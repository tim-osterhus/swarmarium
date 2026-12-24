"""Run one owner-approved launch on this computer.

configured-thread sends the work to one existing thread the owner registered, through the
adapter that ordinary workers use. dedicated-stdio creates a new isolated thread, and until its
tools are qualified it can only prove itself without inference.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import time
import tomllib
from uuid import UUID

from . import desktop_transport, launch_authority, orchestration as authority, owner_agent, scoped_grants
from .agent_review import ConfiguredThread
from .codex_activation import Busy, Hold
from .codex_app_server import AppServer, NativeChild, canonical_uuid, check_account, check_usage, wire_json
from .enrollment_cli import (
    EnrollmentFileError, locked_device_key, make_private_directory, open_new_private_file, read_private_json,
    require_private, write_durable,
)
from .models import SwarmariumError
from .peer_secrets import PREFIX
from .research import order_input
from .store import SqliteStore

_REGISTRATION = {
    "enabled", "allow_inference", "billing", "account", "billing_account", "backend_origin", "plan",
    "platform", "profile", "model", "cli", "cli_sha256", "user_agent", "home", "config_sha256",
    "python", "python_sha256", "scratch", "gateway", "expires_at_ms", "effort",
}
# The host keeps its own settings, so only the account, the exact thread and whose orders it serves are pinned.
_THREAD_REGISTRATION = _REGISTRATION - {
    "platform", "cli_sha256", "user_agent", "config_sha256", "python", "python_sha256", "scratch", "gateway", "effort",
} | {"thread", "cwd", "requester"}
_BACKENDS = {"https://chatgpt.com", "https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/"}
_INFERENCE_HOLD = "native_builtin_tool_isolation_unproven"
_RUNTIME_ERRORS = (Hold, SwarmariumError, EnrollmentFileError, OSError, AttributeError, TypeError, KeyError, ValueError, sqlite3.Error)
_DAEMON = "dedicated-stdio"
_THREAD = "configured-thread"


def now_ms():
    return time.time_ns() // 1_000_000


def _reason(exc):
    """A fixed label, safe to display. Authority codes say why, without private detail."""
    if isinstance(exc, Hold):
        return str(exc)
    return exc.code if isinstance(exc, SwarmariumError) else "launch_guard_failed"


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _same_tree(first, second):
    return first == second or first in second.parents or second in first.parents


def _private_roots(cfg, registration):
    home, scratch = Path(cfg["home"]), Path(cfg["scratch"])
    for root in (home, scratch):
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise Hold("local_path_mismatch")
        require_private(root, directory=True)
    if (_same_tree(home, scratch) or home in registration.parents or scratch in registration.parents
            or any(_same_tree(root, Path(cfg[name])) for root in (home, scratch) for name in ("cli", "python"))):
        raise Hold("local_paths_overlap")


def _paths(cfg, registration):
    _private_roots(cfg, registration)
    for name in ("cli", "python"):
        path = Path(cfg[name])
        if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
            raise Hold("local_path_mismatch")
        if name != "python" and path.resolve(strict=True) != path:
            raise Hold("local_path_mismatch")
        if not path.is_file() or not os.access(path, os.X_OK) or _digest(path) != cfg[name + "_sha256"]:
            raise Hold("local_binary_mismatch")
    home = Path(cfg["home"])
    config = home / "config.toml"
    require_private(config)
    if _digest(config) != cfg["config_sha256"]:
        raise Hold("local_config_mismatch")
    return config


def _registration_file(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise Hold("local_path_mismatch")
    cfg = read_private_json(path)
    if cfg.get("enabled") is not True:
        raise Hold("disabled")
    thread = "thread" in cfg
    fields = _THREAD_REGISTRATION if thread else _REGISTRATION
    if (set(cfg) != fields or type(cfg["allow_inference"]) is not bool
            or type(cfg["expires_at_ms"]) is not int or cfg["expires_at_ms"] <= 0
            or any(not isinstance(cfg[key], str) or not cfg[key].strip() for key in fields
                   - {"enabled", "allow_inference", "expires_at_ms"})):
        raise Hold("invalid_registration")
    return cfg | {
        "generation": hashlib.sha256(wire_json(cfg).encode("ascii")).hexdigest(),
        "daemon": _THREAD if thread else _DAEMON, "workspace": cfg["cwd"] if thread else cfg["scratch"],
    }


def registration(path):
    cfg = _registration_file(path)
    if cfg["expires_at_ms"] <= now_ms():
        raise Hold("invalid_registration")
    if (cfg["backend_origin"] not in _BACKENDS
            or cfg["billing"] not in {"owner-attested-included-subscription", "owner-configured"}
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", cfg[key])
                   for key in ("model", "profile"))):
        raise Hold("invalid_registration")
    if cfg["daemon"] == _THREAD:
        canonical_uuid(cfg["thread"])
        cli, home, cwd = (Path(cfg[name]) for name in ("cli", "home", "cwd"))
        if (not all(item.is_absolute() for item in (cli, home, cwd)) or not home.is_dir() or not cwd.is_dir()
                or not cli.is_file() or not os.access(cli, os.X_OK)):
            raise Hold("local_path_mismatch")
        return cfg
    gateway = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", cfg["gateway"])
    if not gateway or int(gateway[1]) > 65535 or cfg["platform"] not in {"macos", "linux"}:
        raise Hold("invalid_registration")
    config_path = _paths(cfg, path)
    base_config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    if (base_config.get("model",cfg["model"]) != cfg["model"]
            or base_config.get("model_reasoning_effort",cfg["effort"]) != cfg["effort"]
            or "swarmarium" in base_config.get("mcp_servers", {})):
        raise Hold("local_config_mismatch")
    return cfg | {"base_config": base_config, "config_path": str(config_path)}


def _ram_mib():
    """Memory a new process can have. Free pages alone are near zero on a healthy, busy computer."""
    if sys.platform.startswith("linux"):
        available = re.search(r"(?m)^MemAvailable:\s*([0-9]+) kB$", Path("/proc/meminfo").read_text(encoding="ascii"))
        if available:
            return int(available[1]) // 1024
    if sys.platform == "darwin":
        info = subprocess.run(
            ["/usr/bin/vm_stat"], env={"LC_ALL": "C"}, timeout=2,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout
        size = re.search(r"page size of ([0-9]+) bytes", info)
        pages = re.findall(r"(?m)^Pages (?:free|inactive|speculative):\s*([0-9]+)\.", info)
        if size and len(pages) == 3:
            return int(size[1]) * sum(map(int, pages)) // 2**20
    raise Hold("local_ram_unproven")


class Scratch:
    """Owner-local files for exactly one attempt. Never clear a foreign lock."""

    def __init__(self, cfg, attempt, *, staging_binding=None, allow_legacy=False):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", attempt):
            raise Hold("invalid_attempt")
        self.attempt = attempt
        self.lock = Path(cfg["home"]) / ".swarmarium-launch.lock"
        self.root = Path(cfg["scratch"]) / attempt
        self.workspace = self.root / "workspace"
        self.temporary = self.root / "tmp"
        self.token = self.root / "worker.token"
        self.wrap = self.root / "worker.wrap"
        self.lock_owned = self.root_owned = False
        self.legacy_lock = (self.attempt + "\n").encode("ascii")
        self.lock_payload = self.legacy_lock
        if staging_binding is not None:
            self.lock_payload += ("sqlite-staging-v1:" + staging_binding + "\n").encode("ascii")
        self.allow_legacy = allow_legacy

    def _create_lock(self):
        payload = self.lock_payload
        created = None
        try:
            with open_new_private_file(self.lock) as stream:
                created = os.fstat(stream.fileno())
                write_durable(stream, payload)
        except (OSError, EnrollmentFileError):
            if created is not None:
                # Close the exclusive handle before checking/removing its own
                # incomplete lock. A replacement or foreign contents stay put.
                try:
                    require_private(self.lock)
                    with self.lock.open("rb") as stream:
                        current = os.fstat(stream.fileno())
                        ours = (current.st_nlink == 1 and os.path.samestat(created, current)
                                and payload.startswith(stream.read(len(payload) + 1)))
                    if ours:
                        latest = self.lock.lstat()
                        if (os.path.samestat(current, latest) and latest.st_nlink == 1
                                and latest.st_size == current.st_size and latest.st_mtime_ns == current.st_mtime_ns):
                            self.lock.unlink()
                except (OSError, EnrollmentFileError):
                    pass
            raise
        self.lock_owned = True

    def stage(self, cfg, grant, scope):
        self._create_lock()
        make_private_directory(self.root)
        self.root_owned = True
        make_private_directory(self.workspace)
        make_private_directory(self.temporary)
        from cryptography.fernet import Fernet

        # Use a fresh wrap key for this execution only. The wire format is the
        # existing worker envelope and carries neither builder nor device keys.
        key = Fernet.generate_key()
        payload = wire_json(["worker", cfg["gateway"], grant]).encode("ascii")
        sealed = PREFIX.encode("ascii") + Fernet(key).encrypt(payload) + b"\n"
        for path, value in ((self.wrap, key + b"\n"), (self.token, sealed)):
            with open_new_private_file(path) as stream:
                write_durable(stream, value)
        return {
            "command": cfg["python"],
            "args": ["-I", "-B", "-m", "swarmarium.mcp_server"],
            "enabled": True,
            "required": True,
            "env": {
                "SWARMARIUM_MCP_PROFILE": "execution", "SWARMARIUM_URL": cfg["gateway"],
                "SWARMARIUM_TOKEN_FILE": str(self.token), "SWARMARIUM_WORKER_WRAP_FILE": str(self.wrap),
                "SWARMARIUM_INSTALLATION_ID": scope["installation_id"],
                "SWARMARIUM_PROJECT_ID": scope["project_id"], "SWARMARIUM_ACTOR_ID": scope["actor_id"],
            },
        }

    def _owned_lock(self):
        require_private(self.lock)
        info = self.lock.lstat()
        with self.lock.open("rb") as stream:
            if info.st_nlink != 1 or not os.path.samestat(info, os.fstat(stream.fileno())):
                raise Hold("local_writer_changed")
            content = stream.read(len(self.lock_payload) + 1)
        if content != self.lock_payload:
            if content != self.legacy_lock:
                raise Hold("local_writer_changed")
            if not self.allow_legacy:
                raise Hold("local_cleanup_closure_unproven")
        return info

    def clean(self, *, unlock):
        if not self.lock_owned or (not os.path.lexists(self.lock) and not os.path.lexists(self.root)):
            return True
        lock_info = self._owned_lock()
        if self.root_owned and os.path.lexists(self.root):
            require_private(self.root, directory=True)
            expected_files = {self.token, self.wrap}
            expected_dirs = {self.workspace, self.temporary}
            entries = list(self.root.iterdir())
            for path in entries:
                if path in expected_files:
                    require_private(path)
                    if path.lstat().st_nlink != 1:
                        return False
                elif path in expected_dirs:
                    require_private(path, directory=True)
                    if any(path.iterdir()):
                        return False
                else:
                    return False
            if not os.path.samestat(lock_info, self._owned_lock()):
                raise Hold("local_writer_changed")
            for path in entries:
                if path in expected_dirs:
                    path.rmdir()
                else:
                    path.unlink()
            self.root.rmdir()
        if unlock:
            if not os.path.samestat(lock_info, self._owned_lock()):
                raise Hold("local_writer_changed")
            self.lock.unlink()
        return True


def _check_policy(candidate, cfg):
    policy = candidate["policy"] or {}
    if (candidate["request"]["model"] != cfg["model"] or policy.get("account") != cfg["account"]
            or policy.get("daemon") != cfg["daemon"] or policy.get("profile") != cfg["profile"]
            or policy.get("workspace") != cfg["workspace"] or policy.get("generation") != cfg["generation"]
            or policy.get("unit") != "requests" or policy.get("max_turns", 0) < 1
            or policy.get("tools") != list(authority.EXECUTION)):
        raise Hold("approval_registration_mismatch")
    return policy


def _unchanged(path, cfg):
    current = hashlib.sha256(wire_json(read_private_json(path)).encode("ascii")).hexdigest()
    if current != cfg["generation"] or cfg["expires_at_ms"] <= now_ms():
        raise Hold("local_registration_changed")
    if cfg["daemon"] == _DAEMON:
        config = Path(cfg["config_path"])
        require_private(config)
        if _digest(config) != cfg["config_sha256"]:
            raise Hold("local_registration_changed")


def _authority_guard(store, launch_id, attempt_id, thread_id, cfg, path):
    _unchanged(path, cfg)
    return authority.authorize_runtime(store, launch_id, attempt_id, thread_id)


def _track_turn(store, launch, native, delivery_id, turn_id, deadline, cfg, path):
    args = store, launch["launch_id"], launch["attempt_id"], native.thread_id
    interrupted = False
    # Reserve time before the hard transport horizon for a verified stop attempt.
    stop_requested_at = deadline - min(2, launch["policy"]["max_seconds"] / 4)
    while time.monotonic() < deadline:
        current = authority.inspect_launch(store, launch["launch_id"])
        stopping = time.monotonic() >= stop_requested_at or current["state"] in {"cancel_requested", "submitted"}
        if not stopping:
            try:
                _authority_guard(*args, cfg, path)
            except _RUNTIME_ERRORS:
                authority.hold(*args[:3])
                stopping = True
        observed_id, activity = native.observe(delivery_id, turn_id)
        if turn_id is None:
            turn_id = observed_id
            authority.record_turn(*args, delivery_id, turn_id)
        if activity != "inProgress":
            return 1
        if stopping and not interrupted:
            native.interrupt(turn_id)
            interrupted = True
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    raise Hold("native_turn_closure_unproven")


def _staging_binding(store, cfg):
    path = Path(store.path)
    if not path.is_absolute():
        return None
    info = path.stat()
    if not info.st_ino:
        return None
    identity = [cfg["generation"], str(path), info.st_dev, info.st_ino]
    return hashlib.sha256(wire_json(identity).encode("ascii")).hexdigest()


def _stage(store, scratch, launch, cfg):
    # The writer lock lasts only through local filesystem work. A competing
    # owner cancellation or recovery cannot overtake a live staging writer.
    with store._transaction(write=True) as conn:
        row = conn.execute(
            "SELECT record FROM launches WHERE launch_id=? AND attempt_id=?",
            (launch["launch_id"], launch["attempt_id"]),
        ).fetchone()
        if row is None or json.loads(row[0])["state"] != "admitted":
            raise Hold("local_staging_inactive")
        return scratch.stage(cfg, launch["token"], launch["me"])


def _platform_hold(cfg, transport_factory):
    if transport_factory is AppServer and (os.name != "posix" or
            cfg["platform"] != ("macos" if sys.platform == "darwin" else sys.platform)):
        return "isolated_stdio_unsupported"


def _run_hold(cfg, transport_factory):
    """The one inference gate, shared by run() and by approval."""
    if not transport_factory.inference_surface_proven:
        return _INFERENCE_HOLD
    if cfg is None:
        return "launcher_registration_required"
    if not cfg["allow_inference"]:
        return "inference_not_allowed_by_owner"


def _thread_profile(cfg, launch):
    return dict(
        installation_id=launch["installation_id"], project_id=launch["project_id"],
        creator_member=cfg["requester"], builder_member=launch["request"]["builder_id"],
        request_owner=cfg["account"], worker_owner=cfg["account"], context_sha256=cfg["generation"],
        configuration_sha256=cfg["generation"], proof_sha256=cfg["generation"], proof_until_ms=cfg["expires_at_ms"],
        model=cfg["model"], harness="codex", mode="configured", required=[],
    )


@contextmanager
def _thread(cfg, on_interaction=None):
    """Connect to the registered thread and prove whose it is. Entering sends no work."""
    if os.name != "posix":
        raise Hold("isolated_stdio_unsupported")

    def verify(init, account, thread):
        check_account(account, cfg)
        return (Path(init["codexHome"]).samefile(cfg["home"]) and Path(thread["cwd"]).samefile(cfg["cwd"])
                and thread["modelProvider"] == "openai")

    command = ["/usr/bin/env", "CODEX_HOME=" + cfg["home"], cfg["cli"], "app-server", "--listen", "stdio://"]
    with desktop_transport.connected(command, thread_id=cfg["thread"], verify_identity=verify) as transport:
        transport.on_interaction = on_interaction
        yield transport


def _host(transport, cfg, profile):
    return ConfiguredThread(
        transport, thread_id=cfg["thread"], observations=lambda *_: [],
        verify=lambda claimed, thread, _: claimed == profile and thread["id"] == cfg["thread"],
    )


def _qualify(transport, cfg):
    """The thread is idle with the approved model, and the owner's billing choice covers a turn."""
    if transport.model != cfg["model"]:
        raise Hold("model_not_approved")
    check_usage(transport._call("account/rateLimits/read"), cfg)


