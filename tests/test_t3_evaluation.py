"""Real SQLite, synthetic outside-agent endpoint and a simulated conditional T3 host."""
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from swarmarium import budgets, orchestration as auth
from swarmarium.models import AuthenticationError, AuthorizationError, ConflictError, NotFoundError
from swarmarium.store import SqliteStore
from swarmarium.t3_evaluation import Evaluation, Target
from swarmarium.t3_mcp import Hold, MODEL, MODE, Outside, probe, selection
from tests.conftest import FakeClock
from tests.test_enrollment import invite, pair
from tests.test_orchestration import creator


class Server:
    """Only public 0.1.17 tool shapes. Every call is inspected for accidental disclosure."""
    schemas = {
        "t3_thread_launch": {"properties": dict.fromkeys(
            ("projectId", "modelSelection", "clientRequestId", "generateTitle", "message"))},
        "t3_thread_send": {"properties": {"mode": {}, "threadId": {}}},
        "t3_thread_interrupt": {"properties": {"runId": {}}},
    }

    def __init__(self):
        self.calls = []
        self.attempt = self.delivery = self.thread = self.run = None
        self.state = "idle"
        self.pending = []
        self.project = "sandbox"
        self.effort = "medium"
        self.fault = None
        self.requests = set()
        self.stop_count = 0

    def call(self, name, **data):
        self.calls.append((name, data))
        assert "environmentId" not in data
        if name == "t3_environment_read":
            return {"environmentId": "home", "serverVersion": "0.1.17"}
        if name == "t3_project_list":
            project = dict(id=self.project, scripts=[], trackedFolders=[], archivedAt=None, deletedAt=None)
            return dict(projects=[project] * (2 if self.fault == "shared" else 1), nextCursor=None)
        if name == "orchestrator_capabilities":
            assert data == {"search": MODEL}
            option = {"id": "reasoningEffort", "values": [self.effort]}
            return dict(parentThreadId=None, runtimeMode=MODE, providers=[
                dict(providerInstanceId="codex", driverKind="codex", models=[dict(id=MODEL, options=[option])])])
        if name == "t3_thread_launch":
            assert self.thread is None and data == {
                "projectId": "sandbox", "title": "Swarmarium isolated evaluation", "generateTitle": False,
                "modelSelection": selection(), "clientRequestId": data["clientRequestId"],
                "runtimeMode": MODE, "interactionMode": "default", "notifyOnCompletion": False,
            }
            self.thread, self.attempt = "owned", data["clientRequestId"]
            if self.fault == "lost_create":
                raise TimeoutError
            return dict(threadId=self.thread, projectId=self.project, runId=None, status=None,
                        modelSelection=selection())
        if name == "t3_thread_list":
            assert data["projectId"] == self.project
            found = self.thread and data["clientRequestId"] == self.attempt and self.fault != "missing"
            rows = [dict(threadId=self.thread, projectId=self.project)] if found else []
            if self.fault == "ambiguous":
                rows *= 2
            return dict(projectId=self.project, currentThreadId=None, threads=rows, nextCursor=None, total=len(rows))
        assert data["threadId"] == self.thread == "owned"
        if name == "t3_thread_configure":
            assert data == {"threadId": self.thread}
            sel = selection()
            sel["options"][0]["value"] = self.effort
            return dict(threadId=self.thread, modelSelection=sel, runtimeMode=MODE, interactionMode="default")
        if name == "t3_thread_read":
            runs = [] if not self.run else [dict(
                runId=self.run, model=MODEL, executedModel=MODEL, providerInstanceId="codex", status=self.state)]
            thread = dict(
                threadId=self.thread, projectId=self.project, status=self.state, model=MODEL,
                providerInstanceId="codex", runtimeMode=MODE, interactionMode="default", archived=False,
                latestRunId=self.run, activeRunId=self.run if self.state == "running" else None,
                pendingRequestCount=len(self.pending), pendingQuestionRequestIds=self.pending,
                runCount=len(runs), itemCount=int(self.fault == "history"), parentThreadId=None,
                titleRegeneration=None,
            )
            return dict(thread=thread, recentRuns=runs, items=[], hasMore=False)
        if name == "t3_thread_wait":
            assert data["runId"] == self.run
            return dict(threadId=self.thread, runId=self.run, status=self.state, timedOut=self.state == "running")
        assert data["clientRequestId"] not in self.requests
        self.requests.add(data["clientRequestId"])
        if name == "t3_thread_interrupt":
            assert data["runId"] == self.run and "stop" not in data
            self.stop_count += 1
            if self.fault == "lost_stop":
                raise TimeoutError
            return dict(threadId=self.thread, runId=self.run, status="interrupt_requested")
        assert name == "t3_thread_send" and data["mode"] in {"queue", "steer"} and not self.pending
        if data["mode"] == "queue":
            assert self.run is None
            self.delivery, self.run, self.state = data["clientRequestId"], "run-1", "running"
        else:
            assert self.state == "running"
        if self.fault == "lost_send":
            raise TimeoutError
        return dict(threadId=self.thread, runId=self.run, delivery="started" if data["mode"] == "queue" else "steered")


