"""Deterministic native transcripts against the real enrolled SQLite authority."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace
from uuid import UUID

import pytest

from swarmarium import codex_launch as launch, orchestration as auth, orchestration_cli
from swarmarium.codex_activation import HINT, Hold
from swarmarium.codex_app_server import AppServer
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, write_durable
from swarmarium.models import AuthenticationError
from swarmarium.peer_secrets import unseal
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.fixture_native import CODEX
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
            assert not {"ephemeral", "environments", "dynamicTools", "approvalPolicy", "sandbox"} & params.keys()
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
            assert params["threadId"] == THREAD and "environments" not in params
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


# The configured-thread launch. Real owner commands, a real child process and pipe, and a synthetic Codex.
ROOT = Path(__file__).parents[1]
posix = pytest.mark.skipif(os.name != "posix", reason="this launcher is POSIX only")


@pytest.fixture
def threaded(tmp_path, monkeypatch):
    """One requested launch, not yet decided, and the registration of the owner's existing thread."""
    home, cwd, cli, path = (tmp_path / name for name in ("codex-home", "project", "codex", "registration.json"))
    home.mkdir()
    cwd.mkdir()
    cli.write_text(f"#!{sys.executable} -IB\n{CODEX}")
    cli.chmod(0o700)
    registration = {
        "enabled": True, "allow_inference": True, "billing": "owner-attested-included-subscription",
        "account": "test-account", "billing_account": "billing", "backend_origin": "https://chatgpt.com",
        "plan": "plus", "profile": "execution", "model": "primary", "cli": str(cli), "home": str(home),
        "cwd": str(cwd), "thread": THREAD, "requester": "creator", "expires_at_ms": launch.now_ms() + 600000,
    }
    private_file(path, json.dumps(registration).encode())
    db = tmp_path / "authority.db"
    with SqliteStore(db) as store:
        store.initialize_project("owner", "project")
        db.chmod(0o600)
        token, policy, *_, reviewer = _prepare(store)
        order = auth.scoped_call(store, token, "create_work_order", {
            "title": "Count", "description": "one two three", "idempotency_key": "count"})
        launch_id = auth.scoped_call(store, token, "request_worker", {
            "work_order_id": order["work_order_id"], "expected_version": 1, "builder_id": "builder",
            "model": "primary", "idempotency_key": "ask"})["launch_id"]
        case = SimpleNamespace(store=store, id=launch_id, path=path, reviewer=reviewer, registration=registration)

        def host(**changes):
            state = dict(thread=THREAD, account="test-account", included=True, model="primary", cwd=str(cwd), mode="work")
            (home / "fixture.json").write_text(json.dumps(state | changes))

        def owner(action, *extra, **changes):
            digest = [] if action == "cancel" else [auth.inspect_launch(store, launch_id)["digest"]]
            if action == "approve":
                pin = launch._registration_file(path)["generation"]
                target = tmp_path / f"policy-{time.time_ns()}.json"
                private_file(target, json.dumps(policy | {
                    "daemon": "configured-thread", "workspace": str(cwd), "generation": pin} | changes).encode())
                extra = ("--policy", str(target), "--registration", str(path), *extra)
            return orchestration_cli.main(["--db", str(db), action, launch_id, *digest, *extra])

        def command(mode):
            return [sys.executable, "-B", "-m", "swarmarium.codex_launch", "--registration", str(path),
                    "--db", str(db), "--launch-id", launch_id, mode]

        def go(mode="--run"):
            done = subprocess.run(command(mode), cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            return json.loads(done.stdout) | {"exit": done.returncode}

        def start():
            return subprocess.Popen(command("--run"), cwd=ROOT, text=True, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def calls(name=None):
            log = home / "calls.log"
            lines = log.read_text().splitlines() if log.exists() else []
            return lines if name is None else lines.count(name)

        def running():
            for _ in range(400):
                state = auth.inspect_launch(store, launch_id)
                if state["turn_id"]:
                    return state
                time.sleep(0.05)
            pytest.fail("the turn did not start")

        def ledger():
            with store._transaction() as conn:
                return dict(
                    submissions=conn.execute("SELECT artifact_sha256,test_evidence_json FROM submissions").fetchall(),
                    usage=[row[0] for row in conn.execute("SELECT actual FROM budget_operations")],
                    order=conn.execute("SELECT status FROM work_orders").fetchone()[0],
                )

        case.__dict__.update(
            host=host, owner=owner, go=go, start=start, calls=calls, running=running, ledger=ledger,
            turns=home / "turns.json", inspect=lambda: auth.inspect_launch(store, launch_id),
            status=lambda: auth.scoped_call(store, token, "work_status", {"work_order_id": order["work_order_id"]}),
        )
        host()
        yield case


def returned_once(case, text):
    """One turn, one submission with the exact bytes, one unit and one review request."""
    ledger = case.ledger()
    (digest, evidence), = ledger["submissions"]
    evidence = json.loads(evidence)
    assert evidence["text"] == text and digest == evidence["receipt"]["output_sha256"]
    assert digest == launch.hashlib.sha256(text.encode()).hexdigest()
    assert ledger["usage"] == [1] and case.calls("turn/start") == 1
    message, = case.store.list_pending_inbox(case.reviewer)["messages"]
    assert message["kind"] == "REVIEW_REQUEST"
    return digest


@posix
def test_approved_launch_does_the_work_once(threaded, capsys):
    case = threaded
    assert launch.main(["--registration", str(case.path), "--preflight"]) == 0
    assert json.loads(capsys.readouterr().out) == {"run": "available"}
    assert case.owner("approve") == 0 and case.inspect()["state"] == "approved"
    assert case.calls("turn/start") == 0  # Approval checks the exact thread and sends nothing.
    assert case.go() == {"state": "closed", "reason": "native_activity_closed", "exit": 0}
    digest = returned_once(case, "3 words")
    turn, = json.loads(case.turns.read_text())
    state = case.inspect()
    assert (state["thread_id"], state["turn_id"], state["actual"]) == (THREAD, turn["id"], 1)
    assert json.loads(turn["items"][0]["content"][0]["text"])["description"] == "one two three"
    assert case.go()["reason"] == "already_handled"
    assert case.go("--cleanup") == {"state": "closed", "reason": "nothing_to_recover", "exit": 0}
    returned_once(case, "3 words")
    order = case.status()
    assert order["review_state"] == "PENDING"
    case.store.review_work_order(case.reviewer, order["work_order_id"], expected_version=order["version"],
                                 submission_revision=1, artifact_sha256=digest, verdict="APPROVE")
    assert case.status()["review_state"] == "APPROVED"


@posix
def test_declined_launch_never_opens_the_thread(threaded):
    assert threaded.owner("decline") == 0
    assert threaded.go() == {"state": "declined", "reason": "already_handled", "exit": 1}
    assert not threaded.calls() and threaded.ledger() == {"submissions": [], "usage": [], "order": "OPEN"}


@posix
@pytest.mark.parametrize("host,registration,policy,extra,reason", [
    ({"account": "someone-else"}, {}, {}, (), "native_account_mismatch"),
    ({"model": "other"}, {}, {}, (), "model_not_approved"),
    ({"thread": TURN}, {}, {}, (), "native_refused"),
    ({"cwd": "/"}, {}, {}, (), "owner_mismatch"),
    ({"included": False}, {}, {}, (), "included_usage_unproven"),
    ({}, {"allow_inference": False}, {}, (), "inference_not_allowed_by_owner"),
    ({}, {"requester": "another-owner"}, {}, (), "project_environment_required"),
    ({}, {"cli": "/missing/codex"}, {}, (), "local_path_mismatch"),
    ({}, {}, {"generation": "older"}, (), "approval_registration_mismatch"),
    ({}, {}, {"daemon": "dedicated-stdio"}, (), "native_builtin_tool_isolation_unproven"),
    ({}, {}, {}, ("--zero-turn",), "--zero-turn applies only"),
])
def test_unrunnable_thread_is_refused_before_approval(threaded, capsys, host, registration, policy, extra, reason):
    case = threaded
    case.path.write_text(json.dumps(case.registration | registration))
    case.host(**host)
    before = case.inspect()
    assert case.owner("approve", *extra, **policy) == 1
    err = capsys.readouterr().err
    assert "nothing was recorded" in err and reason in err
    assert case.inspect() == before and case.calls("turn/start") == 0


@posix
def test_windows_is_refused_before_connecting(threaded, monkeypatch):
    monkeypatch.setattr(launch.os, "name", "nt")
    with pytest.raises(Hold, match="isolated_stdio_unsupported"), launch._thread(threaded.registration):
        pytest.fail("connected")


@posix
def test_busy_thread_keeps_the_approval_and_runs_later(threaded):
    case = threaded
    case.host(mode="busy")
    assert case.owner("approve") == 0
    assert case.go() == {"state": "blocked", "reason": "busy_or_locked", "exit": 1}
    assert case.inspect()["state"] == "approved" and case.ledger()["usage"] == []
    case.host()
    assert case.go()["state"] == "closed"
    returned_once(case, "3 words")


@posix
def test_approval_for_another_route_never_reaches_this_thread(threaded):
    case = threaded
    # The same request, approved elsewhere. This registration must not pick it up.
    assert case.owner("approve", "--zero-turn", daemon="dedicated-stdio") == 0
    assert case.go() == {"state": "blocked", "reason": "approval_registration_mismatch", "exit": 1}
    assert not case.calls() and case.inspect()["state"] == "approved"


@posix
@pytest.mark.parametrize("answer,decision", [("no", "decline"), ("yes", "accept")])
def test_owner_answers_a_command_approval_once(threaded, answer, decision):
    case = threaded
    case.host(mode="ask")
    assert case.owner("approve") == 0
    with case.start() as runner:
        assert "make report" in runner.stderr.readline()
        assert 'yes 1001' in runner.stderr.readline()
        assert case.calls("turn/start") == 1 and not any(line.startswith("answer") for line in case.calls())
        runner.stdin.write(answer + " 1001\n")
        runner.stdin.flush()
        assert json.loads(runner.stdout.readline())["state"] == "closed"
    assert [line for line in case.calls() if line.startswith("answer")] == ["answer " + json.dumps({"decision": decision})]
    returned_once(case, "owner said " + decision)


@posix
def test_cancel_interrupts_the_exact_turn_and_settles(threaded):
    case = threaded
    case.host(mode="hold")
    assert case.owner("approve") == 0
    with case.start() as runner:
        turn = case.running()["turn_id"]
        assert case.go() == {"state": "blocked", "reason": "launcher_busy", "exit": 1}
        assert case.go("--cleanup") == {"state": "blocked", "reason": "launcher_busy", "exit": 1}
        assert case.owner("cancel") == 0
        assert json.loads(runner.stdout.readline()) == {"state": "cancelled", "reason": "TURN_UNSUCCESSFUL"}
    assert case.calls("turn/interrupt") == case.calls("turn/start") == 1
    assert json.loads(case.turns.read_text())[0]["id"] == turn
    assert case.ledger() == {"submissions": [], "usage": [1], "order": "OPEN"}
    assert case.go()["reason"] == "already_handled" and case.calls("turn/start") == 1


@posix
def test_stopping_the_runner_settles_without_a_second_send(threaded):
    case = threaded
    case.host(mode="hold")
    assert case.owner("approve") == 0
    with case.start() as runner:
        case.running()
        runner.send_signal(signal.SIGINT)
        assert json.loads(runner.stdout.readline()) == {"state": "cancelled", "reason": "TURN_UNSUCCESSFUL"}
    assert case.calls("turn/start") == 1 and case.ledger()["usage"] == [1]


@posix
def test_long_turn_keeps_its_live_session_but_not_a_withdrawn_one(threaded):
    case = threaded
    case.host(mode="hold")
    assert case.owner("approve") == 0

    def session(sql, *args):
        with case.store._transaction(write=True) as conn:
            return conn.execute(sql, args).fetchall()

    with case.start() as runner:
        case.running()
        session("UPDATE worker_sessions SET expires_at_ms=?", launch.now_ms() + 3000)
        time.sleep(4)
        assert case.inspect()["state"] == "running" and not case.calls("turn/interrupt")
        (until,), = session("SELECT expires_at_ms FROM worker_sessions")
        assert until > launch.now_ms() + 120000
        session("DELETE FROM worker_sessions")
        assert json.loads(runner.stdout.readline()) == {"state": "cancelled", "reason": "TURN_UNSUCCESSFUL"}
    assert case.calls("turn/interrupt") == case.calls("turn/start") == 1


@posix
def test_time_limit_interrupts_and_settles(threaded):
    case = threaded
    case.host(mode="hold")
    assert case.owner("approve", max_seconds=2) == 0
    assert case.go() == {"state": "cancelled", "reason": "TURN_UNSUCCESSFUL", "exit": 1}
    assert case.calls("turn/interrupt") == case.calls("turn/start") == 1
    assert case.ledger() == {"submissions": [], "usage": [1], "order": "OPEN"}


@posix
@pytest.mark.parametrize("finished,cancelled", [(True, False), (True, True), (False, False)])
def test_killed_runner_recovers_by_readback_only(threaded, finished, cancelled):
    case = threaded
    case.host(mode="hold")
    assert case.owner("approve") == 0
    with case.start() as runner:
        case.running()
        runner.kill()
    assert case.go() == {"state": "running", "reason": "already_handled", "exit": 1}
    if finished:  # The answer was complete, but nobody was left to return it.
        turns = json.loads(case.turns.read_text())
        turns[0]["status"] = "completed"
        turns[0]["items"].append(dict(id="final", type="agentMessage", phase="final_answer", text="saved answer"))
        case.turns.write_text(json.dumps(turns))
    if cancelled:
        assert case.owner("cancel") == 0
    result = case.go("--cleanup")
    if finished and not cancelled:
        assert result == {"state": "closed", "reason": "native_activity_closed", "exit": 0}
        returned_once(case, "saved answer")
    else:
        assert result == {"state": "cancelled", "exit": 1,
                          "reason": "UNAUTHORIZED" if cancelled else "TURN_UNSUCCESSFUL"}
        assert case.ledger() == {"submissions": [], "usage": [1], "order": "OPEN"}
    assert case.go("--cleanup")["reason"] == "nothing_to_recover"
    assert case.calls("turn/start") == 1


@posix
def test_lost_start_reply_returns_the_one_answer(threaded):
    threaded.host(mode="lost")
    assert threaded.owner("approve") == 0
    assert threaded.go() == {"state": "closed", "reason": "native_activity_closed", "exit": 0}
    returned_once(threaded, "3 words")


@posix
def test_refused_send_settles_at_zero(threaded):
    threaded.host(mode="refuse")
    assert threaded.owner("approve") == 0
    assert threaded.go() == {"state": "cancelled", "reason": "native_refused", "exit": 1}
    assert threaded.calls("turn/start") == 1
    assert threaded.ledger() == {"submissions": [], "usage": [0], "order": "OPEN"}


@posix
def test_finished_answer_waits_for_the_builder_session(threaded, monkeypatch):
    case = threaded
    assert case.owner("approve") == 0
    operate = launch._operate

    def lapse(store, row, operation, **data):
        if operation == "submit_work_order":
            with store._transaction(write=True) as conn:
                conn.execute("UPDATE worker_sessions SET expires_at_ms=1")
        return operate(store, row, operation, **data)

    with monkeypatch.context() as patch:
        patch.setattr(launch, "_operate", lapse)
        result = launch.run(case.store, case.path, case.id, zero_turn=False, available_ram=lambda: 4096)
    assert result == {"state": "running", "reason": "SESSION_UNAVAILABLE"}
    with case.store._transaction(write=True) as conn:
        conn.execute("UPDATE worker_sessions SET expires_at_ms=?", (launch.now_ms() + 60000,))
    assert case.go("--cleanup")["state"] == "closed"
    returned_once(case, "3 words")


@posix
def test_unconfirmed_send_is_never_repeated_or_released(threaded):
    case = threaded
    case.host(mode="silent")
    assert case.owner("approve") == 0
    for mode in ("--run", "--cleanup"):
        result = case.go(mode)
        assert result["reason"] == "UNCONFIRMED_DELIVERY" and result["exit"] == 1
    assert case.go()["reason"] == "already_handled"
    assert case.inspect()["state"] == "hinting" and case.calls("turn/start") == 1
    assert case.ledger() == {"submissions": [], "usage": [None], "order": "CLAIMED"}


@posix
@pytest.mark.parametrize("edge,final", [
    ("admit", ("cancelled", "not_sent", 0)), ("ready", ("cancelled", "not_sent", 0)),
    ("begin_hint", ("cancelled", "not_sent", 0)), ("close_launch", ("closed", "native_activity_closed", 1)),
])
def test_crash_at_each_boundary_recovers_without_a_second_send(threaded, monkeypatch, edge, final):
    case = threaded
    assert case.owner("approve") == 0
    original = getattr(auth, edge)

    def crash(*args, **kwargs):
        if edge == "admit":
            original(*args, **kwargs)
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(auth, edge, crash)
        with pytest.raises(SimulatedCrash):
            launch.run(case.store, case.path, case.id, zero_turn=False, available_ram=lambda: 4096)
    assert case.go()["reason"] == "already_handled"
    state, reason, used = final
    assert case.go("--cleanup") == {"state": state, "reason": reason, "exit": 0}
    assert case.calls("turn/start") == used and case.ledger()["usage"] == [used]
    if used:
        returned_once(case, "3 words")
    else:
        assert case.ledger()["order"] == "OPEN"


def test_available_memory_counts_reclaimable_pages(monkeypatch):
    report = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 64.\nPages active: 9.\n"
              "Pages inactive: 64000.\nPages speculative: 0.\n")
    monkeypatch.setattr(launch.sys, "platform", "darwin")
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=report))
    assert launch._ram_mib() == 1001


@posix
@pytest.mark.parametrize("prior", [b"yes 1002\n", b"no 1001\nyes 1002\n"])
def test_owner_cannot_answer_an_unseen_prompt(monkeypatch, prior):
    reader, writer = os.pipe()
    question = dict(method="item/commandExecution/requestApproval", params={})
    ask = launch._ask_owner()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as target:
        monkeypatch.setattr(sys, "stdin", source)
        assert ask(1001, question) is None
        target.write(prior)
        assert ask(1002, question) is None
        assert ask(1002, question) is None
        target.write(b"no 1002\n")
        assert ask(1002, question) == {"decision": "decline"}


@posix
def test_owner_answers_two_visible_questions_in_one_write(monkeypatch):
    reader, writer = os.pipe()
    question = dict(method="item/fileChange/requestApproval", params={})
    ask = launch._ask_owner()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as target:
        monkeypatch.setattr(sys, "stdin", source)
        assert ask(1, question) is None and ask(2, question) is None
        target.write(b"no 1\nyes 2\n")
        assert ask(1, question) == {"decision": "decline"}
        assert ask(2, question) == {"decision": "accept"}