def _check_consent(candidate, cfg):
    """The approval names this registration, and the order comes from the creator this thread serves."""
    if not cfg["allow_inference"]:
        raise Hold("inference_not_allowed_by_owner")
    if candidate is not None:
        _check_policy(candidate, cfg)
        if candidate["requester"] != cfg["requester"]:
            raise Hold("project_environment_required")


def _thread_hold(cfg, candidate=None):
    """Why an approved launch could not run on this thread. Reads the thread and sends nothing."""
    try:
        _check_consent(candidate, cfg)
        with _thread(cfg) as transport:
            _qualify(transport, cfg)
    except Busy as exc:
        # Ordinary use of the thread does not stop an approval. A run refuses until it is idle.
        return None if candidate is not None else str(exc)
    except _RUNTIME_ERRORS as exc:
        return _reason(exc)


def preflight(path, *, transport_factory=AppServer):
    """Say what this launcher can do here, before any approval. Sends no work."""
    cfg = registration(path)
    if cfg["daemon"] == _THREAD:
        return {"run": _thread_hold(cfg) or "available"}
    zero = _platform_hold(cfg, transport_factory)
    return {"zero_turn": zero or "available", "run": _run_hold(cfg, transport_factory) or zero or "available"}


def approval_hold(policy, path=None, *, transport_factory=AppServer, candidate=None):
    """Reason an approved run of this launcher could never execute, or None. Other daemons are unaffected."""
    daemon = policy.get("daemon") if isinstance(policy, dict) else None
    if daemon == _THREAD:
        if path is None:
            return "launcher_registration_required"
        cfg = registration(path)
        if cfg["daemon"] != _THREAD:
            return "approval_registration_mismatch"
        return _thread_hold(cfg, candidate and candidate | {"policy": policy})
    if daemon == _DAEMON:
        return _run_hold(None if path is None else registration(path), transport_factory)


