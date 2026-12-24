"""Included-only work when the computer sleeps inside one check of a running turn. The lease outlives the usage reading."""
import time

import pytest

from swarmarium import creator_access, orchestration
from tests.test_late_review import _launch, between, clock, one_of_each, working  # noqa: F401
from tests.test_removal_pickup import l, lab, owner, q, routes, until  # noqa: F401

SHORT = 10 / 60


@pytest.fixture
def meter(lab):  # noqa: F811
    """The account of the core thread, included-only and covered until a test says otherwise."""
    class Meter:
        reads, spent, broken, during = 0, False, None, None

        def call(self, method, **p):
            if method == "account/read":
                return dict(account=dict(type="chatgpt"), workspaceRouting=dict(chatgptAccountId="x"))
            assert method == "account/rateLimits/read"
            self.reads += 1
            act, self.during = self.during, None
            if act:
                act()
            if self.broken == "refused":
                raise routes.dt.Hold("native_refused")
            if self.broken == "shape":
                return {}
            return dict(accountId="x", ordinaryUsageAllowed=not self.spent, rateLimits=dict(
                spendControlReached=False, credits=dict(hasCredits=False, unlimited=False, balance="0")))

    made = Meter()
    lab.threads["core"]._call = made.call
    lab.save(usage="included-only")
    return made


def finish(lab, a, stops):  # noqa: F811
    """The turn ends normally. It was sent, returned and settled once."""
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops


def stopped(lab, a, stops, reason):  # noqa: F811
    """The turn was interrupted once, for that reason. Its unit stays reserved and it is never sent again."""
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and a not in l.RUNNING and l.NOTES[a]["phase"] == "uncertain" and reason in l.NOTES[a]["reason"]
    (q.STATE / "PAUSE").unlink(missing_ok=True)
    lab.tick()
    assert lab.sent("core") == 1 and lab.units(a) == (0, 1) and _launch(a).get("submission") is None


@pytest.mark.parametrize("minutes", [4, 6, 10, 25])
def test_a_short_sleep_inside_a_check_reads_the_usage_again(lab, meter, between, minutes):  # noqa: F811
    a, stops = working(lab)
    host, before = l.RUNNING[a], meter.reads
    between(minutes / 60)
    time.sleep(2.5)  # More than one check of the turn.
    assert a in l.RUNNING and not stops
    assert _launch(a)["expires_at_ms"] > l.now()
    assert meter.reads > before and l.now() - host.read_at < routes.USAGE_AGAIN_MS
    assert not l.last(a).refused
    finish(lab, a, stops)


def test_each_sleep_needs_its_own_reading(lab, meter, between, clock):  # noqa: F811
    a, stops = working(lab)
    before = meter.reads
    meter.during = lambda: clock.sleep(SHORT)  # Again, while the account is being asked. That answer is old too.
    between(SHORT)
    time.sleep(2.5)
    assert a in l.RUNNING and not stops and meter.reads >= before + 2
    finish(lab, a, stops)


def test_a_reading_counts_from_the_question(lab, meter, clock):  # noqa: F811
    a, stops = working(lab)
    host = l.RUNNING[a]
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    meter.during = lambda: clock.sleep(SHORT)
    host.covered()
    assert l.now() - host.read_at >= routes.USAGE_MS
    assert routes.usage_hold(l.config(), [host.row], strict=True)


@pytest.mark.parametrize("state,reason", [("spent", "usage policy"), ("refused", "could not be read"), ("shape", "usage policy")])
def test_usage_that_ran_out_or_cannot_be_read_still_interrupts(lab, meter, between, state, reason):  # noqa: F811
    a, stops = working(lab)

    def change():
        if state == "spent":
            meter.spent = True
        else:
            meter.broken = state

    between(SHORT, change)
    stopped(lab, a, stops, reason)


@pytest.mark.parametrize("change,reason", [
    ("pause", "The owner paused pickup."), ("withdraw", "The route was withdrawn."), ("limit", "max_seconds"),
    ("unknown", "unknown usage choice"), ("host", "usage policy"), ("cancel", ""), ("grant", ""), ("binding", ""),
])
@pytest.mark.parametrize("late", [False, True])
def test_every_real_stop_still_interrupts(lab, meter, between, change, reason, late):  # noqa: F811
    """Also when it lands only while the usage is being read again."""
    if change == "limit":
        if late:
            pytest.skip("It passes with the sleep itself.")
        lab.save(max_seconds=300)
    a, stops = working(lab)
    launch = _launch(a)["launch_id"]

    def act():
        if change == "pause":
            (q.STATE / "PAUSE").touch()
        elif change == "withdraw":
            lab.save(targets=lab.config["targets"][1:])
        elif change == "unknown":
            lab.save(usage="nonsense")
        elif change == "host":
            lab.save(hosts={k: dict(v, cli=v["cli"] + "x") for k, v in lab.config["hosts"].items()})
        elif change != "limit":
            with q.opened("alpha", owner=True) as (d, s, i):
                pin = q.bindings(d)[a]
                if change == "cancel":
                    orchestration.cancel_local(s, launch)
                elif change == "grant":
                    orchestration.revoke_grant(s, pin["grant_id"])
                else:
                    creator_access.withdraw(s, work_order_id=a, grant_id=pin["grant_id"], expected_generation=pin["generation"])

    if late:
        meter.during = act
    between(SHORT, (lambda: None) if late else act)
    stopped(lab, a, stops, reason)


