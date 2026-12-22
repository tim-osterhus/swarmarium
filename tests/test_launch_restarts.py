"""SQLite recovery at authority commits, with no transport or inference."""
from contextlib import contextmanager

import pytest

from swarmarium import orchestration as auth
from swarmarium.models import AuthenticationError, AuthorizationError, ConflictError, hash_request
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.test_orchestration import _admit, _approve, _connect, setup_launch


pytestmark = pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])


class Interrupted(RuntimeError):
    pass


@contextmanager
def interrupt_write(monkeypatch, store, committed):
    transaction = store._transaction

    @contextmanager
    def interrupted(*, write=False):
        assert write
        with transaction(write=True) as conn:
            yield conn
            if not committed:
                raise Interrupted
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(store, "_transaction", interrupted)
        with pytest.raises(Interrupted):
            yield


@pytest.fixture
def approved(tmp_path):
    path, clock = tmp_path / "authority.db", FakeClock()
    with SqliteStore(path, clock_fn=clock) as store:
        store.initialize_project("owner", "project")
        creator, launch_id, policy = setup_launch(store)
    return path, clock, creator, launch_id, policy


@pytest.mark.parametrize("edge", ["admission", "dispatch", "thread"])
def test_start_boundaries_never_allow_two_attempts(approved, monkeypatch, edge, committed):
    path, clock, creator, launch_id, policy = approved
    with SqliteStore(path, clock_fn=clock, init_schema=False) as store:
        if edge == "admission":
            with interrupt_write(monkeypatch, store, committed):
                _admit(store, launch_id, policy)
        else:
            grant = _admit(store, launch_id, policy)
            args = store, launch_id, grant["attempt_id"]
            if edge == "dispatch":
                with interrupt_write(monkeypatch, store, committed):
                    auth.begin_dispatch(*args)
            else:
                auth.begin_dispatch(*args)
                with interrupt_write(monkeypatch, store, committed):
                    auth.record_thread(*args, "thread")

    with SqliteStore(path, clock_fn=clock, init_schema=False) as reopened:
        state = auth.inspect_launch(reopened, launch_id)
        assert state["state"] == {
            "admission": ("approved", "admitted"),
            "dispatch": ("admitted", "dispatching"),
            "thread": ("dispatching", "connected"),
        }[edge][committed]
        if state["state"] == "approved":
            with reopened._transaction() as conn:
                assert conn.execute("SELECT count(*) FROM budget_operations").fetchone() == (0,)
                assert conn.execute("SELECT count(*) FROM scoped_grants").fetchone() == (1,)
            state = _admit(reopened, launch_id, policy)

        args = reopened, launch_id, state["attempt_id"]
        with pytest.raises(ConflictError):
            _admit(reopened, launch_id, policy)
        if state["state"] == "admitted":
            assert not state.get("dispatched")
            assert auth.cancel_local(reopened, launch_id)["actual"] == 0
            actual = 0
        else:
            with pytest.raises(ConflictError):
                auth.begin_dispatch(*args)
            another = _approve(reopened, creator, policy, "replacement")
            with pytest.raises(ConflictError) as denied:
                _admit(reopened, another, policy)
            assert denied.value.code == "BUILDER_BUSY"
            child = grant["token"]
            assert auth.scoped_call(reopened, child, "pickup", {}) == {"messages": []}
            assert state["thread_id"] == ("thread" if edge == "thread" and committed else None)
            auth.hold(*args)
            with pytest.raises(ConflictError):
                auth.abort(*args)
            with pytest.raises(AuthenticationError):
                auth.scoped_call(reopened, child, "pickup", {})
            actual = None
        with reopened._transaction() as conn:
            assert conn.execute("SELECT operation_id,actual FROM budget_operations").fetchall() == [
                (state["attempt_id"], actual),
            ]


