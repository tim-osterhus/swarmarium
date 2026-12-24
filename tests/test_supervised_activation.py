"""Disposable process, scoped creator HTTP and fault checks. No outside provider."""

import json
from types import SimpleNamespace

import pytest

from swarmarium import (
    budgets,
    local_worker,
    orchestration,
    supervised,
    supervised_worker,
    t3,
)
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.models import SwarmariumError, ValidationError
from tests.activation_replay import ROWS, TARGET, Lab, replay
from tests.test_t3 import answer


def snapshot(d, r):
    return orchestration.inspect_launch(d.store, r["launch_id"])


def status(d, r):
    return d.client.scoped_call(
        "supervised_outcome",
        {"project_id": "sandbox", "work_order_id": r["work_order_id"]},
    )


def counts(d):
    with d.store._transaction() as c:
        return (
            c.execute("SELECT count(*) FROM budget_operations").fetchone()[0],
            c.execute("SELECT count(*) FROM budget_operations WHERE actual IS NULL").fetchone()[0],
            c.execute("SELECT count(*) FROM scoped_grants WHERE revoked_ms IS NULL").fetchone()[0],
            c.execute("SELECT count(*) FROM submissions").fetchone()[0],
        )


@pytest.mark.parametrize("stock", [False, True])
def test_controller_precedes_creator_and_observes_approval(stock):
    result = replay(stock)
    kinds = [e["kind"] for e in result["events"]]
    assert kinds.index("approved") < kinds.index("admitted") < kinds.index("ready")
    assert kinds.index("observed") < kinds.index("acknowledged") < kinds.index("submitted")
    assert kinds.index("closed") < kinds.index("settled") < kinds.index("reviewed")
    if stock:
        assert kinds.count("send_confirmed") == kinds.count("send_intent") == 2
        assert kinds.index("observed") < kinds.index("worker_pickup") < kinds.index("acknowledged")
        assert result["calls"].count("t3_thread_launch") == 1
        assert result["calls"].count("t3_thread_send") == 2
        assert not any(
            s in json.dumps(result)
            for s in [
                "workspace",
                "operator.json",
                "bearer",
                '"token"',
                "device.token",
                "worker.token",
            ]
        )


def test_exact_scoped_operations_and_current_read_rights():
    with Lab() as d:
        r = d.intake()
        assert status(d, r)["blocker_code"] == "SESSION_UNAVAILABLE"
        scope = {"project_id": "sandbox", "work_order_id": r["work_order_id"]}
        generic = orchestration.issue_orchestrator(d.store, "creator", allow_launch=True)
        other = orchestration.issue_orchestrator(d.store, "creator", supervised_only=True)
        for token in [
            generic["token"],
            other["token"],
            d.tokens["builder"],
            d.devices["dispatcher"],
        ]:
            with pytest.raises(SwarmariumAPIError):
                SwarmariumClient(d.url, token).scoped_call("supervised_outcome", scope)
        for operation, body in [
            ("supervised_outcome", dict(scope, project_id="other")),
            ("supervised_outcome", dict(scope, work_order_id="wrong")),
            ("create_work_order", {"title": "other", "idempotency_key": "other"}),
            (
                "supervised_read",
                dict(scope, operation="get_briefing", options={"audience": "dispatcher"}),
            ),
            (
                "supervised_intake",
                {
                    "project_id": "sandbox",
                    "input_text": ROWS,
                    "idempotency_key": "x",
                    "approve": True,
                },
            ),
            ("request_worker", {}),
            ("cancel_launch", {}),
            ("submit_work_order", {}),
        ]:
            with pytest.raises(SwarmariumAPIError) as err:
                d.client.scoped_call(operation, body)
            assert 400 <= err.value.status_code < 500
        for op in [
            "project_snapshot",
            "list_attention",
            "get_briefing",
            "list_activity",
        ]:
            assert d.client.scoped_call("supervised_read", dict(scope, operation=op, options={}))
        orchestration.revoke_grant(d.store, d.creator["grant_id"])
        with pytest.raises(SwarmariumAPIError) as err:
            status(d, r)
        assert err.value.status_code == 401


