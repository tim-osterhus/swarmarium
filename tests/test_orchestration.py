"""Offline SQLite acceptance for scoped authority. No provider or service required."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarmarium import orchestration as auth
from swarmarium.models import (
    AuthenticationError, AuthorizationError, ConflictError, NotFoundError, ValidationError,
)
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.test_enrollment import invite, pair, renew


def creator(store, name="creator"):
    return pair(store, invite(store, name, ("work:read", "work:create")))


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        store.initialize_project("owner", "project")
        yield store, clock


def create(store, token, key="new"):
    return auth.scoped_call(store, token, "create_work_order", {"title": "Private", "idempotency_key": key})


def test_restricted_ownership_and_revocation(project, tmp_path):
    store, clock = project
    device, worker, info = creator(store)
    grant = auth.issue_orchestrator(store, "creator")
    token = grant["token"]
    assert auth.scoped_call(store, token, "me", {}) == grant["me"]
    assert grant["me"]["tools"] == list(auth.ORCHESTRATOR)
    order = create(store, token)
    assert set(order) == {"work_order_id", "status", "version", "revision", "review_state", "blocker_code"}
    target = {"work_order_id": order["work_order_id"]}
    assert auth.scoped_call(store, token, "work_status", target) == order
    for operation in ("pickup", "request_worker", "get_work_order", "review_work_order"):
        with pytest.raises(AuthorizationError):
            auth.scoped_call(store, token, operation, {})
    for extra in ({"profile": "worker"}, {"payload": {}}, {"description": None},
                  {"idempotency_key": None}, {"title": "   "}):
        with pytest.raises(ValidationError):
            auth.scoped_call(store, token, "create_work_order", {"title": "a", "idempotency_key": "bad"} | extra)
    with pytest.raises(AuthenticationError):
        store.authenticate(token)
    with pytest.raises(AuthenticationError):
        create(store, worker)
    ordinary = store.create_work_order(worker, title="ordinary").body["work_order"]
    with pytest.raises(NotFoundError):
        auth.scoped_call(store, token, "work_status", {"work_order_id": ordinary["work_order_id"]})
    creator(store, "other")
    with pytest.raises(NotFoundError):
        auth.scoped_call(store, auth.issue_orchestrator(store, "other")["token"], "work_status", target)
    with SqliteStore(tmp_path / "other.db") as second:
        second.initialize_project("owner", "project")
        creator(second)
        auth.issue_orchestrator(second, "creator")
        with pytest.raises(AuthenticationError):
            create(second, token)
    renew(store, info["installation_id"], device)
    with pytest.raises(AuthenticationError):
        create(store, token)
    current = auth.issue_orchestrator(store, "creator", ttl_seconds=1)
    assert create(store, current["token"]) == order
    clock.advance(1000)
    with pytest.raises(AuthenticationError):
        create(store, current["token"])
    current = auth.issue_orchestrator(store, "creator")
    auth.revoke_grant(store, current["grant_id"])
    with pytest.raises(AuthenticationError):
        create(store, current["token"])


def test_work_status_tracks_current_revision_during_rework(project):
    store, _ = project
    token, _, _, worker, reviewer = _prepare(store)
    creator(store, "other")
    other = auth.issue_orchestrator(store, "other")["token"]
    oid = create(store, token)["work_order_id"]
    target = {"work_order_id": oid}

    def check(version, status, revision, review_state):
        assert auth.scoped_call(store, token, "work_status", target) == {
            **target, "version": version, "status": status, "revision": revision,
            "review_state": review_state, "blocker_code": None,
        }
        with pytest.raises(NotFoundError):
            auth.scoped_call(store, other, "work_status", target)

    for revision, verdict in ((1, "REQUEST_CHANGES"), (2, "APPROVE")):
        version = 1 if revision == 1 else 4
        digest = str(revision) * 64
        store.claim_work_order(worker, oid, expected_version=version)
        check(version + 1, "CLAIMED", revision - 1, None if revision == 1 else "CHANGES_REQUESTED")
        store.submit_work_order(worker, oid, expected_version=version + 1, fence_token=revision,
                                artifact_ref="private", artifact_sha256=digest, test_evidence={"ok": True})
        check(version + 2, "SUBMITTED", revision, "PENDING")
        store.review_work_order(reviewer, oid, expected_version=version + 2, submission_revision=revision,
                                artifact_sha256=digest, verdict=verdict, notes="private review")
        state = "CHANGES_REQUESTED" if revision == 1 else "APPROVED"
        check(version + 3, state, revision, state)


def test_create_reconnect_and_race(project):
    store, clock = project
    creator(store)
    token = auth.issue_orchestrator(store, "creator")["token"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: create(store, token), range(8)))
    assert results == [results[0]] * 8
    with SqliteStore(store.path, clock_fn=clock) as restart:
        assert create(restart, token) == results[0]
        with pytest.raises(ConflictError):
            auth.scoped_call(restart, token, "create_work_order", {"title": "changed", "idempotency_key": "new"})
        with restart._transaction() as conn:
            assert conn.execute("SELECT count(*) FROM work_orders").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)


def _prepare(store):
    from swarmarium import budgets

    creator(store)
    token = auth.issue_orchestrator(store, "creator", allow_launch=True)["token"]
    key, worker, metadata = pair(store, invite(store, "builder", ("work:read", "work:claim", "work:submit")))
    _, reviewer, _ = pair(store, invite(store, "reviewer", ("work:read", "work:review")))
    profile = {
        "harness": "codex", "version": "1", "os": "test", "delivery": "pull", "ram_mib": 4096,
        "tools": [], "data": [], "simulators": [], "checks": [],
    }
    store.publish_session(worker, "builder-session", profile)
    budgets.configure(store, "requests", 1)
    reset = store._now_ms() + 600000
    budgets.device_action(store, key, "offer", {
        "installation_id": metadata["installation_id"], "models": ["primary"], "agents": ["builder"],
        "pool": "local", "reset_at_ms": reset, "expires_at_ms": reset, "parallel": 1,
        "unit": "requests", "capacity": 1,
    })
    policy = {
        "account": "test-account", "daemon": "test-daemon", "profile": "execution",
        "workspace": "test-workspace", "generation": "test-generation", "reviewer_actor_id": "reviewer",
        "pool": "local", "unit": "requests", "reset_at_ms": reset, "min_ram_mb": 512, "max_seconds": 60,
        "max_turns": 1, "tools": list(auth.EXECUTION),
    }
    return token, policy, key, worker, reviewer


def _request(store, token, key="new"):
    return {
        "work_order_id": create(store, token, key)["work_order_id"], "expected_version": 1,
        "builder_id": "builder", "model": "primary", "idempotency_key": key,
    }


def _approve(store, token, policy, key="new"):
    request = _request(store, token, key)
    lid = auth.scoped_call(store, token, "request_worker", request)["launch_id"]
    auth.decide_launch(store, lid, auth.inspect_launch(store, lid)["digest"], approve=True, policy=policy)
    return lid


def setup_launch(store):
    token, policy, *_ = _prepare(store)
    return token, _approve(store, token, policy), policy


def _admit(store, lid, policy):
    return auth.admit(store, lid, policy, available_ram_mb=4096, capable=True)


def _connect(store, lid, policy):
    grant = _admit(store, lid, policy)
    args = store, lid, grant["attempt_id"]
    auth.begin_dispatch(*args)
    auth.record_thread(*args, "thread")
    me = auth.scoped_call(store, grant["token"], "me", {})
    pickup = auth.scoped_call(store, grant["token"], "pickup", {})
    assert pickup == {"messages": []}
    result = auth.ready(*args, "thread", policy["generation"], me, pickup)
    return grant, result["delivery_id"]


def test_work_status_reports_only_owned_unresolved_attempt(project, tmp_path):
    store, clock = project
    token, policy, *_ = _prepare(store)
    reader = auth.issue_orchestrator(store, "creator")["token"]
    order = create(store, token)
    target = {"work_order_id": order["work_order_id"]}
    assert auth.scoped_call(store, reader, "work_status", target) == order
    with store._transaction() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='launches'").fetchone()
    lid = _approve(store, token, policy)
    assert auth.scoped_call(store, reader, "work_status", target) == order
    with pytest.raises(AuthorizationError):
        auth.scoped_call(store, reader, "launch_status", {"launch_id": lid})
    attempt = _admit(store, lid, policy)["attempt_id"]
    auth.begin_dispatch(store, lid, attempt)
    auth.record_thread(store, lid, attempt, "thread")
    auth.hold(store, lid, attempt)
    blocked = target | {"version": 2, "status": "CLAIMED", "revision": 0,
                        "review_state": None, "blocker_code": "LAUNCH_PENDING"}
    assert auth.scoped_call(store, reader, "work_status", target) == blocked
    creator(store, "other")
    other = auth.issue_orchestrator(store, "other")["token"]
    with pytest.raises(NotFoundError):
        auth.scoped_call(store, other, "work_status", target)
    sibling = create(store, token, "sibling")
    assert auth.scoped_call(store, reader, "work_status", {"work_order_id": sibling["work_order_id"]}) == sibling
    with SqliteStore(tmp_path / "other.db", clock_fn=clock) as second:
        second.initialize_project("owner", "other")
        creator(second)
        other_reader = auth.issue_orchestrator(second, "creator")["token"]
        with pytest.raises(AuthenticationError):
            auth.scoped_call(store, other_reader, "work_status", target)
    clock.advance(61000)
    with SqliteStore(store.path, clock_fn=clock) as restart:
        auth.cancel_local(restart, lid)
        with pytest.raises(ConflictError):
            auth.close_launch(restart, lid, attempt, "wrong", actual=0)
        assert auth.scoped_call(restart, reader, "work_status", target) == blocked
        auth.close_launch(restart, lid, attempt, "thread", actual=0)
        assert auth.scoped_call(restart, reader, "work_status", target) == order | {"version": 3}


def test_reconcile_only_expired_undispatched_admission(project):
    store, clock = project
    token, policy, _, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    grant = _admit(store, lid, policy)
    oid = grant["request"]["work_order_id"]
    with SqliteStore(store.path, clock_fn=clock) as restart:
        assert auth.reconcile_launch(restart, lid)["state"] == "admitted"
        clock.set(grant["expires_at_ms"])
        assert auth.inspect_launch(restart, lid)["state"] == "admitted"
        assert not _releases(restart, worker, oid)
        closed = auth.reconcile_launch(restart, lid)
        assert closed["state"] == "cancelled" and closed["actual"] == 0
        clock.advance(1)
        assert auth.reconcile_launch(restart, lid) == closed
        assert len(_releases(restart, worker, oid)) == 1
        with restart._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(0,)]
            assert conn.execute("SELECT revoked_ms FROM scoped_grants WHERE grant_id=?",
                                (grant["execution_id"],)).fetchone() == (grant["expires_at_ms"],)
        assert restart.claim_work_order(worker, oid, expected_version=3).body["lease"]["fence_token"] == 2


def test_expired_dispatch_stays_blocked_in_pull_discovery(project):
    store, clock = project
    token, policy, _, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    grant = _admit(store, lid, policy)
    oid = grant["request"]["work_order_id"]
    sibling = create(store, token, "other")["work_order_id"]
    auth.begin_dispatch(store, lid, grant["attempt_id"])
    clock.set(grant["expires_at_ms"])
    with SqliteStore(store.path, clock_fn=clock) as restart:
        def listed(available):
            rows = restart.list_work_orders(worker, available=available)["work_orders"]
            return {row["work_order_id"] for row in rows}

        assert listed(True) == {sibling}
        assert auth.reconcile_launch(restart, lid)["state"] == "dispatching"
        auth.hold(restart, lid, grant["attempt_id"])
        assert auth.reconcile_launch(restart, lid)["state"] == "held"
        assert listed(True) == {sibling}
        assert listed(False) == {oid}
        assert listed(None) == {oid, sibling}
        assert not _releases(restart, worker, oid)
        with restart._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


def test_exact_submission_one_charge_independent_review(project):
    store, clock = project
    token, policy, device, worker, reviewer = _prepare(store)
    lid = _approve(store, token, policy)
    grant, delivery = _connect(store, lid, policy)
    args = store, lid, grant["attempt_id"], "thread"
    child = grant["token"]
    auth.begin_hint(*args, delivery)
    with pytest.raises(ConflictError):
        auth.begin_hint(*args, delivery)
    assignment, = auth.scoped_call(store, child, "pickup", {})["messages"]
    assert assignment["message_id"] == delivery
    for stage in ("OBSERVED", "ACKNOWLEDGED"):
        receipt = auth.scoped_call(store, child, "record_receipt", {"message_id": delivery, "stage": stage})
        assert receipt[stage.lower() + "_at_ms"] == clock()
        clock.advance(2)
    target = {"work_order_id": assignment["work_order_id"]}
    assert auth.scoped_call(store, child, "get_work_order", target)["work_order"]["title"] == "Private"
    with pytest.raises(NotFoundError):
        auth.scoped_call(store, child, "get_work_order", {"work_order_id": "sibling"})
    submission = target | {
        "expected_version": assignment["version"], "fence_token": assignment["fence_token"],
        "artifact_ref": "local", "artifact_sha256": "a" * 64, "test_evidence": {"ok": True},
        "idempotency_key": "submit",
    }
    result = auth.scoped_call(store, child, "submit_work_order", submission)
    assert result == target | {"revision": 1, "artifact_sha256": "a" * 64}
    auth.record_turn(*args, delivery, "turn")
    with pytest.raises(AuthenticationError):
        auth.scoped_call(store, child, "submit_work_order", submission)
    assert auth.close_launch(*args, actual=1)["state"] == "closed"
    assert auth.close_launch(*args, actual=1)["actual"] == 1
    assert not _releases(store, worker, target["work_order_id"])
    assert auth.scoped_call(store, token, "work_status", target)["review_state"] == "PENDING"
    message, = store.list_pending_inbox(reviewer)["messages"]
    assert message["kind"] == "REVIEW_REQUEST"
    assert message["submission_revision"] == 1
    store.review_work_order(reviewer, target["work_order_id"], expected_version=3,
                            submission_revision=1, artifact_sha256="a" * 64, verdict="APPROVE")
    assert auth.scoped_call(store, token, "work_status", target)["review_state"] == "APPROVED"


def test_request_identity_owner_decision_and_expiry(project):
    store, clock = project
    token, policy, *_ = _prepare(store)
    request = _request(store, token)
    call = lambda data: auth.scoped_call(store, token, "request_worker", data)
    with ThreadPoolExecutor(max_workers=3) as pool:
        requests = list(pool.map(call, [request] * 3))
    assert requests == [requests[0]] * 3
    lid = requests[0]["launch_id"]
    assert set(requests[0]) == {"launch_id", "state", "expires_at_ms"}
    with pytest.raises(ConflictError):
        call(request | {"model": "changed"})
    with pytest.raises(ConflictError):
        call(request | {"idempotency_key": "duplicate"})
    for change in ({"command": "run"}, {"workspace": "/tmp"}, {"prompt": "job"}):
        with pytest.raises(ValidationError):
            call(request | change)
    creator(store, "sibling")
    other = auth.issue_orchestrator(store, "sibling", allow_launch=True)["token"]
    with pytest.raises(NotFoundError):
        auth.scoped_call(store, other, "launch_status", {"launch_id": lid})
    with pytest.raises(ConflictError):
        auth.decide_launch(store, lid, "changed", approve=True, policy=policy)
    digest = auth.inspect_launch(store, lid)["digest"]
    with pytest.raises(ConflictError):
        auth.decide_launch(store, lid, digest, approve=True, policy=policy | {"tools": ["me"]})
    assert auth.decide_launch(store, lid, digest, approve=False)["state"] == "declined"
    with pytest.raises(ConflictError):
        auth.decide_launch(store, lid, digest, approve=True, policy=policy)
    lid = call(request | {"idempotency_key": "replacement"})["launch_id"]
    clock.advance(auth.inspect_launch(store,lid)["expires_at_ms"] - store._now_ms())
    assert auth.inspect_launch(store, lid)["state"] == "expired"
    before = auth.inspect_launch(store, lid)["history"]
    from swarmarium.models import SwarmariumError
    # This ordinary request now expires with the creator grant.
    with pytest.raises(SwarmariumError):
        auth.scoped_call(store, token, "launch_status", {"launch_id": lid})
    assert auth.inspect_launch(store, lid)["history"] == before
    with pytest.raises(SwarmariumError):
        call(request | {"idempotency_key": "newer"})


@pytest.mark.parametrize("reason", ["cap", "ram", "capable", "session", "policy", "withdrawn", "revoked", "busy"])
def test_admission_refusal_keeps_order_and_budget_untouched(project, reason):
    from swarmarium import budgets
    from swarmarium.models import SwarmariumError

    store, clock = project
    token, policy, key, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    if reason == "cap":
        budgets.configure(store, "requests", 0)
    if reason == "session":
        store.withdraw_session(worker, "builder-session")
    if reason == "policy":
        policy["generation"] = "changed"
    if reason == "withdrawn":
        budgets.device_action(store, key, "withdraw", {
            "installation_id": store.project_info()["installation_id"],
            "pool": "local", "reset_at_ms": policy["reset_at_ms"],
        })
    if reason == "revoked":
        store.revoke_access(agent_id="creator")
    if reason == "busy":
        store.claim_work_order(worker, create(store, token, "different")["work_order_id"], expected_version=1)
    with pytest.raises(SwarmariumError):
        auth.admit(store, lid, policy, capable=reason != "capable", available_ram_mb=1 if reason == "ram" else 1024)
    assert auth.inspect_launch(store, lid)["state"] == "approved"
    with store._transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_operations").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM scoped_grants").fetchone() == (1,)
        assert conn.execute("SELECT version,fence_token FROM work_orders WHERE status='OPEN'").fetchall() == [(1, 0)]


def test_atomic_rollback_on_failed_issue(project, monkeypatch):
    from swarmarium import scoped_grants

    store, clock = project
    token, lid, policy = setup_launch(store)

    def interrupt(*args):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(scoped_grants, "_issue", interrupt)
    with pytest.raises(RuntimeError):
        _admit(store, lid, policy)
    with store._transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_operations").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone() == (1,)
        assert conn.execute("SELECT version,fence_token FROM work_orders").fetchall() == [(1, 0)]


def test_one_admission_and_dispatch_right_after_restart(project):
    store, clock = project
    token, lid, policy = setup_launch(store)
    other = _approve(store, token, policy, "other")

    def race(target):
        try:
            return _admit(store, target, policy)
        except ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(race, [lid, other, lid]))
    grant, = [result for result in results if result]
    lid = grant["launch_id"]
    attempt = grant["attempt_id"]
    auth.begin_dispatch(store, lid, attempt)
    with SqliteStore(store.path, clock_fn=clock) as restart:
        with pytest.raises(ConflictError):
            auth.begin_dispatch(restart, lid, attempt)
        with pytest.raises(ConflictError):
            _admit(restart, lid, policy)
        auth.hold(restart, lid, attempt)
        auth.cancel_local(restart, lid)
        with pytest.raises(ConflictError):
            auth.abort(restart, lid, attempt)
        with pytest.raises(AuthenticationError):
            auth.scoped_call(restart, grant["token"], "me", {})
        with restart._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


def _releases(store, worker, oid):
    events = store.list_audit_events(worker, work_order_id=oid)["events"]
    return [event for event in events if event["event_type"] == "LAUNCH_LEASE_RELEASED"]


def test_stale_launch_cleanup_does_not_report_release(project):
    store, clock = project
    token, policy, key, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    grant = _admit(store, lid, policy)
    oid = grant["request"]["work_order_id"]
    with store._transaction(write=True) as conn:
        conn.execute("UPDATE work_orders SET fence_token=fence_token+1 WHERE work_order_id=?", (oid,))
    auth.abort(store, lid, grant["attempt_id"])
    assert not _releases(store, worker, oid)


def test_pretransport_abort_replay_does_not_release_new_fence(project):
    store, clock = project
    token, policy, key, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    grant = _admit(store, lid, policy)
    attempt = grant["attempt_id"]
    oid = grant["request"]["work_order_id"]
    auth.begin_dispatch(store, lid, attempt)
    auth.abort(store, lid, attempt)
    release, = _releases(store, worker, oid)
    assert (release["actor_id"], release["version"], release["fence_token"]) == ("builder", 3, 1)
    assert release["payload"] == {"status": "OPEN"}
    new = store.claim_work_order(worker, oid, expected_version=3).body["work_order"]
    assert new["fence_token"] == 2
    auth.abort(store, lid, attempt)
    assert _releases(store, worker, oid) == [release]
    with store._transaction() as conn:
        assert store._load_work_order(conn, oid).to_dict() == new
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(0,)]


def test_cancel_after_dispatch_holds_until_exact_closure(project):
    from swarmarium import budgets

    store, clock = project
    token, policy, key, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    grant = _admit(store, lid, policy)
    args = store, lid, grant["attempt_id"]
    oid = grant["request"]["work_order_id"]
    auth.begin_dispatch(*args)
    cancel = {"launch_id": lid, "idempotency_key": "stop"}
    assert auth.scoped_call(store, token, "cancel_launch", cancel)["state"] == "cancel_requested"
    assert auth.record_thread(*args, "thread")["state"] == "cancel_requested"
    with pytest.raises(AuthenticationError):
        auth.scoped_call(store, grant["token"], "pickup", {})
    with pytest.raises(ConflictError):
        auth.close_launch(*args, "other", actual=0)
    with pytest.raises(ConflictError):
        store.submit_work_order(worker, oid, expected_version=2, fence_token=1, artifact_ref="local",
                                artifact_sha256="b" * 64, test_evidence={"ok": True})
    with pytest.raises(ConflictError):
        budgets.device_action(store, key, "settle", {
            "operation_id": grant["attempt_id"], "actual": 0, "installation_id": grant["installation_id"],
        })
    clock.advance(61000)
    with pytest.raises(ConflictError):
        store.claim_work_order(worker, oid, expected_version=2)
    auth.close_launch(*args, "thread", actual=0)
    store.claim_work_order(worker, oid, expected_version=3)
    assert auth.close_launch(*args, "thread", actual=0)["state"] == "cancelled"


def test_no_task_bytes_before_bound_probe_and_no_new_calls_after_pause(project):
    from swarmarium import budgets

    store, clock = project
    token, lid, policy = setup_launch(store)
    grant = _admit(store, lid, policy)
    args = store, lid, grant["attempt_id"]
    child = grant["token"]
    auth.begin_dispatch(*args)
    auth.record_thread(*args, "thread")
    target = {"work_order_id": grant["request"]["work_order_id"]}
    with pytest.raises(AuthorizationError):
        auth.scoped_call(store, child, "get_work_order", target)
    with pytest.raises(AuthorizationError):
        auth.scoped_call(store, child, "create_work_order", {})
    assert auth.scoped_call(store, child, "pickup", {}) == {"messages": []}
    me = auth.scoped_call(store, child, "me", {})
    assert target["work_order_id"] not in str(me) and "Private" not in str(me)
    with pytest.raises(ConflictError):
        auth.ready(*args, "thread", policy["generation"], me, {"messages": []})
    empty = auth.scoped_call(store, child, "pickup", {})
    for proof in (("other", policy["generation"], me, empty), ("thread", "changed", me, empty),
                  ("thread", policy["generation"], me | {"active": 1}, empty),
                  ("thread", policy["generation"], me, {"messages": [], "receipt": 1})):
        with pytest.raises(ConflictError):
            auth.ready(*args, *proof)
    auth.ready(*args, "thread", policy["generation"], me, empty)
    budgets.configure(store, "requests", 0)
    with pytest.raises(ConflictError):
        auth.scoped_call(store, child, "pickup", {})
    with pytest.raises(ConflictError):
        auth.authorize_runtime(*args, "thread")


def test_two_builders_one_project_unit(project):
    from swarmarium import budgets

    store, clock = project
    token, policy, *_ = _prepare(store)
    first = _approve(store, token, policy)
    key, worker, info = pair(store, store.create_invitation(
        device_id="second-device", agent_id="second", member_id="second-member",
        permissions=["work:read", "work:claim", "work:submit"],
    ))
    store.publish_session(worker, "second-session", {
        "harness": "codex", "version": "1", "os": "test", "delivery": "pull", "ram_mib": 4096,
        "tools": [], "data": [], "simulators": [], "checks": [],
    })
    budgets.device_action(store, key, "offer", {
        "installation_id": info["installation_id"], "models": ["primary"], "agents": ["second"],
        "pool": "local", "reset_at_ms": policy["reset_at_ms"], "expires_at_ms": policy["reset_at_ms"],
        "parallel": 1, "unit": "requests", "capacity": 1,
    })
    request = _request(store, token, "second") | {"builder_id": "second"}
    second = auth.scoped_call(store, token, "request_worker", request)["launch_id"]
    auth.decide_launch(store, second, auth.inspect_launch(store, second)["digest"], approve=True, policy=policy)

    def race(lid):
        try:
            return _admit(store, lid, policy)["state"]
        except ConflictError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(race, (first, second))) == {"admitted", "PROJECT_EXHAUSTED"}
    with store._transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_operations").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM work_orders WHERE status='OPEN' AND version=1").fetchone() == (1,)


def test_protected_cli_issue_revoke_without_bearer_output(tmp_path, monkeypatch, capsys):
    import json
    from swarmarium import peer_secrets
    from swarmarium.enrollment_cli import make_private_directory, open_new_private_file
    from swarmarium.orchestration_cli import main

    pytest.importorskip("cryptography")
    home = tmp_path / "owner"
    make_private_directory(home)
    db = home / "authority.db"
    with open_new_private_file(db):
        pass
    with SqliteStore(db) as store:
        store.initialize_project("owner", "project")
        creator(store)
        keys = tmp_path / "keys"
        peer_secrets.create_keys(keys)
        for role in ("device", "worker"):
            monkeypatch.setenv("SWARMARIUM_" + role.upper() + "_WRAP_FILE", str(keys / (role + ".wrap")))
        out = home / "sealed"
        url = "http://127.0.0.1:12345"
        common = ["--db", str(db)]
        assert main(common + ["issue", "creator", "--url", url, "--out", str(out)]) == 0
        sealed = out.read_text().strip()
        assert sealed.startswith(peer_secrets.PREFIX)
        token = peer_secrets.unseal("worker", sealed, url)
        printed = capsys.readouterr()
        assert token not in printed.out + printed.err
        result = json.loads(printed.out)
        assert result["actor_id"] == "creator" and result["tools"] == list(auth.ORCHESTRATOR)
        assert main(common + ["revoke", result["grant_id"]]) == 0
        with pytest.raises(AuthenticationError):
            create(store, token)


def test_owner_rejects_changed_order_and_revoked_builder(project):
    store, clock = project
    token, policy, key, worker, _ = _prepare(store)
    lid = _approve(store, token, policy)
    oid = auth.inspect_launch(store, lid)["request"]["work_order_id"]
    store.claim_work_order(worker, oid, expected_version=1, lease_seconds=1)
    with pytest.raises(ConflictError):
        _admit(store, lid, policy)
    clock.advance(1000)
    lid = _approve(store, token, policy, "second")
    grant = _admit(store, lid, policy)
    store.revoke_access(agent_id="builder")
    with pytest.raises(AuthenticationError):
        auth.begin_dispatch(store, lid, grant["attempt_id"])
    with pytest.raises(AuthenticationError):
        auth.scoped_call(store, grant["token"], "me", {})
    assert auth.cancel_local(store, lid)["actual"] == 0


def test_only_one_owner_decision_can_commit(project):
    store, clock = project
    token, policy, *_ = _prepare(store)
    lid = auth.scoped_call(store, token, "request_worker", _request(store, token))["launch_id"]
    digest = auth.inspect_launch(store, lid)["digest"]

    def decide(approve):
        try:
            return auth.decide_launch(store, lid, digest, approve=approve, policy=policy if approve else None)["state"]
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, (True, False)))
    assert results.count("conflict") == 1
    assert auth.inspect_launch(store, lid)["state"] in results


def test_lost_hint_response_reconciles_only_exact_turn(project):
    store, clock = project
    token, lid, policy = setup_launch(store)
    grant, delivery = _connect(store, lid, policy)
    attempt = grant["attempt_id"]
    auth.begin_hint(store, lid, attempt, "thread", delivery)
    expected = auth.scoped_call(store, grant["token"], "pickup", {})
    with SqliteStore(store.path, clock_fn=clock) as restart:
        args = restart, lid, attempt, "thread"
        with pytest.raises(ConflictError):
            auth.begin_hint(*args, delivery)
        assert auth.scoped_call(restart, grant["token"], "pickup", {}) == expected
        with pytest.raises(ConflictError):
            auth.record_turn(*args, "different-delivery", "turn")
        with pytest.raises(ConflictError):
            auth.close_launch(*args, actual=1)
        assert auth.record_turn(*args, delivery, "turn")["state"] == "running"
        assert auth.record_turn(*args, delivery, "turn")["turn_id"] == "turn"
        with pytest.raises(ConflictError):
            auth.record_turn(*args, delivery, "other-turn")
        auth.cancel_local(restart, lid)
        with pytest.raises(ConflictError):
            auth.close_launch(*args, actual=0)
        auth.close_launch(*args, actual=1)
        with restart._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(1,)]


def test_scoped_ttl_follows_exact_enrolled_parent(project):
    store, clock = project
    pair(store, invite(store,"creator",("work:read","work:create"),agent_ttl=86402))
    for seconds, expected in ((86401,86401),(86403,86402)):
        grant = auth.issue_orchestrator(store, "creator", ttl_seconds=seconds)
        assert grant["expires_at_ms"] == clock() + expected*1000
    assert auth.issue_orchestrator(store, "creator")["expires_at_ms"] == clock()+3600000
    clock.advance(86402000)
    with pytest.raises(AuthenticationError):
        auth.scoped_call(store,grant["token"],"me",{})