class BoundaryFixture:
    """The real T3 outside client cannot attest these properties or install a worker."""
    allowed = True
    closure = True
    token = None

    def __init__(self, store, server):
        self.store, self.server = store, server
        self.probes = []

    def verify(self, target, launch):
        return self.allowed and target.account == "included" and target.session == "synthetic"

    def bind(self, thread, token):
        self.token = token
        tools = list(auth.EXECUTION)
        if self.server.fault == "extra":
            tools.append("shell")
        return SimpleNamespace(tools=tools, thread=thread, call=self.call)

    def call(self, op, data):
        self.probes.append(op)
        if op == "get_work_order" and self.server.fault == "early":
            return {}
        result = auth.scoped_call(self.store, self.token, op, data)
        if op == "me" and self.server.fault == "identity":
            return result | {"actor_id": "other"}
        if op == "pickup" and self.server.fault == "inbox":
            return {"messages": [{}]}
        return result

    def send_if_current(self, thread, run, payload):
        if self.server.fault == "race":
            self.server.pending.append("new")
        if (thread, run) != (self.server.thread, self.server.run) or self.server.pending:
            raise Hold("condition_failed")
        return self.server.call("t3_thread_send", **payload)

    def run_for_delivery(self, thread, delivery):
        if self.server.fault == "unconfirmed":
            return None
        if (thread, delivery) == (self.server.thread, self.server.delivery):
            return self.server.run

    def closed(self, attempt, thread, run, requests):
        return self.closure and (attempt, thread, run) == (
            self.server.attempt, self.server.thread, self.server.run
        ) and requests == int(run is not None) and self.server.state in ("idle", "completed", "interrupted")


