"""Synthetic SQLite authority, with no listener, invitations or model."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarmarium import orchestration as auth
from swarmarium import supervised as core
from swarmarium.local_worker import LocalWorker, reconcile
from swarmarium.models import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    SwarmariumError,
    ValidationError,
)
from tests.conftest import FakeClock
from tests.supervised_replay import Fixture, replay


@pytest.fixture
def demo(tmp_path):
    d = Fixture(tmp_path, clock=FakeClock())
    yield d
    d.store.close()


def row(d, r):
    return auth.inspect_launch(d.store, r["launch_id"])


def counts(d):
    with d.store._transaction() as c:
        return (
            c.execute("SELECT count(*) FROM budget_operations").fetchone()[0],
            c.execute("SELECT count(*) FROM budget_operations WHERE actual IS NULL").fetchone()[0],
            c.execute("SELECT count(*) FROM scoped_grants WHERE revoked_ms IS NULL").fetchone()[0],
            c.execute("SELECT count(*) FROM submissions").fetchone()[0],
        )


def test_disposable_client():
    result = replay({"input_text": "box abc", "idempotency_key": "unit"})
    assert result["outcome"]["evidence"]["text"] == "BOX ABC"
    assert result["cleanup"] == {
        "active_devices": 0,
        "active_grants": 0,
        "reservations": 0,
        "settlements": 1,
    }


@pytest.mark.parametrize("bad", ["", "  ", 2, False])
def test_bounded(demo, bad):
    with pytest.raises(ValidationError):
        demo.request(bad)


def test_preserve_input(demo):
    text = " 漢字\ná🌱" * 2100
    r = demo.request(text)
    assert row(demo,r)["supervised"]["input"] == text


def test_exact_approval_and_no_legacy_bypass(demo):
    d = demo
    r = d.request()
    assert d.request() == r and d.outcome(r)["blocker_code"] == "DISPATCH_REQUIRED"
    with pytest.raises(ConflictError):
        d.request("different")
    with pytest.raises(ConflictError):
        d.store.claim_work_order(d.actors["builder"], r["work_order_id"], expected_version=1)
    assert d.worker.poll(d.store) is None
    for key in (
        d.token,
        d.actors["dispatcher"],
        d.devices["creator"],
        d.devices["builder"],
        d.devices["reviewer"],
    ):
        with pytest.raises((AuthenticationError, AuthorizationError)):
            core.dispatch(d.store, key, r, approve=True)
    with pytest.raises(ConflictError):
        auth.decide_launch(d.store, r["launch_id"], r["digest"], approve=True, policy={})
    for field, value in {
        "revision": 2,
        "project_id": "other",
        "digest": "e" * 64,
        "input_sha256": "1" * 64,
        "limit": 2,
        "expires_at_ms": r["expires_at_ms"] + 1,
        "result": "other",
        "launch_id": "other",
    }.items():
        with pytest.raises(ConflictError):
            d.approve(r | {field: value})
    assert d.approve(r) == d.approve(r)
    with pytest.raises(ConflictError):
        core.dispatch(d.store, d.devices["dispatcher"], r, approve=False)
    assert counts(d) == (0, 0, 1, 0)
    with d.store._transaction(write=True) as c:
        c.execute("UPDATE work_orders SET version=version+1 WHERE work_order_id=?", (r["work_order_id"],))
    with pytest.raises(ConflictError):
        d.worker.poll(d.store)
    assert counts(d) == (0, 0, 1, 0)


def test_decline_and_wrong_project(demo):
    r = demo.request()
    assert (
        core.dispatch(demo.store, demo.devices["dispatcher"], r, approve=False)["decision"] == "declined"
    )
    with pytest.raises(ConflictError):
        demo.approve(r)
    assert demo.worker.poll(demo.store) is None
    with pytest.raises(AuthorizationError):
        core.outcome(demo.store, demo.token, project_id="wrong", work_order_id=r["work_order_id"])
    with pytest.raises(AuthorizationError):
        core.intake(demo.store, demo.token, project_id="wrong", input_text="a", idempotency_key="b")
    assert counts(demo) == (0, 0, 1, 0)


def test_wrong_worker_off_project_and_ordinary_request(demo, tmp_path):
    d = demo
    r = d.request()
    d.approve(r)
    with pytest.raises(SwarmariumError):
        auth.scoped_call(
            d.store,
            d.token,
            "request_worker",
            {
                "work_order_id": r["work_order_id"],
                "expected_version": 1,
                "builder_id": "builder",
                "model": core.MODEL,
                "idempotency_key": "parallel",
            },
        )
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    for key, path in [(d.devices["creator"], d.workspace), (d.devices["builder"], other)]:
        with pytest.raises(AuthorizationError):
            LocalWorker(key, path).claim(d.store, r["launch_id"])
    with pytest.raises(AuthenticationError):
        auth.admit(d.store, r["launch_id"], row(d, r)["policy"], available_ram_mb=1, capable=True)
    d.seed("another", ["work:read", "work:create"])
    unauthorized = auth.issue_orchestrator(d.store, "another", allow_launch=True)["token"]
    with pytest.raises(NotFoundError):
        core.outcome(d.store, unauthorized, project_id=d.project, work_order_id=r["work_order_id"])
    with pytest.raises(AuthorizationError):
        core.intake(d.store, unauthorized, project_id=d.project, input_text="a", idempotency_key="b")
    with pytest.raises(AuthorizationError):
        core.dispatch(d.store, d.devices["reviewer"], r, approve=True)
    assert counts(d) == (0, 0, 2, 0)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("model", "ROUTE_DENIED"),
        ("capacity", "CONTRIBUTION_EXHAUSTED"),
        ("missing", "SESSION_UNAVAILABLE"),
        ("capability", "CAPABILITY_UNAVAILABLE"),
        ("offer_expiry", "OFFER_EXPIRED"),
    ],
)
def test_wait_reason_and_refusal(tmp_path, case, expected):
    d = Fixture(
        tmp_path,
        clock=FakeClock(),
        capacity=int(case != "capacity"),
        model="other" if case == "model" else core.MODEL,
    )
    if case == "missing":
        d.store.withdraw_session(d.actors["builder"], d.window["pool"])
    if case == "capability":
        d.profile["tools"] = []
        d.publish()
    r = d.request()
    if case == "offer_expiry":
        d.clock.advance(240001)
    assert d.outcome(r)["blocker_code"] == expected
    with pytest.raises(SwarmariumError) as err:
        d.approve(r)
    assert err.value.code == expected and counts(d) == (0, 0, 1, 0)
    d.store.close()


def test_expired_order_and_budget_contention(demo):
    d = demo
    r = d.request()
    d.clock.advance(r["expires_at_ms"] - d.store._now_ms() + 1)
    with pytest.raises(ConflictError):
        d.approve(r)
    assert d.outcome(r)["blocker_code"] == "EXPIRED"


def test_budget_once_and_two_controllers(demo):
    d = demo
    r = d.request()
    s = d.request("second", "second")
    d.approve(r)
    d.approve(s)

    def attempt(_):
        w = LocalWorker(d.devices["builder"], d.workspace)
        try:
            return w.claim(d.store, r["launch_id"])
        except ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as ex:
        assert len([v for v in ex.map(attempt, [1, 2]) if v]) == 1
    assert d.worker.poll(d.store) == "reconcile_required"
    assert counts(d) == (1, 1, 2, 0)
    with pytest.raises(ConflictError):
        d.worker.claim(d.store, s["launch_id"])
    assert reconcile(d.store, r["launch_id"]) == "cancelled"
    assert d.worker.poll(d.store) == "closed"
    assert d.device("status")["remaining"] == 0
    t = d.request("third", "third")
    with pytest.raises(ConflictError):
        d.approve(t)
    assert counts(d) == (2, 0, 1, 1)


def test_disconnect_lost_ack_scoped_worker_and_submission(demo, monkeypatch):
    d = demo
    r = d.request()
    d.approve(r)
    lid = r["launch_id"]
    attempt = d.worker.claim(d.store, lid)
    d.restart()
    token = d.worker._token
    original = d.worker._call

    def lose(store, op, **args):
        result = original(store, op, **args)
        if args.get("stage") == "ACKNOWLEDGED":
            raise ConnectionError
        return result

    monkeypatch.setattr(d.worker, "_call", lose)
    with pytest.raises(ConnectionError):
        d.worker.pickup(d.store, lid)
    before = row(d, r)
    d.restart()
    monkeypatch.setattr(d.worker, "_call", original)
    receipt = d.worker.pickup(d.store, lid)
    assert receipt["message_id"] == before["delivery_id"]
    assert row(d, r) == before
    with pytest.raises(NotFoundError):
        auth.scoped_call(d.store, token, "get_work_order", {"work_order_id": "wo-not-ours"})
    with pytest.raises(AuthorizationError):
        auth.scoped_call(d.store, token, "work_status", {"work_order_id": r["work_order_id"]})

    def lose_submit(store, op, **args):
        result = original(store, op, **args)
        if op == "submit_work_order":
            raise ConnectionError
        return result

    monkeypatch.setattr(d.worker, "_call", lose_submit)
    with pytest.raises(ConnectionError):
        d.worker.poll(d.store)
    assert row(d, r)["state"] == "submitted"
    d.restart()
    assert LocalWorker(d.devices["builder"], d.workspace).poll(d.store) == "closed"
    assert row(d, r)["attempt_id"] == attempt
    with pytest.raises(AuthenticationError):
        auth.scoped_call(d.store, token, "me", {})
    assert reconcile(d.store, lid) == "closed" and counts(d) == (1, 0, 1, 1)
    assert d.outcome(r)["evidence"] is None
    d.review(r)
    assert d.outcome(r)["evidence"]["text"] == "LOT 17"
    auth.revoke_grant(d.store, d.creator["grant_id"])
    with pytest.raises(AuthenticationError):
        d.outcome(r)


def test_lost_after_start_holds_immutable_reservation(demo, monkeypatch):
    d = demo
    r = d.request()
    d.approve(r)

    def crash(text):
        raise ConnectionError

    monkeypatch.setattr(d.worker, "_transform", crash)
    with pytest.raises(ConnectionError):
        d.worker.poll(d.store)
    d.restart()
    assert reconcile(d.store, r["launch_id"]) == "held"
    assert reconcile(d.store, r["launch_id"]) == "held"
    assert d.worker.poll(d.store) == "reconcile_required"
    assert counts(d) == (1, 1, 1, 0)


def stop(d, case):
    if case == "pause":
        d.store.withdraw_session(d.actors["builder"], d.window["pool"])
    if case == "withdraw":
        d.device("withdraw")
    if case == "expires":
        d.clock.advance(d.window["reset_at_ms"]-d.store._now_ms()+1)
    if case == "revoke":
        d.store.revoke_access(device_id="device-builder")
    if case == "dispatcher":
        d.store.revoke_access(device_id="device-dispatcher")
    if case == "creator":
        auth.revoke_grant(d.store, d.creator["grant_id"])


@pytest.mark.parametrize("case", ["pause", "withdraw", "revoke", "dispatcher", "creator"])
def test_withdrawal_before_pickup(demo, case):
    d = demo
    r = d.request()
    d.approve(r)
    d.worker.claim(d.store, r["launch_id"])
    token = d.worker._token
    stop(d, case)
    assert row(d, r)["state"] == "cancelled" and row(d, r)["actual"] == 0
    with pytest.raises(AuthenticationError):
        auth.scoped_call(d.store, token, "me", {})
    assert counts(d) == (1, 0, 0 if case == "creator" else 1, 0)


@pytest.mark.parametrize("case", ["pause", "withdraw", "expires", "revoke", "dispatcher", "creator"])
def test_withdrawal_during_work(demo, case, monkeypatch):
    d = demo
    r = d.request()
    d.approve(r)

    def interrupt(text):
        stop(d, case)
        return text.upper()

    monkeypatch.setattr(d.worker, "_transform", interrupt)
    with pytest.raises(SwarmariumError):
        d.worker.poll(d.store)
    assert row(d, r)["actual"] == 1 and row(d, r)["state"] == "cancelled"
    assert counts(d) == (1, 0, 0 if case == "creator" else 1, 0)


def test_changed_answer_and_tampered_authority(demo, monkeypatch):
    d = demo
    r = d.request()
    d.approve(r)
    monkeypatch.setattr(d.worker, "_transform", lambda s: s.upper() + "!")
    with pytest.raises(ConflictError) as failure:
        d.worker.poll(d.store)
    assert failure.value.code == "ARTIFACT_MISMATCH"
    assert counts(d) == (1, 0, 1, 0)


def test_expired_before_dispatch_and_fresh_session_required(demo):
    d = demo
    r = d.request()
    d.approve(r)
    d.clock.advance(240001)
    assert d.outcome(r)["blocker_code"] == "OFFER_EXPIRED"
    with pytest.raises(ConflictError):
        d.worker.poll(d.store)
    assert counts(d) == (0, 0, 1, 0)


def test_pause_after_approval_cannot_reactivate_old_work(demo):
    d = demo
    r = d.request()
    d.approve(r)
    stop(d, "pause")
    d.publish()
    assert d.approve(r)["decision"] == "approved"  # original receipt only
    assert d.outcome(r)["blocker_code"] == "PAUSED" and d.worker.poll(d.store) is None
    assert counts(d) == (0, 0, 1, 0)


def test_success_is_still_pinned_on_readback(demo):
    d = demo
    r = d.request()
    d.approve(r)
    assert d.worker.poll(d.store) == "closed"
    d.review(r)
    events = core.activity(d.store, d.token, project_id=d.project, work_order_id=r["work_order_id"])
    assert [e["kind"] for e in events] == [
        "created",
        "requested",
        "approved",
        "admitted",
        "dispatching",
        "connected",
        "identified",
        "probed",
        "ready",
        "hinting",
        "observed",
        "acknowledged",
        "running",
        "submitted",
        "closed",
        "settled",
        "reviewed",
    ]
    assert events[2]["digest"] == r["digest"] and events[-2]["units"] == 1
    with d.store._transaction(write=True) as c:
        c.execute("UPDATE submissions SET artifact_sha256=?", ("0" * 64,))
    with pytest.raises(ConflictError):
        d.outcome(r)


def test_altered_evidence_and_wrong_reviewer(demo):
    d = demo
    r = d.request()
    d.approve(r)
    d.worker.poll(d.store)
    d.seed("other-reviewer", ["work:read", "work:review"])
    pin = row(d, r)["submission"]["artifact_sha256"]

    def approve(who, revision=1):
        return d.store.review_work_order(
            d.actors[who],
            r["work_order_id"],
            expected_version=3,
            submission_revision=revision,
            artifact_sha256=pin,
            verdict="APPROVE",
        )

    with pytest.raises(AuthorizationError):
        approve("other-reviewer")
    with pytest.raises(ConflictError):
        approve("reviewer", 2)
    with d.store._transaction(write=True) as c:
        raw = json.loads(c.execute("SELECT record FROM launches").fetchone()[0])
        raw["artifact"] += "!"
        c.execute("UPDATE launches SET record=?", (json.dumps(raw),))
    with pytest.raises(ConflictError):
        approve("reviewer")
    assert d.outcome(r)["evidence"] is None
