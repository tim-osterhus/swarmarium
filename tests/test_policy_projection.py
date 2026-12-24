"""Policy method, authorization decision and the original reason are independent."""

import json

import pytest

from swarmarium import capability_proof as proof
from swarmarium import local_worker, orchestration, standing, supervised, t3
from swarmarium.models import SwarmariumError, hash_request
from tests.activation_replay import Lab
from tests.capability_replay import advertise, install, profile, qualify, route
from tests.policy_replay import generic, scope
from tests.test_capability_selection import intake, ready, started
from tests.test_peer_handoff import Rig
from tests.test_standing import brief, row, setup


@pytest.fixture
def capability_lab(tmp_path):
    d = setup(tmp_path, model=t3.MODEL)
    d.tokens = d.actors
    d.seed("alternate", ["work:read", "work:claim", "work:submit"])
    (tmp_path / "alternate").mkdir(mode=0o700)
    try:
        yield d
    finally:
        d.store.close()


def live_requirement():
    # Only a requirement. There is no tool, provider or network execution.
    return proof.profile(
        ["https://first.example.org/a", "https://second.example.org/b"],
        interactive=False,
        max_bytes=2048,
        simulation=False,
    )


def assert_blocked(read, decision, reason):
    summary = read("get_briefing")
    authorization = summary["authorization"]
    assert (
        authorization["mode"],
        authorization["decision"],
        authorization["reason"],
        authorization["next"],
    ) == ("policy", decision, reason, "renew")
    assert summary["reason"] == reason and summary["waiting_on"] == "dispatcher"
    item = read("get_attention", reference=summary["attention"])
    assert item["kind"] == "blocker" and item["options"] == [] and item["decision_surface"] is None
    assert read("list_attention")["items"] == [item]
    assert read("project_snapshot")["authorization"] == item["authorization"] == authorization
    events = read("list_activity")["events"]
    assert events == summary["changes"]
    if decision == "exception":
        (event,) = [e for e in events if e["kind"] == "policy_exception"]
        assert (event["mode"], event["decision"], event["reason"]) == ("policy", decision, reason)
    assert not any(value in json.dumps([summary, item]) for value in ('"manual"', '"dispatch"'))
    return summary


@pytest.mark.parametrize(
    "reason", ["NO_POLICY", "SESSION_UNAVAILABLE", "LIVE_PROOF_REQUIRED", "POLICY_EXPIRED"]
)
def test_method_at_write_and_on_legacy_reads(capability_lab, reason):
    d = capability_lab
    spec = live_requirement() if reason == "LIVE_PROOF_REQUIRED" else profile()
    worker = route(d)
    if reason == "SESSION_UNAVAILABLE":
        advertise(d, worker, spec, budget=False)
        qualify(d, worker, spec)
        d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
    if reason != "NO_POLICY":
        install(d, [worker], spec)
    if reason == "POLICY_EXPIRED":
        d.clock.advance(90001)
    r = intake(d, spec)
    decision = "pending" if reason == "NO_POLICY" else "exception"
    assert row(d, r)["evaluation"] == dict(
        mode="policy",
        decision=decision,
        reason=reason,
        policy_revision=None if reason == "NO_POLICY" else 1,
    )
    with pytest.raises(SwarmariumError) as exc:
        d.approve(r)
    assert exc.value.code == "POLICY_ONLY"

    def creator(op, **opts):
        return orchestration.scoped_call(
            d.store, d.token, "supervised_read", dict(scope(r), operation=op, options=opts)
        )

    def dispatcher(op, **opts):
        return supervised.read_dispatcher(d.store, d.devices["dispatcher"], op, **scope(r), **opts)

    fresh = assert_blocked(creator, decision, reason)
    assert fresh["authorization"]["policy_state"] == (
        None if reason == "NO_POLICY" else "expired" if reason == "POLICY_EXPIRED" else "active"
    )
    # Recreate an old record without rewriting decisions or approval history on read.
    with d.store._transaction(write=True) as conn:
        conn.execute("UPDATE launches SET record=json_set(record,'$.evaluation.mode','manual')")
    d.restart()
    assert assert_blocked(creator, decision, reason) == fresh
    # The creator alone gets the independent input-verification action.
    assert assert_blocked(dispatcher, decision, reason) == fresh | {"independent_work": []}
    assert supervised.activity(d.store, d.token, **scope(r)) == fresh["changes"]
    assert d.outcome(r)["blocker_code"] == reason
    if decision == "exception":
        old = [e | {"mode": "manual"} if e["kind"] == "policy_exception" else e for e in fresh["changes"]]
        with pytest.raises(SwarmariumError) as err:
            creator("list_activity", since=fresh["cutoff"] | {"prefix": hash_request(old)})
        assert err.value.code == "STALE_CUTOFF"
    assert creator("list_activity", since=fresh["cutoff"])["events"] == []
    with d.store._transaction() as conn:
        assert conn.execute(
            "SELECT json_extract(record,'$.evaluation.mode'),attempt_id FROM launches"
        ).fetchone() == ("manual", None)
        assert conn.execute("SELECT count(*) FROM budget_operations").fetchone() == (0,)