@pytest.fixture
def case(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "solo.db", clock_fn=clock) as store:
        p = store.initialize_project("owner", "fictional")
        creator(store)
        token = auth.issue_orchestrator(store, "creator", allow_launch=True)["token"]
        device, worker, _ = pair(store, invite(store, "builder", ("work:read", "work:claim", "work:submit")))
        _, reviewer, _ = pair(store, invite(store, "reviewer", ("work:read", "work:review")))
        store.publish_session(worker, "evaluation", {
            "harness": "codex", "version": "1", "os": "test", "delivery": "pull", "ram_mib": 4096,
            "tools": ["t3-evaluation"], "data": [], "simulators": [], "checks": [],
        })
        budgets.configure(store, "requests", 1)
        end = clock() + 600000
        budgets.device_action(store, device, "offer", {
            "installation_id": p["installation_id"], "models": [MODEL], "agents": ["builder"], "pool": "lab",
            "reset_at_ms": end, "expires_at_ms": end, "parallel": 1, "unit": "requests", "capacity": 1,
        })
        oid = auth.scoped_call(store, token, "create_work_order", {
            "title": "Count the cartons", "description": "Red, green, blue", "idempotency_key": "create",
        })["work_order_id"]
        request = {"work_order_id": oid, "expected_version": 1, "builder_id": "builder", "model": MODEL,
                   "idempotency_key": "launch"}
        lid = auth.scoped_call(store, token, "request_worker", request)["launch_id"]
        target = Target("home", "sandbox", "included", "synthetic")
        row = auth.inspect_launch(store, lid)
        policy = target.policy(row) | dict(max_turns=1, max_seconds=60, min_ram_mb=512, pool="lab", unit="requests",
                                           reset_at_ms=end, reviewer_actor_id="reviewer")
        server = Server()
        host = BoundaryFixture(store, server)
        ev = Evaluation(store, target, server, host)
        yield SimpleNamespace(store=store, token=token, worker=worker, reviewer=reviewer, oid=oid, lid=lid,
                              server=server, host=host, ev=ev, clock=clock, target=target, policy=policy,
                              request=request, digest=row["digest"])


def approve(c):
    auth.decide_launch(c.store, c.lid, c.digest, approve=True, policy=c.policy)


def begin(c):
    approve(c)
    return c.ev.start(c.lid, available_ram_mb=2048)


def charges(c):
    with c.store._transaction() as conn:
        return conn.execute("SELECT actual FROM budget_operations").fetchall()


def test_scoped_fixture_completion_and_independent_review(case):
    c = case
    assert begin(c)["state"] == "running"
    assert c.host.probes == ["me", "pickup", "get_work_order", "work_status"]
    assert auth.scoped_call(c.store, c.token, "request_worker", c.request)["launch_id"] == c.lid
    assert c.ev.start(c.lid, available_ram_mb=2048)["state"] == "running"
    assert c.ev.steer(c.lid) == "steered"
    with pytest.raises(Hold):
        c.ev.steer(c.lid)
    assert c.ev.reconcile(c.lid)["state"] == "running"
    item, = c.host.call("pickup", {})["messages"]
    assert item["message_id"] == c.server.delivery and item["work_order_id"] == c.oid
    for stage in ("OBSERVED", "ACKNOWLEDGED"):
        c.host.call("record_receipt", {"message_id": item["message_id"], "stage": stage})
    with pytest.raises(NotFoundError):
        c.host.call("get_work_order", {"work_order_id": "sibling"})
    detail = c.host.call("get_work_order", {"work_order_id": c.oid})["work_order"]
    answer = str(len(detail["description"].split(", "))).encode()
    assert answer == b"3"
    digest = hashlib.sha256(answer).hexdigest()
    result = c.host.call("submit_work_order", {
        "work_order_id": c.oid, "expected_version": item["version"], "fence_token": item["fence_token"],
        "artifact_ref": "fixture:count", "artifact_sha256": digest, "test_evidence": {"count": 3},
        "idempotency_key": "result",
    })
    c.server.state = "completed"
    c.host.closure = False
    with pytest.raises(Hold, match="closure"):
        c.ev.reconcile(c.lid)
    assert charges(c) == [(None,)]
    c.host.closure = True
    for _ in range(2):
        assert c.ev.reconcile(c.lid)["submission"] == result
    assert charges(c) == [(1,)]
    with pytest.raises(AuthenticationError):
        c.host.call("pickup", {})
    review, = c.store.list_pending_inbox(c.reviewer)["messages"]
    assert review["kind"] == "REVIEW_REQUEST" and result["revision"] == 1
    c.store.review_work_order(c.reviewer, c.oid, expected_version=3, submission_revision=1,
                              artifact_sha256=digest, verdict="APPROVE", notes="Synthetic check")
    traffic = json.dumps(c.server.calls)
    assert all(s not in traffic for s in (c.host.token, c.token, c.oid, "Count the cartons", "Red, green, blue"))
    assert len([n for n, _ in c.server.calls if n == "t3_thread_launch"]) == 1
    assert len([n for n, _ in c.server.calls if n == "t3_thread_send"]) == 2


