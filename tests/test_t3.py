"""Actual SQLite and T3 message bridge with a deterministic outside server."""

import hashlib
import json
import time
from types import SimpleNamespace
from typing import ClassVar

import pytest

from swarmarium import budgets
from swarmarium import orchestration as auth
from swarmarium.models import AuthenticationError, ConflictError, NotFoundError
from swarmarium.store import SqliteStore
from swarmarium.t3 import (
    MODE,
    MODEL,
    PROFILE,
    T3,
    Hold,
    NotDelivered,
    Operator,
    selection,
)
from tests.test_enrollment import invite, pair
from tests.test_orchestration import creator


class Sim:
    schemas: ClassVar[dict] = {
        "t3_thread_launch": {
            "properties": dict.fromkeys(["modelSelection", "projectId", "title", "clientRequestId"])
        },
        "t3_thread_send": {"properties": dict.fromkeys(["threadId", "message", "mode", "clientRequestId"])},
        "t3_thread_interrupt": {"properties": dict.fromkeys(["threadId", "runId", "clientRequestId"])},
    }

    def __init__(self, folder):
        self.folder, self.title = folder, None
        self.runs, self.items, self.calls = [], [], []
        self.pending, self.fault, self.effort = 0, "", "medium"

    def call(self, name, **data):
        self.calls.append((name, data))
        if name == "t3_environment_read":
            return {"environmentId": "env", "serverVersion": "0.1.5"}
        if name == "t3_project_read":
            return {"id": "scratch", "workspaceRoot": str(self.folder), "deletedAt": None, "scripts": []}
        if name == "t3_thread_list":
            rows = [{"threadId": "pilot"}] if self.title else []
            return {
                "projectId": "scratch",
                "currentThreadId": None,
                "nextCursor": None,
                "total": len(rows),
                "threads": rows,
            }
        if name == "orchestrator_capabilities":
            return {
                "runtimeMode": MODE,
                "parentThreadId": None,
                "providers": [
                    {
                        "providerInstanceId": "codex",
                        "driverKind": "codex",
                        "constraints": [],
                        "models": [
                            {"id": MODEL, "options": [{"id": "reasoningEffort", "values": [self.effort]}]}
                        ],
                    }
                ],
            }
        if name == "t3_thread_launch":
            assert not self.title and "message" not in data and data["modelSelection"] == selection()
            self.title = data["title"]
            if self.fault == "creation":
                raise TimeoutError
            return {"threadId": "pilot", "projectId": "scratch", "runId": None, "status": None}
        assert data["threadId"] == "pilot"
        if name == "t3_thread_configure":
            model = selection()
            model["options"][0]["value"] = self.effort
            return {
                "threadId": "pilot",
                "runtimeMode": MODE,
                "interactionMode": "default",
                "modelSelection": model,
            }
        last = self.runs[-1] if self.runs else {}
        active = last.get("status") == "running"
        if name == "t3_thread_read":
            t = {
                "threadId": "pilot",
                "projectId": "scratch",
                "title": self.title,
                "model": MODEL,
                "providerInstanceId": "codex",
                "runtimeMode": MODE,
                "interactionMode": "default",
                "archived": False,
                "parentThreadId": None,
                "titleRegeneration": None,
                "pendingRequestCount": self.pending,
                "latestRunId": last.get("runId"),
                "activeRunId": last["runId"] if active else None,
                "status": last.get("status", "idle"),
                "itemCount": len(self.items),
                "runCount": len(self.runs),
            }
            return {"thread": t, "recentRuns": self.runs, "items": self.items, "hasMore": False}
        if name == "t3_thread_wait":
            (target,) = [x for x in self.runs if x["runId"] == data["runId"]]
            return {
                "threadId": "pilot",
                "runId": data["runId"],
                "status": target["status"],
                "timedOut": False,
            }
        if name == "t3_thread_interrupt":
            assert data["runId"] == last["runId"] and "stop" not in data
            last["status"] = "interrupted"
            return {"threadId": "pilot", "runId": data["runId"], "status": "interrupt_requested"}
        assert name == "t3_thread_send" and data["mode"] == "auto" and not self.pending
        if self.fault == "rejected":
            self.fault = ""
            last["status"] = "completed"
            raise NotDelivered(last["runId"])
        if self.fault == "unknown":
            raise TimeoutError
        if not active:
            self.runs.append(
                {
                    "runId": f"run{len(self.runs) + 1}",
                    "model": MODEL,
                    "executedModel": MODEL,
                    "providerInstanceId": "codex",
                    "status": "running",
                }
            )
        rid = self.runs[-1]["runId"]
        mid = "message:mcp:tester:thread-send:" + data["clientRequestId"]
        self.items.append(
            {
                "type": "user_message",
                "sourceThreadId": "pilot",
                "messageId": mid,
                "textTruncated": False,
                "text": data["message"],
                "runId": rid,
            }
        )
        if self.fault == "lost":
            raise TimeoutError
        return {
            "threadId": "pilot",
            "runId": rid,
            "messageId": mid,
            "delivery": "steered" if active else "started",
        }


