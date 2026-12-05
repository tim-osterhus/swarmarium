"""Isolated SpacetimeDB v2.17.0 standalone & CLI fixture helpers for pytest.

Design invariants:
- Uses ONLY pinned local SpacetimeDB v2.17.0 binaries (defaulting to
  `F:/swarmarium/spacetime-runtime/engine-2.17.0/` or `SWARMARIUM_STDB_BIN_DIR`).
- Keeps ALL persisted engine data, ephemeral JWT keys, isolated CLI config
  (`--config-path`, `--root-dir`), and engine logs strictly OUTSIDE the git
  repository (defaulting to `<repo-parent>/spacetime-runtime/run-integration/`
  or `SWARMARIUM_STDB_RUNTIME_DIR`).
- NEVER uses the global SpacetimeDB CLI config, default account, or Maincloud.
- NEVER passes destructive publish flags (`--delete-data`, `-c`, `--clear-database`)
  against persisted data.
- Redacts all minted JWTs / bearer tokens from errors and log helpers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

STDB_BIN_DIR_ENV = "SWARMARIUM_STDB_BIN_DIR"
STDB_CLI_ENV = "SWARMARIUM_STDB_CLI"
STDB_STANDALONE_ENV = "SWARMARIUM_STDB_STANDALONE"
STDB_RUNTIME_DIR_ENV = "SWARMARIUM_STDB_RUNTIME_DIR"
STDB_PORT_START_ENV = "SWARMARIUM_STDB_PORT_START"
STDB_PORT_END_ENV = "SWARMARIUM_STDB_PORT_END"
STDB_TOKEN_ENV = "SWARMARIUM_SPACETIME_TOKEN"
STDB_ENABLED_ENV = "SWARMARIUM_TEST_STDB"

DEFAULT_PORT_START = 3161
DEFAULT_PORT_END = 3179

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s\"']+)")
_DESTRUCTIVE_FLAGS = frozenset({"-c", "--delete-data", "--clear-database"})


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub exact secret values, Bearer tokens, and JWT strings from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 8:
            out = out.replace(secret, "[REDACTED]")
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


@dataclass(frozen=True)
class SpacetimeBinaries:
    cli_path: Path
    standalone_path: Path


@dataclass(frozen=True)
class StopResult:
    """Honest record of how `ManagedSpacetimeServer.stop()` terminated the engine."""

    platform: str
    method: str
    escalated_to_kill: bool
    returncode: int | None
    process_stopped: bool


def resolve_stdb_binaries() -> SpacetimeBinaries | None:
    """Locate pinned local v2.17.0 spacetimedb-cli and spacetimedb-standalone."""
    exe_suffix = ".exe" if os.name == "nt" else ""
    cli_override = os.environ.get(STDB_CLI_ENV, "").strip()
    srv_override = os.environ.get(STDB_STANDALONE_ENV, "").strip()
    if cli_override and srv_override:
        cli_p = Path(cli_override)
        srv_p = Path(srv_override)
        if cli_p.is_file() and srv_p.is_file():
            return SpacetimeBinaries(cli_path=cli_p, standalone_path=srv_p)
        return None

    candidate_dirs: list[Path] = []
    env_dir = os.environ.get(STDB_BIN_DIR_ENV, "").strip()
    if env_dir:
        candidate_dirs.append(Path(env_dir))
    candidate_dirs.append(REPO_ROOT.parent / "spacetime-runtime" / "engine-2.17.0")
    if os.name == "nt":
        candidate_dirs.append(Path("F:/swarmarium/spacetime-runtime/engine-2.17.0"))

    for directory in candidate_dirs:
        cli_p = directory / f"spacetimedb-cli{exe_suffix}"
        srv_p = directory / f"spacetimedb-standalone{exe_suffix}"
        if cli_p.is_file() and srv_p.is_file():
            return SpacetimeBinaries(cli_path=cli_p, standalone_path=srv_p)
    return None


def resolve_runtime_root() -> Path:
    """Return isolated runtime root strictly outside the git repository."""
    env_root = os.environ.get(STDB_RUNTIME_DIR_ENV, "").strip()
    if env_root:
        root = Path(env_root).resolve()
    else:
        root = (REPO_ROOT.parent / "spacetime-runtime" / "run-integration").resolve()
    if _is_within(root, REPO_ROOT):
        raise RuntimeError(
            f"Refusing to place SpacetimeDB runtime directory inside source repo: {root}"
        )
    root.mkdir(parents=True, exist_ok=True)
    return root


def default_module_path() -> Path:
    return REPO_ROOT / "spacetime" / "module"


def generate_ephemeral_ec_keypair(priv_path: Path, pub_path: Path) -> None:
    """Generate a disposable P-256 EC PKCS#8 / SPKI PEM keypair portably."""
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)

    node_bin = shutil.which("node")
    if node_bin:
        js = (
            "const fs=require('fs'),crypto=require('crypto');"
            "const {privateKey,publicKey}=crypto.generateKeyPairSync('ec',{"
            "namedCurve:'prime256v1',"
            "publicKeyEncoding:{type:'spki',format:'pem'},"
            "privateKeyEncoding:{type:'pkcs8',format:'pem'}"
            "});"
            "fs.writeFileSync(process.argv[1],privateKey,{mode:0o600});"
            "fs.writeFileSync(process.argv[2],publicKey,{mode:0o644});"
        )
        proc = subprocess.run(
            [node_bin, "-e", js, str(priv_path), str(pub_path)],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0 and priv_path.is_file() and pub_path.is_file():
            return

    openssl_candidates = [shutil.which("openssl")]
    if os.name == "nt":
        openssl_candidates.append(r"C:\Program Files\Git\usr\bin\openssl.exe")
    for cand in openssl_candidates:
        if cand and Path(cand).is_file():
            subprocess.run(
                [
                    cand,
                    "genpkey",
                    "-algorithm",
                    "EC",
                    "-pkeyopt",
                    "ec_paramgen_curve:P-256",
                    "-out",
                    str(priv_path),
                ],
                capture_output=True,
                check=True,
                timeout=15.0,
            )
            subprocess.run(
                [cand, "pkey", "-in", str(priv_path), "-pubout", "-out", str(pub_path)],
                capture_output=True,
                check=True,
                timeout=15.0,
            )
            return

    raise RuntimeError(
        "Unable to generate ephemeral EC P-256 JWT keypair (neither node nor openssl found)"
    )


class LoopbackPortPool:
    """Thread-safe allocator for loopback ports within a bounded range."""

    def __init__(self, start: int = DEFAULT_PORT_START, end: int = DEFAULT_PORT_END) -> None:
        if start <= 0 or end < start or end > 65535:
            raise ValueError(f"Invalid port range: {start}..{end}")
        self._start = start
        self._end = end
        self._lock = threading.Lock()
        self._in_use: set[int] = set()

    @staticmethod
    def _is_port_free(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                return False
            return True

    def acquire(self, preferred: int | None = None) -> int:
        with self._lock:
            if preferred is not None:
                if preferred not in self._in_use and self._is_port_free(preferred):
                    self._in_use.add(preferred)
                    return preferred
            for port in range(self._start, self._end + 1):
                if port in self._in_use:
                    continue
                if self._is_port_free(port):
                    self._in_use.add(port)
                    return port
            raise RuntimeError(
                f"No free loopback port available in range {self._start}..{self._end}"
            )

    def release(self, port: int) -> None:
        with self._lock:
            self._in_use.discard(port)


def create_default_port_pool() -> LoopbackPortPool:
    start = int(os.environ.get(STDB_PORT_START_ENV, str(DEFAULT_PORT_START)))
    end = int(os.environ.get(STDB_PORT_END_ENV, str(DEFAULT_PORT_END)))
    return LoopbackPortPool(start=start, end=end)


def _assert_no_destructive_flags(args: Sequence[str]) -> None:
    for idx, arg in enumerate(args):
        lower = arg.strip().lower()
        if lower in _DESTRUCTIVE_FLAGS or lower.startswith("--delete-data="):
            raise ValueError(
                f"Destructive SpacetimeDB CLI flag forbidden against persisted data: {arg!r}"
            )
        if lower == "clear" and idx > 0 and args[idx - 1].strip().lower() == "server":
            raise ValueError("Destructive `server clear` command is forbidden")


def _loopback_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class ManagedSpacetimeServer:
    """Isolated persisted SpacetimeDB standalone instance with clean restart support."""

    binaries: SpacetimeBinaries
    run_dir: Path
    port: int
    port_pool: LoopbackPortPool | None = None
    host: str = "127.0.0.1"
    startup_timeout: float = 20.0

    proc: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    owner_identity: str | None = None
    owner_token: str | None = field(default=None, repr=False)
    last_stop_result: StopResult | None = None
    _secrets: set[str] = field(default_factory=set, repr=False)
    _generation: int = 0
    _log_handle: object | None = field(default=None, repr=False)
    _port_released: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.run_dir = self.run_dir.resolve()
        if _is_within(self.run_dir, REPO_ROOT):
            raise RuntimeError(f"Runtime dir must be outside repo: {self.run_dir}")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cli_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.cli_root_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if not (self.jwt_priv_key_path.is_file() and self.jwt_pub_key_path.is_file()):
            generate_ephemeral_ec_keypair(self.jwt_priv_key_path, self.jwt_pub_key_path)

    @property
    def data_dir(self) -> Path:
        return self.run_dir / "data"

    @property
    def keys_dir(self) -> Path:
        return self.run_dir / "keys"

    @property
    def jwt_priv_key_path(self) -> Path:
        return self.keys_dir / "jwt-private.pem"

    @property
    def jwt_pub_key_path(self) -> Path:
        return self.keys_dir / "jwt-public.pem"

    @property
    def cli_config_path(self) -> Path:
        return self.run_dir / "cli-config" / "cli.toml"

    @property
    def cli_root_dir(self) -> Path:
        return self.run_dir / "cli-root"

    @property
    def logs_dir(self) -> Path:
        return self.run_dir / "logs"

    @property
    def http_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}"

    def dsn_for(self, db_name: str) -> str:
        return f"spacetimedb://{self.host}:{self.port}/{db_name}"

    def register_secret(self, secret: str) -> None:
        if secret:
            self._secrets.add(secret)

    def redact(self, text: str) -> str:
        return redact_secrets(text, self._secrets)

    def start(self) -> "ManagedSpacetimeServer":
        if self.proc is not None and self.proc.poll() is None:
            return self
        self._generation += 1
        log_path = self.logs_dir / f"standalone-gen{self._generation}.log"
        log_fp = log_path.open("wb")
        self._log_handle = log_fp

        cmd = [
            str(self.binaries.standalone_path),
            "start",
            "--listen-addr",
            f"{self.host}:{self.port}",
            "--data-dir",
            str(self.data_dir),
            "--non-interactive",
            "--jwt-priv-key-path",
            str(self.jwt_priv_key_path),
            "--jwt-pub-key-path",
            str(self.jwt_pub_key_path),
        ]
        popen_kwargs: dict[str, object] = {
            "cwd": str(self.run_dir),
            "stdout": log_fp,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        self.proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]

        opener = _loopback_opener()
        deadline = time.monotonic() + self.startup_timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            rc = self.proc.poll()
            if rc is not None:
                self._close_log()
                excerpt = self._read_log_tail(log_path)
                raise RuntimeError(
                    f"spacetimedb-standalone exited early (rc={rc}) on {self.http_url}.\n"
                    f"log={excerpt}"
                )
            try:
                req = urllib.request.Request(
                    f"{self.http_url}/v1/ping",
                    headers={"Connection": "close"},
                )
                with opener.open(req, timeout=1.0) as resp:
                    if resp.status == 200:
                        return self
            except (OSError, urllib.error.URLError) as exc:
                last_err = exc
                time.sleep(0.1)

        self.stop()
        excerpt = self._read_log_tail(log_path)
        raise RuntimeError(
            f"spacetimedb-standalone did not pass /v1/ping within {self.startup_timeout}s "
            f"at {self.http_url} (last_err={last_err}).\nlog={excerpt}"
        )

    def _close_log(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            try:
                handle.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def _read_log_tail(self, log_path: Path, max_bytes: int = 4096) -> str:
        if not log_path.is_file():
            return ""
        raw = log_path.read_bytes()[-max_bytes:]
        return self.redact(raw.decode("utf-8", errors="replace"))

    def mint_identity(self) -> tuple[str, str]:
        """Mint a fresh disposable SpacetimeDB identity and JWT token via loopback."""
        opener = _loopback_opener()
        req = urllib.request.Request(
            f"{self.http_url}/v1/identity",
            method="POST",
            headers={"Connection": "close"},
        )
        with opener.open(req, timeout=10.0) as resp:
            if resp.status != 200:
                raise RuntimeError(f"POST /v1/identity failed with HTTP {resp.status}")
            payload = json.loads(resp.read().decode("utf-8"))
        identity = str(payload["identity"])
        token = str(payload["token"])
        self.register_secret(token)
        return identity, token

    def run_cli(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float = 90.0,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run pinned spacetimedb-cli strictly against this instance's isolated config."""
        _assert_no_destructive_flags(args)
        cmd = [
            str(self.binaries.cli_path),
            "--config-path",
            str(self.cli_config_path),
            "--root-dir",
            str(self.cli_root_dir),
            *args,
        ]
        env = os.environ.copy()
        env.pop("HTTP_PROXY", None)
        env.pop("HTTPS_PROXY", None)
        env.pop("http_proxy", None)
        env.pop("https_proxy", None)
        proc = subprocess.run(
            cmd,
            cwd=str(cwd or self.run_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if check and proc.returncode != 0:
            safe_args = [self.redact(a) for a in args]
            raise RuntimeError(
                f"spacetimedb-cli failed (rc={proc.returncode}) for args={safe_args!r}\n"
                f"stdout={self.redact(proc.stdout)}\n"
                f"stderr={self.redact(proc.stderr)}"
            )
        return proc

    def ensure_owner_identity(self) -> tuple[str, str]:
        """Mint and bind the disposable owner identity into the isolated CLI config."""
        if self.owner_identity is None or self.owner_token is None:
            identity, token = self.mint_identity()
            self.owner_identity = identity
            self.owner_token = token
        self.register_secret(self.owner_token)
        self.run_cli(
            ["login", "--token", self.owner_token, "--no-browser"],
            timeout=20.0,
            check=True,
        )
        assert self.cli_config_path.is_file()
        return self.owner_identity, self.owner_token

    def publish_module(
        self,
        db_name: str,
        *,
        module_path: Path | None = None,
        js_path: Path | None = None,
        bin_path: Path | None = None,
        timeout: float = 120.0,
    ) -> str:
        """Publish module to a database WITHOUT destructive flags."""
        self.ensure_owner_identity()
        args = [
            "publish",
            db_name,
            "--server",
            self.http_url,
            "--no-config",
            "--yes=skip-login,remote",
        ]
        if js_path is not None:
            args.extend(["--js-path", str(js_path)])
        elif bin_path is not None:
            args.extend(["--bin-path", str(bin_path)])
        else:
            mod_dir = module_path or default_module_path()
            args.extend(["--module-path", str(mod_dir)])

        proc = self.run_cli(args, timeout=timeout, check=True)
        return self.redact(proc.stdout + "\n" + proc.stderr)

    def stop(self, timeout: float = 10.0) -> StopResult:
        """Stop the standalone engine and record the exact termination path.

        Platform behavior:
        - POSIX: sends ``SIGTERM`` first and waits up to ``timeout`` seconds; if
          the process does not exit (or signaling fails), escalates to ``SIGKILL``
          with ``escalated_to_kill=True``.
        - Windows: sends ``CTRL_BREAK_EVENT`` to the child's process group
          (``CREATE_NEW_PROCESS_GROUP``) and waits up to ``timeout`` seconds
          (``spacetimedb-standalone.exe`` exits immediately with
          ``0xC000013A`` / ``STATUS_CONTROL_C_EXIT``); if signaling fails or
          times out, escalates to Win32 ``TerminateProcess`` via
          ``proc.terminate()`` with ``escalated_to_kill=True``.
        """
        plat = "windows" if os.name == "nt" else "posix"
        if self.proc is None:
            self._close_log()
            result = StopResult(
                platform=plat,
                method="not_running",
                escalated_to_kill=False,
                returncode=None,
                process_stopped=True,
            )
            self.last_stop_result = result
            return result

        proc = self.proc
        method = "already_exited"
        escalated = False

        if proc.poll() is None:
            if os.name == "nt":
                signal_sent = False
                try:
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    signal_sent = True
                except Exception:
                    signal_sent = False

                if signal_sent:
                    try:
                        proc.wait(timeout=timeout)
                        method = "ctrl_break"
                    except subprocess.TimeoutExpired:
                        escalated = True
                        method = "terminate_process"
                        proc.terminate()
                        try:
                            proc.wait(timeout=4.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            try:
                                proc.wait(timeout=4.0)
                            except subprocess.TimeoutExpired:
                                pass
                else:
                    escalated = True
                    method = "terminate_process"
                    proc.terminate()
                    try:
                        proc.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=4.0)
                        except subprocess.TimeoutExpired:
                            pass
            else:
                signal_sent = False
                try:
                    proc.send_signal(signal.SIGTERM)
                    signal_sent = True
                except Exception:
                    try:
                        proc.terminate()
                        signal_sent = True
                    except Exception:
                        signal_sent = False

                if signal_sent:
                    try:
                        proc.wait(timeout=timeout)
                        method = "sigterm"
                    except subprocess.TimeoutExpired:
                        escalated = True
                        method = "sigkill"
                        proc.kill()
                        try:
                            proc.wait(timeout=4.0)
                        except subprocess.TimeoutExpired:
                            pass
                else:
                    escalated = True
                    method = "sigkill"
                    proc.kill()
                    try:
                        proc.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        pass

        rc = proc.returncode
        stopped = proc.poll() is not None
        self.proc = None
        self._close_log()
        result = StopResult(
            platform=plat,
            method=method,
            escalated_to_kill=escalated,
            returncode=rc,
            process_stopped=stopped,
        )
        self.last_stop_result = result
        return result

    def restart(self, *, port: int | None = None) -> "ManagedSpacetimeServer":
        """Stop standalone cleanly and restart on the SAME persisted data dir without publishing."""
        if self.proc is not None:
            self.stop()
        if port is not None and port != self.port:
            if self.port_pool is not None and not self._port_released:
                self.port_pool.release(self.port)
            self.port = port
        # Wait briefly on Windows for TCP socket cleanup before re-binding same port.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if LoopbackPortPool._is_port_free(self.port):
                break
            time.sleep(0.05)
        return self.start()

    def cold_backup_to(self, backup_dir: Path) -> dict[str, int]:
        """Take an offline cold copy of persisted data_dir + keys_dir (must be stopped)."""
        if self.proc is not None and self.proc.poll() is None:
            raise RuntimeError("cold_backup_to requires the standalone server to be stopped first")
        backup_dir = backup_dir.resolve()
        if _is_within(backup_dir, REPO_ROOT):
            raise RuntimeError(f"Backup dir must be outside repo: {backup_dir}")
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.data_dir, backup_dir / "data")
        shutil.copytree(self.keys_dir, backup_dir / "keys")

        files = [p for p in backup_dir.rglob("*") if p.is_file()]
        total_bytes = sum(p.stat().st_size for p in files)
        return {"file_count": len(files), "total_bytes": total_bytes}

    def restore_from_cold_backup(
        self,
        backup_dir: Path,
        restore_run_dir: Path,
        *,
        port: int,
        port_pool: LoopbackPortPool | None = None,
    ) -> "ManagedSpacetimeServer":
        """Restore a cold backup into a fresh runtime dir and start WITHOUT re-publishing."""
        restore_run_dir = restore_run_dir.resolve()
        if _is_within(restore_run_dir, REPO_ROOT):
            raise RuntimeError(f"Restore dir must be outside repo: {restore_run_dir}")
        if restore_run_dir.exists():
            shutil.rmtree(restore_run_dir)
        restore_run_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(backup_dir / "data", restore_run_dir / "data")
        shutil.copytree(backup_dir / "keys", restore_run_dir / "keys")

        restored = ManagedSpacetimeServer(
            binaries=self.binaries,
            run_dir=restore_run_dir,
            port=port,
            port_pool=port_pool,
            host=self.host,
            owner_identity=self.owner_identity,
            owner_token=self.owner_token,
        )
        for sec in self._secrets:
            restored.register_secret(sec)
        restored.start()
        if restored.owner_token is not None:
            restored.ensure_owner_identity()
        return restored

    def cleanup(self, *, remove_files: bool = True) -> None:
        self.stop()
        if self.port_pool is not None and not self._port_released:
            self.port_pool.release(self.port)
            self._port_released = True
        if remove_files and self.run_dir.exists():
            for _ in range(5):
                try:
                    shutil.rmtree(self.run_dir)
                    break
                except OSError:
                    time.sleep(0.1)


def find_prebuilt_module_bundle(module_dir: Path) -> Path | None:
    """Return pre-built JS module bundle if present (avoids rebuilding per DB)."""
    candidates = (
        module_dir / "dist" / "index.js",
        module_dir / "dist" / "bundle.js",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def build_module_bundle(
    binaries: SpacetimeBinaries,
    module_dir: Path,
    *,
    work_dir: Path,
    timeout: float = 180.0,
) -> Path | None:
    """Run `spacetimedb-cli build` with isolated CLI config and return bundle path if created."""
    cfg_dir = work_dir / f"build-cfg-{uuid.uuid4().hex[:8]}"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(binaries.cli_path),
        "--config-path",
        str(cfg_dir / "cli.toml"),
        "--root-dir",
        str(cfg_dir / "root"),
        "build",
        "--module-path",
        str(module_dir),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    try:
        shutil.rmtree(cfg_dir, ignore_errors=True)
    except Exception:
        pass
    if proc.returncode != 0:
        raise RuntimeError(
            f"spacetimedb-cli build failed (rc={proc.returncode}):\n"
            f"stdout={redact_secrets(proc.stdout)}\n"
            f"stderr={redact_secrets(proc.stderr)}"
        )
    return find_prebuilt_module_bundle(module_dir)


def new_disposable_db_name(prefix: str = "sw-it") -> str:
    """Generate a valid SpacetimeDB database name (`/^[a-z0-9]+(-[a-z0-9]+)*$/`)."""
    clean_prefix = re.sub(r"[^a-z0-9-]+", "-", prefix.lower()).strip("-") or "sw-it"
    return f"{clean_prefix}-{uuid.uuid4().hex[:10]}"