@pytest.mark.parametrize("fault", ["extra", "early", "identity", "inbox", "history", "race"])
def test_failed_precondition_stops_before_any_send(case, fault):
    c = case
    c.server.fault = fault
    with pytest.raises(Hold):
        begin(c)
    assert not any(n == "t3_thread_send" for n, _ in c.server.calls)
    assert charges(c) == [(None,)]
    if c.host.token:
        with pytest.raises(AuthenticationError):
            auth.scoped_call(c.store, c.host.token, "me", {})
    assert c.ev.start(c.lid, available_ram_mb=2048)["state"] == "held"


@pytest.mark.parametrize("kind", ["wrong_project", "wrong_session", "account", "shared", "effort",
                                   "disabled", "unverified", "unsupported", "decline", "ram"])
def test_no_admission_on_missing_consent_or_proof(case, kind):
    c = case
    if kind == "decline":
        auth.decide_launch(c.store, c.lid, c.digest, approve=False)
    else:
        approve(c)
    if kind in {"wrong_project", "wrong_session", "account"}:
        c.ev.target = replace(c.target, **{kind.removeprefix("wrong_"): "mismatch"})
    if kind == "shared":
        c.server.fault = "shared"
    if kind == "effort":
        c.server.effort = "high"
    if kind == "disabled":
        c.ev.host = None
    if kind == "unverified":
        c.host.allowed = False
    if kind == "unsupported":
        c.server.schemas = {}
    with pytest.raises((Hold, ConflictError)):
        c.ev.start(c.lid, available_ram_mb=1 if kind == "ram" else 2048)
    assert not charges(c) and c.server.thread is None and c.host.token is None


@pytest.mark.parametrize("loss", ["lost_create", "lost_send"])
def test_reopen_and_reconcile_never_relaunch_or_repeat_a_hint(case, loss):
    c = case
    c.server.fault = loss
    with pytest.raises(TimeoutError):
        begin(c)
    assert charges(c) == [(None,)]
    with SqliteStore(c.store.path, init_schema=False, clock_fn=c.clock) as reopened:
        ev = Evaluation(reopened, c.target, c.server, c.host)
        assert ev.start(c.lid, available_ram_mb=2048)["state"] == "held"
        if loss == "lost_create":
            c.server.fault = "missing"
            assert ev.reconcile(c.lid)["state"] == "held"
            c.server.fault = "ambiguous"
            with pytest.raises(Hold):
                ev.reconcile(c.lid)
            c.server.fault = None
        else:
            c.server.fault = "unconfirmed"
            assert ev.reconcile(c.lid)["state"] == "held"
            assert not c.server.stop_count
            c.server.fault = None
            for _ in range(2):
                assert ev.reconcile(c.lid)["state"] == "held"
            assert c.server.stop_count == 1 and charges(c) == [(None,)]
            c.server.state = "interrupted"
        for _ in range(2):
            assert ev.reconcile(c.lid)["state"] == "cancelled"
    assert charges(c) == [(int(loss == "lost_send"),)]
    assert [k for k, _ in c.server.calls].count("t3_thread_launch") == 1
    assert [k for k, _ in c.server.calls].count("t3_thread_send") == int(loss == "lost_send")


@pytest.mark.parametrize("change", ["other_run", "input", "effort", "race", "moved"])
def test_no_steer_on_changed_target(case, change):
    c = case
    begin(c)
    if change == "other_run":
        c.server.run = "unrelated"
    if change == "input":
        c.server.pending = ["do-not-answer"]
    if change == "effort":
        c.server.effort = "high"
    if change == "race":
        c.server.fault = "race"
    if change == "moved":
        c.server.project = "sibling"
    with pytest.raises(Hold):
        c.ev.steer(c.lid)
    with pytest.raises(Hold):
        c.ev.cancel(c.lid)
    assert [k for k, _ in c.server.calls].count("t3_thread_send") == 1 and not c.server.stop_count
    assert charges(c) == [(None,)]
    with pytest.raises(AuthenticationError):
        c.host.call("pickup", {})


