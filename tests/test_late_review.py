"""Reviews, readbacks and wake-ups that come long after the send. The same offline lab as test_owned_listener.py, with a movable wall clock."""
import json
import threading
import time

import pytest

from swarmarium import creator_access, launch_authority as ledger, orchestration
from tests.test_removal_execution import refused, rig, uncertain as uncertain_rig  # noqa: F401
from tests.test_removal_pickup import kit, l, lab, owner, q, routes, uncertain, until  # noqa: F401

HOUR = 3_600_000


@pytest.fixture
def clock(monkeypatch):
    """Only the wall clock moves, as when a computer sleeps. renewed() also runs the documented access renewal on the way."""
    class Clock:
        ahead = 0

        def sleep(self, hours):
            self.ahead += int(hours * HOUR)

        def renewed(self, hours, *projects):
            for _ in range(int(hours * 2)):
                self.sleep(0.5)
                for p in projects or ("alpha", "beta"):
                    assert owner.maintain(p) in ("current", "renewed")

    made, ns, seconds = Clock(), time.time_ns, time.time
    monkeypatch.setattr(time, "time_ns", lambda: ns() + made.ahead * 1_000_000)
    monkeypatch.setattr(time, "time", lambda: seconds() + made.ahead / 1000)
    return made


def submitted(lab, title="Core: A", project="alpha"):  # noqa: F811
    a = lab.add(title, project=project)
    lab.tick()
    lab.tick()
    assert lab.status(a, project)["status"] == "SUBMITTED"
    return a


def run(capsys, *args):
    capsys.readouterr()
    l.main(list(args))
    return capsys.readouterr().out


def row(oid, role="reviewer"):
    """This attempt's role as the authority has it."""
    j = l.last(oid)
    with q.opened(j.project) as (d, s, i), s._transaction() as db:
        cur = db.execute("""SELECT e.*, a.token_hash, a.permissions_json, a.active FROM enrolled_devices e
                            JOIN actors a ON a.actor_id=e.agent_id WHERE e.agent_id=?""", (j.get("roles.json")[role],))
        return dict(zip([c[0] for c in cur.description], cur.fetchone()))


def totals(project="alpha"):
    with q.opened(project) as (d, s, i), s._transaction() as db:
        return [db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("launches", "budget_operations", "submissions", "actors")]


def one_of_each(lab, oid):  # noqa: F811
    assert lab.status(oid)["status"] == "APPROVED" and lab.status(oid)["evidence"]["text"].startswith("Read it:")
    assert (lab.sent("core"), lab.units(oid), len(lab.delivered), len(owner.attempts(oid))) == (1, (1, 0), 1, 1)


# Review after the day of its enrollment

@pytest.mark.parametrize("hours,restart", [(23, False), (25, False), (25, True), (75, True)])
def test_a_late_review_is_inspected_and_decided_with_the_same_reviewer(lab, clock, capsys, hours, restart):  # noqa: F811
    a = submitted(lab)
    before, counts = row(a), totals()
    clock.renewed(hours)
    if restart:
        lab.restart()
    lab.tick()
    assert l.NOTES[a] == dict(project="alpha", phase="awaiting review")
    seen = json.loads(run(capsys, "inspect", a))
    after = row(a)
    late = hours > 24
    assert (after["agent_expires_at_ms"] > before["agent_expires_at_ms"]) is late
    assert after["agent_expires_at_ms"] <= l.now() + before["agent_ttl"] * 1000
    changing = ("agent_expires_at_ms", "renewed_at_ms")
    assert {k: v for k, v in after.items() if k not in changing} == {k: v for k, v in before.items() if k not in changing}
    with pytest.raises(l.Refused, match="revision changed"):
        l.main(["decide", a, "0" * 64, "APPROVE", "Wrong"])
    assert run(capsys, "decide", a, seen["sha256"], "APPROVE", "Good").startswith("Recorded")
    lab.tick()
    one_of_each(lab, a)
    assert totals() == counts
    with pytest.raises(l.Refused, match="stale submission"):  # A closed review renews nothing.
        l.main(["decide", a, seen["sha256"], "REQUEST_CHANGES", "Late"])
    clock.renewed(25)
    lab.tick()
    ended = row(a)
    assert not ended["active"] and ended["agent_expires_at_ms"] == after["agent_expires_at_ms"]