@contextmanager
def _exclusive(path):
    """One run or recovery per registration. The lock ends with its process."""
    with ExitStack() as stack:
        try:
            stack.enter_context(locked_device_key(path))
        except EnrollmentFileError:
            raise Hold("launcher_busy") from None
        yield


def _operate(store, launch, operation, **data):
    """One operation under the launch's own live grant. The bearer never leaves this process."""
    with store._transaction(write=True) as conn:
        actor, me = scoped_grants._grant(store, conn, launch["execution_id"])
        return launch_authority.execution_operation(store, conn, actor, me, operation, data)


def _stay_present(store, launch):
    """Extend the builder's live session while it works, as ordinary workers do. Never revive an ended one."""
    due = """SELECT session_id,capabilities_json FROM worker_sessions
             WHERE agent_id=? AND expires_at_ms>? AND expires_at_ms<?"""
    now, builder = store._now_ms(), launch["request"]["builder_id"]
    with store._transaction() as conn:
        if not conn.execute(due, (builder, now, now + 120_000)).fetchone():
            return
    with store._transaction(write=True) as conn:
        actor, _ = scoped_grants._grant(store, conn, launch["execution_id"])
        row = conn.execute(due, (builder, now, now + 120_000)).fetchone()
        if row:
            store._publish_session(conn, store._project_in_txn(conn), actor, row[0], json.loads(row[1]), now)


