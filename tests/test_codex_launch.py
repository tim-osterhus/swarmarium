"""Deterministic native transcripts against the real enrolled SQLite authority."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from threading import Event
from uuid import UUID

import pytest

from swarmarium import codex_launch as launch, orchestration as auth
from swarmarium.codex_activation import HINT, Hold
from swarmarium.codex_app_server import AppServer
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, write_durable
from swarmarium.models import AuthenticationError
from swarmarium.peer_secrets import unseal
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.test_orchestration import _approve, _prepare

THREAD = str(UUID(int=1))
TURN = str(UUID(int=2))
CONFIG = """model = "primary"
model_provider = "openai"
model_reasoning_effort = "low"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
forced_login_method = "chatgpt"
cli_auth_credentials_store = "file"

[features]
shell_tool = false
"""


def private_file(path, payload):
    with open_new_private_file(path) as stream:
        write_durable(stream, payload)


@pytest.fixture
def approved(tmp_path):
    home = tmp_path / "codex-home"
    scratch = tmp_path / "scratch"
    for path in (home, scratch):
        make_private_directory(path)
    config = home / "config.toml"
    private_file(config, CONFIG.encode("ascii"))
    executable = tmp_path / "synthetic.exe"
    private_file(executable, b"only a pin, never executed")
    if os.name != "nt":
        executable.chmod(0o700)
    registration = {
        "enabled": True, "allow_inference": True, "billing": "owner-attested-included-subscription",
        "account": "test-account", "billing_account": "billing", "backend_origin": "https://chatgpt.com",
        "plan": "plus", "platform": "macos", "profile": "execution", "model": "primary",
        "cli": str(executable), "cli_sha256": launch._digest(executable), "user_agent": "codex/fixture",
        "home": str(home), "config_sha256": launch._digest(config), "effort": "low",
        "python": str(executable), "python_sha256": launch._digest(executable), "scratch": str(scratch),
        "gateway": "http://127.0.0.1:1", "expires_at_ms": launch.now_ms() + 60000,
    }
    path = tmp_path / "registration.json"
    private_file(path, json.dumps(registration).encode())
    pin = launch.registration(path)
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        store.initialize_project("owner", "project")
        token, policy, *_, reviewer = _prepare(store)
        policy |= {"daemon": "dedicated-stdio", "workspace": str(scratch), "generation": pin["generation"]}
        launch_id = _approve(store, token, policy)
        yield store, clock, launch_id, path, pin, reviewer


class Transcript:
    inference_surface_proven = True

    def __init__(self, approved, monkeypatch, case):
        self.store, self.clock, self.launch_id, _, self.pin, _ = approved
        self.monkeypatch = monkeypatch
        self.case = case
        self.calls = []
        self.thread_created = False
        self.hint_entered = False
        self.delivery_id = None
        self.terminal = "completed"
        self.stopped = False

    def start(self, executable, *, cwd, env, deadline):
        self.calls.append("process")
        self.workspace = str(cwd)
        assert not list(cwd.iterdir())
        assert executable == self.pin["cli"]
        assert set(env) == {"HOME", "CODEX_HOME", "TMPDIR", "PATH"}
        assert env["HOME"] == env["CODEX_HOME"] == self.pin["home"]
        assert self.state()["state"] == "dispatching"
        return self

    def state(self):
        return auth.inspect_launch(self.store, self.launch_id)

    def initialized(self):
        self.calls.append("initialized")

    def stop(self):
        self.calls.append("stop")
        self.stopped = True
        if self.case == "preflight_stop_raises":
            raise OSError("lost synthetic writer")
        return self.case not in {"writer_unknown", "preflight_stop_unknown"}

    def thread(self):
        turns = []
        if self.hint_entered and self.case != "hint_absent":
            client_id = "sibling" if self.case == "hint_mismatch" else self.delivery_id
            turns.append({
                "id": TURN,
                "status": self.terminal,
                "items": [{
                    "type": "userMessage", "id": "native-message", "clientId": client_id,
                    "content": [{"type": "text", "text": HINT, "text_elements": []}],
                }],
            })
        active = bool(turns and self.terminal == "inProgress")
        return {
            "id": THREAD, "cwd": self.workspace, "ephemeral": True, "modelProvider": "openai",
            "model": "primary", "source": "appServer", "environments": [], "path": None,
            "status": {"type": "active" if active else "idle"},
            "canAcceptDirectInput": True, "preview": HINT if turns else "", "turns": turns,
        }

    def deployed_submission(self):
        assignment, = self.scoped("pickup")["messages"]
        message_id = assignment["message_id"]
        assert message_id == self.delivery_id
        self.scoped("record_receipt", {"message_id": message_id, "stage": "OBSERVED"})
        assert self.state()["acknowledged_at_ms"] is None
        self.clock.advance(2)
        self.scoped("record_receipt", {"message_id": message_id, "stage": "ACKNOWLEDGED"})
        work_id = assignment["work_order_id"]
        assert self.scoped("get_work_order", {"work_order_id": work_id})["work_order"]["title"] == "Private"
        assert self.scoped("submit_work_order", {
            "work_order_id": work_id, "expected_version": assignment["version"], "fence_token": assignment["fence_token"],
            "artifact_ref": "fixture", "artifact_sha256": "a" * 64, "test_evidence": {"ok": True},
            "idempotency_key": "native-submit",
        })["revision"] == 1

    def scoped(self, operation, args=None):
        return auth.scoped_call(self.store, self.token, operation, args or {})

    def rpc(self, method, **params):
        self.calls.append(method)
        if method == "initialize":
            return {
                "codexHome": self.pin["home"], "userAgent": self.pin["user_agent"],
                "platformFamily": "unix", "platformOs": self.pin["platform"],
            }
        if method == "config/read":
            config = dict(self.pin["base_config"])
            layers = [{
                "name": {"type": "user", "file": self.pin["config_path"], "profile": None},
                "version": "1", "config": config,
            }]
            if self.case == "managed_config":
                layers.append({"name": {"type": "system"}})
            return {"config": config, "layers": layers, "origins": {}}
        if method == "account/read":
            reply = {
                "account": {"type": "chatgpt", "email": "fixture.invalid", "planType": "plus"},
                "userId": self.pin["account"], "requiresOpenaiAuth": True, "workspaceRouting": {
                    "chatgptAccountId": "billing", "backendOrigin": "https://chatgpt.com",
                    "accountRoutingOverride": "NO_CONSTRAINT",
                },
            }
            assert params == {"refreshToken": False}
            if self.case in {"changed_account", "preflight_stop_unknown", "preflight_stop_raises"}:
                reply["userId"] = "different-account"
            if self.case == "legacy_account":
                del reply["userId"]
                del reply["workspaceRouting"]
            return reply
        if method == "account/rateLimits/read":
            return {
                "ordinaryUsageAllowed": self.case != "quota_unknown", "accountId": "billing",
                "rateLimits": {"spendControlReached": False, "credits": {"hasCredits": False, "unlimited": False}},
            }
        if method == "model/list":
            return {"data": [{"model": "fallback" if self.case == "model_fallback" else "primary", "hidden": False}]}
        if method == "thread/start":
            assert not self.thread_created
            assert self.state()["state"] == "dispatching"
            assert not params["allowProviderModelFallback"]
            assert params["ephemeral"] and params["environments"] == [] and params["dynamicTools"] == []
            assert "Private" not in json.dumps(params) and "input" not in params
            record = params["config"]["mcp_servers"]["swarmarium"]
            assert record["required"] and record["enabled"]
            assert record["args"] == ["-I", "-B", "-m", "swarmarium.mcp_server"]
            env = record["env"]
            assert "SWARMARIUM_TOKEN" not in env and "SWARMARIUM_DEVICE_WRAP_FILE" not in env
            self.monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", env["SWARMARIUM_WORKER_WRAP_FILE"])
            self.token = unseal("worker", Path(env["SWARMARIUM_TOKEN_FILE"]).read_text().strip(), self.pin["gateway"])
            self.thread_created = True
            assert self.scoped("pickup") == {"messages": []}
            if self.case == "create_lost":
                raise Hold("native_reply_lost")
            return {
                "thread": self.thread(), "model": "primary", "modelProvider": "openai", "cwd": self.workspace,
                "approvalPolicy": "never", "sandbox": {"type": "readOnly", "networkAccess": False},
                "instructionSources": [], "serviceTier": None, "reasoningEffort": "low",
                "runtimeWorkspaceRoots": [self.workspace],
            }
        if method == "thread/read":
            assert params == {"threadId": THREAD, "includeTurns": True}
            assert self.state()["thread_id"] == THREAD
            return {"thread": self.thread()}
        if method == "mcpServerStatus/list":
            assert params["threadId"] == THREAD and "serverName" not in params
            names = list(auth.EXECUTION)
            if self.case == "extra_tool":
                names.append("create_work_order")
            return {
                "data": [{"name": "swarmarium", "tools": {name: {"name": name} for name in names},
                          "resources": [], "resourceTemplates": [], "runtimeStatus": "connected"}],
                "nextCursor": None,
            }
        if method == "mcpServer/tool/call":
            operation = params["tool"]
            self.calls.append(operation)
            assert params == {"threadId": THREAD, "server": "swarmarium", "tool": operation, "arguments": {}}
            assert self.state()["state"] == "connected" and not self.hint_entered
            result = self.scoped(operation)
            if self.case == "wrong_identity" and operation == "me":
                result["device_id"] = "sibling"
            if self.case == "nonempty" and operation == "pickup":
                result["messages"] = [{"message_id": "unexpected"}]
            if self.case == "malformed_content":
                return {"structuredContent": result, "content": [{"type": "text", "text": "{bad"}]}
            if self.case == "cancel_before_hint" and operation == "pickup":
                auth.cancel_local(self.store, self.launch_id)
            return {"structuredContent": result, "content": [{"type": "text", "text": json.dumps(result)}]}
        if method == "turn/start":
            assert not self.hint_entered and self.state()["state"] == "hinting"
            assert params["threadId"] == THREAD and params["environments"] == []
            assert params["input"] == [{"type": "text", "text": HINT, "text_elements": []}]
            self.hint_entered = True
            self.delivery_id = self.state()["delivery_id"]
            assert params["clientUserMessageId"] == self.delivery_id
            if self.case in {"normal", "hint_lost"}:
                self.deployed_submission()
            if self.case in {"hint_lost", "hint_absent", "hint_mismatch"}:
                raise Hold("native_reply_lost")
            if self.case == "cancel_active":
                self.terminal = "inProgress"
                auth.cancel_local(self.store, self.launch_id)
            return {"turn": {"id": TURN, "status": self.terminal}}
        if method == "turn/interrupt":
            assert params == {"threadId": THREAD, "turnId": TURN}
            assert self.state()["state"] == "cancel_requested"
            self.terminal = "interrupted"
            return {}
        raise AssertionError(method)


def execute(approved, monkeypatch, case, *, zero_turn=True):
    store, _, launch_id, path, _, _ = approved
    transcript = Transcript(approved, monkeypatch, case)

    def start(*args, **kwargs):
        return transcript.start(*args, **kwargs)

    start.inference_surface_proven = transcript.inference_surface_proven
    result = launch.run(store, path, launch_id, zero_turn=zero_turn, transport_factory=start, available_ram=lambda: 4096)
    return result, transcript


def test_zero_turn_exact_thread_and_cleanup(approved, monkeypatch):
    store, _, launch_id, _, pin, _ = approved
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "zero_turn_proven"}
    assert transcript.calls.count("thread/start") == 1
    assert "turn/start" not in transcript.calls and "account/rateLimits/read" not in transcript.calls
    assert transcript.calls.index("me") < transcript.calls.index("pickup")
    state = auth.inspect_launch(store, launch_id)
    assert state["identified"] and state["probed"] and state["actual"] == 0
    assert state["delivery_id"] is None and state["turn_id"] is None
    assert not list(Path(pin["scratch"]).iterdir())
    assert not (Path(pin["home"]) / ".swarmarium-launch.lock").exists()
    with pytest.raises(AuthenticationError):
        transcript.scoped("me")


@pytest.mark.parametrize("case", ["normal", "hint_lost"])
def test_one_hint_one_submission_and_independent_review(approved, monkeypatch, case):
    store, _, launch_id, _, _, reviewer = approved
    result, transcript = execute(approved, monkeypatch, case, zero_turn=False)
    assert result == {"state": "closed", "reason": "native_activity_closed"}
    state = auth.inspect_launch(store, launch_id)
    assert state["actual"] == 1 and state["thread_id"] == THREAD and state["turn_id"] == TURN
    assert state["submission"]["revision"] == 1
    assert state["observed_at_ms"] < state["acknowledged_at_ms"]
    assert transcript.calls.count("thread/start") == transcript.calls.count("turn/start") == 1
    with store._transaction() as conn:
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(1,)]
    message, = store.list_pending_inbox(reviewer)["messages"]
    assert message["kind"] == "REVIEW_REQUEST" and message["submission_revision"] == 1


@pytest.mark.parametrize(
    "case,reason,has_thread,zero_turn",
    [
        ("preflight_stop_unknown", "native_writer_closure_unproven", False, True),
        ("preflight_stop_raises", "native_writer_closure_unproven", False, True),
        ("create_lost", "native_reply_lost", False, True),
        ("extra_tool", "native_mcp_inventory_mismatch", True, True),
        ("wrong_identity", "scoped_identity_mismatch", True, True),
        ("nonempty", "scoped_pickup_not_empty", True, True),
        ("malformed_content", "native_mcp_call_unproven", True, True),
        ("writer_unknown", "native_writer_closure_unproven", True, True),
        ("hint_mismatch", "native_turn_unproven", True, False),
        ("hint_absent", "native_turn_unproven", True, False),
    ],
)
def test_uncertainty_is_durable_and_restart_never_dispatches(approved, monkeypatch, case, reason, has_thread, zero_turn):
    store, clock, launch_id, path, pin, _ = approved
    result, transcript = execute(approved, monkeypatch, case, zero_turn=zero_turn)
    assert result == {"state": "held", "reason": reason}
    state = auth.inspect_launch(store, launch_id)
    assert state["thread_id"] == (THREAD if has_thread else None)
    assert state.get("actual") is None and state["turn_id"] is None
    assert transcript.calls.count("thread/start") <= 1 and transcript.calls.count("turn/start") <= 1
    with store._transaction() as conn:
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]
    assert transcript.stopped
    assert (Path(pin["home"]) / ".swarmarium-launch.lock").exists()
    if hasattr(transcript, "token"):
        with pytest.raises(AuthenticationError):
            transcript.scoped("pickup")
    with SqliteStore(store.path, clock_fn=clock) as restarted:
        assert launch.run(restarted, path, launch_id) == {"state": "held", "reason": "already_handled"}


def test_cancellation_interrupts_only_exact_owned_turn(approved, monkeypatch):
    store, _, launch_id, _, _, _ = approved
    result, transcript = execute(approved, monkeypatch, "cancel_active", zero_turn=False)
    assert result == {"state": "cancelled", "reason": "native_activity_closed"}
    assert transcript.calls.count("turn/interrupt") == 1
    assert auth.inspect_launch(store, launch_id)["actual"] == 1
    with pytest.raises(AuthenticationError):
        transcript.scoped("me")


def test_cancel_before_hint_settles_zero_without_delivery(approved, monkeypatch):
    store, _, launch_id, _, _, _ = approved
    result, transcript = execute(approved, monkeypatch, "cancel_before_hint", zero_turn=False)
    assert result["state"] == "cancelled"
    state = auth.inspect_launch(store, launch_id)
    assert state["actual"] == 0 and state["delivery_id"] is None
    assert "turn/start" not in transcript.calls


def test_native_run_requires_unavailable_builtin_tool_gate(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved
    monkeypatch.setattr(AppServer, "__init__", lambda *args, **kwargs: pytest.fail("Native process started"))
    with pytest.raises(Hold, match="native_builtin_tool_isolation_unproven"):
        launch.run(store, path, launch_id, zero_turn=False)
    assert auth.inspect_launch(store, launch_id)["state"] == "approved"


def test_zero_turn_platform_refusal_precedes_admission(approved, monkeypatch):
    store, _, launch_id, path, *_ = approved
    monkeypatch.setattr(AppServer, "__init__", lambda *args, **kwargs: pytest.fail("Native process started"))
    monkeypatch.setattr(launch.sys, "platform", "unsupported")
    with pytest.raises(Hold, match="isolated_stdio_unsupported"):
        launch.run(store, path, launch_id)
    assert auth.inspect_launch(store, launch_id)["state"] == "approved"


def test_existing_home_lock_never_deleted(approved, monkeypatch):
    store, _, launch_id, _, pin, _ = approved
    lock = Path(pin["home"]) / ".swarmarium-launch.lock"
    private_file(lock, b"another-attempt\n")
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result["state"] == "cancelled"
    assert auth.inspect_launch(store, launch_id)["actual"] == 0
    assert not transcript.calls and lock.read_bytes() == b"another-attempt\n"



def test_included_usage_unproven_stops_before_assignment(approved, monkeypatch):
    store, _, launch_id, _, _, _ = approved
    result, transcript = execute(approved, monkeypatch, "quota_unknown", zero_turn=False)
    assert result == {"state": "cancelled", "reason": "included_usage_unproven"}
    state = auth.inspect_launch(store, launch_id)
    assert state["actual"] == 0 and state["delivery_id"] is None
    assert "turn/start" not in transcript.calls


@pytest.mark.parametrize(
    "frames,last",
    [
        ([{"method": "thread/started", "params": {}}, {"id": 1, "result": {}}, {"id": 2, "result": {}}], None),
        ([{"id": 3, "method": "item/tool/requestUserInput", "params": {}}], "native_server_request"),
        ([{"id": True, "result": {}}], "native_unexpected_response"),
        ([{"id": 2, "error": {"code": -32601}}], "native_method_unsupported"),
        ([{"id": 2, "error": {"code": -32600, "message": "active writer"}}], "native_writer_conflict"),
    ],
)
def test_native_wire_correlates_only_explicit_response(frames, last):
    import time

    transport = AppServer.__new__(AppServer)
    transport.serial = 1
    transport.deadline = time.monotonic() + 1
    sent = []
    replies = iter(frames)
    transport._send = lambda request, _: sent.append(request)
    transport._receive = lambda _: next(replies)
    if last:
        with pytest.raises(Hold, match=last):
            transport.rpc("thread/read", threadId=THREAD)
    else:
        assert transport.rpc("thread/read", threadId=THREAD) == {}
    assert sent == [{"id": 2, "method": "thread/read", "params": {"threadId": THREAD}}]


@pytest.mark.parametrize(
    "case,reason",
    [
        ("legacy_account", "native_account_mismatch"),
        ("changed_account", "native_account_mismatch"),
        ("managed_config", "native_config_mismatch"),
        ("model_fallback", "native_model_unavailable"),
    ],
)
def test_precreate_refusal_with_owned_writer_closed_settles_zero(approved, monkeypatch, case, reason):
    store, _, launch_id, _, pin, _ = approved
    result, transcript = execute(approved, monkeypatch, case)
    assert result == {"state": "cancelled", "reason": reason}
    state = auth.inspect_launch(store, launch_id)
    assert state["actual"] == 0 and state["thread_id"] is None
    assert state["delivery_id"] is None and state["turn_id"] is None
    assert "thread/start" not in transcript.calls and "turn/start" not in transcript.calls
    assert transcript.stopped
    with store._transaction() as conn:
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(0,)]
        assert conn.execute(
            "SELECT status, active_holder_id FROM work_orders WHERE work_order_id=?",
            (state["request"]["work_order_id"],),
        ).fetchone() == ("OPEN", None)
        assert conn.execute(
            "SELECT revoked_ms FROM scoped_grants WHERE grant_id=?", (state["execution_id"],),
        ).fetchone()[0] is not None
    assert not list(Path(pin["scratch"]).iterdir())
    assert not (Path(pin["home"]) / ".swarmarium-launch.lock").exists()


class SimulatedCrash(BaseException):
    pass


def leave_settled_files(approved, monkeypatch, case="zero"):
    store, _, launch_id, _, pin, _ = approved

    def crash_before_clean(self, *, unlock):
        assert unlock
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(launch.Scratch, "clean", crash_before_clean)
        with pytest.raises(SimulatedCrash):
            execute(approved, patch, case, zero_turn=(case == "zero"))
    state = auth.inspect_launch(store, launch_id)
    scratch = launch.Scratch(pin, state["attempt_id"])
    assert scratch.lock.is_file() and scratch.token.is_file() and scratch.wrap.is_file()
    return state, scratch


@pytest.mark.parametrize("case,final,actual", [("zero", "cancelled", 0), ("normal", "closed", 1)])
def test_owner_recovery_after_settlement_is_idempotent(approved, monkeypatch, case, final, actual):
    store, clock, launch_id, path, pin, _ = approved
    previous, scratch = leave_settled_files(approved, monkeypatch, case)
    assert previous["state"] == final and previous["actual"] == actual
    # Cleanup remains possible after the exact original registration expires.
    monkeypatch.setattr(launch, "now_ms", lambda: pin["expires_at_ms"] + 1)
    monkeypatch.setattr(AppServer, "__init__", lambda *args, **kwargs: pytest.fail("Native process started"))
    with SqliteStore(store.path, clock_fn=clock) as restarted:
        assert launch.cleanup(restarted, path, launch_id) == {"state": final, "reason": "local_scratch_cleaned"}
        assert launch.cleanup(restarted, path, launch_id) == {
            "state": final, "reason": "local_scratch_already_clean",
        }
    assert not scratch.lock.exists() and not scratch.root.exists()
    assert auth.inspect_launch(store, launch_id) == previous


@pytest.mark.parametrize("changed", ["lock", "missing_lock", "registration", "unexpected_file"])
def test_owner_recovery_preserves_unproven_local_state(approved, monkeypatch, changed):
    store, _, launch_id, path, _, _ = approved
    previous, scratch = leave_settled_files(approved, monkeypatch)
    original_lock = scratch.lock.read_bytes()
    before = {item.name: item.read_bytes() for item in (scratch.token, scratch.wrap)}
    if changed == "lock":
        scratch.lock.write_bytes(b"another-attempt\n")
        reason = "local_writer_changed"
    elif changed == "missing_lock":
        scratch.lock.unlink()
        reason = "local_writer_unproven"
    elif changed == "registration":
        raw = json.loads(path.read_text(encoding="ascii"))
        raw["expires_at_ms"] += 1
        path.write_text(json.dumps(raw), encoding="ascii")
        reason = "approval_registration_mismatch"
    else:
        sentinel = scratch.temporary / "unowned"
        sentinel.write_bytes(b"keep")
        assert launch.cleanup(store, path, launch_id) == {
            "state": "cancelled", "reason": "local_scratch_cleanup_pending",
        }
        assert sentinel.read_bytes() == b"keep"
        reason = None
    if reason:
        with pytest.raises(Hold, match=reason):
            launch.cleanup(store, path, launch_id)
    if changed == "lock":
        assert scratch.lock.read_bytes() == b"another-attempt\n"
    elif changed != "missing_lock":
        assert scratch.lock.read_bytes() == original_lock
    assert {item.name: item.read_bytes() for item in (scratch.token, scratch.wrap)} == before
    assert auth.inspect_launch(store, launch_id) == previous


def test_owner_recovery_refuses_link_and_keeps_original_file(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved
    _, scratch = leave_settled_files(approved, monkeypatch)
    relocated = scratch.root.parent / "unrelated"
    private_file(relocated, b"never delete")
    scratch.token.unlink()
    try:
        scratch.token.symlink_to(relocated)
    except OSError:
        pytest.skip("Creating symlinks requires local permission")
    with pytest.raises(launch.EnrollmentFileError):
        launch.cleanup(store, path, launch_id)
    assert scratch.token.is_symlink() and scratch.lock.is_file()
    assert relocated.read_bytes() == b"never delete"


@pytest.mark.parametrize("state", ["held", "dispatching", "cancelled_before_dispatch"])
def test_cleanup_never_recovers_unproven_writer_or_crash_gap(approved, monkeypatch, state):
    store, _, launch_id, path, pin, _ = approved
    if state == "held":
        result, _ = execute(approved, monkeypatch, "create_lost")
        assert result["state"] == "held"
        current = auth.inspect_launch(store, launch_id)
        scratch = launch.Scratch(pin, current["attempt_id"])
    else:
        current = auth.inspect_launch(store, launch_id)
        admitted = auth.admit(store, launch_id, current["policy"], available_ram_mb=4096, capable=True)
        scratch = launch.Scratch(pin, admitted["attempt_id"])
        scratch.stage(pin, admitted["token"], admitted["me"])
        if state == "dispatching":
            auth.begin_dispatch(store, launch_id, admitted["attempt_id"])
            # Simulate an external process crash before a closure proof exists.
            assert launch.run(store, path, launch_id) == {"state": state, "reason": "already_handled"}
        else:
            # A separate owner can cancel while the dispatcher's stage is live.
            assert auth.cancel_local(store, launch_id)["state"] == "cancelled"
    original_lock = scratch.lock.read_bytes()
    with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
        launch.cleanup(store, path, launch_id)
    assert scratch.lock.read_bytes() == original_lock
    if state != "held":
        assert scratch.token.is_file() and scratch.wrap.is_file()



def test_owner_recovery_refuses_hardlink_and_keeps_original_file(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved
    _, scratch = leave_settled_files(approved, monkeypatch)
    other = scratch.root.parent / "unrelated"
    private_file(other, b"keep")
    scratch.token.unlink()
    os.link(other, scratch.token)
    assert launch.cleanup(store, path, launch_id) == {
        "state": "cancelled", "reason": "local_scratch_cleanup_pending",
    }
    assert scratch.token.samefile(other)
    assert scratch.lock.is_file() and other.read_bytes() == b"keep"


def test_factory_failure_with_no_owned_closure_stays_held(approved):
    store, _, launch_id, path, pin, _ = approved

    def lost_writer(*args, **kwargs):
        raise OSError("synthetic writer disappeared before returning its handle")

    assert launch.run(store, path, launch_id, transport_factory=lost_writer, available_ram=lambda: 4096) == {
        "state": "held", "reason": "native_writer_closure_unproven",
    }
    state = auth.inspect_launch(store, launch_id)
    scratch = launch.Scratch(pin, state["attempt_id"])
    assert state["thread_id"] is None and "actual" not in state
    assert scratch.lock.is_file() and scratch.token.is_file() and scratch.wrap.is_file()



@pytest.mark.parametrize("error", [OSError, launch.EnrollmentFileError])
def test_initial_lock_write_failure_releases_own_incomplete_lock(approved, monkeypatch, error):
    store, _, launch_id, _, pin, _ = approved

    def fail_write(stream, payload):
        if error is OSError:
            stream.write(payload[:4])
        raise error("synthetic lock write failure")

    monkeypatch.setattr(launch, "write_durable", fail_write)
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "launch_guard_failed"}
    assert transcript.calls == []
    state = auth.inspect_launch(store, launch_id)
    assert state["actual"] == 0 and state["thread_id"] is None
    assert not launch.Scratch(pin, state["attempt_id"]).lock.exists()



@pytest.mark.parametrize("replace_inode", [False, True])
def test_failed_initial_write_preserves_changed_lock(approved, monkeypatch, replace_inode):
    store, _, launch_id, _, pin, _ = approved
    foreign = b"another-attempt\n"

    @contextmanager
    def exchange(path):
        try:
            with open_new_private_file(path) as stream:
                yield stream
        except OSError:
            if replace_inode:
                # Preserve the old inode and create a replacement with the
                # same bytes. Content alone cannot establish ownership.
                old = path.with_name("initial-writer")
                path.rename(old)
                private_file(path, old.read_bytes())
            raise

    def fail_write(stream, payload):
        stream.write(payload[:4] if replace_inode else foreign)
        raise OSError("synthetic lock write failure")

    monkeypatch.setattr(launch, "open_new_private_file", exchange)
    monkeypatch.setattr(launch, "write_durable", fail_write)
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "launch_guard_failed"}
    assert transcript.calls == []
    state = auth.inspect_launch(store, launch_id)
    scratch = launch.Scratch(pin, state["attempt_id"])
    if replace_inode:
        assert scratch.lock.read_bytes() == state["attempt_id"][:4].encode("ascii")
        assert not scratch.lock.samefile(scratch.lock.with_name("initial-writer"))
    else:
        assert scratch.lock.read_bytes() == foreign



def test_owner_recovers_terminated_predispatch_writer(approved, monkeypatch):
    store, _, launch_id, path, pin, _ = approved
    original_stage = launch.Scratch.stage

    def crash_after_stage(self, cfg, grant, scope):
        original_stage(self, cfg, grant, scope)
        raise SimulatedCrash

    def crash_skips_final_abort(*args):
        raise SimulatedCrash

    with monkeypatch.context() as fault:
        fault.setattr(launch.Scratch, "stage", crash_after_stage)
        fault.setattr(auth, "abort", crash_skips_final_abort)
        with pytest.raises(SimulatedCrash):
            execute(approved, fault, "zero")
    admitted = auth.inspect_launch(store, launch_id)
    assert admitted["state"] == "admitted" and not admitted.get("dispatched")
    scratch = launch.Scratch(pin, admitted["attempt_id"])
    assert scratch.lock.is_file() and scratch.token.is_file()
    with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
        launch.cleanup(store, path, launch_id)
    settled = auth.cancel_local(store, launch_id)
    assert settled["state"] == "cancelled" and settled["actual"] == 0
    assert launch.cleanup(store, path, launch_id) == {"state": "cancelled", "reason": "local_scratch_cleaned"}
    assert not scratch.lock.exists() and not scratch.root.exists()
    assert auth.inspect_launch(store, launch_id) == settled
    with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
        launch.cleanup(store, path, launch_id)
    assert not scratch.lock.exists() and not scratch.root.exists()


def test_cleanup_cannot_overtake_live_staging(approved, monkeypatch):
    store, _, launch_id, path, pin, _ = approved
    original_stage = launch.Scratch.stage
    begin_dispatch = auth.begin_dispatch
    staged = Event()
    release_staging = Event()
    before_dispatch = Event()
    release_dispatch = Event()

    def stage(self, cfg, grant, scope):
        mcp = original_stage(self, cfg, grant, scope)
        staged.set()
        assert release_staging.wait(10)
        return mcp

    def dispatch(*args):
        before_dispatch.set()
        assert release_dispatch.wait(10)
        return begin_dispatch(*args)

    def unexpected_native(*args, **kwargs):
        pytest.fail("Native process started")

    monkeypatch.setattr(launch.Scratch, "stage", stage)
    monkeypatch.setattr(auth, "begin_dispatch", dispatch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        runner = pool.submit(
            launch.run, store, path, launch_id, transport_factory=unexpected_native, available_ram=lambda: 4096,
        )
        try:
            assert staged.wait(10)
            current = auth.inspect_launch(store, launch_id)
            scratch = launch.Scratch(pin, current["attempt_id"])
            with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
                launch.cleanup(store, path, launch_id)
            # A second connection cannot enter cancellation's write transaction
            # while the original runner holds the staging lifetime guard.
            contender = sqlite3.connect(store.path, timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    contender.execute("BEGIN IMMEDIATE")
            finally:
                contender.close()
            assert scratch.lock.is_file() and scratch.token.is_file()
            release_staging.set()
            assert before_dispatch.wait(10)
            settled = auth.cancel_local(store, launch_id)
            assert settled["actual"] == 0 and not settled.get("dispatched")
            assert launch.cleanup(store, path, launch_id) == {
                "state": "cancelled", "reason": "local_scratch_cleaned",
            }
            assert not scratch.lock.exists() and not scratch.root.exists()
        finally:
            release_staging.set()
            release_dispatch.set()
        assert runner.result(timeout=10)["state"] == "cancelled"


def test_cancellation_committed_before_guard_prevents_staging(approved, monkeypatch):
    store, _, launch_id, _, pin, _ = approved
    admit = auth.admit

    def admit_then_cancel(*args, **kwargs):
        admitted = admit(*args, **kwargs)
        assert auth.cancel_local(store, launch_id)["state"] == "cancelled"
        return admitted

    monkeypatch.setattr(auth, "admit", admit_then_cancel)
    monkeypatch.setattr(launch.Scratch, "stage", lambda *args: pytest.fail("Started staging after cancellation"))
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "local_staging_inactive"}
    assert transcript.calls == []
    state = auth.inspect_launch(store, launch_id)
    scratch = launch.Scratch(pin, state["attempt_id"])
    assert not scratch.lock.exists() and not scratch.root.exists()


def test_staging_binding_failure_precedes_admission(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved

    def missing_authority(*args):
        raise OSError("synthetic authority stat failure")

    monkeypatch.setattr(launch, "_staging_binding", missing_authority)
    with pytest.raises(OSError, match="synthetic authority stat failure"):
        launch.run(store, path, launch_id, transport_factory=lambda *a, **kw: None)
    assert auth.inspect_launch(store, launch_id)["state"] == "approved"



def admit_for_reconciliation(approved, *, stage=None, dispatched=False):
    store, clock, launch_id, _, pin, _ = approved
    policy = auth.inspect_launch(store, launch_id)["policy"]
    admitted = auth.admit(store, launch_id, policy, available_ram_mb=4096, capable=True)
    binding = launch._staging_binding(store, pin) if stage == "guarded" else None
    scratch = launch.Scratch(pin, admitted["attempt_id"], staging_binding=binding)
    if stage == "guarded":
        launch._stage(store, scratch, admitted, pin)
    elif stage == "legacy":
        scratch.stage(pin, admitted["token"], admitted["me"])
    if dispatched:
        auth.begin_dispatch(store, launch_id, admitted["attempt_id"])
    clock.set(admitted["expires_at_ms"])
    return admitted, scratch


@pytest.mark.parametrize("stage", [None, "guarded", "legacy"])
def test_cleanup_reconciles_expired_admitted_attempt_with_original_registration(approved, monkeypatch, stage):
    store, _, launch_id, path, pin, _ = approved
    admitted, scratch = admit_for_reconciliation(approved, stage=stage)
    monkeypatch.setattr(launch, "now_ms", lambda: pin["expires_at_ms"] + 1)
    monkeypatch.setattr(AppServer, "__init__", lambda *args, **kwargs: pytest.fail("Native process started"))
    assert auth.inspect_launch(store, launch_id)["state"] == "admitted"
    if stage == "legacy":
        original_lock = scratch.lock.read_bytes()
        with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
            launch.cleanup(store, path, launch_id)
        assert scratch.lock.read_bytes() == original_lock and scratch.token.is_file()
    else:
        reason = "local_scratch_cleaned" if stage else "predispatch_reconciled"
        assert launch.cleanup(store, path, launch_id) == {"state": "cancelled", "reason": reason}
        assert not scratch.lock.exists() and not scratch.root.exists()
    settled = auth.inspect_launch(store, launch_id)
    assert settled["actual"] == 0 and not settled.get("dispatched")
    assert settled["thread_id"] is None and settled["delivery_id"] is None
    assert settled["attempt_id"] == admitted["attempt_id"]
    with pytest.raises(AuthenticationError):
        auth.scoped_call(store, admitted["token"], "me", {})
    with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
        launch.cleanup(store, path, launch_id)
    assert auth.inspect_launch(store, launch_id) == settled


def test_run_reconciles_expired_admission_without_entering_transport(approved, monkeypatch):
    store, _, launch_id, _, _, _ = approved
    admit_for_reconciliation(approved)
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "predispatch_reconciled"}
    assert not transcript.calls
    settled = auth.inspect_launch(store, launch_id)
    assert settled["actual"] == 0 and not settled.get("dispatched")
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "already_handled"}
    assert not transcript.calls and auth.inspect_launch(store, launch_id) == settled


def test_expired_dispatch_remains_unsettled_on_cleanup_and_reentry(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved
    _, scratch = admit_for_reconciliation(approved, stage="guarded", dispatched=True)
    before = auth.inspect_launch(store, launch_id)
    original_lock = scratch.lock.read_bytes()
    assert before["state"] == "dispatching"
    with pytest.raises(Hold, match="local_cleanup_closure_unproven"):
        launch.cleanup(store, path, launch_id)
    result, transcript = execute(approved, monkeypatch, "zero")
    assert result == {"state": "dispatching", "reason": "already_handled"}
    assert not transcript.calls and auth.inspect_launch(store, launch_id) == before
    assert scratch.lock.read_bytes() == original_lock and scratch.token.is_file()
    with store._transaction() as conn:
        assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


def test_expired_admission_recovery_requires_matching_registration(approved, monkeypatch):
    store, _, launch_id, path, _, _ = approved
    _, scratch = admit_for_reconciliation(approved, stage="guarded")
    previous = auth.inspect_launch(store, launch_id)
    registration = json.loads(path.read_text(encoding="ascii"))
    registration["expires_at_ms"] += 1
    path.write_text(json.dumps(registration), encoding="ascii")
    with pytest.raises(Hold, match="approval_registration_mismatch"):
        launch.cleanup(store, path, launch_id)
    with pytest.raises(Hold, match="approval_registration_mismatch"):
        execute(approved, monkeypatch, "zero")
    assert auth.inspect_launch(store, launch_id) == previous and scratch.token.is_file()