@pytest.mark.parametrize("kind", ["owner", "expiry", "budget", "builder", "lost_stop"])
def test_only_interrupt_owned_run_and_never_infer_closure(case, kind):
    c = case
    begin(c)
    if kind == "owner":
        c.ev.cancel(c.lid)
    elif kind == "expiry":
        c.clock.advance(61000)
    elif kind == "budget":
        budgets.configure(c.store, "requests", 0)
    elif kind == "builder":
        c.store.revoke_access(agent_id="builder")
    else:
        c.server.fault = kind
        with pytest.raises(TimeoutError):
            c.ev.cancel(c.lid)
    for _ in range(2):
        assert c.ev.reconcile(c.lid)["state"] == "cancel_requested"
    assert charges(c) == [(None,)] and c.server.stop_count == 1
    with pytest.raises(AuthenticationError):
        c.host.call("pickup", {})
    c.server.state = "interrupted"
    assert c.ev.reconcile(c.lid) == {"launch_id": c.lid, "state": "cancelled", "submission": None, "actual": 1}
    assert charges(c) == [(1,)]


def test_real_connector_never_allows_launch_or_other_writes(case):
    c = case
    client = object.__new__(Outside)
    for name in ["t3_thread_send", "t3_thread_launch", "t3_thread_interrupt", "t3_pending_request"]:
        with pytest.raises(Hold, match="outside_read_only"):
            client.call(name)
    c.ev.client = client
    with pytest.raises(Hold, match="binding_unproven"):
        begin(c)
    assert not charges(c)
    assert probe(c.server, "home", "sandbox")["live_turns_enabled"] is False


def test_execution_mcp_real_stdio_and_http_while_t3_binding_is_simulated(case, tmp_path, monkeypatch):
    """Only the T3 host, its attachment to the worker, and the model are simulated."""
    import asyncio
    pytest.importorskip("mcp")
    pytest.importorskip("cryptography")
    from tests.test_mcp_profiles import gateway, credentials, stdio, _call, _error
    from swarmarium.client import SwarmariumClient, SwarmariumAPIError

    c = case
    with gateway(c.store) as url:
        env = {}

        async def before():
            async with stdio(env) as session:
                assert {t.name for t in (await session.list_tools()).tools} == set(auth.EXECUTION)
                identity = await _call(session, "me")
                assert identity == auth.inspect_launch(c.store, c.lid)["expected_me"]
                assert await _call(session, "pickup") == {"messages": []}
                await _error(session, "get_work_order", "NOT_READY", work_order_id=c.oid)
                await _error(session, "create_work_order", "UNKNOWN_TOOL")
                await _error(session, "review_work_order", "UNKNOWN_TOOL")

        def bind(thread, token):
            expected = auth.inspect_launch(c.store, c.lid)["expected_me"]
            env.update(credentials(monkeypatch, tmp_path, url, {"me": expected, "token": token}))
            asyncio.run(before())
            client = SwarmariumClient(url, token)

            def call(op, body):
                try:
                    return client.scoped_call(op, body)
                except SwarmariumAPIError as exc:
                    assert exc.status_code == 403
                    raise AuthorizationError(exc.code, "denied") from None

            return SimpleNamespace(thread=thread, tools=expected["tools"], call=call)

        monkeypatch.setattr(c.host, "bind", bind)
        begin(c)

        async def work():
            async with stdio(env) as session:
                item, = (await _call(session, "pickup"))["messages"]
                assert item["message_id"] == c.server.delivery and item["work_order_id"] == c.oid
                await _error(session, "get_work_order", "NOT_FOUND", work_order_id="other")
                for stage in ("OBSERVED", "ACKNOWLEDGED"):
                    await _call(session, "record_receipt", message_id=item["message_id"], stage=stage)
                order = await _call(session, "get_work_order", work_order_id=c.oid)
                count = len(order["work_order"]["description"].split(", "))
                assert count == 3
                output = tmp_path / "count.txt"
                output.write_bytes(str(count).encode())
                result = await _call(
                    session, "submit_work_order", work_order_id=c.oid, expected_version=item["version"],
                    fence_token=item["fence_token"], artifact_ref="fixture:count.txt",
                    artifact_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                    test_evidence={"count": count}, idempotency_key="synthetic",
                )
                await _error(session, "pickup", "UNAUTHORIZED")
                return result

        result = asyncio.run(work())
        c.server.state = "completed"
        assert c.ev.reconcile(c.lid)["submission"] == result
        assert result["artifact_sha256"] == hashlib.sha256(b"3").hexdigest()
        assert charges(c) == [(1,)]



