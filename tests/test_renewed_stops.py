"""A real stop after the computer slept and the creator's access was renewed. The same offline lab as test_late_review.py."""
import json
import time

import pytest

from swarmarium import launch_authority as ledger, orchestration
from tests.test_late_review import _launch, clock, one_of_each, totals, working  # noqa: F401
from tests.test_removal_pickup import l, lab, owner, q, uncertain  # noqa: F401

CHANGES = ["pause", "project pause", "disable", "usage", "withdraw", "edit"]


def renewed(lab, clock):  # noqa: F811
    """A turn that still runs after its lease ended in the sleep and the regular renewal moved its access on."""
    a, stops = working(lab)
    clock.sleep(45 / 60)
    time.sleep(1.5)
    assert owner.maintain("alpha", 90000000) == "renewed"
    time.sleep(1.2)
    assert a in l.RUNNING and not stops and _launch(a)["stop_reason"] == ledger.ROUTE_REPLACED
    return a, stops


def choose(lab, change):  # noqa: F811
    """Make one choice of the owner. Return how to take it back."""
    if change in ("pause", "project pause"):
        path = q.STATE / "PAUSE" if change == "pause" else q.home("alpha") / "paused"
        path.touch()
        return path.unlink
    key, value = {
        "disable": ("enabled", False), "usage": ("usage", "included-only"),
        "withdraw": ("targets", lab.config["targets"][1:]),
        "edit": ("targets", [dict(lab.config["targets"][0], model="another-model"), *lab.config["targets"][1:]]),
    }[change]
    before = lab.config.get(key)
    lab.save(**{key: value})

    def back():
        if before is None:
            lab.config.pop(key)
            lab.save()
        else:
            lab.save(**{key: before})
    return back


def late(lab, a):  # noqa: F811
    """The turn completed just as the interrupt arrived. Every later pass and an explicit readback may look for it."""
    lab.threads["core"].finish()
    for _ in range(3):
        l.RETRY.clear()
        lab.tick()
    try:
        l.reconcile_command(l.find(a))
    except l.Refused:
        pass
    lab.tick()
    return _launch(a).get("submission")


def never_delivered(lab, a, counts):  # noqa: F811
    assert late(lab, a) is None and not lab.delivered
    assert lab.sent("core") == 1 and lab.units(a) == (0, 1) and len(owner.attempts(a)) == 1 and totals() == counts
    with q.opened("alpha") as (d, s, i), s._transaction() as db:
        route = _route(db)
        assert db.execute("SELECT revoked_ms FROM scoped_grants WHERE grant_id=?", (route["peer_id"],)).fetchone()[0]


def _route(db):
    return json.loads(db.execute("SELECT route FROM supervised_route").fetchone()[0])


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", CHANGES)
def test_a_stop_after_the_renewal_outlives_its_reversal(lab, clock, change, restart):  # noqa: F811
    a, stops = renewed(lab, clock)
    counts, back = totals(), choose(lab, change)
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and a not in l.RUNNING
    if restart:
        lab.restart()
    back()
    never_delivered(lab, a, counts)
    assert _launch(a)["stop_reason"] == "POLICY_REVOKED"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("sleep", [False, True])
@pytest.mark.parametrize("change", CHANGES)
def test_a_stop_taken_back_while_it_interrupts_is_still_a_stop(lab, clock, change, sleep, restart):  # noqa: F811
    a, stops = renewed(lab, clock) if sleep else working(lab)
    core, counts, back = lab.threads["core"], totals(), []
    real = core.rpc

    def rpc(method, **p):
        if method == "turn/interrupt":
            back.pop()()
        return real(method, **p)

    core.rpc = rpc
    back.append(choose(lab, change))
    l.LANES["alpha"].join(20)
    assert len(stops) == 1 and not back
    if restart:
        lab.restart()
    never_delivered(lab, a, counts)
    assert _launch(a)["stop_reason"] == "POLICY_REVOKED"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("sleep", [False, True])
@pytest.mark.parametrize("change", CHANGES)
def test_a_stop_outlives_a_crash_at_the_interrupt(lab, clock, change, sleep):  # noqa: F811
    """The process ends there, before it can record anything else. The owner then takes the choice back."""
    a, stops = renewed(lab, clock) if sleep else working(lab)
    core, counts = lab.threads["core"], totals()
    real = core.rpc

    def rpc(method, **p):
        if method == "turn/interrupt":
            stops.append(p["turnId"])
            raise SystemExit
        return real(method, **p)

    core.rpc = rpc
    back = choose(lab, change)
    l.LANES["alpha"].join(20)
    path = l.last(a).path
    assert len(stops) == 1 and not (path / "uncertain.json").exists() and not (path / "released.json").exists()
    core.rpc = real
    lab.restart()
    back()
    never_delivered(lab, a, counts)
    assert _launch(a)["stop_reason"] == "POLICY_REVOKED"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_crash_without_a_stop_still_delivers_once(lab, clock):  # noqa: F811
    a, stops = renewed(lab, clock)
    core = lab.threads["core"]
    real = core.pump_notification

    def crash(*args):
        raise SystemExit

    core.pump_notification = crash
    l.LANES["alpha"].join(20)
    core.pump_notification = real
    lab.restart()
    assert late(lab, a) and not stops
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)


def test_a_stop_that_cannot_be_saved_still_interrupts(lab, clock, monkeypatch):  # noqa: F811
    a, stops = renewed(lab, clock)
    counts, real = totals(), l.put

    def put(path, obj):
        if path.name == "stopped.json":
            raise OSError("full")
        real(path, obj)

    monkeypatch.setattr(l, "put", put)
    back = choose(lab, "usage")
    l.LANES["alpha"].join(20)
    back()
    assert len(stops) == 1
    never_delivered(lab, a, counts)


def test_a_cancellation_after_the_renewal_stays_one(lab, clock):  # noqa: F811
    a, stops = renewed(lab, clock)
    launch, counts = _launch(a)["launch_id"], totals()
    with q.opened("alpha", owner=True) as (d, s, i):
        orchestration.cancel_local(s, launch)
    l.LANES["alpha"].join(20)
    assert len(stops) == 1
    lab.restart()
    never_delivered(lab, a, counts)


@pytest.mark.parametrize("end", ["finished", "lost", "lost and restarted", "lost and paused"])
def test_sleep_and_renewal_alone_still_deliver_once(lab, clock, end):  # noqa: F811
    a, stops = renewed(lab, clock)
    core = lab.threads["core"]
    if end == "finished":
        core.gate.set()
        l.LANES["alpha"].join(20)
        lab.tick()
    else:
        core.reachable = False
        l.LANES["alpha"].join(20)
        assert _launch(a)["stop_reason"] == ledger.ROUTE_REPLACED
        if end == "lost and restarted":
            lab.restart()
        if end == "lost and paused":  # Nothing ran under this pause any more.
            back = choose(lab, "pause")
            lab.tick()
            back()
        core.reachable = True
        assert late(lab, a)
    lab.tick()
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
    assert not stops or end != "finished"  # A lost connection is let go with one attempt to interrupt.


def test_a_renewal_with_time_left_on_the_lease_frees_the_route_at_once(lab):  # noqa: F811
    a = uncertain(lab)
    assert owner.maintain("alpha", 90000000) == "renewed"
    assert late(lab, a) and l.find(a).has("released.json")
    lab.decide(a)
    lab.tick()
    one_of_each(lab, a)