def test_another_refusal_is_not_taken_for_an_old_reading(lab, meter, between, monkeypatch):  # noqa: F811
    """The same code from the authority, and usage that is covered. The repeated check refuses it."""
    a, stops = working(lab)

    def attest(*args):
        raise l.Refused("authority changed")

    between(SHORT, lambda: monkeypatch.setattr(l, "attest", attest))
    stopped(lab, a, stops, "authority changed")


def test_a_turn_that_ends_while_usage_is_read_keeps_its_answer(lab, meter, between):  # noqa: F811
    a, stops = working(lab)
    stream = l.RUNNING[a].stream

    def end():
        meter.spent = True
        lab.threads["core"].gate.set()
        lab.threads["core"].pump_notification(0)  # Its last events arrive with the reply.
        assert stream.ended

    meter.during = end
    between(SHORT)
    finish(lab, a, stops)


def test_nothing_new_is_sent_on_an_old_reading(lab, meter, clock, monkeypatch):  # noqa: F811
    """The same sleep in the last check before the send."""
    core, real, slept = lab.threads["core"], l.participant.SwarmariumClient.scoped_call, []

    def scoped_call(self, name, body):
        host = next((h for h in l.RUNNING.values() if h), None)
        if not slept and body.get("action") == "check" and host and host.observed and not host.stream:
            slept.append(lab.sent("core"))
            clock.sleep(SHORT)
        return real(self, name, body)

    monkeypatch.setattr(l.participant.SwarmariumClient, "scoped_call", scoped_call)
    a = lab.add("Core: A")
    lab.tick()
    assert slept == [0] and lab.sent("core") == 0 and lab.units(a) == (0, 0)
    assert "It was not sent." in l.NOTES[a]["reason"] and core.gate.is_set()


@pytest.mark.parametrize("inside", [False, True])
def test_a_lease_that_ends_later_is_not_blamed_on_usage(lab, meter, between, clock, inside):  # noqa: F811
    a, stops = working(lab)
    if not inside:
        between(SHORT)
        time.sleep(1.5)
        clock.sleep(45 / 60)
    else:
        between(45 / 60)
    time.sleep(1.5)
    assert a in l.RUNNING and not stops
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    assert "lease ended" in l.NOTES[a]["reason"] and "usage" not in l.NOTES[a]["reason"]
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize("usage", ["spent", "refused"])
@pytest.mark.parametrize("choice", [None, "pause", "unknown"])
def test_a_choice_is_kept_when_usage_ends_the_turn(lab, meter, between, clock, choice, usage, inside, crash):  # noqa: F811
    """The choice is taken back at the interrupt. Usage alone is no choice, so its late answer still counts."""
    a, stops = working(lab)
    core, pause, kept = lab.threads["core"], q.STATE / "PAUSE", []
    real, path = core.rpc, l.last(a).path

    def change():
        if choice == "pause":
            pause.touch()
        elif choice:
            lab.save(usage="nonsense")
        if usage == "spent":
            meter.spent = True
        else:
            meter.broken = usage

    def rpc(method, **p):
        if method == "turn/interrupt":
            kept.append((path / "stopped.json").exists())
            pause.unlink(missing_ok=True)
            lab.save(usage="included-only")
            if crash:
                stops.append(p["turnId"])
                raise SystemExit
        return real(method, **p)

    core.rpc = rpc
    if inside:
        between(SHORT, change)
    else:
        change()
        clock.sleep(SHORT)
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and kept == [bool(choice)]
    core.rpc, meter.spent, meter.broken = real, False, None
    if crash:
        lab.restart()
    core.finish()
    for _ in range(3):
        l.RETRY.clear()
        lab.tick()
    assert bool(_launch(a).get("submission")) == (not choice)
    assert lab.sent("core") == 1 and lab.units(a) == ((0, 1) if choice else (1, 0))