def test_codex_session_without_specific_opt_in_cannot_start(case):
    c = case
    c.store.publish_session(c.worker, "evaluation", {
        "harness": "codex", "version": "1", "os": "test", "delivery": "pull", "ram_mib": 4096,
        "tools": [], "data": [], "simulators": [], "checks": [],
    })
    with pytest.raises(Hold, match="opt_in"):
        begin(c)
    assert c.server.calls == [] and not charges(c)


@pytest.mark.parametrize("operation", ["t3_thread_launch", "t3_thread_send"])
def test_controller_exit_after_acceptance_requires_resolution_not_replay(case, operation, monkeypatch):
    c = case
    original = c.server.call

    def exit_after(name, **data):
        result = original(name, **data)
        if name == operation:
            raise SystemExit
        return result

    with monkeypatch.context() as m:
        m.setattr(c.server, "call", exit_after)
        with pytest.raises(SystemExit):
            begin(c)

    with SqliteStore(c.store.path, init_schema=False, clock_fn=c.clock) as reopened:
        ev = Evaluation(reopened, c.target, c.server, c.host)
        state = "dispatching" if operation == "t3_thread_launch" else "hinting"
        assert ev.start(c.lid, available_ram_mb=2048)["state"] == state
        assert ev.reconcile(c.lid)["state"] == state
        assert charges(c) == [(None,)]
        ev.cancel(c.lid)
        if state == "hinting":
            assert c.server.stop_count == 1
            c.server.state = "interrupted"
        assert ev.reconcile(c.lid)["state"] == "cancelled"
    assert charges(c) == [(int(state == "hinting"),)]
    assert [n for n, _ in c.server.calls].count(operation) == 1


@pytest.mark.parametrize("fault", ["lost_steer", "different_run", "host_changed", "executed_model"])
def test_unconfirmed_active_operation_revokes_without_replay(case, fault, monkeypatch):
    c = case
    begin(c)
    if fault == "lost_steer":
        c.server.fault = "lost_send"
        with pytest.raises(TimeoutError):
            c.ev.steer(c.lid)
        with pytest.raises(Hold):
            c.ev.steer(c.lid)
    else:
        if fault == "different_run":
            c.server.run = "other"
        elif fault == "host_changed":
            c.host.allowed = False
        else:
            original = c.server.call

            def mismatched(name, **data):
                result = original(name, **data)
                if name == "t3_thread_read":
                    result["recentRuns"][0]["executedModel"] = None
                return result

            monkeypatch.setattr(c.server, "call", mismatched)
        with pytest.raises(Hold):
            c.ev.reconcile(c.lid)

    assert auth.inspect_launch(c.store, c.lid)["state"] == "held"
    assert [n for n, _ in c.server.calls].count("t3_thread_send") == 1 + int(fault == "lost_steer")
    assert charges(c) == [(None,)] and not c.server.stop_count
    with pytest.raises(AuthenticationError):
        c.host.call("pickup", {})
