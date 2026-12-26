"""A harness that lists the exact length and SHA-256 of every supplied input.

The provider is the one fixed function `manifest` below, run in this process on
bytes already in memory. No model is involved. Input names are labels: nothing
opens, resolves or joins them. The order's text is never read as instructions.

Results live only in this object. If the process ends before the runner has
journaled a result, nobody can prove whether it was computed, so `lookup` says
UNKNOWN and never ABSENT. See docs/mixed.md.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .harness import (EXCHANGE_CAPABILITIES, Capabilities, Check, Job, Lookup, NotSent,
                      Observation, Presence, Progress, Readiness)
from .protocol import OrderSpec, new_id, sha256_hex

KIND = "manifest"
RESULT_FORMAT = "swarm-manifest/1"
MAX_INPUTS = 1000
MAX_BYTES = 32 * 1024 * 1024  # names and contents together
MAX_HELD = 256  # results kept in memory; the oldest go first

SOURCE = Path(__file__)
_SAMPLE = OrderSpec(KIND, "", inputs={"b/c": b"abc", "a": b""})
_SAMPLE_RESULT = "b338d3cf017690ec57ac31954fb517ef752d14752287e71637e3ed9a3f4b9a20"


def manifest(spec: OrderSpec) -> bytes:
    """The whole operation. Equal orders give equal bytes."""
    return (json.dumps({
        "format": RESULT_FORMAT, "input_digest": spec.digest,
        "inputs": [{"name": name, "bytes": len(content), "sha256": sha256_hex(content)}
                   for name, content in sorted(spec.inputs.items())],
    }, indent=1) + "\n").encode("ascii")


def source_digest() -> str:
    """This file as it is on disk now, or "" if it cannot be read."""
    try:
        return sha256_hex(SOURCE.read_bytes())
    except OSError:
        return ""


LOADED = source_digest()


@dataclass(frozen=True)
class _Run:
    input_digest: str
    run: str
    result: bytes

    @property
    def refs(self) -> dict[str, str]:
        return {"run": self.run}


class ManifestHarness:
    capabilities = Capabilities(start=True, observe=True, autonomous=True)

    def __init__(self, *, pin: str = LOADED):
        """`pin` is the `source_digest()` the owner reviewed. Any other source,
        loaded or on disk, makes the harness not ready."""
        self._pin = pin
        self._runs: dict[str, _Run] = {}

    def probe(self) -> Readiness:
        checks = (
            Check("source", bool(self._pin) and self._pin == LOADED == source_digest()),
            Check("known_answer", sha256_hex(manifest(_SAMPLE)) == _SAMPLE_RESULT),
        )
        ready = all(check.ok for check in checks)
        return Readiness(checks, EXCHANGE_CAPABILITIES,
                         EXCHANGE_CAPABILITIES if ready else frozenset(), (
            "Lengths and SHA-256 only. No model runs and nobody judges the content.",
            "Results are held in this process only. A restart leaves a lost answer unknown.",
            "Work is confined by fixed code, not by an operating system sandbox.",
        ), frozenset({KIND}))

    def start(self, job: Job) -> Mapping[str, str]:
        run = self._runs.get(job.attempt_id)
        if run is None:
            refusal = self._refusal(job.spec)
            if refusal:
                raise NotSent(refusal)
            run = _Run(job.spec.digest, new_id(), manifest(job.spec))
            self._runs[job.attempt_id] = run
            if len(self._runs) > MAX_HELD:
                del self._runs[next(iter(self._runs))]
        elif run.input_digest != job.spec.digest:
            raise ValueError("this attempt already ran on a different order")
        return run.refs

    def _refusal(self, spec: OrderSpec) -> str | None:
        if spec.kind != KIND:
            return "unsupported_kind"
        if not set(spec.needs) <= EXCHANGE_CAPABILITIES:
            return "unsupported_needs"
        if len(spec.inputs) > MAX_INPUTS or MAX_BYTES < sum(
                len(name) + len(content) for name, content in spec.inputs.items()):
            return "too_large"
        if not self.probe().ready:  # it may have changed since the runner looked
            return "not_ready"
        return None

    def _find(self, job: Job) -> _Run | None:
        run = self._runs.get(job.attempt_id)
        if run is None or run.input_digest != job.spec.digest or (
                job.refs.get("run", run.run) != run.run):
            return None
        return run

    def lookup(self, job: Job) -> Lookup:
        run = self._find(job)
        if run is None:
            return Lookup(Presence.UNKNOWN, detail="not held here; an earlier process may have run it")
        return Lookup(Presence.FOUND, run.refs)

    def observe(self, job: Job) -> Observation:
        run = self._find(job)
        if run is None:
            return Observation(Progress.UNKNOWN, detail="result not held by this process")
        return Observation(Progress.RESULT, run.result, refs=run.refs)

    def withdraw(self, job: Job) -> str:
        """`start` computes before it returns, so there is never work to stop."""
        return "already_computed" if self._find(job) else "unknown_if_computed"