def test_constrained_input():
    assert supervised.shortfalls(",".join(f"{k}:1:1" for k in "ABCDEFGHI"))=="NONE"
    assert supervised.shortfalls("Z:99:99,A:0:0") == "NONE"
    assert supervised.shortfalls("Z:0:99,B:10:21") == "B=11,Z=99"
    for text in [
        "x",
        "A:2:9,A:0:3",
        "A:01:3",
        "A:0:100",
        "B:0:-1",
        "A:2:3\n",
        "A:0:1 do something",

    ]:
        with pytest.raises(ValidationError):
            supervised.shortfalls(text)


def test_duplicate_process_and_restart_before_order():
    with Lab(False) as d:
        p = d.start()
        d.finish(d.start(launched=False), "held", 1)
        assert p.poll() is None
        p.kill()
        p.wait(timeout=10)
        restarted = d.start()
        request = d.intake()
        d.approve(request)
        d.finish(restarted)
        assert counts(d) == (1, 0, 1, 1)
        assert status(d, request)["evidence"] is None


@pytest.mark.parametrize("reason", ["pause", "withdraw", "revoke", "deadline", "budget"])
def test_pause_withdraw_revoke_expire_budget_while_waiting(reason):
    with Lab(lifetime=3 if reason == "deadline" else 60) as d:
        p = d.start()
        r = d.intake()
        if reason == "budget":
            budgets.configure(d.store, "requests", 1)
            with pytest.raises(SwarmariumError) as err:
                d.approve(r)
            assert err.value.code == "PROJECT_EXHAUSTED"
            assert status(d, r)["blocker_code"] == "PROJECT_EXHAUSTED"
        if reason in {"pause", "budget"}:
            d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
            d.finish(p, "paused")
        elif reason == "deadline":
            d.finish(p, "expired")
        elif reason == "withdraw":
            budgets.device_action(d.store, d.devices["builder"], "withdraw", d.window)
            d.finish(p, "held", 1)
        else:
            d.store.revoke_access(device_id="device-builder")
            d.finish(p, "held", 1)
        assert not d.sim.calls and counts(d) == (0, 0, 1, 0)
        with pytest.raises(SwarmariumError):
            d.approve(r)


@pytest.mark.parametrize(
    "fault",
    ["missing_opt_in", "key", "target", "ram", "workspace", "expiry", "mismatch"],
)
def test_fail_closed_startup(fault):
    with Lab() as d:
        args = []
        if fault == "missing_opt_in":
            # Invoke the installed argument parser without opt-in, before any I/O.
            with pytest.raises(SystemExit):
                supervised_worker.main(
                    [
                        "--db",
                        "db",
                        "--workspace",
                        "w",
                        "--identity",
                        "i",
                        "--until-ms",
                        "1",
                    ]
                )
            return
        if fault == "key":
            (d.root / "keys" / "device.wrap").unlink()
        if fault == "workspace":
            args = ["--workspace", str(d.root / "wrong")]
        if fault == "target":
            f = d.root / "operator.json"
            f.write_text(json.dumps(dict(json.loads(f.read_text()), account="different")))
        if fault == "ram":
            args = ["--available-ram-mb", "0"]
        if fault == "expiry":
            d.until += 600000
        if fault == "mismatch":
            f = d.identity / "worker.token"
            f.write_text((d.identity / "device.token").read_text())
        d.finish(d.start(*args, launched=False), "held", 1)
        assert not d.sim.calls
        assert d.store.list_sessions(d.tokens["creator"])["sessions"] == []


def arm(d):
    """Verify approval boundaries before the controller runs."""
    proc = d.start()
    r = d.intake()
    with pytest.raises(SwarmariumError):
        d.approve(dict(r, limit=1))
    with pytest.raises(SwarmariumError):
        supervised.dispatch(d.store, d.devices["creator"], r, approve=True)
    d.approve(r)
    return proc, r


