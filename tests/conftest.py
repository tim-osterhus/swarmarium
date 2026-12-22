"""Shared pytest fixtures for Swarmarium core protocol tests.

Provides:
- Parametrized `backend_dsn` over ["sqlite", "postgres", "spacetimedb"] with:
  * isolated SQLite files under `tmp_path`,
  * isolated disposable PostgreSQL schema lifecycle driven by `SWARMARIUM_TEST_PG_DSN`,
  * isolated live SpacetimeDB v2.17.0 standalone databases with per-run CLI config
    and ephemeral owner identity strictly outside the repository.
- Parametrized `sql_backend_dsn` over ["sqlite", "postgres"] for SQL-whitebox
  tests (`FakeClock`, SQLite/PG internal transaction & `pg_locks` hooks).
- Dedicated `stdb_instance_factory` for full engine stop/restart, cold backup/restore,
  and native subscription end-to-end tests.
- Deterministic `FakeClock` for server-time lease expiry SQL store tests.
- Portable real-subprocess CLI runner (`run_cli`, `run_cli_json`) and
  `ManagedServer` supporting clean stop/restart on both Windows and Linux.
"""

from __future__ import annotations

import importlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from tests.spacetime_fixture import (
    STDB_ENABLED_ENV,
    STDB_TOKEN_ENV,
    LoopbackPortPool,
    ManagedSpacetimeServer,
    SpacetimeBinaries,
    build_module_bundle,
    create_default_port_pool,
    default_module_path,
    find_prebuilt_module_bundle,
    new_disposable_db_name,
    redact_secrets,
    resolve_runtime_root,
    resolve_stdb_binaries,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_DSN_ENV = "SWARMARIUM_TEST_PG_DSN"
_SCHEMA_RE = re.compile(r"^swarmarium_test_[0-9a-f]{12}$")


class FakeClock:
    """Thread-safe injectable UTC epoch-millisecond clock for store tests."""

    def __init__(self, initial_ms: int = 1_700_000_000_000) -> None:
        self._lock = threading.Lock()
        self._now_ms = int(initial_ms)

    def __call__(self) -> int:
        with self._lock:
            return self._now_ms

    def set(self, ms: int) -> int:
        with self._lock:
            self._now_ms = int(ms)
            return self._now_ms

    def advance(self, delta_ms: int) -> int:
        with self._lock:
            self._now_ms += int(delta_ms)
            return self._now_ms


def _validate_schema_name(schema: str) -> str:
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"Unsafe disposable schema name: {schema!r}")
    return schema


def build_schema_scoped_dsn(base_dsn: str, schema: str) -> str:
    """Append `-csearch_path=<schema>` to a PostgreSQL URI preserving params."""
    _validate_schema_name(schema)
    parts = urllib.parse.urlsplit(base_dsn)
    if parts.scheme.lower() not in ("postgresql", "postgres"):
        raise ValueError(
            "SWARMARIUM_TEST_PG_DSN must be a postgresql:// or postgres:// URI "
            f"(got scheme {parts.scheme!r})"
        )
    params = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    updated: list[tuple[str, str]] = []
    merged_options = False
    search_opt = f"-csearch_path={schema}"
    for key, value in params:
        if key == "options" and not merged_options:
            combined = f"{value} {search_opt}".strip()
            updated.append((key, combined))
            merged_options = True
        else:
            updated.append((key, value))
    if not merged_options:
        updated.append(("options", search_opt))
    new_query = urllib.parse.urlencode(updated, quote_via=urllib.parse.quote)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
    )


def _import_pg_driver() -> tuple[str, Any] | None:
    for name in ("psycopg", "psycopg2"):
        try:
            mod = importlib.import_module(name)
            return name, mod
        except ImportError:
            continue
    return None


def _execute_pg_ddl(driver_name: str, driver_mod: Any, dsn: str, sql: str) -> None:
    if driver_name == "psycopg":
        conn = driver_mod.connect(dsn, autocommit=True)
    else:
        conn = driver_mod.connect(dsn)
        conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
    finally:
        conn.close()