def _assignment(store, launch, profile):
    """The exact order text and the context that identifies its one request."""
    with store._transaction() as conn:
        text = order_input(store._load_work_order(conn, launch["request"]["work_order_id"]))
    return text, dict(
        installation_id=launch["installation_id"], project_id=launch["project_id"],
        order=launch["request"]["work_order_id"], attempt=launch["attempt_id"],
        context_sha256=profile["context_sha256"], profile=owner_agent.profile(profile),
        request=str(UUID(launch["delivery_id"])), input_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def _close(store, launch, actual):
    args = store, launch["launch_id"], launch["attempt_id"]
    if launch["thread_id"] is None:
        return authority.abort(*args)["state"]
    return authority.close_launch(*args, launch["thread_id"], actual=actual)["state"]


def _return(store, launch, turn, result, reason):
    """Record the ended turn, submit its answer at most once, and settle one request."""
    authority.record_turn(store, launch["launch_id"], launch["attempt_id"], launch["thread_id"],
                          launch["delivery_id"], turn)
    if result is not None:
        answer, receipt = result
        try:
            _operate(
                store, launch, "submit_work_order", work_order_id=launch["request"]["work_order_id"],
                expected_version=launch["version"], fence_token=launch["fence_token"],
                artifact_ref="inline:launch-result.txt", artifact_sha256=receipt["output_sha256"],
                test_evidence={"text": answer, "receipt": receipt},
            )
        except SwarmariumError as exc:
            live = authority.inspect_launch(store, launch["launch_id"])["state"] == "running"
            if live and store._now_ms() < launch["expires_at_ms"]:
                raise  # Something else is missing, such as the builder's session. --cleanup can still return it.
            reason = _reason(exc)  # Cancelled or expired. The answer stays in the owner's thread.
    return {"state": _close(store, launch, 1), "reason": reason}


def _recover_thread(store, cfg, launch_id, *, refused=False):
    """Settle an interrupted attempt from exact readback. Never sends."""
    launch = authority.inspect_launch(store, launch_id)
    if not launch["attempt_id"] or launch["state"] in {"cancelled", "closed"}:
        return {"state": launch["state"], "reason": "nothing_to_recover"}
    _check_policy(launch, cfg)
    if launch.get("submission"):
        return {"state": _close(store, launch, 1), "reason": "native_activity_closed"}
    if not launch.get("hint_intent"):
        # The send intent is one transaction that a closed launch refuses, so nothing was or can be sent.
        return {"state": _close(store, launch, 0), "reason": "not_sent"}
    profile = _thread_profile(cfg, launch)
    _, context = _assignment(store, launch, profile)
    with _thread(cfg) as transport:
        host = _host(transport, cfg, profile)
        turns = [turn for turn in host._current(profile, None, turns=True)["turns"] if any(
            item.get("type") == "userMessage" and item.get("clientId") == context["request"]
            for item in turn.get("items", []))]
        if refused and not turns:  # Codex answered the send with an error, and its history agrees.
            return {"state": _close(store, launch, 0), "reason": "native_refused"}
        if len(turns) != 1:
            raise Hold("UNCONFIRMED_DELIVERY")
        if turns[0]["status"] not in {"completed", "failed", "interrupted"}:
            raise Hold("TURN_IN_PROGRESS")
        result, reason = None, "native_activity_closed"
        try:
            result = host.reconcile(profile, context, lambda: None, time.monotonic() + 60)
        except SwarmariumError as exc:
            reason = _reason(exc)
            if reason not in {"TURN_UNSUCCESSFUL", "UNCONFIRMED_DELIVERY", "STALE_INPUT"}:
                raise  # Only these say that the exact turn ended without one usable answer.
    return _return(store, launch, canonical_uuid(turns[0]["id"]), result, reason)


def _run_thread(store, path, cfg, launch_id, available_ram, on_interaction):
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] != "approved":
        return {"state": candidate["state"], "reason": "already_handled"}
    _check_consent(candidate, cfg)
    policy, profile = candidate["policy"], _thread_profile(cfg, candidate)
    result, thread_id = None, cfg["thread"]
    with _thread(cfg, on_interaction) as transport:
        host = _host(transport, cfg, profile)
        _qualify(transport, cfg)
        # Nothing before this line changes the approval, so a busy thread can simply be tried again.
        launch = authority.admit(store, launch_id, policy, available_ram_mb=available_ram(), capable=True)
        args = store, launch_id, launch["attempt_id"]
        deadline = time.monotonic() + min(
            policy["max_seconds"], (cfg["expires_at_ms"] - now_ms()) / 1000,
            (launch["expires_at_ms"] - store._now_ms()) / 1000,
        )

        def guard():
            _authority_guard(*args, thread_id, cfg, path)
            _stay_present(store, launch)
            if host.stream is not None and host.stream.turn:
                authority.record_turn(*args, thread_id, launch["delivery_id"], host.stream.turn)

        def start():
            guard()
            authority.begin_hint(*args, thread_id, launch["delivery_id"])

        try:
            authority.begin_dispatch(*args)
            authority.record_thread(*args, thread_id)
            me, empty = _operate(store, launch, "me"), _operate(store, launch, "pickup")
            launch = authority.ready(*args, thread_id, cfg["generation"], me, empty)
            text, context = _assignment(store, launch, profile)
            for stage in ("OBSERVED", "ACKNOWLEDGED"):
                _operate(store, launch, "record_receipt", message_id=launch["delivery_id"], stage=stage)
            transport.worker_window = start, deadline  # The transport's last step before the send.
            result, reason = host.run(profile, context, text, guard, lambda: None, deadline), "native_activity_closed"
        except (*_RUNTIME_ERRORS, KeyboardInterrupt) as exc:
            reason = _reason(exc)
        sent = bool(transport.used)
    launch = authority.inspect_launch(store, launch_id)
    try:
        if not sent:
            return {"state": _close(store, launch, 0), "reason": reason}
        if result is not None:
            return _return(store, launch, result[1]["run"], result, reason)
        return _recover_thread(store, cfg, launch_id, refused=reason in {"native_refused", "writer_conflict"})
    except _RUNTIME_ERRORS as exc:
        # Unsettled on purpose. --cleanup reads the same request back when the thread is reachable.
        return {"state": authority.inspect_launch(store, launch_id)["state"], "reason": _reason(exc)}