def test_selected_original_status_and_dispatcher_history():
    with Lab(False) as lab:
        creator, client, selected, sibling = generic(lab)
        selected.pop("sources")
        spec = live_requirement()
        r = install(lab, [route(lab)], spec, creator=creator, selection=selected)
        oid = selected["work_order_id"]
        assert row(lab, r)["evaluation"]["mode"] == "policy"
        with lab.store._transaction(write=True) as conn:
            conn.execute("UPDATE launches SET record=json_set(record,'$.evaluation.mode','manual')")

        def dispatcher(op, **opts):
            return supervised.read_dispatcher(
                lab.store, lab.devices["dispatcher"], op, project_id="sandbox", work_order_id=oid, **opts
            )

        view = assert_blocked(dispatcher, "exception", "LIVE_PROOF_REQUIRED")
        status = client.scoped_call("work_status", {"work_order_id": oid})
        assert (
            status["authorization"] == view["authorization"] and status["capability"]["next"] == "qualify"
        )
        assert status["evidence"] is None
        assert client.scoped_call("work_status", {"work_order_id": sibling["work_order_id"]}) == sibling


def test_selection_without_capability_never_advertises_dispatch(capability_lab):
    # New static selections roll back on evaluation failure. Exercise the read boundary
    # separately, without depending on the presence of a capability profile.
    d = capability_lab
    record = {
        "state": "requested",
        "request": {"expected_version": 1},
        "supervised": {"selection": {"version": 1}, "input_sha256": "a" * 64, "route": {}},
        "evaluation": dict(
            mode="manual", decision="exception", reason="SESSION_UNAVAILABLE", policy_revision=1
        ),
    }
    with d.store._transaction() as conn:
        reason = supervised._blocker(d.store, conn, record, None)
        auth = standing.view(d.store, conn, record, {"blocker_code": reason})
    assert reason == auth["reason"] == "SESSION_UNAVAILABLE"
    assert (auth["mode"], auth["next"], auth["decision"]) == ("policy", "renew", "exception")


def test_permitted_then_expired_is_not_waiting_for_dispatch(capability_lab):
    d = capability_lab
    r = ready(d)
    auth = brief(d, r)["authorization"]
    assert (auth["mode"], auth["decision"], auth["next"]) == ("policy", "authorized", "wait")
    d.clock.advance(90001)
    summary = brief(d, r)
    assert summary["authorization"] == auth | dict(
        decision="invalidated", reason="POLICY_EXPIRED", policy_state="expired", next="renew"
    )
    (approval,) = [e for e in summary["changes"] if e["kind"] == "approved"]
    assert approval["mode"] == "policy" and approval["decision"] == "authorized"


def test_started_and_held_keep_recovery_precedence(capability_lab):
    d = capability_lab
    r, _, _ = started(d)
    running = brief(d, r)["authorization"]
    assert (running["mode"], running["decision"], running["next"]) == ("policy", "authorized", "wait")
    d.restart()
    assert local_worker.reconcile(d.store, r["launch_id"]) == "held"
    view = brief(d, r)
    assert view["waiting_on"] == "controller" and view["capability"]["next"] == "reconcile"
    assert view["authorization"] == running | dict(decision="invalidated", reason="HELD", next="reconcile")


def test_peer_exception_cannot_be_dispatched(tmp_path):
    d = Rig(tmp_path)
    try:
        r = d.order()

        def dispatcher(op, **opts):
            return supervised.read_dispatcher(d.store, d.devices["dispatcher"], op, **scope(r), **opts)

        assert_blocked(dispatcher, "exception", "SESSION_UNAVAILABLE")
    finally:
        d.store.close()


def test_real_manual_dispatch_still_available(tmp_path):
    d = setup(tmp_path)
    try:
        r = d.request()
        view = brief(d, r)
        auth = view["authorization"]
        assert (auth["mode"], auth["decision"], auth["next"]) == ("manual", "pending", "dispatch")
        item = supervised.read_dispatcher(
            d.store, d.devices["dispatcher"], "get_attention", reference=view["attention"], **scope(r)
        )
        assert item["options"] == ["approve", "decline"] and item["kind"] == "approval"
        d.approve(r)
        assert brief(d, r)["authorization"] == auth | dict(
            decision="authorized", reason="DISPATCH_APPROVED", next="wait"
        )
    finally:
        d.store.close()