@pytest.fixture
def rig(tmp_path):
    folder = tmp_path / "workspace"
    folder.mkdir(mode=0o700)
    sim = Sim(folder)
    db = tmp_path / "state"
    with SqliteStore(db) as store:
        project = store.initialize_project("owner", "fictional")
        creator(store)
        creator_key = auth.issue_orchestrator(store, "creator", allow_launch=True)["token"]
        device, worker, _ = pair(
            store, invite(store, "builder", ("work:read", "work:claim", "work:submit"))
        )
        _, reviewer, _ = pair(store, invite(store, "reviewer", ("work:read", "work:review")))
        store.publish_session(
            worker,
            "runner",
            {
                "harness": "codex",
                "version": "1",
                "os": "test",
                "delivery": "pull",
                "ram_mib": 1024,
                "tools": [PROFILE],
                "data": [],
                "simulators": [],
                "checks": [],
            },
        )
        end = int(time.time() * 1000) + 600000
        budgets.configure(store, "requests", 3)
        budgets.device_action(
            store,
            device,
            "offer",
            {
                "installation_id": project["installation_id"],
                "models": [MODEL],
                "agents": ["builder"],
                "pool": "lab",
                "reset_at_ms": end,
                "expires_at_ms": end,
                "parallel": 1,
                "unit": "requests",
                "capacity": 3,
            },
        )

        def create(key):
            return auth.scoped_call(
                store,
                creator_key,
                "create_work_order",
                {"title": "Example", "description": "Private " + key, "idempotency_key": key},
            )["work_order_id"]

        oid, other = create("order"), create("sibling")
        lid = auth.scoped_call(
            store,
            creator_key,
            "request_worker",
            {
                "work_order_id": oid,
                "expected_version": 1,
                "builder_id": "builder",
                "model": MODEL,
                "idempotency_key": "launch",
            },
        )["launch_id"]

        def adapter(s):
            return T3(s, sim, environment="env", project="scratch", account="included", workspace=folder)

        t = adapter(store)
        row = auth.inspect_launch(store, lid)
        policy = t.binding(row) | {
            "max_turns": 3,
            "max_seconds": 180,
            "min_ram_mb": 512,
            "pool": "lab",
            "unit": "requests",
            "reset_at_ms": end,
            "reviewer_actor_id": "reviewer",
        }
        auth.decide_launch(store, lid, row["digest"], approve=True, policy=policy)
        yield SimpleNamespace(
            t=t,
            sim=sim,
            lid=lid,
            folder=folder,
            store=store,
            oid=oid,
            other=other,
            reviewer=reviewer,
            start=lambda: t.start(lid, available_ram_mb=1024),
            reopen=lambda: adapter(SqliteStore(db, init_schema=False)),
            row=lambda: auth.inspect_launch(store, lid),
        )


def answer(r, op, **fields):
    last = r.sim.runs[-1]
    last["status"] = "completed"
    r.sim.items.append(
        {
            "runId": last["runId"],
            "type": "assistant_message",
            "text": json.dumps(dict(op=op, **fields)),
            "itemId": "result-" + last["runId"],
            "sourceThreadId": "pilot",
            "visibility": "local",
            "status": "completed",
            "textTruncated": False,
        }
    )


def pickup(r):
    answer(r, "pickup")
    assert r.t.service(r.lid)["operation"] == "pickup"