def run(store, path, launch_id, *, zero_turn=True, transport_factory=AppServer, available_ram=_ram_mib,
        on_interaction=None):
    """Run an approved attempt once. Restart never re-enters native transport."""
    cfg = registration(path)
    if cfg["daemon"] == _THREAD:
        if zero_turn:
            raise Hold("dedicated_registration_required")
        with _exclusive(path):
            return _run_thread(store, path, cfg, launch_id, available_ram, on_interaction)
    if not zero_turn and (reason := _run_hold(cfg, transport_factory)):
        raise Hold(reason)
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] == "admitted" and candidate["expires_at_ms"] <= store._now_ms():
        _check_policy(candidate, cfg)
        candidate = authority.reconcile_launch(store, launch_id)
        if candidate["state"] == "cancelled":
            return {"state": candidate["state"], "reason": "predispatch_reconciled"}
    if candidate["state"] != "approved":
        return {"state": candidate["state"], "reason": "already_handled"}
    policy = _check_policy(candidate, cfg)
    if reason := _platform_hold(cfg, transport_factory):
        raise Hold(reason)
    staging_binding = _staging_binding(store, cfg)
    launch = authority.admit(store, launch_id, policy, available_ram_mb=available_ram(), capable=True)
    deadline = time.monotonic() + min(
        policy["max_seconds"], (cfg["expires_at_ms"] - now_ms()) / 1000,
        (launch["expires_at_ms"] - store._now_ms()) / 1000,
    )
    attempt_id = launch["attempt_id"]
    args = store, launch_id, attempt_id
    scratch = Scratch(cfg, attempt_id, staging_binding=staging_binding)
    transport = native = None
    process_entered = create_entered = proven_empty = hint_entered = False
    actual = None
    reason = "zero_turn_proven" if zero_turn else "native_activity_closed"
    try:
        mcp = _stage(store, scratch, launch, cfg)
        if registration(path) != cfg:
            raise Hold("local_registration_changed")
        authority.begin_dispatch(*args)
        _authority_guard(*args, None, cfg, path)
        if time.monotonic() >= deadline:
            raise Hold("local_deadline")
        process_entered = True
        transport = transport_factory(
            cfg["cli"], cwd=scratch.workspace, deadline=deadline,
            env={"CODEX_HOME": cfg["home"], "HOME": cfg["home"], "TMPDIR": str(scratch.temporary),
                 "PATH": "/usr/bin:/bin"},
        )
        native = NativeChild(transport, cfg, scratch.workspace)
        native.preflight()
        _authority_guard(*args, None, cfg, path)
        create_entered = True
        started = native.create(mcp)
        authority.record_thread(*args, native.thread_id)
        native.check_start(started)
        native.read(idle=True)
        native.catalog(policy["tools"])
        _authority_guard(*args, native.thread_id, cfg, path)
        me = native.tool("me")
        if wire_json(me) != wire_json(launch["me"]):
            raise Hold("scoped_identity_mismatch")
        _authority_guard(*args, native.thread_id, cfg, path)
        pickup = native.tool("pickup")
        if pickup != {"messages": []}:
            raise Hold("scoped_pickup_not_empty")
        native.read(idle=True)
        proven_empty = True
        _authority_guard(*args, native.thread_id, cfg, path)
        if zero_turn:
            actual = 0
        else:
            native.check_config()
            native.check_account(before_hint=True)
            native.catalog(policy["tools"])
            ready = authority.ready(*args, native.thread_id, cfg["generation"], me, pickup)
            delivery_id = ready["delivery_id"]
            _authority_guard(*args, native.thread_id, cfg, path)
            authority.begin_hint(*args, native.thread_id, delivery_id)
            _authority_guard(*args, native.thread_id, cfg, path)
            native.read(idle=True)
            _authority_guard(*args, native.thread_id, cfg, path)
            hint_entered = True
            try:
                turn_id = native.send_hint(delivery_id)
            except Hold:
                # Only exact native message correlation can recover a lost reply.
                turn_id = None
            if turn_id is not None:
                authority.record_turn(*args, native.thread_id, delivery_id, turn_id)
            actual = _track_turn(store, launch, native, delivery_id, turn_id, deadline, cfg, path)
    except _RUNTIME_ERRORS as exc:
        reason = _reason(exc)
    finally:
        if proven_empty and not hint_entered:
            actual = 0
        hold_before_stop = create_entered and actual is None
        try:
            if hold_before_stop:
                authority.hold(*args)
        finally:
            # Process startup and read-only preflight cannot create a thread.
            # If startup may have entered, require affirmative owned closure
            # before treating a failure before thread/start as zero use.
            stopped = not process_entered
            if not stopped and transport is not None:
                try:
                    stopped = transport.stop() is True
                except (Hold, OSError, subprocess.SubprocessError):
                    stopped = False
        unlock = False
        if not stopped:
            if not hold_before_stop:
                authority.hold(*args)
            reason = "native_writer_closure_unproven"
        elif not create_entered:
            authority.abort(*args)
            unlock = True
        elif actual is not None:
            authority.close_launch(*args, native.thread_id, actual=actual)
            unlock = True
        if stopped:
            with store._transaction(write=True):
                if not scratch.clean(unlock=unlock):
                    reason = "local_scratch_cleanup_pending"
    state = authority.inspect_launch(store, launch_id)["state"]
    return {"state": state, "reason": reason}


