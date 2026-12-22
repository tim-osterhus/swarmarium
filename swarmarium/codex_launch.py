"""Opt-in owner-local dispatch of one isolated Codex app-server child."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import tomllib

from . import orchestration as authority
from .codex_activation import Hold
from .codex_app_server import AppServer, NativeChild, wire_json
from .enrollment_cli import (
    EnrollmentFileError, make_private_directory, open_new_private_file, read_private_json,
    require_private, write_durable,
)
from .models import SwarmariumError
from .peer_secrets import PREFIX
from .store import SqliteStore

_REGISTRATION = {
    "enabled", "allow_inference", "billing", "account", "billing_account", "backend_origin", "plan",
    "platform", "profile", "model", "cli", "cli_sha256", "user_agent", "home", "config_sha256",
    "python", "python_sha256", "scratch", "gateway", "expires_at_ms", "effort",
}
_PAID_PLANS = {"plus", "pro", "prolite", "promax", "team", "business", "enterprise", "edu", "edu_plus", "edu_pro"}
_BACKENDS = {"https://chatgpt.com", "https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/"}
_INFERENCE_HOLD = "native_builtin_tool_isolation_unproven"
_RUNTIME_ERRORS = (Hold, SwarmariumError, EnrollmentFileError, OSError, AttributeError, TypeError, KeyError, ValueError, sqlite3.Error)
_DAEMON = "dedicated-stdio"


def now_ms():
    return time.time_ns() // 1_000_000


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
    for name in ("AGENTS.md", "AGENTS.override.md", "hooks.json", "plugins", "skills"):
        if os.path.lexists(home / name):
            raise Hold("local_home_not_isolated")
    sessions = home / "sessions"
    if os.path.lexists(sessions):
        require_private(sessions, directory=True)
        if any(sessions.iterdir()):
            raise Hold("local_home_not_isolated")
    config = home / "config.toml"
    require_private(config)
    if _digest(config) != cfg["config_sha256"] or config.stat().st_size > 16384:
        raise Hold("local_config_mismatch")
    return config


def _registration_file(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise Hold("local_path_mismatch")
    cfg = read_private_json(path)
    if cfg.get("enabled") is not True:
        raise Hold("disabled")
    if (set(cfg) != _REGISTRATION or type(cfg["allow_inference"]) is not bool
            or type(cfg["expires_at_ms"]) is not int or cfg["expires_at_ms"] <= 0
            or any(not isinstance(cfg[key], str) or not cfg[key].strip() for key in _REGISTRATION
                   - {"enabled", "allow_inference", "expires_at_ms"})):
        raise Hold("invalid_registration")
    return cfg | {"generation": hashlib.sha256(wire_json(cfg).encode("ascii")).hexdigest()}


def registration(path):
    cfg = _registration_file(path)
    if cfg["expires_at_ms"] <= now_ms():
        raise Hold("invalid_registration")
    gateway = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", cfg["gateway"])
    if (not gateway or int(gateway[1]) > 65535 or cfg["plan"] not in _PAID_PLANS
            or cfg["backend_origin"] not in _BACKENDS or cfg["effort"] not in {"low", "medium", "high"}
            or cfg["billing"] != "owner-attested-included-subscription"
            or cfg["platform"] not in {"macos", "linux"}
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", cfg[key])
                   for key in ("model", "profile"))):
        raise Hold("invalid_registration")
    config_path = _paths(cfg, path)
    base_config = {
        "model": cfg["model"], "model_provider": "openai", "model_reasoning_effort": cfg["effort"],
        "approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled",
        "forced_login_method": "chatgpt", "cli_auth_credentials_store": "file",
        "features": {"shell_tool": False},
    }
    if tomllib.loads(config_path.read_text(encoding="utf-8")) != base_config:
        raise Hold("local_config_mismatch")
    return cfg | {"base_config": base_config, "config_path": str(config_path)}


def _ram_mib():
    if sys.platform.startswith("linux"):
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    if sys.platform == "darwin":
        info = subprocess.run(
            ["/usr/bin/vm_stat"], env={"LC_ALL": "C"}, timeout=2,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout
        size = re.search(r"page size of ([0-9]+) bytes", info)
        free = re.search(r"(?m)^Pages free:\s*([0-9]+)\.", info)
        if size and free:
            return int(size[1]) * int(free[1]) // 2**20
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
            or policy.get("daemon") != _DAEMON or policy.get("profile") != cfg["profile"]
            or policy.get("workspace") != cfg["scratch"] or policy.get("generation") != cfg["generation"]
            or policy.get("unit") != "requests" or policy.get("max_turns") != 1
            or policy.get("tools") != list(authority.EXECUTION)):
        raise Hold("approval_registration_mismatch")
    return policy


def _unchanged(path, cfg):
    current = hashlib.sha256(wire_json(read_private_json(path)).encode("ascii")).hexdigest()
    config = Path(cfg["config_path"])
    require_private(config)
    if (current != cfg["generation"] or _digest(config) != cfg["config_sha256"]
            or cfg["expires_at_ms"] <= now_ms()):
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


def run(store, path, launch_id, *, zero_turn=True, transport_factory=AppServer, available_ram=_ram_mib):
    """Run an approved attempt once. Restart never re-enters native transport."""
    cfg = registration(path)
    if not zero_turn and not (cfg["allow_inference"] and transport_factory.inference_surface_proven):
        raise Hold(_INFERENCE_HOLD)
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] == "admitted" and candidate["expires_at_ms"] <= store._now_ms():
        _check_policy(candidate, cfg)
        candidate = authority.reconcile_launch(store, launch_id)
        if candidate["state"] == "cancelled":
            return {"state": candidate["state"], "reason": "predispatch_reconciled"}
    if candidate["state"] != "approved":
        return {"state": candidate["state"], "reason": "already_handled"}
    policy = _check_policy(candidate, cfg)
    if transport_factory is AppServer and (os.name != "posix" or
            cfg["platform"] != ("macos" if sys.platform == "darwin" else sys.platform)):
        raise Hold("isolated_stdio_unsupported")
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
        reason = str(exc) if isinstance(exc, Hold) else "launch_guard_failed"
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
    """Reconcile expired pre-dispatch admission and recover settled local files."""
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] not in {"admitted", "cancelled", "closed"} or not candidate["attempt_id"]:
        raise Hold("local_cleanup_closure_unproven")
    cfg = _registration_file(path)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generation", action="store_true", help="Read local pin only, without starting Codex")
    mode.add_argument("--zero-turn", action="store_true", help="Prove me and empty pickup without opening assignment")
    mode.add_argument("--cleanup", action="store_true", help="Reconcile expired pre-dispatch admission or clean settled local files")
    mode.add_argument("--run", action="store_true", help="Run only after the native tool gate is qualified")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--launch-id")
    args = parser.parse_args(argv)
    try:
        if args.generation:
            print(json.dumps({"generation": registration(args.registration)["generation"]}))
            return 0
        if args.db is None or not args.db.is_absolute() or not args.launch_id:
            parser.error("--db ABSOLUTE_PATH and --launch-id are required for a launch")
        require_private(args.db.parent, directory=True)
        require_private(args.db)
        with SqliteStore(args.db, init_schema=False) as store:
            if args.cleanup:
                result = cleanup(store, args.registration, args.launch_id)
            else:
                result = run(store, args.registration, args.launch_id, zero_turn=args.zero_turn)
        print(json.dumps(result))
        return 0 if result["reason"] in {
            "zero_turn_proven", "native_activity_closed", "local_scratch_cleaned", "local_scratch_already_clean",
            "predispatch_reconciled",
        } else 1
    except (*_RUNTIME_ERRORS, subprocess.SubprocessError, ImportError, KeyboardInterrupt) as exc:
        print(json.dumps({"state": "blocked", "reason": str(exc) if isinstance(exc, Hold) else "launch_guard_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