def _yield_sqlite_or_pg(
    backend: str, tmp_path: Path
) -> Iterator[tuple[str, str]]:
    if backend == "sqlite":
        db_path = tmp_path / f"swarmarium_{uuid.uuid4().hex[:8]}.db"
        yield "sqlite", str(db_path)
        return

    base_dsn = os.environ.get(PG_DSN_ENV, "").strip()
    if not base_dsn:
        pytest.skip(
            f"{PG_DSN_ENV} is not set; live PostgreSQL verification is delegated "
            "to Linux/Alpha Cloud (local PostgresStore mock/dialect tests still run)."
        )

    driver = _import_pg_driver()
    if driver is None:
        pytest.skip(
            "Neither psycopg nor psycopg2 is installed locally; live PostgreSQL "
            "verification requires a PostgreSQL driver (Linux/Alpha Cloud)."
        )

    driver_name, driver_mod = driver
    schema = _validate_schema_name(f"swarmarium_test_{uuid.uuid4().hex[:12]}")
    scoped_dsn = build_schema_scoped_dsn(base_dsn, schema)

    _execute_pg_ddl(driver_name, driver_mod, base_dsn, f'CREATE SCHEMA "{schema}"')
    try:
        yield "postgres", scoped_dsn
    finally:
        _execute_pg_ddl(
            driver_name,
            driver_mod,
            base_dsn,
            f'DROP SCHEMA IF EXISTS "{schema}" CASCADE',
        )


def _stdb_gateway_available() -> bool:
    """Check whether `open_store('spacetimedb://...', init_schema=False)` is wired."""
    try:
        from swarmarium.store import open_store

        store = open_store("spacetimedb://127.0.0.1:3161/probe-check", init_schema=False)
        store.close()
        return True
    except Exception:
        return False


class LazySpacetimeSession:
    """Lazily starts one isolated persisted SpacetimeDB standalone server per pytest session."""

    def __init__(self, port_pool: LoopbackPortPool) -> None:
        self._port_pool = port_pool
        self._lock = threading.Lock()
        self.binaries: SpacetimeBinaries | None = None
        self.runtime_root: Path | None = None
        self.server: ManagedSpacetimeServer | None = None
        self.module_dir: Path = default_module_path()
        self.prebuilt_bundle: Path | None = None
        self._skip_reason: str | None = None

    def ensure_ready(self) -> tuple[ManagedSpacetimeServer, Path | None]:
        with self._lock:
            if self._skip_reason is not None:
                pytest.skip(self._skip_reason)
            if self.server is not None:
                return self.server, self.prebuilt_bundle

            enabled = os.environ.get(STDB_ENABLED_ENV, "1").strip().lower()
            if enabled in ("0", "false", "no", "off"):
                self._skip_reason = f"{STDB_ENABLED_ENV}={enabled!r}; SpacetimeDB tests skipped."
                pytest.skip(self._skip_reason)

            bins = resolve_stdb_binaries()
            if bins is None:
                self._skip_reason = (
                    "Pinned SpacetimeDB v2.17.0 binaries not found; set SWARMARIUM_STDB_BIN_DIR "
                    "to run live SpacetimeDB tests."
                )
                pytest.skip(self._skip_reason)

            if not (self.module_dir / "package.json").is_file():
                self._skip_reason = (
                    f"SpacetimeDB module not yet present at {self.module_dir}; skipping live STDB tests."
                )
                pytest.skip(self._skip_reason)

            if not _stdb_gateway_available():
                self._skip_reason = (
                    "SpacetimeStore gateway forwarding (`spacetimedb://`) not yet wired in swarmarium.store."
                )
                pytest.skip(self._skip_reason)

            self.binaries = bins
            self.runtime_root = resolve_runtime_root()
            session_dir = self.runtime_root / f"session-{uuid.uuid4().hex[:8]}"
            session_dir.mkdir(parents=True, exist_ok=True)

            bundle = find_prebuilt_module_bundle(self.module_dir)
            if bundle is None:
                bundle = build_module_bundle(bins, self.module_dir, work_dir=session_dir)
            self.prebuilt_bundle = bundle

            port = self._port_pool.acquire()
            srv = ManagedSpacetimeServer(
                binaries=bins,
                run_dir=session_dir / "standalone",
                port=port,
                port_pool=self._port_pool,
            )
            srv.start()
            srv.ensure_owner_identity()
            self.server = srv
            return srv, self.prebuilt_bundle

    def publish_fresh_db(self, prefix: str = "sw-it") -> tuple[ManagedSpacetimeServer, str, str, str]:
        srv, bundle = self.ensure_ready()
        db_name = new_disposable_db_name(prefix)
        if bundle is not None and bundle.is_file():
            srv.publish_module(db_name, js_path=bundle)
        else:
            srv.publish_module(db_name, module_path=self.module_dir)
        assert srv.owner_token is not None
        return srv, db_name, srv.dsn_for(db_name), srv.owner_token

    def close(self) -> None:
        with self._lock:
            if self.server is not None:
                parent_dir = self.server.run_dir.parent
                self.server.cleanup(remove_files=True)
                self.server = None
                try:
                    import shutil

                    if parent_dir.exists() and parent_dir.name.startswith("session-"):
                        shutil.rmtree(parent_dir, ignore_errors=True)
                except Exception:
                    pass