@pytest.mark.parametrize("edge", ["readiness", "hint", "turn"])
def test_delivery_requires_durable_proof_and_exact_ids(approved, monkeypatch, edge, committed):
    path, clock, _, launch_id, policy = approved
    with SqliteStore(path, clock_fn=clock, init_schema=False) as store:
        grant = _admit(store, launch_id, policy)
        args = store, launch_id, grant["attempt_id"]
        auth.begin_dispatch(*args)
        auth.record_thread(*args, "thread")
        child = grant["token"]
        me = auth.scoped_call(store, child, "me", {})
        empty = auth.scoped_call(store, child, "pickup", {})
        assert empty == {"messages": []}
        proof = "thread", policy["generation"], me, empty
        if edge == "readiness":
            with interrupt_write(monkeypatch, store, committed):
                auth.ready(*args, *proof)
        else:
            delivery = auth.ready(*args, *proof)["delivery_id"]
            if edge == "hint":
                with interrupt_write(monkeypatch, store, committed):
                    auth.begin_hint(*args, "thread", delivery)
            else:
                auth.begin_hint(*args, "thread", delivery)
                with interrupt_write(monkeypatch, store, committed):
                    auth.record_turn(*args, "thread", delivery, "turn")

    with SqliteStore(path, clock_fn=clock, init_schema=False) as reopened:
        args = reopened, launch_id, grant["attempt_id"]
        state = auth.inspect_launch(reopened, launch_id)
        assert state["state"] == {
            "readiness": ("connected", "ready"),
            "hint": ("ready", "hinting"),
            "turn": ("hinting", "running"),
        }[edge][committed]
        if state["state"] == "connected":
            assert state["delivery_id"] is None
            assert auth.scoped_call(reopened, child, "pickup", {}) == empty
            with pytest.raises(AuthorizationError):
                auth.scoped_call(reopened, child, "get_work_order", {
                    "work_order_id": grant["request"]["work_order_id"],
                })
            state = auth.ready(*args, *proof)
        delivery = state["delivery_id"]
        native = (*args, "thread", delivery)
        assignment, = auth.scoped_call(reopened, child, "pickup", {})["messages"]
        assert assignment["message_id"] == delivery
        assert assignment["work_order_id"] == grant["request"]["work_order_id"]
        with pytest.raises(ConflictError):
            auth.begin_hint(*args, "wrong-thread", delivery)
        if state["state"] == "ready":
            with pytest.raises(ConflictError):
                auth.record_turn(*native, "turn")
            auth.begin_hint(*native)
        with pytest.raises(ConflictError):
            auth.begin_hint(*native)
        with pytest.raises(ConflictError):
            auth.record_turn(*args, "thread", "wrong-delivery", "turn")
        turn = auth.record_turn(*native, "turn")
        assert turn["turn_id"] == "turn"
        assert auth.record_turn(*native, "turn")["history"] == turn["history"]


@pytest.mark.parametrize("edge", ["OBSERVED", "ACKNOWLEDGED", "cancel"])
def test_assignment_receipts_and_revocation_survive_reopen(approved, monkeypatch, edge, committed):
    path, clock, _, launch_id, policy = approved
    with SqliteStore(path, clock_fn=clock, init_schema=False) as store:
        grant, delivery = _connect(store, launch_id, policy)
        args = store, launch_id, grant["attempt_id"], "thread", delivery
        auth.begin_hint(*args)
        auth.record_turn(*args, "turn")
        child = grant["token"]
        observed = {"message_id": delivery, "stage": "OBSERVED"}
        first_observation = clock()
        if edge != "OBSERVED":
            auth.scoped_call(store, child, "record_receipt", observed)
            clock.advance(10)
        started_at = clock()
        receipt = {"message_id": delivery, "stage": edge}
        with interrupt_write(monkeypatch, store, committed):
            if edge == "cancel":
                auth.cancel_local(store, launch_id)
            else:
                auth.scoped_call(store, child, "record_receipt", receipt)

    with SqliteStore(path, clock_fn=clock, init_schema=False) as reopened:
        state = auth.inspect_launch(reopened, launch_id)
        clock.advance(10)
        if edge == "cancel":
            assert state["state"] == ("cancel_requested" if committed else "running")
            if not committed:
                receipt = auth.scoped_call(reopened, child, "record_receipt", observed)
                assert receipt["observed_at_ms"] == first_observation
                auth.cancel_local(reopened, launch_id)
            with pytest.raises(AuthenticationError):
                auth.scoped_call(reopened, child, "record_receipt", observed)
            with reopened._transaction() as conn:
                assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]
        else:
            field = edge.lower() + "_at_ms"
            assert state[field] == (started_at if committed else None)
            result = auth.scoped_call(reopened, child, "record_receipt", receipt)
            assert result["message_id"] == delivery
            assert result[field] == (started_at if committed else clock())
            if edge == "ACKNOWLEDGED":
                assert result["observed_at_ms"] == first_observation