def test_late_requested_changes_still_reach_the_same_thread(lab, clock):  # noqa: F811
    a = submitted(lab)
    clock.renewed(26)
    lab.decide(a, "REQUEST_CHANGES", "Add the date")
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 2 and "Add the date" in lab.threads["core"].sent[1]
    clock.renewed(26)
    lab.decide(a)
    lab.tick()
    assert lab.status(a)["evidence"]["revision"] == 2 and lab.units(a) == (2, 0)


def test_a_reviewer_away_for_a_day_is_asked_once_when_it_answers(lab, clock):  # noqa: F811
    def gone(c):
        raise ConnectionError("off")

    here, l.ws.check = l.ws.check, gone
    a = submitted(lab)
    assert not lab.delivered
    clock.renewed(25)
    lab.tick()
    assert not lab.delivered and "cannot be reached" in l.NOTES[a]["reason"]
    l.ws.check = here
    for _ in range(3):
        lab.tick()
    assert l.NOTES[a] == dict(project="alpha", phase="awaiting review")
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


def test_a_late_review_waits_for_the_creators_access(lab, clock):  # noqa: F811
    a = submitted(lab)
    before = row(a)
    clock.sleep(30)  # Nothing ran, not even service.py.
    with pytest.raises(l.Refused, match="Waiting for access to be renewed"):
        l.main(["inspect", a])
    assert row(a) == before
    assert owner.maintain("alpha") == "renewed"
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


@pytest.mark.parametrize("change,words", [
    ("project pause", "paused"), ("pause", "paused"), ("disable", "paused"), ("separate", "own owner approval"),
    ("reviewer", "UNAUTHORIZED"), ("binding", "NOT_FOUND"), ("creator", "UNAUTHORIZED"),
])
def test_ended_access_is_not_renewed_for_a_late_review(lab, clock, change, words):  # noqa: F811
    a, b = submitted(lab), submitted(lab, "Other: B", "beta")
    clock.renewed(25)
    if change == "project pause":
        (q.home("alpha") / "paused").touch()
    elif change == "pause":
        (q.STATE / "PAUSE").touch()
    elif change == "disable":
        lab.save(enabled=False)
    elif change == "separate":
        lab.save(separate_authority=["alpha"])
    else:
        with q.opened("alpha", owner=True) as (d, s, i):
            if change == "reviewer":
                s.revoke_access(device_id=l.last(a).get("roles.json")["reviewer"] + "-device")
            elif change == "creator":
                s.revoke_access(agent_id=q.actor())
            else:
                pin = q.bindings(d)[a]
                creator_access.withdraw(s, work_order_id=a, grant_id=pin["grant_id"], expected_generation=pin["generation"])
    before, other = row(a), row(b)
    for args in (["inspect", a], ["decide", a, "0" * 64, "APPROVE", "Late"]):
        with pytest.raises(l.Refused, match=words):
            l.main(args)
    lab.tick()
    assert row(a) == before and row(b) == other
    with q.opened("alpha") as (d, s, i):
        assert l.last(a).evidence(s)[0].status == "SUBMITTED"
    if "pause" in change:
        for p in (q.home("alpha") / "paused", q.STATE / "PAUSE"):
            p.unlink(missing_ok=True)
        lab.decide(a)
        lab.tick()
        assert lab.status(a)["status"] == "APPROVED"


def test_one_late_review_renews_no_other_reviewer(lab, clock):  # noqa: F811
    a, b, c = submitted(lab), submitted(lab, "Mac Build: B"), submitted(lab, "Other: C", "beta")
    others = row(b), row(c), row(a, "builder"), row(a, "dispatcher")
    clock.renewed(25)
    lab.decide(a)
    assert (row(b), row(c), row(a, "builder"), row(a, "dispatcher")) == others


# Uncertain delivery