@pytest.fixture(scope="session")
def stdb_port_pool() -> LoopbackPortPool:
    return create_default_port_pool()


@pytest.fixture(scope="session")
def stdb_session(stdb_port_pool: LoopbackPortPool) -> Iterator[LazySpacetimeSession]:
    session = LazySpacetimeSession(stdb_port_pool)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def stdb_fresh_db(
    stdb_session: LazySpacetimeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ManagedSpacetimeServer, str, str, str]:
    """Publish a fresh isolated SpacetimeDB database on the session server."""
    srv, db_name, dsn, owner_token = stdb_session.publish_fresh_db()
    monkeypatch.setenv(STDB_TOKEN_ENV, owner_token)
    return srv, db_name, dsn, owner_token


@pytest.fixture
def stdb_instance_factory(
    stdb_port_pool: LoopbackPortPool,
    stdb_session: LazySpacetimeSession,
) -> Iterator[Callable[..., ManagedSpacetimeServer]]:
    """Create dedicated persisted ManagedSpacetimeServer instances with auto-cleanup."""
    created: list[ManagedSpacetimeServer] = []
    extra_dirs: list[Path] = []

    def _make(
        *,
        name: str = "inst",
        start: bool = True,
        port: int | None = None,
    ) -> ManagedSpacetimeServer:
        # Ensure binaries/module/gateway availability and build once if needed.
        stdb_session.ensure_ready()
        assert stdb_session.binaries is not None
        assert stdb_session.runtime_root is not None
        acquired_port = stdb_port_pool.acquire(preferred=port)
        run_dir = stdb_session.runtime_root / f"{name}-{uuid.uuid4().hex[:8]}"
        srv = ManagedSpacetimeServer(
            binaries=stdb_session.binaries,
            run_dir=run_dir,
            port=acquired_port,
            port_pool=stdb_port_pool,
        )
        created.append(srv)
        if start:
            srv.start()
            srv.ensure_owner_identity()
        return srv

    def _register(srv: ManagedSpacetimeServer, *cleanup_dirs: Path) -> ManagedSpacetimeServer:
        created.append(srv)
        extra_dirs.extend(cleanup_dirs)
        return srv

    _make.register = _register  # type: ignore[attr-defined]
    _make.prebuilt_bundle = lambda: stdb_session.prebuilt_bundle  # type: ignore[attr-defined]
    _make.module_dir = stdb_session.module_dir  # type: ignore[attr-defined]
    _make.port_pool = stdb_port_pool  # type: ignore[attr-defined]

    try:
        yield _make
    finally:
        import shutil

        for srv in reversed(created):
            srv.cleanup(remove_files=True)
        for d in reversed(extra_dirs):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(params=["sqlite", "postgres"])
def sql_backend_dsn(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[str, str]]:
    """Yield `(backend_name, dsn)` for SQLite and PostgreSQL only (SQL-whitebox tests)."""
    yield from _yield_sqlite_or_pg(str(request.param), tmp_path)


@pytest.fixture(params=["sqlite", "postgres", "spacetimedb"])
def backend_dsn(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    stdb_session: LazySpacetimeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, str]]:
    """Yield `(backend_name, dsn)` for SQLite, PostgreSQL, and live SpacetimeDB."""
    backend = str(request.param)
    if backend in ("sqlite", "postgres"):
        yield from _yield_sqlite_or_pg(backend, tmp_path)
        return

    _srv, _db_name, dsn, owner_token = stdb_session.publish_fresh_db()
    monkeypatch.setenv(STDB_TOKEN_ENV, owner_token)
    yield "spacetimedb", dsn


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if root_str not in parts:
            env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}"
    else:
        env["PYTHONPATH"] = root_str
    env["PYTHONUNBUFFERED"] = "1"
    if extra:
        env.update(extra)
    return env


