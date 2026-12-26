"""Types shared by the hub and everything that talks to it. No behaviour, no storage."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Mapping, Protocol

Outcome = Literal["unbegun", "unsent", "sent", "uncertain", "finished", "failed"]
Verdict = Literal["approved", "changes"]
Decision = Literal["approved", "declined"]

ROLES = frozenset({"owner", "participant", "creator", "worker", "reviewer"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_VALID_FOR = 7200.0  # seconds that a worker's report may count as current


class SwarmError(Exception):
    """Base error. `code` is stable and safe to branch on; the message is for people."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class Invalid(SwarmError, ValueError):
    """The arguments are malformed."""


class Denied(SwarmError):
    """The caller is not permitted to do this now."""


class NotFound(SwarmError):
    """It does not exist, or the caller may not know that it does."""


class Conflict(SwarmError):
    """The request contradicts something already recorded."""


class Stale(Conflict):
    """The request names a revision that has been superseded."""


def new_id() -> str:
    return secrets.token_hex(16)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def canonical(value: Any) -> str:
    """One spelling per JSON value, so equal requests have equal fingerprints."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise Invalid("not_json", str(error)) from None


def session_mark(attempt_id: str, session: str) -> str:
    """Says which session worked on an attempt, but only to somebody who knows that session.
    The same session has another mark for each attempt, so marks cannot be linked either."""
    return sha256_hex(canonical(["swarm.session/1", attempt_id, session]).encode())


def check_id(value: str, what: str = "id") -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise Invalid("bad_id", f"{what} must be 1-128 letters, digits or . _ : @ -")
    return value


def check_digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise Invalid("bad_digest", "expected 64 lowercase hex characters")
    return value


def check_secret(value: str) -> str:
    if not isinstance(value, str) or len(value) < 32:
        raise Invalid("weak_secret", "use new_token()")
    return value


def check_count(value: int | None, what: str) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value < 2**63):
        raise Invalid("bad_count", f"{what} must be a non-negative integer or None")
    return value


def check_text(value: str, what: str) -> str:
    if not isinstance(value, str):
        raise Invalid("bad_text", f"{what} must be a string")
    return value


def _names(values: Any, what: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise Invalid("bad_names", f"{what} must be a sequence of names, not one string")
    return tuple(sorted({check_id(value, what) for value in values}))


def _time(value: float | None, what: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 1e12:
        raise Invalid("bad_time", f"{what} must be a non-negative number of seconds or None")
    return float(value)


# What people submit


@dataclass(frozen=True, slots=True)
class OrderSpec:
    """Everything a worker is asked to do. `digest` covers every field."""

    kind: str
    instructions: str
    acceptance: str = ""
    inputs: Mapping[str, bytes] = field(default_factory=dict)
    needs: tuple[str, ...] = ()
    units: int | None = None

    def __post_init__(self) -> None:
        check_id(self.kind, "kind")
        check_text(self.instructions, "instructions")
        check_text(self.acceptance, "acceptance")
        check_count(self.units, "units")
        for name, content in self.inputs.items():
            if not isinstance(name, str) or not name or not isinstance(content, bytes):
                raise Invalid("bad_input", "inputs map non-empty names to bytes")
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))
        object.__setattr__(self, "needs", _names(self.needs, "needs"))

    def manifest(self) -> str:
        return canonical(
            {
                "v": "swarm.order/1",
                "kind": self.kind,
                "instructions": self.instructions,
                "acceptance": self.acceptance,
                "inputs": {name: sha256_hex(content) for name, content in self.inputs.items()},
                "needs": self.needs,
                "units": self.units,
            }
        )

    @property
    def digest(self) -> str:
        return sha256_hex(self.manifest().encode())


@dataclass(frozen=True, slots=True)
class Terms:
    """What one side of a share allows. Limits are off unless set."""

    kinds: tuple[str, ...] | None = None
    capabilities: tuple[str, ...] = ()
    expires_at: float | None = None
    max_attempts: int | None = None
    max_open: int | None = None
    max_units: int | None = None

    def __post_init__(self) -> None:
        if self.kinds is not None:
            object.__setattr__(self, "kinds", _names(self.kinds, "kinds"))
        object.__setattr__(self, "capabilities", _names(self.capabilities, "capabilities"))
        object.__setattr__(self, "expires_at", _time(self.expires_at, "expires_at"))
        for name in ("max_attempts", "max_open", "max_units"):
            check_count(getattr(self, name), name)


@dataclass(frozen=True, slots=True)
class Policy:
    """The owner's standing rules for the whole project."""

    kinds: tuple[str, ...] | None = None
    begin_within: float | None = None
    separate_principals: bool = False

    def __post_init__(self) -> None:
        if self.kinds is not None:
            object.__setattr__(self, "kinds", _names(self.kinds, "kinds"))
        object.__setattr__(self, "begin_within", _time(self.begin_within, "begin_within"))
        if type(self.separate_principals) is not bool:
            raise Invalid("bad_flag", "separate_principals must be true or false")


