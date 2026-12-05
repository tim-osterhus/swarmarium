"""End-to-end native SpacetimeDB v2.17.0 subscription proof driven from pytest.

Invokes `spacetime/client/dist/trace_suite.js` (built strictly on real generated
typed TypeScript bindings in `spacetime/client/src/module_bindings/`) against a
live dedicated `ManagedSpacetimeServer` + `ManagedServer` fixture in split-phase
external mode:
  1. Phase 1 (`--phase pre-restart`):
     - Two-client live `my_events` push (0 loss, 0 duplicates).
     - Same-identity reconnect with explicit `last_seen_seq` cursor across real
       intervening gateway transitions + mandatory snapshot-only negative control.
     - Identity auth & live revocation matrix (authorized / unbound / non-read /
       live-revoked connected & post-reconnect).
     - Commits durable pre-restart transitions and saves an out-of-repo checkpoint.
  2. External persistent restart managed by pytest:
     - Stops BOTH `swarmarium serve` AND `spacetimedb-standalone`.
     - Restarts `spacetimedb-standalone` on the EXACT SAME persisted `--data-dir`
       with ZERO publish commands and ZERO destructive flags.
     - Starts a fresh `swarmarium serve` gateway against the restarted engine.
  3. Phase 2 (`--phase post-restart`):
     - Reconnects the same subscriber identity with its pre-restart cursor,
       proves exact durable replay + subsequent live push, and scrubs the
       out-of-repo checkpoint file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

import pytest

from tests.conftest import REPO_ROOT, ManagedServer
from tests.spacetime_fixture import (
    STDB_TOKEN_ENV,
    ManagedSpacetimeServer,
    new_disposable_db_name,
    redact_secrets,
)

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
NATIVE_EVIDENCE_DIR_ENV = "SWARMARIUM_NATIVE_TRACE_EVIDENCE_DIR"


def _publish_on(
    srv: ManagedSpacetimeServer,
    stdb_instance_factory: Callable[..., ManagedSpacetimeServer],
    db_name: str,
) -> None:
    bundle = stdb_instance_factory.prebuilt_bundle()  # type: ignore[attr-defined]
    if bundle is not None and bundle.is_file():
        srv.publish_module(db_name, js_path=bundle)
    else:
        srv.publish_module(db_name, module_path=stdb_instance_factory.module_dir)  # type: ignore[attr-defined]


def _assert_no_secret_leak(text: str, owner_token: str, label: str) -> None:
    assert owner_token not in text, f"Raw owner token leaked in {label}"
    assert _JWT_RE.search(text) is None, f"Raw JWT token leaked in {label}"


def test_spacetime_native_subscriptions_auth_cursor_revocation_and_restart_e2e(
    stdb_instance_factory: Callable[..., ManagedSpacetimeServer],
    server_factory: Callable[..., ManagedServer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run real generated-binding native trace suite across a real standalone+gateway restart."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node executable not found on PATH; skipping native subscription E2E test")

    client_dir = REPO_ROOT / "spacetime" / "client"
    trace_entry = client_dir / "dist" / "trace_suite.js"
    if not trace_entry.is_file():
        pytest.skip(
            f"Compiled native client trace entrypoint not found at {trace_entry}; "
            "run `npm ci && npm run build` in spacetime/client/."
        )

    stdb = stdb_instance_factory(name="native-sub-e2e")
    db_name = new_disposable_db_name("sw-nsub")
    _publish_on(stdb, stdb_instance_factory, db_name)
    dsn = stdb.dsn_for(db_name)
    assert stdb.owner_token is not None
    owner_token = stdb.owner_token
    monkeypatch.setenv(STDB_TOKEN_ENV, owner_token)

    gw1 = server_factory(dsn, seed_test_actors=False).start()
    gw2: ManagedServer | None = None

    checkpoint_file = stdb.run_dir / "native-restart-checkpoint.json"
    pre_json = stdb.run_dir / "native_trace_pre.json"
    pre_log = stdb.run_dir / "native_trace_pre.log"
    post_json = stdb.run_dir / "native_trace_post.json"
    post_log = stdb.run_dir / "native_trace_post.log"

    sub_env = os.environ.copy()
    sub_env[STDB_TOKEN_ENV] = owner_token
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        sub_env.pop(proxy_var, None)

    try:
        # Phase 1: Core native trace suites (two-client, reconnect+cursor+negative control,
        # identity auth & live revocation matrix) + pre-restart durable transitions.
        pre_cmd = [
            node_bin,
            str(trace_entry),
            "--managed",
            "false",
            "--phase",
            "pre-restart",
            "--stdb-url",
            stdb.http_url,
            "--stdb-db",
            db_name,
            "--gateway-url",
            gw1.base_url,
            "--checkpoint-file",
            str(checkpoint_file),
            "--out-json",
            str(pre_json),
            "--out-log",
            str(pre_log),
        ]
        pre_proc = subprocess.run(
            pre_cmd,
            cwd=str(client_dir),
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120.0,
            check=False,
        )
        assert pre_proc.returncode == 0, (
            f"Native trace pre-restart failed (rc={pre_proc.returncode}):\n"
            f"stdout={redact_secrets(pre_proc.stdout, [owner_token])}\n"
            f"stderr={redact_secrets(pre_proc.stderr, [owner_token])}"
        )
        assert pre_json.is_file() and pre_log.is_file() and checkpoint_file.is_file()

        pre_json_text = pre_json.read_text(encoding="utf-8")
        pre_log_text = pre_log.read_text(encoding="utf-8")
        _assert_no_secret_leak(pre_proc.stdout, owner_token, "pre-restart stdout")
        _assert_no_secret_leak(pre_proc.stderr, owner_token, "pre-restart stderr")
        _assert_no_secret_leak(pre_json_text, owner_token, "pre-restart JSON")
        _assert_no_secret_leak(pre_log_text, owner_token, "pre-restart log")

        pre_report = json.loads(pre_json_text)
        assert pre_report["passed"] is True
        suites = pre_report["suites"]
        assert suites["two_client_native_trace"]["passed"] is True
        assert suites["same_identity_reconnect_with_cursor"]["passed"] is True
        auth_matrix = suites["identity_auth_and_revocation_matrix"]
        assert auth_matrix["passed"] is True
        assert auth_matrix["unbound_identity"]["total_events_ever_received"] == 0
        assert auth_matrix["mismatched_non_read_actor_identity"]["total_events_ever_received"] == 0
        revoked = auth_matrix["revoked_identity"]
        assert revoked["connected_before_revoke"] is True
        assert revoked["connected_after_eviction"] is True
        assert revoked["connected_after_post_revoke_quiet_window"] is True
        assert revoked["connected_after_reconnect"] is True
        assert revoked["connected_after_post_reconnect_quiet_window"] is True
        assert revoked["post_revoke_connected_new_inserts"] == 0
        assert revoked["post_revoke_reconnected_applied_rows"] == 0
        assert revoked["post_revoke_reconnected_new_inserts"] == 0

        # External persistent restart: stop BOTH gateway #1 AND spacetimedb-standalone,
        # restart standalone on the EXACT SAME persisted data_dir (NO publish, NO delete-data!).
        assert gw1.stop() == 0
        stdb.restart()
        gw2 = server_factory(dsn, seed_test_actors=False).start()

        # Phase 2: Post-restart same-identity cursor replay + subsequent live push.
        post_cmd = [
            node_bin,
            str(trace_entry),
            "--managed",
            "false",
            "--phase",
            "post-restart",
            "--stdb-url",
            stdb.http_url,
            "--stdb-db",
            db_name,
            "--gateway-url",
            gw2.base_url,
            "--checkpoint-file",
            str(checkpoint_file),
            "--out-json",
            str(post_json),
            "--out-log",
            str(post_log),
        ]
        post_proc = subprocess.run(
            post_cmd,
            cwd=str(client_dir),
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120.0,
            check=False,
        )
        assert post_proc.returncode == 0, (
            f"Native trace post-restart failed (rc={post_proc.returncode}):\n"
            f"stdout={redact_secrets(post_proc.stdout, [owner_token])}\n"
            f"stderr={redact_secrets(post_proc.stderr, [owner_token])}"
        )
        assert not checkpoint_file.exists(), "Checkpoint file must be scrubbed after post-restart phase"
        assert post_json.is_file() and post_log.is_file()

        post_json_text = post_json.read_text(encoding="utf-8")
        post_log_text = post_log.read_text(encoding="utf-8")
        _assert_no_secret_leak(post_proc.stdout, owner_token, "post-restart stdout")
        _assert_no_secret_leak(post_proc.stderr, owner_token, "post-restart stderr")
        _assert_no_secret_leak(post_json_text, owner_token, "post-restart JSON")
        _assert_no_secret_leak(post_log_text, owner_token, "post-restart log")

        post_report = json.loads(post_json_text)
        assert post_report["passed"] is True
        restart_suite = post_report["suites"]["persistent_engine_restart_replay"]
        assert restart_suite["passed"] is True

        # Optional: export redacted reports when requested by integration evidence run.
        ev_dir_raw = os.environ.get(NATIVE_EVIDENCE_DIR_ENV, "").strip()
        if ev_dir_raw:
            ev_dir = Path(ev_dir_raw).resolve()
            assert REPO_ROOT.resolve() not in ev_dir.parents and ev_dir != REPO_ROOT.resolve()
            ev_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pre_json, ev_dir / "pytest_native_trace_pre.json")
            shutil.copy2(pre_log, ev_dir / "pytest_native_trace_pre.log")
            shutil.copy2(post_json, ev_dir / "pytest_native_trace_post.json")
            shutil.copy2(post_log, ev_dir / "pytest_native_trace_post.log")
    finally:
        if checkpoint_file.exists():
            try:
                checkpoint_file.unlink()
            except OSError:
                pass
        if gw2 is not None:
            gw2.stop()
        gw1.stop()
