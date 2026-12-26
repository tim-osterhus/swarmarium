"""A harness that does its work in a new, confined Windows process for every attempt.

The work: select records from supplied JSON lines, keep the named fields and
replace the redacted ones with labels. The program is fixed and reviewed. An order
supplies data and never code, and its instructions are not even passed on.

The boundary is a Windows app container with no capabilities, inside a one-process
job. If anything it depends on is missing, changed or not demonstrated, the harness
is not ready and refuses work. There is no unconfined fallback.

Results live only in this object, so after a restart `lookup` says UNKNOWN and never
ABSENT. See docs/isolation.md.
"""

from __future__ import annotations

import base64
import json
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import _isolated_worker as programs
from .harness import (EXCHANGE_CAPABILITIES, Capabilities, Check, Job, Lookup, NotSent,
                      Observation, Presence, Progress, Readiness)
from .protocol import OrderSpec, canonical, new_id, sha256_hex

if sys.platform == "win32":
    from . import _isolated_windows as boundary
else:
    boundary = None

KIND = "record-extract"
RESULT_FORMAT = "swarm-record-extract/1"
MAX_INPUT_BYTES = 8 * 1024 * 1024  # names and contents together
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_MEMORY = 512 * 1024 * 1024
MAX_SECONDS = 15
MAX_HELD = 16  # results kept in memory; the oldest go first

# Node's own permission model is a second layer. The container is the boundary.
_NODE = ("--input-type=commonjs", "--max-old-space-size=384")
_WORK = ("--permission", *_NODE, "-e", programs.WORKER)
_CHECK = (*_NODE, "-e", programs.BOUNDARY_CHECK)
_REFUSED = 3  # exit code of a worker that will not do this order, with one of these reasons
_REASONS = {b"bad_inputs", b"bad_request", b"bad_records"}

SOURCES = tuple(Path(__file__).with_name(name) for name in (
    "isolated_harness.py", "_isolated_windows.py", "_isolated_worker.py"))
_SAMPLE = OrderSpec(KIND, "", inputs={
    "request.json": b'{"where":{"s":["x"]},"keep":["n","who"],"redact":["who"]}',
    "records.jsonl": b'{"n":12345678901234567890,"who":"a","s":"x"}\n{"n":2,"s":"y"}\n'})
_SAMPLE_RESULT = "6a56aee58534eb633084a39eddf170183944767ffd0215b1ea8785a3c6fd82d2"


def _digests() -> dict[str, str]:
    """The three source files as they are on disk now."""
    return {path.name: sha256_hex(path.read_bytes()) for path in SOURCES}


try:
    LOADED = _digests()
except OSError:
    LOADED = {}


def installation_digest(node: Path) -> str:
    """One value for the three source files and the Node program. Review them, then
    keep it as the pin. Raises `OSError` if any of them cannot be read."""
    return sha256_hex(canonical(
        {**_digests(), "node": sha256_hex(Path(node).read_bytes())}).encode())


@dataclass
class _Run:
    input_digest: str
    run: str
    progress: Progress = Progress.UNKNOWN  # until it is known how the process ended
    result: bytes | None = None
    failure: str = ""

    @property
    def refs(self) -> dict[str, str]:
        return {"run": self.run, **({"failure": self.failure} if self.failure else {})}