def test_worker_enrollment_and_updates(rig):
    r = rig
    assert r.start() == r.start() == "running"
    token = r.t._token
    assert r.row()["probed"] and r.row()["identified"]
    with pytest.raises(NotFoundError):
        auth.scoped_call(r.store, token, "get_work_order", {"work_order_id": r.other})
    pickup(r)
    payload = json.loads(r.sim.items[-1]["text"])
    assert (
        payload["assignment"]["work_order_id"] == r.oid and payload["execution"] == r.row()["execution_id"]
    )
    steer = r.t.message(r.lid, "update", "change")
    assert steer["run"] == "run2" and steer["delivery"] == "steered"
    assert r.t.message(r.lid, "update", "change") == steer
    with pytest.raises(Hold):
        r.t.message(r.lid, "update", "other")
    with pytest.raises(Hold, match="message_budget"):
        r.t.message(r.lid, "excess", "overflow")
    answer(r, "submit", text="result")
    assert r.t.service(r.lid)["operation"] == "submit"
    assert r.row()["submission"]["artifact_sha256"] == hashlib.sha256(b"result").hexdigest()
    with pytest.raises(AuthenticationError):
        auth.scoped_call(r.store, token, "me", {})
    r.sim.runs[-1]["status"] = "completed"
    assert r.reopen().reconcile(r.lid) == r.t.reconcile(r.lid) == "closed"
    assert r.row()["actual"] == 3 and len(r.sim.items) == 5
    assert "Private sibling" not in str(r.sim.calls) and token not in str(r.sim.calls)
    assert all(token.encode() not in f.read_bytes() for f in r.folder.iterdir())


@pytest.mark.parametrize("fault", ["lost", "unknown", "creation"])
def test_no_replay(rig, fault):
    r = rig
    r.sim.fault = fault
    with pytest.raises(TimeoutError):
        r.start()
    assert r.start() == "held"
    again = r.reopen()
    if fault == "lost":
        r.sim.runs[0]["status"] = "completed"
        assert again.reconcile(r.lid) == "cancelled"
        assert r.row()["actual"] == 1
    elif fault == "unknown":
        with pytest.raises(Hold, match="delivery_unknown"):
            again.reconcile(r.lid)
    else:
        assert again.reconcile(r.lid) == "unconfirmed_creation"
    assert len([1 for k, _ in r.sim.calls if k == "t3_thread_launch"]) == 1
    assert len([1 for k, _ in r.sim.calls if k == "t3_thread_send"]) == int(fault != "creation")


def test_genuine_rejection_only(rig):
    r = rig
    r.start()
    pickup(r)
    r.sim.fault = "rejected"
    reply = r.t.message(r.lid, "update", "change")
    assert reply["rejected"] != reply["request"] and reply["run"] == "run3"
    assert r.t.message(r.lid, "update", "change") == reply
    assert len(r.sim.items) == 4


def test_refuse_pending_and_drift_then_cancel(rig):
    r = rig
    r.start()
    token = r.t._token
    pickup(r)
    r.sim.pending = 1
    with pytest.raises(Hold, match="pending"):
        r.t.message(r.lid, "update", "change")
    r.sim.pending = 0
    r.sim.effort = "high"
    with pytest.raises(Hold, match="configuration"):
        r.t.message(r.lid, "update", "change")
    r.sim.effort = "medium"
    r.sim.pending = 1
    assert r.t.cancel(r.lid) == "cancel_requested"
    with pytest.raises(AuthenticationError):
        auth.scoped_call(r.store, token, "pickup", {})
    assert r.reopen().cancel(r.lid) == "cancelled"
    assert r.row()["actual"] == 2
    assert len([1 for k, _ in r.sim.calls if k == "t3_thread_interrupt"]) == 1


def test_revoked_and_insufficient(rig):
    r = rig
    budgets.configure(r.store, "requests", 2)
    with pytest.raises(ConflictError):
        r.start()
    assert r.sim.title is None
    budgets.configure(r.store, "requests", 3)
    r.start()
    r.store.revoke_access(agent_id="builder")
    assert r.t.reconcile(r.lid) == "cancel_requested"
    assert r.t.reconcile(r.lid) == "cancelled"


