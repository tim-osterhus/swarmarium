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


def _paths(cfg, registration):
    for name in ("cli", "python", "home", "scratch"):
        path = Path(cfg[name])
        if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
            raise Hold("local_path_mismatch")
        if name != "python" and path.resolve(strict=True) != path:
            raise Hold("local_path_mismatch")
    home, scratch = Path(cfg["home"]), Path(cfg["scratch"])
    require_private(home, directory=True)
    require_private(scratch, directory=True)
    if (_same_tree(home, scratch) or home in registration.parents or scratch in registration.parents
            or any(_same_tree(root, Path(cfg[name])) for root in (home, scratch) for name in ("cli", "python"))):
        raise Hold("local_paths_overlap")
    for name in ("cli", "python"):
        path = Path(cfg[name])
        if not path.is_file() or not os.access(path, os.X_OK) or _digest(path) != cfg[name + "_sha256"]:
            raise Hold("local_binary_mismatch")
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


def registration(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise Hold("local_path_mismatch")
    cfg = read_private_json(path)
    if cfg.get("enabled") is not True:
        raise Hold("disabled")
    if (set(cfg) != _REGISTRATION or type(cfg["allow_inference"]) is not bool
            or type(cfg["expires_at_ms"]) is not int or cfg["expires_at_ms"] <= now_ms()
            or any(not isinstance(cfg[key], str) or not cfg[key].strip() for key in _REGISTRATION
                   - {"enabled", "allow_inference", "expires_at_ms"})):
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
    generation = hashlib.sha256(wire_json(cfg).encode("ascii")).hexdigest()
    return cfg | {"generation": generation, "base_config": base_config, "config_path": str(config_path)}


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

    def __init__(self, cfg, attempt):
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

    def stage(self, cfg, grant, scope):
        with open_new_private_file(self.lock) as stream:
            self.lock_owned = True
            write_durable(stream, (self.attempt + "\n").encode("ascii"))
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

    def clean(self, *, unlock):
        clean = True
        if self.root_owned:
            require_private(self.root, directory=True)
            for path in (self.token, self.wrap):
                path.unlink(missing_ok=True)
            for path in (self.workspace, self.temporary, self.root):
                try:
                    path.rmdir()
                except FileNotFoundError:
                    continue
                except OSError:
                    clean = False
        if unlock and self.lock_owned:
            require_private(self.lock)
            if self.lock.read_text(encoding="ascii") != self.attempt + "\n":
                raise Hold("local_writer_changed")
            self.lock.unlink()
        return clean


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


def run(store, path, launch_id, *, zero_turn=True, transport_factory=AppServer, available_ram=_ram_mib):
    """Run an approved attempt once. Restart never re-enters native transport."""
    cfg = registration(path)
    if not zero_turn and not (cfg["allow_inference"] and transport_factory.inference_surface_proven):
        raise Hold(_INFERENCE_HOLD)
    candidate = authority.inspect_launch(store, launch_id)
    if candidate["state"] != "approved":
        return {"state": candidate["state"], "reason": "already_handled"}
    policy = _check_policy(candidate, cfg)
    if transport_factory is AppServer and (os.name != "posix" or
            cfg["platform"] != ("macos" if sys.platform == "darwin" else sys.platform)):
        raise Hold("isolated_stdio_unsupported")
    launch = authority.admit(store, launch_id, policy, available_ram_mb=available_ram(), capable=True)
    deadline = time.monotonic() + min(
        policy["max_seconds"], (cfg["expires_at_ms"] - now_ms()) / 1000,
        (launch["expires_at_ms"] - store._now_ms()) / 1000,
    )
    attempt_id = launch["attempt_id"]
    args = store, launch_id, attempt_id
    scratch = Scratch(cfg, attempt_id)
    transport = native = None
    entered = proven_empty = hint_entered = False
    actual = None
    reason = "zero_turn_proven" if zero_turn else "native_activity_closed"
    try:
        mcp = scratch.stage(cfg, launch["token"], launch["me"])
        if registration(path) != cfg:
            raise Hold("local_registration_changed")
        authority.begin_dispatch(*args)
        _authority_guard(*args, None, cfg, path)
        if time.monotonic() >= deadline:
            raise Hold("local_deadline")
        entered = True
        transport = transport_factory(
            cfg["cli"], cwd=scratch.workspace, deadline=deadline,
            env={"CODEX_HOME": cfg["home"], "HOME": cfg["home"], "TMPDIR": str(scratch.temporary),
                 "PATH": "/usr/bin:/bin"},
        )
        native = NativeChild(transport, cfg, scratch.workspace)
        native.preflight()
        _authority_guard(*args, None, cfg, path)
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
        # Even a local interrupt must revoke the attempt or leave a durable
        # dispatch hold. Never infer a retry right from missing native replies.
        if not entered:
            authority.abort(*args)
            stopped = True
            unlock = True
        else:
            if reason != "zero_turn_proven" and proven_empty and not hint_entered:
                actual = 0
            try:
                if actual is None:
                    authority.hold(*args)
            finally:
                try:
                    stopped = transport is not None and transport.stop()
                except (OSError, subprocess.SubprocessError):
                    stopped = False
            unlock = stopped and actual is not None
            if unlock:
                authority.close_launch(*args, native.thread_id, actual=actual)
            else:
                authority.hold(*args)
                if actual is not None:
                    reason = "native_writer_closure_unproven"
        if stopped:
            if not scratch.clean(unlock=unlock):
                reason = "local_scratch_cleanup_pending"
    state = authority.inspect_launch(store, launch_id)["state"]
    return {"state": state, "reason": reason}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generation", action="store_true", help="Read local pin only, without starting Codex")
    mode.add_argument("--zero-turn", action="store_true", help="Prove me and empty pickup without opening assignment")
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
            result = run(store, args.registration, args.launch_id, zero_turn=args.zero_turn)
        print(json.dumps(result))
        return 0 if result["reason"] in {"zero_turn_proven", "native_activity_closed"} else 1
    except (*_RUNTIME_ERRORS, subprocess.SubprocessError, ImportError, KeyboardInterrupt) as exc:
        print(json.dumps({"state": "blocked", "reason": str(exc) if isinstance(exc, Hold) else "launch_guard_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