@pytest.mark.parametrize("hours,command", [(25, False), (25, True), (75, False)])
def test_a_lost_reply_is_recorded_once_days_later(lab, clock, hours, command):  # noqa: F811
    a = uncertain(lab)
    core = lab.threads["core"]
    core.finish()
    core.reachable = False
    lab.tick()
    counts, builder = totals(), row(a, "builder")
    clock.renewed(hours)
    lab.restart()
    with pytest.raises(l.Refused, match="not reachable"):
        l.reconcile_command(l.find(a))
    core.reachable = True
    if not command:
        lab.tick()
        assert "It is read back." in l.NOTES[a]["reason"]
    if command:
        assert "Recorded" in l.reconcile_command(l.find(a))
    for _ in range(3):
        lab.tick()
    assert l.reconcile_command(l.find(a)) == "Already recorded."
    assert row(a, "builder") == builder  # Nothing can run under it again.
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert totals() == [counts[0], counts[1], counts[2] + 1, counts[3]]


@pytest.mark.parametrize("role", ["builder", "reviewer"])
def test_a_revoked_role_still_ends_a_late_readback(lab, clock, role):  # noqa: F811
    a = uncertain(lab)
    lab.threads["core"].finish()
    lab.threads["core"].reachable = False
    lab.tick()
    clock.renewed(25)
    with q.opened("alpha", owner=True) as (d, s, i):
        s.revoke_access(device_id=l.last(a).get("roles.json")[role] + "-device")
    before = row(a)
    lab.threads["core"].reachable = True
    with pytest.raises(l.Refused, match="REVOKED"):
        l.reconcile_command(l.find(a))
    assert row(a) == before and lab.units(a) == (0, 1) and lab.sent("core") == 1


@pytest.mark.parametrize("renewal", [False, True])
def test_reconcile_during_a_pause_changes_nothing(lab, renewal):  # noqa: F811
    a = uncertain(lab)
    lab.threads["core"].finish()
    (q.STATE / "PAUSE").touch()
    before = sorted(p.name for p in l.find(a).path.iterdir())
    with pytest.raises(l.Refused, match="after resume"):
        l.reconcile_command(l.find(a))
    assert sorted(p.name for p in l.find(a).path.iterdir()) == before
    if renewal:  # service.py goes on during this pause.
        assert owner.maintain("alpha", 90000000) == "renewed"
    (q.STATE / "PAUSE").unlink()
    assert "Recorded" in l.reconcile_command(l.find(a))
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


def test_a_pause_after_a_crash_keeps_it_recoverable(lab, clock, monkeypatch):  # noqa: F811
    """The process died while the turn ran, so nothing says that it is uncertain. Its access is renewed during the pause."""
    class Crash(BaseException):
        pass

    def pump(deadline):
        raise Crash

    core, a = lab.threads["core"], lab.add("Core: A")
    with monkeypatch.context() as m:
        m.setattr(core, "pump_notification", pump)
        with pytest.raises(Crash):
            l.lane("alpha")
    core.finish()
    lab.restart()
    (q.STATE / "PAUSE").touch()
    lab.tick()
    assert not l.find(a).has("uncertain.json")
    clock.renewed(25)
    (q.STATE / "PAUSE").unlink()
    for _ in range(3):
        lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