def test_only_specific_refusal():
    c = object.__new__(Operator)
    c.schemas = {"t3_thread_send": {}}
    for text in [
        "timeout",
        "Unable to send to thread pilot: Target run r1 is completed and cannot be steered.",
    ]:
        c._rpc = lambda *_args, t=text: {"isError": True, "content": [{"text": t}]}
        with pytest.raises(Hold) as e:
            c.call("t3_thread_send", threadId="pilot")
        assert isinstance(e.value, NotDelivered) == text.startswith("Unable")


@pytest.mark.parametrize(
    "change",
    [
        {"visibility": "inherited"},
        {"status": "running"},
        {"sourceThreadId": "different"},
        {"textTruncated": True},
        {"subagentId": "other"},
        {"text": '{"op":"submit","text":"not ready"}'},
        {"text": '{"op":"pickup","arg":"other"}'},
    ],
)
def test_no_work_release_from_invalid_or_foreign_call(rig, change):
    r = rig
    r.start()
    answer(r, "pickup")
    r.sim.items[-1].update(change)
    with pytest.raises(Hold):
        r.t.service(r.lid)
    assert not r.row().get("t3_pickup") and "Private order" not in str(r.sim.items)


def test_unowned_steer_on_same_run_is_not_a_worker_call(rig):
    rig.start()
    pickup(rig)
    rig.sim.items.append(rig.sim.items[-1] | {"messageId": "outsider"})
    answer(rig, "submit", text="untrusted")
    with pytest.raises(Hold, match="unexpected_sender"):
        rig.t.service(rig.lid)
    assert not rig.row().get("submission")


def test_lost_steer_restart_no_resend(rig):
    rig.start()
    pickup(rig)
    rig.sim.fault = "lost"
    with pytest.raises(TimeoutError):
        rig.t.message(rig.lid, "clarify", "units")
    with pytest.raises(Hold):
        rig.t.message(rig.lid, "clarify", "units")
    rig.sim.runs[-1]["status"] = "completed"
    assert rig.reopen().reconcile(rig.lid) == "cancelled"
    assert rig.row()["actual"] == 3
    assert len([n for n, _ in rig.sim.calls if n == "t3_thread_send"]) == 3


def test_foreign_delivery_cannot_resolve_a_lost_reply(rig):
    rig.sim.fault = "lost"
    with pytest.raises(TimeoutError):
        rig.start()
    rig.sim.items[0]["text"] = "unrelated"
    with pytest.raises(Hold, match="delivery_unknown"):
        rig.reopen().reconcile(rig.lid)
    assert rig.row()["state"] == "held"


def test_no_assignment_on_duplicate_worker_keys(rig):
    rig.start()
    answer(rig, "pickup")
    rig.sim.items[-1]["text"] = '{"op":"submit","op":"pickup"}'
    with pytest.raises(ValueError):
        rig.t.service(rig.lid)
    assert not rig.row().get("t3_pickup")


def test_no_assignment_on_expired_identity_or_routing_change(rig):
    rig.start()
    answer(rig, "pickup")
    rig.store.revoke_access(agent_id="builder")
    with pytest.raises((AuthenticationError, ConflictError)):
        rig.t.service(rig.lid)
    assert "Private order" not in str(rig.sim.items)
    assert rig.t.reconcile(rig.lid) == "cancelled"


def test_no_retry_when_refusal_does_not_match_run(rig):
    rig.start()
    pickup(rig)
    original = rig.sim.call
    count = []

    def refuse(name, **args):
        if name == "t3_thread_send":
            count.append(1)
            raise NotDelivered("other-run")
        return original(name, **args)

    rig.sim.call = refuse
    with pytest.raises(Hold, match="unconfirmed"):
        rig.t.message(rig.lid, "clarify", "units")
    assert count == [1] and rig.row()["state"] == "held"


def test_owner_pump_and_review_pin(rig, monkeypatch):
    from swarmarium.t3_owner import drive

    original = rig.sim.call

    def outside(name, **args):
        if name == "t3_thread_wait" and rig.sim.runs[-1]["status"] == "running":
            if len(rig.sim.runs) == 1:
                answer(rig, "pickup")
            else:
                answer(rig, "submit", text="proof")
        return original(name, **args)

    monkeypatch.setattr(rig.sim, "call", outside)
    assert drive(rig.t, rig.lid, 1024) == "closed"
    (sub,) = rig.store.get_work_order(rig.reviewer, rig.oid)["submissions"]
    digest = hashlib.sha256(b"proof").hexdigest()
    assert sub["revision"] == 1 and sub["artifact_sha256"] == digest
    assert sub["test_evidence"]["text"] == "proof"
    rig.store.review_work_order(
        rig.reviewer,
        rig.oid,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=digest,
        verdict="APPROVE",
        idempotency_key="verify",
    )
    assert rig.row()["actual"] == 2 and rig.t.reconcile(rig.lid) == "closed"