def cleanup(store, path, launch_id):
    """Settle an interrupted configured thread, or a dedicated attempt's expired admission and local files."""
    cfg = _registration_file(path)
    if cfg["daemon"] == _THREAD:
        with _exclusive(path):
            return _recover_thread(store, cfg, launch_id)
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] not in {"admitted", "cancelled", "closed"} or not candidate["attempt_id"]:
        raise Hold("local_cleanup_closure_unproven")
    _check_policy(candidate, cfg)
    _private_roots(cfg, path)
    reconciled = False
    if candidate["state"] == "admitted" and candidate["expires_at_ms"] <= store._now_ms():
        candidate = authority.reconcile_launch(store, launch_id)
        reconciled = candidate["state"] == "cancelled"
    dispatched = candidate.get("dispatched") is True
    actual = candidate.get("actual")
    if (type(actual) is not int or actual not in {0, 1}
            or (not dispatched and (actual != 0 or candidate["state"] != "cancelled"
                                   or candidate["thread_id"] is not None or candidate.get("uncertain")))):
        raise Hold("local_cleanup_closure_unproven")
    binding = _staging_binding(store, cfg)
    scratch = Scratch(cfg, candidate["attempt_id"], staging_binding=binding, allow_legacy=dispatched)
    # Serialize with live staging and normal cleanup on this exact authority.
    # Pre-dispatch recovery requires the tag produced by that staging path.
    with store._transaction(write=True):
        if not os.path.lexists(scratch.lock):
            if os.path.lexists(scratch.root):
                raise Hold("local_writer_unproven")
            if reconciled:
                return {"state": candidate["state"], "reason": "predispatch_reconciled"}
            if not dispatched:
                raise Hold("local_cleanup_closure_unproven")
            return {"state": candidate["state"], "reason": "local_scratch_already_clean"}
        if not dispatched and binding is None:
            raise Hold("local_cleanup_closure_unproven")
        scratch.lock_owned = scratch.root_owned = True
        if not scratch.clean(unlock=True):
            return {"state": candidate["state"], "reason": "local_scratch_cleanup_pending"}
    return {"state": candidate["state"], "reason": "local_scratch_cleaned"}


