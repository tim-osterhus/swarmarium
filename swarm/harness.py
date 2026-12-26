"""Provider-neutral harness protocol.

A harness turns one journaled job into at most one provider effect, and later
answers questions about it. The runner never branches on which harness it is
using: differences are data (`Readiness`, `Capabilities`) or one of the outcomes
below.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, Mapping, Protocol

from .protocol import OrderSpec

# Every job needs these: read the supplied order, return one result. An order's
# `needs` are in addition to them.
EXCHANGE_CAPABILITIES = frozenset({"packet.read", "result.write"})


class UnsafeInput(ValueError):
    """An input name cannot be written as a file of its own in the destination."""


def check_input_names(names: Iterable[str], destination: str | os.PathLike[str] | None = None
                      ) -> None:
    """Refuse names that this computer could not write below one new folder, each as its own
    file. For use just before writing: a name that never becomes a file needs no check.

    "/" separates folders. Everything else is judged by the current system, so a name can be
    fine on one computer and refused on another. `destination` is where the folder will be,
    and need not exist yet. Names that may be the same file there, such as "a" and "A", are
    tried out in a temporary folder beside it, or in the system's one without a destination.
    """
    names = list(names)
    for name in names:
        if not isinstance(name, str) or not all(map(_is_file_name, name.split("/"))):
            raise UnsafeInput(f"unsafe input name: {name!r}")
    # Folding finds more pairs than any file system does, so it only raises the question.
    folded = [unicodedata.normalize("NFC", name).casefold() for name in names]
    folders = {name[:i] for name in folded for i, c in enumerate(name) if c == "/"}
    if len(set(folded)) < len(names) or not folders.isdisjoint(folded):
        _try_out(names, Path(destination or tempfile.gettempdir()).absolute())


def _is_file_name(part: str) -> bool:
    if part in ("", ".", "..") or "\0" in part:
        return False
    try:
        os.fsencode(part)
    except UnicodeError:
        return False
    if os.name != "nt":
        return True
    if any(c in '\\:*?"<>|' or ord(c) < 32 for c in part):
        return False
    # Windows itself says what it makes of the rest: devices, final dots and spaces.
    path = f"C:\\folder\\{part}"
    return os.path.abspath(path) == path


def _try_out(names: list[str], destination: Path) -> None:
    existing = next((p for p in (destination, *destination.parents) if p.is_dir()), destination)
    with tempfile.TemporaryDirectory(dir=existing, ignore_cleanup_errors=True) as folder:
        for name in names:
            path = Path(folder, name)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except (FileExistsError, NotADirectoryError):
                raise UnsafeInput(f"input is both a file and a folder: {name!r}") from None
            if os.path.lexists(path):
                raise UnsafeInput(f"input has the place of another one: {name!r}")
            path.touch(exist_ok=False)


def encode_spec(spec: OrderSpec) -> bytes:
    """Exact local copy of an order, for the journal."""
    return json.dumps({
        "kind": spec.kind, "instructions": spec.instructions, "acceptance": spec.acceptance,
        "needs": list(spec.needs), "units": spec.units,
        "inputs": {n: base64.b64encode(c).decode("ascii") for n, c in spec.inputs.items()},
    }).encode("utf-8")


def decode_spec(raw: bytes) -> OrderSpec:
    body = json.loads(raw)
    inputs = {n: base64.b64decode(c, validate=True) for n, c in body.pop("inputs").items()}
    return OrderSpec(**body, inputs=inputs)


@dataclass(frozen=True)
class Job:
    """Everything a harness may use. `attempt_id` is journaled before `start` and
    never reused, so it is the harness's idempotency and lookup key. `spec` is the
    complete selected input: a harness must not add context of its own.

    `own_work`: by the hub's account, nobody but the owner of this machine had a part in it.
    False if another person had, and also if that is not known.

    `granted` is the share's grant at worker start only. An empty grant is distinct
    from None for reviews and later observations, which have no worker permit."""

    attempt_id: str
    spec: OrderSpec
    refs: Mapping[str, str] = field(default_factory=dict)
    own_work: bool = False
    granted: frozenset[str] | None = None


class NotSent(Exception):
    """Raised by `start` ONLY when the harness can prove nothing was sent.
    Timeouts, dropped connections and unknown errors must not use this."""


class Presence(Enum):
    FOUND = "found"  # the effect for this attempt exists
    ABSENT = "absent"  # PROOF that it never happened, not merely "not seen"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Lookup:
    presence: Presence
    refs: Mapping[str, str] = field(default_factory=dict)
    detail: str = ""


class Progress(Enum):
    RUNNING = "running"
    RESULT = "result"
    FAILED = "failed"  # the provider ended without a result
    UNKNOWN = "unknown"  # includes a result that fails its correlation checks


@dataclass(frozen=True)
class Observation:
    progress: Progress
    result: bytes | None = None
    units: int | None = None  # measured use, only when the provider reports it
    refs: Mapping[str, str] = field(default_factory=dict)
    detail: str = ""


@dataclass(frozen=True)
class Capabilities:
    """What the adapter can actually do, for display and scheduling."""

    start: bool = False
    attach: bool = False
    observe: bool = False
    steer: bool = False
    interrupt: bool = False
    recover: bool = False
    autonomous: bool = False  # False: a person must move the work along


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class Readiness:
    """The result of a fresh check, never a cached heartbeat.

    `capabilities` is what the worker can be asked to use. `confined` is the
    subset this harness ENFORCES to be limited to the job, including packet and
    result. Leave it empty unless enforcement was demonstrated: another person's
    work is denied without it, and no local setting overrides that.
    `kinds` names the order kinds this harness can carry out. None is any kind.
    """

    checks: tuple[Check, ...]
    capabilities: frozenset[str] = frozenset()
    confined: frozenset[str] = frozenset()
    limits: tuple[str, ...] = ()  # what this check could not establish
    kinds: frozenset[str] | None = None

    @property
    def ready(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)


class Harness(Protocol):
    """One that uses another agent for its owner's own work than for that of others says so
    with `by_owner = True`. Its `probe`, and its `session_of` if it has one, then also take
    `own_work`, with the same meaning as in `Job`. Everything else it learns from the job."""

    capabilities: Capabilities

    def probe(self) -> Readiness:
        """Check the actual account, executable or thread now. No provider work."""

    def start(self, job: Job) -> Mapping[str, str]:
        """Cause one effect and return its identifiers, all kept locally. The
        value under "run" is also reported to the hub, so keep it non-sensitive.
        "session", here or in `observe`, names the provider and session that does the
        work. The hub gets only its `session_mark`, to keep it from reviewing its own work.
        Raise `NotSent` only with proof; any other exception leads to `lookup`."""

    def lookup(self, job: Job) -> Lookup:
        """Report whether `start` took effect. Must never cause an effect."""

    def observe(self, job: Job) -> Observation:
        """Return progress or the exact result bytes. Read-only."""

    def withdraw(self, job: Job) -> str:
        """Idempotent best effort to stop pickup or work. Return a short status
        that does not overstate what stopped."""