def test_policy_can_request_owner_authorized_units(rig):
    from swarmarium import launch_authority
    from swarmarium.models import ValidationError

    policy = rig.row()["policy"]
    launch_authority._validate_policy(policy | {"profile": "native"})
    launch_authority._validate_policy(policy | {"max_turns": 4})
    with pytest.raises(ValidationError):
        launch_authority._validate_policy(policy | {"max_turns": 0})


def test_failed_preflight_spends_nothing(rig):
    rig.sim.effort = "high"
    with pytest.raises(Hold, match="model_unavailable"):
        rig.start()
    assert rig.row()["state"] == "approved" and not rig.sim.title
    with rig.store._transaction() as c:
        assert not c.execute("select * from budget_operations").fetchall()


def test_revocation_before_assignment_releases_no_work(rig):
    rig.start()
    answer(rig, "pickup")
    assert rig.t.cancel(rig.lid) == "cancelled"
    with pytest.raises(Hold):
        rig.t.service(rig.lid)
    assert len(rig.sim.items) == 2 and not rig.row().get("submission")


@pytest.mark.parametrize("window", ["before_wait", "after_wait", "receipt_at_deadline"])
def test_owner_keeps_worker_during_pending_update(rig, monkeypatch, window):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from swarmarium import t3_owner

    rig.start()
    pickup(rig)
    other = rig.reopen()
    token = rig.t._token
    original = rig.sim.call
    in_flight, release = Event(), Event()
    sleeps = []
    future = None

    def send():
        nonlocal future
        future = pool.submit(other.message, rig.lid, "follow-up", "hello")
        assert in_flight.wait(10)

    def outside(name, **data):
        if name == "t3_thread_send":
            result = original(name, **data)
            in_flight.set()  # T3 saw the update, but the CLI hasn't committed its receipt.
            assert release.wait(10)
            return result
        if name == "t3_thread_wait" and rig.sim.runs[-1]["status"] == "running":
            if future is None:
                send()
            else:
                assert future.done()
                answer(rig, "submit", text="updated")
        return original(name, **data)

    def pause(seconds):
        assert 0 < seconds <= 1
        sleeps.append(seconds)
        assert rig.t._token == token
        if window != "receipt_at_deadline":
            release.set()
            assert future.result(10)["delivery"] == "steered"

    previous_hold = auth.hold

    def at_hold(*args, **kwargs):
        assert window == "receipt_at_deadline"
        release.set()
        assert future.result(10)["delivery"] == "steered"
        return previous_hold(*args, **kwargs)

    monkeypatch.setattr(t3_owner, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=pause))
    monkeypatch.setattr(auth, "hold", at_hold)
    monkeypatch.setattr(rig.sim, "call", outside)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            if window != "after_wait":
                send()
                assert rig.t.service(rig.lid) is None
            assert t3_owner.drive(rig.t, rig.lid, 8192) == "closed"
        finally:
            release.set()
    assert sleeps and len(rig.sim.runs) == 2
    assert sum(name == "t3_thread_send" for name, _ in rig.sim.calls) == 3
    assert rig.row()["actual"] == 3 and rig.row()["submission"]["revision"] == 1
    assert rig.row()["submission"]["artifact_sha256"] == hashlib.sha256(b"updated").hexdigest()