def _ask_owner():
    """Show a pending command or file approval in this terminal and pass on the owner's yes or no."""
    shown, answers = {}, {}
    pending = b""

    def ask(key, record):
        nonlocal pending
        # Read complete lines without waiting for Enter or losing buffered replies.
        # Process input before displaying a new prompt. Never bank answers to unseen prompts.
        if select.select([sys.stdin], [], [], 0)[0]:
            pending += os.read(sys.stdin.fileno(), 4096)
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                choice, _, label = line.decode("utf-8", "replace").strip().partition(" ")
                if label in shown and choice.lower() in ("yes", "no"):
                    answers.setdefault(label, choice.lower() == "yes")
        label = json.dumps(key)
        if shown.get(label) != record:
            answers.pop(label, None)
            shown[label] = record
            how = (f'Type "yes {label}" or "no {label}".' if desktop_transport.decision(record, False)
                   else "This terminal cannot answer it. Cancel the launch to stop.")
            print(f"Your thread asks: {json.dumps(record)}\n{how}", file=sys.stderr, flush=True)
        if label in answers:
            del shown[label]
            return desktop_transport.decision(record, answers.pop(label))
        return None

    return ask


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generation", action="store_true", help="Read local pin only, without starting Codex")
    mode.add_argument("--preflight", action="store_true", help="Report what can run here before approval, without inference")
    mode.add_argument("--zero-turn", action="store_true", help="Prove a dedicated thread's me and empty pickup without opening assignment")
    mode.add_argument("--cleanup", action="store_true", help="Settle an interrupted attempt from readback, or clean settled local files. Never sends")
    mode.add_argument("--run", action="store_true", help="Do the approved work once on the registered thread")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--launch-id")
    args = parser.parse_args(argv)
    try:
        if args.generation:
            print(json.dumps({"generation": registration(args.registration)["generation"]}))
            return 0
        if args.preflight:
            result = preflight(args.registration)
            print(json.dumps(result))
            return 0 if result["run"] == "available" else 1
        if args.db is None or not args.db.is_absolute() or not args.launch_id:
            parser.error("--db ABSOLUTE_PATH and --launch-id are required for a launch")
        require_private(args.db.parent, directory=True)
        require_private(args.db)
        with SqliteStore(args.db, init_schema=False) as store:
            if args.cleanup:
                result = cleanup(store, args.registration, args.launch_id)
            else:
                result = run(store, args.registration, args.launch_id, zero_turn=args.zero_turn,
                             on_interaction=_ask_owner())
        print(json.dumps(result))
        return 0 if result["reason"] in {
            "zero_turn_proven", "native_activity_closed", "local_scratch_cleaned", "local_scratch_already_clean",
            "predispatch_reconciled", "not_sent", "nothing_to_recover",
        } else 1
    except (*_RUNTIME_ERRORS, subprocess.SubprocessError, ImportError, KeyboardInterrupt) as exc:
        print(json.dumps({"state": "blocked", "reason": _reason(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