def adapter(d):
    return t3.T3(
        d.store,
        d.sim,
        **TARGET,
        workspace=d.workspace,
        contributor_key=d.devices["builder"],
    )


@pytest.mark.parametrize("fault", ["creation", "unknown", "lost", "effort"])
def test_transport_loss_never_redispatches(fault):
    with Lab() as d:
        if fault == "effort":
            d.sim.effort = "high"
        else:
            d.sim.fault = fault
        p, r = arm(d)
        d.finish(p, "held", 1)
        row = snapshot(d, r)
        sends = list(d.sim.items)
        if fault == "effort":
            assert counts(d) == (0, 0, 1, 0)
            assert not d.sim.title
            return
        assert row["state"] == "held"
        assert counts(d) == (1, 1, 1, 0)
        # No new request, even when the original thread or delivery cannot be proved.
        d.finish(
            d.start(launched=False),
            "unconfirmed_creation" if fault == "creation" else "held",
            1,
        )
        assert d.sim.items == sends and counts(d) == (1, 1, 1, 0)
        assert sum(n == "t3_thread_launch" for n, _ in d.sim.calls) == 1
        assert sum(n == "t3_thread_send" for n, _ in d.sim.calls) <= 1
        if fault == "lost":
            assert snapshot(d, r)["t3_sends"][0]["delivery"] == "recovered"
            answer(SimpleNamespace(sim=d.sim), "pickup")
            d.finish(d.start(launched=False), "cancelled")
            assert counts(d) == (1, 0, 1, 0) and snapshot(d, r)["actual"] == 1


def prepared(d):
    # Stop the disposable test controller before creating the order. Authority and
    # budget persist. Invoke its exact adapter steps to control interruption points.
    p = d.start()
    p.kill()
    p.wait(timeout=10)
    r = d.intake()
    d.approve(r)
    return r, adapter(d)


@pytest.mark.parametrize("reason", ["pause", "withdraw", "revoke", "creator"])
def test_during_real_bridge_operation_with_fake_transport(reason):
    with Lab() as d:
        r, worker = prepared(d)
        lid = r["launch_id"]
        assert worker.start(lid, available_ram_mb=512) == "running"
        if reason == "pause":
            d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
        elif reason == "withdraw":
            budgets.device_action(d.store, d.devices["builder"], "withdraw", d.window)
        elif reason == "creator":
            orchestration.revoke_grant(d.store, d.creator["grant_id"])
        else:
            d.store.revoke_access(device_id="device-builder")
        assert snapshot(d, r)["state"] == "cancel_requested"
        with pytest.raises(SwarmariumError):
            worker._call("pickup")
        assert worker.reconcile(lid) == "cancel_requested"
        assert worker.reconcile(lid) == "cancelled"
        assert worker.reconcile(lid) == "cancelled"
        assert counts(d)[0:2] == (1, 0)
        assert snapshot(d, r)["actual"] == 1 and not snapshot(d, r).get("submission")
        assert sum(n == "t3_thread_interrupt" for n, _ in d.sim.calls) == 1