@pytest.mark.parametrize("limit", [30, 1.25])
def test_unresolved_update_holds_without_retry_or_settlement(rig, monkeypatch, limit):
    from swarmarium import t3_owner

    rig.start()
    pickup(rig)
    token = rig.t._token
    sleeps = []
    monkeypatch.setattr(
        t3_owner, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append)
    )
    original = rig.sim.call

    def lost(name, **data):
        if name == "t3_thread_send":
            count = len(rig.sim.calls)
            if limit < 30:
                start = rig.row()["expires_at_ms"] - int(limit * 1000)
                monkeypatch.setattr(rig.store, "_now_ms", lambda: start + round(sum(sleeps) * 1000))
            assert t3_owner.drive(rig.t, rig.lid, 8192) == "held"
            assert len(rig.sim.calls) == count
            raise TimeoutError
        return original(name, **data)

    monkeypatch.setattr(rig.sim, "call", lost)
    with pytest.raises(TimeoutError):
        rig.reopen().message(rig.lid, "follow-up", "hello")
    assert sum(sleeps) == pytest.approx(limit)
    assert rig.row()["state"] == "held" and rig.row()["uncertain"]
    assert rig.t._token is None
    with pytest.raises(AuthenticationError):
        auth.scoped_call(rig.store, token, "me", {})
    with pytest.raises(Hold, match="delivery_unknown"):
        rig.reopen().reconcile(rig.lid)
    assert len(rig.row()["t3_sends"]) == 3 and not rig.row().get("submission")
    with rig.store._transaction() as conn:
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


@pytest.mark.parametrize("window", ["before_read", "after_read", "before_commit", "same_run"])
def test_superseded_answer_cannot_commit(rig, monkeypatch, window):
    from copy import deepcopy

    rig.start()
    pickup(rig)
    answer(rig, "submit", text="obsolete")
    other = rig.reopen()
    read, call = rig.sim.call, rig.t._call

    def update():
        assert other.message(rig.lid, "follow-up", "hello")["delivery"] == "started"

    def interleaved_read(name, **args):
        if name == "t3_thread_read":
            monkeypatch.setattr(rig.sim, "call", read)
            if window == "before_read":
                update()
            view = deepcopy(read(name, **args))
            if window == "after_read":
                update()
            return view
        return read(name, **args)

    def interleaved_commit(name, **args):
        if name == "submit_work_order" and window in ("before_commit", "same_run"):
            monkeypatch.setattr(rig.t, "_call", call)
            if window == "same_run":
                # Model a stale terminal snapshot while the same run accepts a steer.
                rig.sim.runs[-1]["status"] = "running"
                assert other.message(rig.lid, "follow-up", "hello")["delivery"] == "steered"
            else:
                update()
        return call(name, **args)

    monkeypatch.setattr(rig.sim, "call", interleaved_read)
    monkeypatch.setattr(rig.t, "_call", interleaved_commit)
    assert rig.t.service(rig.lid) is None
    assert rig.row()["state"] == "running" and not rig.row().get("submission")
    assert not rig.store.list_pending_inbox(rig.reviewer)["messages"]
    if window == "same_run":
        rig.sim.runs[-1]["status"] = "completed"
        with pytest.raises(Hold, match="no_worker_message"):
            rig.t.service(rig.lid)
    answer(rig, "submit", text="current")
    rig.sim.items[-1]["itemId"] = "current-answer"
    assert rig.t.service(rig.lid)["run"] == ("run2" if window == "same_run" else "run3")
    assert rig.t.reconcile(rig.lid) == "closed"
    assert rig.row()["submission"]["artifact_sha256"] == hashlib.sha256(b"current").hexdigest()


def test_missing_executed_model_does_not_inherit_requested_model(rig):
    rig.start()
    answer(rig, "pickup")
    del rig.sim.runs[0]["executedModel"]
    with pytest.raises(Hold, match="run_changed"):
        rig.t.service(rig.lid)
    assert not rig.row().get("t3_pickup")

def test_populated_owner_project_and_multilingual_text(rig,monkeypatch):
    original=rig.sim.call
    def call(name,**args):
        assert name!="t3_thread_list"
        result=original(name,**args)
        if name=="t3_project_read":
            result.update(scripts=["present"],trackedFolders=["existing"])
        return result
    monkeypatch.setattr(rig.sim,"call",call)
    marker = rig.folder / "existing"
    marker.write_text("unchanged")
    rig.start()
    pickup(rig)
    answer(rig,"submit",text="fixture")
    raw="A long answer.\n" + "新しい答え 🌱\n" * 2100
    rig.sim.items[-1]["text"]=raw
    assert rig.t.service(rig.lid)["operation"]=="submit"
    assert rig.row()["submission"]["artifact_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert marker.read_text()=="unchanged"