def run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Execute `python -m swarmarium <args>` in a real subprocess."""
    cmd = [sys.executable, "-m", "swarmarium", *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def run_cli_json(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    expect_ok: bool = True,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any], str]:
    """Run CLI and parse strict JSON output from stdout (ok) or stderr (error)."""
    proc = run_cli(args, env=env, timeout=timeout)
    if expect_ok:
        assert proc.returncode == 0, (
            f"CLI failed (rc={proc.returncode}) for {args!r}\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        )
        assert proc.stdout.strip(), f"Expected JSON on stdout for {args!r}"
        data = json.loads(proc.stdout)
        assert isinstance(data, dict)
        return proc.returncode, data, proc.stderr

    assert proc.returncode != 0, (
        f"Expected CLI failure for {args!r}, got rc=0 stdout={proc.stdout!r}"
    )
    raw = proc.stderr.strip() or proc.stdout.strip()
    assert raw, f"Expected JSON error output for {args!r}"
    data = json.loads(raw)
    assert isinstance(data, dict)
    return proc.returncode, data, proc.stderr


@dataclass
class ManagedServer:
    """Real `python -m swarmarium serve` subprocess with portable clean shutdown."""

    dsn: str
    host: str = "127.0.0.1"
    port: int = 0
    seed_test_actors: bool = False
    quiet: bool = True
    startup_timeout: float = 15.0
    env: dict[str, str] | None = None

    proc: subprocess.Popen[str] | None = None
    readiness: dict[str, Any] | None = None
    bound_host: str = ""
    bound_port: int = 0
    base_url: str = ""
    _stderr_lines: list[str] | None = None
    _stderr_thread: threading.Thread | None = None

    def start(self) -> "ManagedServer":
        cmd = [
            sys.executable,
            "-m",
            "swarmarium",
            "serve",
            "--dsn",
            self.dsn,
            "--host",
            self.host,
            "--port",
            str(self.port),
        ]
        if self.seed_test_actors:
            cmd.append("--seed-test-actors")
        if self.quiet:
            cmd.append("--quiet")

        popen_kwargs: dict[str, Any] = {
            "cwd": str(REPO_ROOT),
            "env": _subprocess_env(self.env),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "bufsize": 1,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        self._stderr_lines = []
        self.proc = subprocess.Popen(cmd, **popen_kwargs)

        def _drain_stderr() -> None:
            assert self.proc is not None and self.proc.stderr is not None
            assert self._stderr_lines is not None
            for line in self.proc.stderr:
                self._stderr_lines.append(line)

        self._stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        self._stderr_thread.start()

        line_queue: queue.Queue[str | None] = queue.Queue()

        def _read_first_line() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            line_queue.put(self.proc.stdout.readline())

        reader = threading.Thread(target=_read_first_line, daemon=True)
        reader.start()

        try:
            first_line = line_queue.get(timeout=self.startup_timeout)
        except queue.Empty as exc:
            self.stop()
            stderr_text = redact_secrets("".join(self._stderr_lines or []))
            raise RuntimeError(
                f"Server did not emit readiness line within {self.startup_timeout}s.\n"
                f"stderr={stderr_text!r}"
            ) from exc

        if not first_line:
            rc = self.proc.wait(timeout=5.0)
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=2.0)
            stderr_text = redact_secrets("".join(self._stderr_lines or []))
            raise RuntimeError(
                f"Server exited early (rc={rc}) before readiness.\nstderr={stderr_text!r}"
            )

        payload = json.loads(first_line.strip())
        assert payload.get("status") == "listening", f"Unexpected readiness: {payload!r}"
        self.readiness = payload
        self.bound_host = str(payload["host"])
        self.bound_port = int(payload["port"])
        self.base_url = str(payload["url"]).rstrip("/")

        # Confirm HTTP listener actually serves /v1/health (bypassing any HTTP_PROXY)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 5.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                req = urllib.request.Request(
                    f"{self.base_url}/v1/health",
                    headers={"Connection": "close"},
                )
                with opener.open(req, timeout=2.0) as resp:
                    if resp.status == 200:
                        return self
            except Exception as exc:  # pragma: no cover - startup race guard
                last_err = exc
                time.sleep(0.05)
        self.stop()
        raise RuntimeError(f"Server failed health check at {self.base_url}: {last_err}")

    def stop(self, timeout: float = 5.0) -> int | None:
        if self.proc is None:
            return None
        proc = self.proc
        if proc.poll() is None:
            try:
                if os.name == "nt":
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    proc.send_signal(signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
        rc = proc.returncode
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2.0)
        self.proc = None
        return rc

    def __enter__(self) -> "ManagedServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


@pytest.fixture
def server_factory() -> Iterator[Callable[..., ManagedServer]]:
    """Create and auto-clean ManagedServer instances."""
    created: list[ManagedServer] = []

    def _make(
        dsn: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        seed_test_actors: bool = False,
        quiet: bool = True,
        env: dict[str, str] | None = None,
    ) -> ManagedServer:
        srv = ManagedServer(
            dsn=dsn,
            host=host,
            port=port,
            seed_test_actors=seed_test_actors,
            quiet=quiet,
            env=env,
        )
        created.append(srv)
        return srv

    yield _make

    for srv in reversed(created):
        srv.stop()