class IsolatedHarness:
    capabilities = Capabilities(start=True, observe=True, autonomous=True)

    def __init__(self, node: Path, *, pin: str):
        """`node` is the full path of node.exe. `pin` is the `installation_digest` the
        owner reviewed. Any other program or source makes the harness not ready."""
        self._node, self._pin = Path(node), pin
        self._runs: dict[str, _Run] = {}

    # --- readiness ---

    def probe(self) -> Readiness:
        """Later checks run Node, so they only follow if the earlier ones passed."""
        checks: list[Check] = []
        for name, check in (("windows", lambda: boundary is not None),
                            ("installation", self._installed), ("boundary", self._bounded),
                            ("known_answer", self._answers)):
            checks.append(Check(name, check()))
            if not checks[-1].ok:
                break
        ready = checks[-1].ok
        return Readiness(tuple(checks), EXCHANGE_CAPABILITIES,
                         EXCHANGE_CAPABILITIES if ready else frozenset(), (
            "Runs one fixed program. No model runs and nobody judges the content.",
            "Windows still lets the process read what every packaged app may read, such as"
            " Windows' own files. Node's permission flag is the only bar to that.",
            "Network refusal was tried on loopback only. For other addresses it rests on Windows'"
            " rule for containers without network capabilities.",
            "Results are held in this process only. A restart leaves a lost answer unknown.",
        ), frozenset({KIND}))

    def _installed(self) -> bool:
        try:
            return (self._node.is_absolute() and _digests() == LOADED
                    and installation_digest(self._node) == self._pin)
        except OSError:
            return False

    def _bounded(self) -> bool:
        """Have a process in the container try to get out, against things that exist."""
        try:
            with socket.create_server(("127.0.0.1", 0)) as listener:
                listener.settimeout(MAX_SECONDS)
                port = listener.getsockname()[1]
                with socket.create_connection(("127.0.0.1", port), MAX_SECONDS):
                    listener.accept()[0].close()  # it can be reached from outside
                ended = self._run(*_CHECK, str(SOURCES[0]), str(port))
                listener.setblocking(False)
                try:
                    listener.accept()[0].close()
                    return False
                except BlockingIOError:
                    pass
            if ended.exit_code != 0:
                return False
            seen = json.loads(ended.output)
            return (seen.pop("environment") == ["SystemRoot"]
                    and seen.pop("network") in ("ETIMEDOUT", "EACCES", "EPERM")
                    and seen == dict.fromkeys(("file", "parent", "program"), "EPERM"))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, boundary.NotRun,
                boundary.Unconfirmed):
            return False

    def _answers(self) -> bool:
        try:
            ended = self._run(*_WORK, packet=_packet(_SAMPLE))
        except (boundary.NotRun, boundary.Unconfirmed):
            return False
        return ended.exit_code == 0 and sha256_hex(ended.output or b"") == _SAMPLE_RESULT

    def _run(self, *arguments: str, packet: bytes = b"") -> boundary.Ended:
        return boundary.run((str(self._node), *arguments), packet, seconds=MAX_SECONDS,
                            memory=MAX_MEMORY, max_output=MAX_RESULT_BYTES)

    # --- one attempt ---

    def start(self, job: Job) -> Mapping[str, str]:
        """Run to the end, which `MAX_SECONDS` bounds. A run that ends badly was still
        sent, so it is reported by `observe` as failed and never as `NotSent`."""
        run = self._runs.get(job.attempt_id)
        if run is None:
            refusal = self._refusal(job.spec)
            if refusal:
                raise NotSent(refusal)
            run = self._runs[job.attempt_id] = _Run(job.spec.digest, new_id())
            if len(self._runs) > MAX_HELD:
                del self._runs[next(iter(self._runs))]
            try:
                ended = self._run(*_WORK, packet=_packet(job.spec))
            except boundary.NotRun as exc:
                del self._runs[job.attempt_id]
                raise NotSent(str(exc)) from exc
            _conclude(run, ended)
        elif run.input_digest != job.spec.digest:
            raise ValueError("this attempt already ran on a different order")
        elif run.progress is Progress.UNKNOWN:
            raise RuntimeError("this attempt may have run, and how it ended is not known")
        return run.refs

    def _refusal(self, spec: OrderSpec) -> str | None:
        if spec.kind != KIND:
            return "unsupported_kind"
        if not set(spec.needs) <= EXCHANGE_CAPABILITIES:
            return "unsupported_needs"
        if MAX_INPUT_BYTES < sum(len(name) + len(content)
                                 for name, content in spec.inputs.items()):
            return "too_large"
        # It may have changed since the runner looked. The container itself is checked
        # again as this attempt's own process is created.
        if boundary is None or not self._installed():
            return "not_ready"
        return None

    def _find(self, job: Job) -> _Run | None:
        run = self._runs.get(job.attempt_id)
        if run is None or run.input_digest != job.spec.digest or (
                run.progress is Progress.UNKNOWN or job.refs.get("run", run.run) != run.run):
            return None
        return run

    def lookup(self, job: Job) -> Lookup:
        run = self._find(job)
        if run is None:
            return Lookup(Presence.UNKNOWN, detail="no account of it here; it may have run")
        return Lookup(Presence.FOUND, run.refs)

    def observe(self, job: Job) -> Observation:
        run = self._find(job)
        if run is None:
            return Observation(Progress.UNKNOWN, detail="result not held by this process")
        return Observation(run.progress, run.result, refs=run.refs, detail=run.failure)

    def withdraw(self, job: Job) -> str:
        """`start` returns only once the process has gone, so there is nothing to stop."""
        return "already_ended" if self._find(job) else "unknown_if_run"


def _packet(spec: OrderSpec) -> bytes:
    """Everything the worker is told."""
    return json.dumps({"input_digest": spec.digest, "inputs": {
        name: base64.b64encode(content).decode("ascii")
        for name, content in spec.inputs.items()}}).encode("ascii")


def _conclude(run: _Run, ended: boundary.Ended) -> None:
    start = f'{{"format":"{RESULT_FORMAT}","input_digest":"{run.input_digest}",'.encode("ascii")
    if ended.exit_code is None:
        run.failure = "time_limit"
    elif ended.output is None:
        run.failure = "result_too_large"
    elif ended.exit_code == _REFUSED and ended.output in _REASONS:
        run.failure = ended.output.decode("ascii")
    elif ended.exit_code != 0 or not ended.output.startswith(start):
        run.failure = "worker_failed"
    else:
        run.result = ended.output
    run.progress = Progress.FAILED if run.failure else Progress.RESULT