@dataclass(frozen=True, slots=True)
class AgentWork:
    """What a worker says of itself about one of its shares, for one audience.

    `own_work`: this is about orders of the worker's own principal, and only that principal is
    told. Otherwise it is about, and shown to, everybody else, so the labels must be ones that
    the worker's owner chose to show them. `free` is how much more it can take, None is no limit.
    """

    share_id: str
    own_work: bool
    ready: bool
    free: int | None = None
    kinds: tuple[str, ...] | None = None
    capabilities: tuple[str, ...] = ()
    machine: str = ""
    thread: str = ""

    def __post_init__(self) -> None:
        check_id(self.share_id, "share_id")
        if type(self.own_work) is not bool or type(self.ready) is not bool:
            raise Invalid("bad_flag", "own_work and ready must be true or false")
        check_count(self.free, "free")
        if self.kinds is not None:
            object.__setattr__(self, "kinds", _names(self.kinds, "kinds"))
        object.__setattr__(self, "capabilities", _names(self.capabilities, "capabilities"))
        for name in ("machine", "thread"):
            check_text(getattr(self, name), name)


@dataclass(frozen=True, slots=True)
class AgentReport:
    """A worker's voluntary word about itself. It counts as live for `valid_for` seconds. 0 says
    that the worker is stopping. It never grants or refuses anything."""

    work: tuple[AgentWork, ...] = ()
    valid_for: float = 60.0

    def __post_init__(self) -> None:
        work = tuple(self.work)
        if len({(item.share_id, item.own_work) for item in work}) != len(work):
            raise Invalid("bad_report", "one entry for each share and audience")
        object.__setattr__(self, "work", work)
        seconds = _time(self.valid_for, "valid_for")
        if seconds is None or seconds > MAX_VALID_FOR:
            raise Invalid("bad_time", f"valid_for is 0 to {MAX_VALID_FOR:.0f} seconds")
        object.__setattr__(self, "valid_for", seconds)


# What the hub answers


@dataclass(frozen=True, slots=True)
class Receipt:
    """Proof of one recorded change. It never grants permission."""

    receipt_id: int
    op: str
    subject: str
    at: float
    result: Mapping[str, Any]
    replayed: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class Permit:
    """Permission for one provider send, including what both sides of the share allow."""

    attempt_id: str
    order_id: str
    revision: int
    input_digest: str
    send_before: float | None
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Actor:
    actor_id: str
    principal: str
    roles: frozenset[str]


@dataclass(frozen=True, slots=True)
class Share:
    share_id: str
    worker: str
    offered: Terms
    consented: Terms | None
    withdrawn_by: str | None


@dataclass(frozen=True, slots=True)
class Offer:
    order_id: str
    revision: int
    input_digest: str
    share_id: str
    kind: str
    needs: tuple[str, ...]
    units: int | None
    project_id: str
    requester_principal: str
    worker_principal: str
    input_bytes: int | None = None  # the size of all inputs together, if the hub knows it


@dataclass(frozen=True, slots=True)
class Attempt:
    """state: claimed, started, running, uncertain, finished, failed, submitted, released."""

    attempt_id: str
    order_id: str
    revision: int
    input_digest: str
    share_id: str
    worker: str
    state: str
    reserved_units: int | None
    settled: bool
    settled_units: int | None
    blocked: str | None


@dataclass(frozen=True, slots=True)
class Submission:
    """A reviewer is also told the order's `kind`, and in `own_work` whether the order's
    creator and the worker both belong to the reviewer's own principal, as the hub finds it.
    `producer` is the `session_mark` of the session that made the result, or empty if the
    worker did not report one."""

    attempt_id: str
    order_id: str
    revision: int
    input_digest: str
    digest: str
    worker: str
    at: float
    kind: str = ""
    own_work: bool = False
    producer: str = ""


@dataclass(frozen=True, slots=True)
class ReviewPacket:
    """`own_work` is that of the submission. False if another person had any part in it."""

    submission: Submission
    spec: OrderSpec
    content: bytes
    own_work: bool = False


@dataclass(frozen=True, slots=True)
class Review:
    reviewer: str
    verdict: str
    note: str
    digest: str
    at: float