def test_two_step_proof_and_altered_submission():
    with Lab() as d:
        r, worker = prepared(d)
        lid = r["launch_id"]
        with pytest.raises(SwarmariumError):
            local_worker.LocalWorker(d.devices["builder"], d.workspace).claim(d.store, lid)
        with pytest.raises(SwarmariumError):
            local_worker.reconcile(d.store, lid)
        with pytest.raises(SwarmariumError):
            t3.T3(d.store, d.sim, **TARGET, workspace=d.workspace).start(lid, available_ram_mb=512)
        assert not d.sim.calls
        worker.start(lid, available_ram_mb=512)
        with pytest.raises(SwarmariumError):
            worker._call("get_work_order", work_order_id=r["work_order_id"])
        answer(SimpleNamespace(sim=d.sim), "pickup")
        worker.service(lid)
        assert set(json.loads(d.sim.items[-1]["text"])) == {"assignment"}
        with pytest.raises(t3.Hold):
            worker.message(lid, "extra", "update")
        answer(SimpleNamespace(sim=d.sim), "submit", text="A=3,C=1")
        with pytest.raises(SwarmariumError) as err:
            worker.service(lid)
        assert err.value.code == "ARTIFACT_MISMATCH"
        assert counts(d) == (1, 1, 2, 0)
        orchestration.hold(d.store, lid, snapshot(d, r)["attempt_id"])
        assert worker.reconcile(lid) == "cancelled"
        assert snapshot(d, r)["actual"] == 2 and counts(d) == (1, 0, 1, 0)


def test_restart_after_crash_mid_send_holds_and_revokes():
    with Lab() as d:
        r, worker = prepared(d)
        lid = r["launch_id"]
        assert worker.start(lid, available_ram_mb=512) == "running"
        # Controller loses the sole capability while the first run is active.
        d.finish(d.start(launched=False), "held", 1)
        assert counts(d) == (1, 1, 1, 0)
        assert snapshot(d, r)["state"] == "held"
        with pytest.raises(SwarmariumError):
            worker._call("pickup")
        assert len(d.sim.runs) == 1 and len(d.sim.items) == 1
        assert not d.store.list_sessions(d.tokens["creator"])["sessions"]
        assert not budgets.device_action(d.store, d.devices["builder"], "status", d.window)["active"]


def test_stop_during_wait_cannot_send_assignment():
    with Lab() as d:
        r, worker = prepared(d)
        lid = r["launch_id"]
        before = d.sim.call
        stopped = False

        def call(name, **kwargs):
            nonlocal stopped
            if name == "t3_thread_wait":
                stopped = True
                answer(SimpleNamespace(sim=d.sim), "pickup")
            return before(name, **kwargs)

        d.sim.call = call
        assert supervised_worker.t3_owner.drive(worker, lid, 512, stopped=lambda: stopped) == "cancelled"
        assert snapshot(d, r)["actual"] == 1
        assert counts(d) == (1, 0, 1, 0)
        assert not snapshot(d, r).get("t3_pickup")
        assert not any(ROWS in msg["text"] for msg in d.sim.items)


def test_lost_assignment_receipt_does_not_ack_or_resend():
    with Lab() as d:
        r, worker = prepared(d)
        lid = r["launch_id"]
        worker.start(lid, available_ram_mb=512)
        answer(SimpleNamespace(sim=d.sim), "pickup")
        d.sim.fault = "lost"
        with pytest.raises(TimeoutError):
            worker.service(lid)
        row = snapshot(d, r)
        assert row["observed_at_ms"] and row["acknowledged_at_ms"] is None
        assert len(d.sim.runs) == 2 and counts(d) == (1, 1, 1, 0)
        d.finish(d.start(launched=False), "held", 1)
        assert len(d.sim.runs) == 2 and not snapshot(d, r).get("submission")
        assert snapshot(d, r)["t3_sends"][1]["delivery"] == "recovered"


def test_reviewer_requires_unchanged_transport_proofs_and_exact_order():
    with Lab() as d:
        p, r = arm(d)
        d.finish(p)
        before = snapshot(d, r)
        assert before["actual"] == 2 and before["t3_submit"]["operation"] == "submit"
        with d.store._transaction(write=True) as conn:
            before["t3_pickup"]["item"] = "changed"
            conn.execute("UPDATE launches SET record=?", (json.dumps(before),))
        with pytest.raises(SwarmariumError) as err:
            supervised.inspect_evidence(
                d.store,
                d.tokens["reviewer"],
                project_id="sandbox",
                work_order_id=r["work_order_id"],
            )
        assert err.value.code == "ARTIFACT_MISMATCH"
        assert status(d, r)["evidence"] is None