def test_a_pause_while_a_found_turn_is_read_back_keeps_it_recoverable(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(l, "GRACE_MS", 120000)
    a = uncertain(lab)
    l.RETRY.clear()
    l.tick()
    until(lambda: a in l.RUNNING and not l.find(a).has("uncertain.json"))
    (q.STATE / "PAUSE").touch()
    l.LANES["alpha"].join(20)
    assert lab.threads["core"].turns[-1]["status"] == "inProgress"
    lab.threads["core"].finish()
    (q.STATE / "PAUSE").unlink()
    for _ in range(3):
        lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


def test_a_pause_during_a_failing_readback_keeps_it_recoverable(lab, monkeypatch):  # noqa: F811
    a = uncertain(lab)
    core, real = lab.threads["core"], l.routes.connect
    core.finish()

    @kit.contextmanager
    def connect(c, target):
        (q.STATE / "PAUSE").touch()
        raise kit.Hold("native_reply_lost")
        yield

    with monkeypatch.context() as m:
        m.setattr(l.routes, "connect", connect)
        l.RETRY.clear()
        l.lane("alpha")
    assert l.routes.connect is real and not l.find(a).has("released.json")
    (q.STATE / "PAUSE").unlink()
    for _ in range(3):
        lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


@pytest.mark.parametrize("error,words", [
    (ConnectionError("off"), "cannot be reached now"), (TimeoutError("thread/read"), "cannot be reached now"),
    (routes.Setup("Check cli in policy.json."), "Check cli"), (ValueError(("thread/read", -1)), "Codex refused"),
])
def test_reconcile_of_a_review_request_says_why_the_reviewer_did_not_answer(lab, error, words):  # noqa: F811
    lab.delivery = None
    a = submitted(lab)

    def find(*args):
        raise error

    l.ws.find = find  # The lab restores it.
    with pytest.raises(l.Refused, match=words):
        l.main(["reconcile", a])
    lab.tick()
    assert l.NOTES[a]["phase"] == "review uncertain" and len(lab.delivered) == 1 and not l.find(a).has("review-queue.json")


# A computer that slept while the thread worked

def working(lab):  # noqa: F811
    """One order whose turn runs, watched by a lane as in the running listener. Return it and the interrupts that thread gets."""
    core, stops = lab.threads["core"], []
    core.gate.clear()
    real = core.rpc

    def rpc(method, **p):
        if method == "turn/interrupt":
            stops.append(p["turnId"])
        return real(method, **p)

    core.rpc = rpc
    a = lab.add("Core: A")
    l.tick()
    until(lambda: lab.sent("core") == 1 and l.RUNNING.get(a) and l.RUNNING[a].stream and l.RUNNING[a].stream.turn)
    until(lambda: _launch(a).get("start_confirmed"))
    return a, stops


def _launch(oid):
    with q.opened("alpha") as (d, s, i):
        return l.last(oid).evidence(s)[1]


def keeps_its_reason(lab, a, reason):  # noqa: F811
    """Later passes, a lost host and a restart add what they find. They never replace why the turn was stopped, and send nothing."""
    core = lab.threads["core"]
    for step in ("read back", "again", "away", "restart"):
        core.reachable = step != "away"
        if step == "restart":
            lab.restart()
        lab.tick()
        said = l.NOTES[a]["reason"]
        assert l.NOTES[a]["phase"] == "uncertain" and said.count(reason) == 1 and said == l.find(a).get("uncertain.json")["reason"]
        assert ("Its host is not reachable." if step == "away" else "The turn ended without a result.") in said
        assert "Nothing was sent again." in said
    assert lab.sent("core") == 1 and lab.units(a) == (0, 1) and _launch(a).get("submission") is None


@pytest.mark.parametrize("minutes,rotated", [(5, False), (45, False), (45, True), (180, False)])
def test_a_turn_survives_the_sleep_of_this_computer(lab, clock, minutes, rotated):  # noqa: F811
    a, stops = working(lab)
    clock.sleep(minutes / 60)
    time.sleep(2.5)  # More than one check of the turn.
    assert a in l.RUNNING and not stops
    if rotated:
        assert owner.maintain("alpha", 90000000) == "renewed"
        time.sleep(1.5)
        assert a in l.RUNNING and not stops
    assert (_launch(a)["expires_at_ms"] <= l.now()) is (minutes > 30)  # An ended lease stays ended.
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops


@pytest.mark.parametrize("change,renewed,reason", [
    ("pause", False, "The owner paused pickup."), ("withdraw", False, "The route was withdrawn."), ("limit", False, "max_seconds"),
    ("day", False, "access behind this order has ended"), ("cancel", False, "It was cancelled."), ("access", False, "It was cancelled."),
    ("grant", True, "access behind this order has ended"), ("binding", False, "access behind this order has ended"),
    ("binding", True, "access behind this order has ended"),
])
def test_after_the_sleep_every_real_stop_still_interrupts(lab, clock, change, renewed, reason):  # noqa: F811
    if change == "limit":
        lab.save(max_seconds=2400)
    a, stops = working(lab)
    clock.sleep(25 if change == "day" else 45 / 60)
    if change not in ("limit", "day"):
        time.sleep(1.5)
        assert a in l.RUNNING and not stops
    if renewed:
        assert owner.maintain("alpha", 90000000) == "renewed"
    if change == "pause":
        (q.STATE / "PAUSE").touch()
    elif change == "withdraw":
        lab.save(targets=lab.config["targets"][1:])
    elif change == "cancel":
        launch = _launch(a)["launch_id"]
        with q.opened("alpha", owner=True) as (d, s, i):
            orchestration.cancel_local(s, launch)
    elif change == "access":
        with q.opened("alpha", owner=True) as (d, s, i):
            s.revoke_access(agent_id=q.actor())
    elif change in ("grant", "binding"):
        with q.opened("alpha", owner=True) as (d, s, i):
            pin = q.bindings(d)[a]
            if change == "grant":
                orchestration.revoke_grant(s, pin["grant_id"])
            else:
                creator_access.withdraw(s, work_order_id=a, grant_id=pin["grant_id"], expected_generation=pin["generation"])
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and a not in l.RUNNING and l.NOTES[a]["phase"] == "uncertain" and reason in l.NOTES[a]["reason"]
    (q.STATE / "PAUSE").unlink(missing_ok=True)
    keeps_its_reason(lab, a, reason)


@pytest.fixture
def between(monkeypatch, clock):
    """Sleep once inside a check of the running turn: after this side looked at the lease and before the authority does."""
    slept, armed, real = threading.Event(), [], l.participant.SwarmariumClient.scoped_call

    def scoped_call(self, name, body):
        if armed and body.get("action") == "check":
            hours, change = armed.pop()
            change()
            clock.sleep(hours)
            slept.set()
        return real(self, name, body)

    def sleep(hours, change=lambda: None):
        armed.append((hours, change))
        assert slept.wait(20)

    monkeypatch.setattr(l.participant.SwarmariumClient, "scoped_call", scoped_call)
    return sleep


@pytest.mark.parametrize("change,hours,reason", [
    ("limit", 45 / 60, "max_seconds"), ("day", 25, "access behind this order has ended"),
    ("pause", 45 / 60, "The owner paused pickup."), ("withdraw", 45 / 60, "The route was withdrawn."),
])
def test_a_stop_says_why_when_the_authority_sees_the_sleep_first(lab, between, change, hours, reason):  # noqa: F811
    if change == "limit":
        lab.save(max_seconds=2400)
    a, stops = working(lab)
    between(hours, {"pause": (q.STATE / "PAUSE").touch,
                    "withdraw": lambda: lab.save(targets=lab.config["targets"][1:])}.get(change, lambda: None))
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and a not in l.RUNNING and l.NOTES[a]["phase"] == "uncertain" and reason in l.NOTES[a]["reason"]
    (q.STATE / "PAUSE").unlink(missing_ok=True)
    keeps_its_reason(lab, a, reason)


def test_a_turn_survives_when_the_authority_sees_the_sleep_first(lab, between):  # noqa: F811
    a, stops = working(lab)
    between(45 / 60)
    time.sleep(1.5)
    assert a in l.RUNNING and not stops
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops


@pytest.mark.parametrize("paused", [False, True])
def test_a_session_that_ages_inside_one_check_is_no_stop(lab, clock, monkeypatch, paused):  # noqa: F811
    a, stops = working(lab)
    slept, real = threading.Event(), l.SqliteStore._publish_session

    def publish(*args):
        result = real(*args)
        if not slept.is_set():
            if paused:
                (q.STATE / "PAUSE").touch()
            clock.sleep(5 / 60)
            slept.set()
        return result

    monkeypatch.setattr(l.SqliteStore, "_publish_session", publish)
    assert slept.wait(20)
    if paused:
        l.LANES["alpha"].join(20)
        assert len(stops) == 1 and l.NOTES[a]["reason"] == "The owner paused pickup."
        return
    time.sleep(2.5)  # More than one check of the turn.
    assert a in l.RUNNING and not stops
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops


def test_an_old_usage_reading_after_the_sleep_is_read_again(lab, clock):  # noqa: F811
    spent = []

    def call(method, **p):
        return {"account/read": dict(account=dict(type="chatgpt"), workspaceRouting=dict(chatgptAccountId="x")),
                "account/rateLimits/read": dict(accountId="x", ordinaryUsageAllowed=not spent, rateLimits=dict(
                    spendControlReached=False, credits=dict(hasCredits=False, unlimited=False, balance="0")))}[method]

    lab.threads["core"]._call = call
    lab.save(usage="included-only")
    a, stops = working(lab)
    host = l.RUNNING[a]
    clock.sleep(45 / 60)
    # A tool item can complete before the next check.
    host._notify("item/completed", dict(threadId=host.thread_id, turnId=host.stream.turn, item=dict(type="commandExecution", id="c")))
    time.sleep(2.5)
    assert a in l.RUNNING and not stops
    spent.append(True)
    clock.sleep(2 / 60)
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and "usage policy" in l.NOTES[a]["reason"]


def test_a_reply_lost_over_the_sleep_is_read_back(lab, clock):  # noqa: F811
    a, _ = working(lab)
    clock.sleep(45 / 60)
    core = lab.threads["core"]
    core.reachable = False
    l.LANES["alpha"].join(20)
    assert l.NOTES[a]["phase"] == "uncertain"
    core.finish()
    core.reachable = True
    for _ in range(3):
        lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


# The authority itself

def test_the_reviewer_of_a_pending_answer_only_is_renewed(rig):  # noqa: F811
    peer = rig.route("one")
    oid = rig.order()
    rig.install(peer, selection=rig.select(oid))
    peer.begin()
    launch = lambda: rig.latest(oid)["launch_id"]
    grant = lambda: rig.grant["grant_id"]
    refused("NO_REVIEW_DUE", ledger.renew_reviewer, rig.store, launch(), grant())  # Still running.
    peer.give()
    refused("NOT_FOUND", ledger.renew_reviewer, rig.store, "0" * 32, grant())
    # The owner enrolled this reviewer for an hour at a time.
    assert ledger.renew_reviewer(rig.store, launch(), grant()) == rig.store._now_ms() + HOUR
    event = rig.store.enrollment_history()[-1]
    assert (event["action"], event["agent_id"], event["agent_ttl"]) == ("renewed", "reviewer", 3600)
    old = grant()
    rig.rotate([oid])
    refused("UNAUTHORIZED", ledger.renew_reviewer, rig.store, launch(), old)
    ledger.renew_reviewer(rig.store, launch(), grant())
    rig.review(oid)
    refused("NO_REVIEW_DUE", ledger.renew_reviewer, rig.store, launch(), grant())


def test_only_an_attempt_that_can_still_be_recorded_renews_its_reviewer(rig):  # noqa: F811
    with uncertain_rig(rig) as (a, oid):
        lid = rig.latest(oid)["launch_id"]
        assert ledger.renew_reviewer(rig.store, lid, rig.grant["grant_id"])
        orchestration.cancel_local(rig.store, lid)
        refused("NO_REVIEW_DUE", ledger.renew_reviewer, rig.store, lid, rig.grant["grant_id"])
        refused("CANCELLED", a.recover)


def test_another_owners_work_renews_no_reviewer(rig):  # noqa: F811
    with uncertain_rig(rig, shared=True) as (_, oid):
        refused("PROJECT_BOUNDARY", ledger.renew_reviewer, rig.store, rig.latest(oid)["launch_id"], rig.grant["grant_id"])


def test_racing_late_decisions_record_one_review(lab, clock):  # noqa: F811
    a = submitted(lab)
    clock.renewed(25)
    sha, said = l.answer_of(l.last(a))["receipt"]["output_sha256"], []

    def decide(verdict):
        try:
            l.decide(l.last(a), sha, verdict, "Checked")
            said.append(verdict)
        except l.Refused:
            pass

    threads = [threading.Thread(target=decide, args=(v,)) for v in ("APPROVE", "REQUEST_CHANGES", "APPROVE")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    with q.opened("alpha") as (d, s, i), s._transaction() as db:
        assert len(said) == 1 and db.execute("SELECT verdict FROM reviews").fetchall() == [(said[0],)]