@dataclass(frozen=True, slots=True)
class Order:
    """status: open, claimed, working, uncertain, withheld, failed, in_review, approved,
    changes, cancelled. Always about the current revision."""

    order_id: str
    creator: str
    revision: int
    input_digest: str
    kind: str
    status: str
    attempt_id: str | None
    review: Review | None


@dataclass(frozen=True, slots=True)
class Result:
    order_id: str
    revision: int
    input_digest: str
    attempt_id: str
    digest: str
    content: bytes
    review: Review


@dataclass(frozen=True, slots=True)
class Launch:
    """A creator's request that the owner consider a worker for one exact order version.
    Approval moves an already eligible offer forward for that worker. It never grants
    permission, starts anything or holds the order for anyone.

    status: requested, approved, declined, cancelled, or why an undecided or approved request
    no longer applies: order_cancelled, superseded, requester_retired, picked_up, closed,
    expired. Only a released or lapsed pickup can reopen.
    `decision` keeps what the owner decided. `attempt_id` and `worker` are whoever holds this
    order version now, which may be a worker other than `builder_id`.
    """

    launch_id: str
    status: str
    work_order_id: str
    version: int
    builder_id: str
    model: str
    requested_by: str
    requested_at: float
    expires_at_ms: int | None
    decision: str | None
    decided_by: str | None
    decided_at: float | None
    note: str
    attempt_id: str | None
    worker: str | None
    replayed: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class LaunchRequest:
    """What an owner is told about a `Launch`. `blocked` is why no share would let the named
    builder take this order version now, or None. It ignores the request's own status, and
    approval does not change it."""

    launch: Launch
    requester_principal: str
    kind: str
    blocked: str | None


@dataclass(frozen=True, slots=True)
class Announcement:
    """`sequence` is the newest one the hub has. If that was not this call's, then `recorded` is
    False and nothing changed."""

    sequence: int
    recorded: bool
    valid_until: float | None


@dataclass(frozen=True, slots=True)
class AgentScope:
    """What one share of an agent lets it do for the caller now. Scopes do not add up: an order
    needs one that covers all of it.

    state: available, busy, not_ready, offline, unreported, or at_limit if the share is used up.
    `kinds` (None is any) and `capabilities` are what the project, both sides of the share and
    the agent's own report all allow. `free` is how much more it could take, and `units_left` how
    many units an order may ask for, and then must state. None is no known limit."""

    state: str
    free: int | None
    kinds: tuple[str, ...] | None
    capabilities: tuple[str, ...]
    units_left: int | None
    machine: str
    thread: str


@dataclass(frozen=True, slots=True)
class Agent:
    """A worker as the caller may know it. presence: live, offline, or unreported if it says
    nothing of itself. `own`: it belongs to the caller's principal. `seen_at` is only told to
    that principal and to the project's owner."""

    agent_id: str
    own: bool
    presence: str
    seen_at: float | None
    scopes: tuple[AgentScope, ...]


@dataclass(frozen=True, slots=True)
class OrderAgents:
    """`agents` are the only ones that may take the order, or empty for any. `candidates` are
    those of them that the creator may know and whose share covers the current revision. There
    are none while an attempt holds it or after it was cancelled."""

    order_id: str
    revision: int
    agents: tuple[str, ...]
    candidates: tuple[Agent, ...]


@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    at: float
    kind: str
    actor: str
    data: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class EventPage:
    events: tuple[Event, ...]
    cursor: int


@dataclass(frozen=True, slots=True)
class Resume:
    events: tuple[Event, ...]
    cursor: int
    unresolved: tuple[Attempt, ...]


class RunnerPort(Protocol):
    """All an outbound runner may ask of the hub. See docs/contract.md."""

    def offers(self) -> tuple[Offer, ...]: ...

    def claim(
        self, attempt_id: str, order_id: str, revision: int, input_digest: str, share_id: str
    ) -> Receipt: ...

    def brief(self, order_id: str, revision: int) -> OrderSpec: ...

    def begin(self, attempt_id: str) -> Permit: ...

    def report(
        self,
        attempt_id: str,
        outcome: Outcome,
        *,
        units: int | None = None,
        digest: str | None = None,
        evidence: Mapping[str, str] | None = None,
    ) -> Receipt: ...

    def submit(
        self, attempt_id: str, content: bytes, digest: str, *, units: int | None = None
    ) -> Receipt: ...

    def submission_receipt(self, attempt_id: str) -> Receipt: ...

    def resume(self, after: int = 0, limit: int = 500) -> Resume: ...