@pytest.mark.parametrize("edge", ["submission", "settlement"])
def test_submission_and_charge_remain_exact_after_restart(approved, monkeypatch, edge, committed):
    path, clock, creator, launch_id, policy = approved
    with SqliteStore(path, clock_fn=clock, init_schema=False) as store:
        grant, delivery = _connect(store, launch_id, policy)
        child = grant["token"]
        args = store, launch_id, grant["attempt_id"], "thread"
        auth.begin_hint(*args, delivery)
        oid = grant["request"]["work_order_id"]
        submission = {
            "work_order_id": oid, "expected_version": grant["version"], "fence_token": grant["fence_token"],
            "artifact_ref": "local/evidence", "artifact_sha256": "d" * 64,
            "test_evidence": {"checks": 3}, "idempotency_key": "submit",
        }
        if edge == "submission":
            with interrupt_write(monkeypatch, store, committed):
                auth.scoped_call(store, child, "submit_work_order", submission)
        else:
            auth.scoped_call(store, child, "submit_work_order", submission)
            auth.record_turn(*args, delivery, "turn")
            with interrupt_write(monkeypatch, store, committed):
                auth.close_launch(*args, actual=1)

    with SqliteStore(path, clock_fn=clock, init_schema=False) as reopened:
        args = reopened, launch_id, grant["attempt_id"], "thread"
        state = auth.inspect_launch(reopened, launch_id)
        has_result = edge == "settlement" or committed
        assert state["state"] == {
            "submission": ("hinting", "submitted"),
            "settlement": ("submitted", "closed"),
        }[edge][committed]
        with reopened._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [
                (1 if edge == "settlement" and committed else None,),
            ]
        auth.cancel_local(reopened, launch_id)
        for data in (submission, submission | {"artifact_sha256": "e" * 64}):
            with pytest.raises(AuthenticationError):
                auth.scoped_call(reopened, child, "submit_work_order", data)
        if edge == "submission":
            if has_result:
                with pytest.raises(ConflictError):
                    auth.close_launch(*args, actual=0)
            with pytest.raises(ConflictError):
                auth.close_launch(*args, actual=1)
            auth.record_turn(*args, delivery, "turn")
        closed = auth.close_launch(*args, actual=1)
        assert closed["state"] == ("closed" if has_result else "cancelled")
        assert auth.close_launch(*args, actual=1)["history"] == closed["history"]
        with pytest.raises(ConflictError):
            auth.close_launch(*args, actual=0)
        status = auth.scoped_call(reopened, creator, "work_status", {"work_order_id": oid})
        assert (status["status"], status["revision"]) == (("SUBMITTED", 1) if has_result else ("OPEN", 0))
        with reopened._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(1,)]
            rows = conn.execute(
                "SELECT revision, artifact_ref, artifact_sha256, test_evidence_json FROM submissions",
            ).fetchall()
            messages = conn.execute(
                "SELECT kind, recipient_actor_id, submission_revision FROM review_messages",
            ).fetchall()
        if has_result:
            assert closed["submission"] == {"work_order_id": oid, "revision": 1, "artifact_sha256": "d" * 64}
            assert closed["submission_digest"] == hash_request(submission)
            assert rows == [(1, "local/evidence", "d" * 64, '{"checks":3}')]
            assert messages == [("REVIEW_REQUEST", "reviewer", 1)]
        else:
            assert not rows and not messages
