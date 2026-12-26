"""What the hub needs from project storage. No permission rules and no database live here.

The hub decides. Storage remembers, and keeps the promises written on the two protocols.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol

from .policy import Usage
from .protocol import Actor, Event, Policy, Receipt, Review, Share, Submission, Terms

# What storage hands back where the public types say too little or decide too much


@dataclass(frozen=True, slots=True)
class ActorRecord:
    actor: Actor
    token_hash: str | None
    retired_at: float | None


@dataclass(frozen=True, slots=True)
class OrderRecord:
    order_id: str
    creator: str
    revision: int
    cancelled_at: float | None


@dataclass(frozen=True, slots=True)
class RevisionRecord:
    digest: str
    manifest: str


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    attempt_id: str
    order_id: str
    revision: int
    input_digest: str
    worker: str
    share_id: str
    delivery_share_id: str
    units: int | None
    begin_by: float | None
    state: str
    result_digest: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchRecord:
    launch_id: str
    order_id: str
    revision: int
    requester: str
    builder_id: str  # as it was asked for, so it may name nobody
    model: str
    at: float
    expires_at_ms: int | None
    decision: str | None = None
    decided_by: str | None = None
    decided_at: float | None = None
    note: str = ""
    cancelled_at: float | None = None


@dataclass(frozen=True, slots=True)
class ReportRecord:
    sequence: int
    at: float
    valid_until: float
    work: str | None  # as the hub wrote it. None after the worker took its report back


@dataclass(frozen=True, slots=True)
class Settlement:
    attempt_id: str
    units: int | None
    measured: bool
    at: float


@dataclass(frozen=True, slots=True)
class ReceiptRecord:
    fingerprint: str
    receipt: Receipt


@dataclass(frozen=True, slots=True)
class Viewer:
    """Whose records a listing covers. The hub decides this and storage only filters by it."""

    actor_id: str
    principal: str | None  # includes this person's workers in share and attempt listings
    everything: bool = False


class ProjectTransaction(Protocol):
    """Reads and writes inside one transaction. Valid only until that transaction ends.

    A lookup answers None when nothing is recorded. Lists come oldest first. A change that
    would break one of these promises must raise, which abandons the whole transaction.

    - Actor, share, order, attempt and launch ids are unique, and so are code and token hashes.
    - An order revision has at most one attempt that is not released.
    - An attempt has at most one settlement, one submission and one review.
    - An actor has at most one receipt for each operation and subject.
    - Contents, revisions, settlements, submissions, reviews, events and receipts never change.
    - What a launch asked for never changes. Only its decision and cancellation are added.
    - Whatever a record refers to exists.
    """

    # Project and people

    def project_id(self) -> str: ...
    def policy(self) -> tuple[int, Policy]: ...
    def set_policy(self, version: int, policy: Policy) -> None: ...
    def actor(self, actor_id: str) -> ActorRecord | None: ...
    def actor_by_code(self, code_hash: str) -> ActorRecord | None: ...
    def actor_by_token(self, token_hash: str) -> ActorRecord | None: ...
    def actors_of(self, principal: str) -> list[ActorRecord]: ...
    def add_actor(
        self, actor: Actor, *, code_hash: str | None = None, token_hash: str | None = None
    ) -> None: ...
    def set_token(self, actor_id: str, token_hash: str) -> None: ...
    def retire_actor(self, actor_id: str, at: float) -> None: ...

    # Shares

    def share(self, share_id: str) -> Share | None: ...
    def shares(self, viewer: Viewer) -> list[Share]:
        """Shares whose worker is the viewer or one of their principal's actors."""

    def live_shares(self) -> list[Share]:
        """Consented, not withdrawn, and the worker is not retired. They may have expired."""

    def usage(self, share_id: str, open_states: Iterable[str]) -> Usage:
        """Totals over attempts not released, by settled units or else the reservation."""

    def add_share(self, share_id: str, worker: str, offered: Terms) -> None: ...
    def set_consent(self, share_id: str, terms: Terms) -> None: ...
    def withdraw_share(self, share_id: str, by: str, at: float) -> None: ...

    # Orders

    def order(self, order_id: str) -> OrderRecord | None: ...

    def orders(self, viewer: Viewer) -> list[OrderRecord]:
        """Orders this actor created. The principal does not widen this listing."""

    def claimable_orders(self) -> list[OrderRecord]:
        """Not cancelled, with a current revision that is free or no further than claimed."""

    def add_order(self, order_id: str, creator: str) -> None:
        """Starts at revision 1, which must be added in the same transaction."""

    def set_revision(self, order_id: str, revision: int) -> None: ...
    def cancel_order(self, order_id: str, at: float) -> None: ...
    def revision(self, order_id: str, revision: int) -> RevisionRecord | None: ...
    def add_revision(self, order_id: str, revision: int, digest: str, manifest: str) -> None: ...
    def content(self, digest: str) -> bytes | None: ...

    def put_content(self, digest: str, content: bytes) -> None:
        """Does nothing when the digest is already stored."""

    # Attempts

    def attempt(self, attempt_id: str) -> AttemptRecord | None: ...

    def holder(self, order_id: str, revision: int) -> AttemptRecord | None:
        """The one attempt on this revision that is not released."""

    def attempts(self, viewer: Viewer) -> list[AttemptRecord]:
        """Attempts by this actor or their principal's workers, or on orders this actor created."""

    def worker_attempts(self, worker: str, states: Iterable[str]) -> list[AttemptRecord]: ...

    def delivering_attempts(self, share_id: str, states: Iterable[str]) -> list[AttemptRecord]:
        """By the share that covers delivery, which `recover` may have replaced."""

    def share_claims(self, share_id: str) -> list[AttemptRecord]:
        """Attempts reserved under this share and still only claimed."""

    def order_claims(self, order_id: str) -> list[AttemptRecord]:
        """Attempts on any revision of this order and still only claimed."""

    def add_attempt(self, attempt: AttemptRecord) -> None: ...
    def set_state(self, attempt_id: str, state: str) -> None: ...
    def set_result(self, attempt_id: str, digest: str) -> None: ...
    def set_delivery_share(self, attempt_id: str, share_id: str) -> None: ...
    def settlement(self, attempt_id: str) -> Settlement | None: ...
    def add_settlement(self, settlement: Settlement) -> None: ...

    # Launch requests. A project made before they existed has none, and can record new ones.

    def launch(self, launch_id: str) -> LaunchRecord | None: ...
    def launches(self) -> list[LaunchRecord]: ...
    def preferred_revisions(self, worker: str, at_ms: float) -> set[tuple[str, int]]:
        """Approvals for this worker, unexpired, uncancelled and from active requesters."""

    def add_launch(self, launch: LaunchRecord) -> None: ...
    def decide_launch(
        self, launch_id: str, decision: str, by: str, at: float, note: str
    ) -> None: ...
    def cancel_launch(self, launch_id: str, at: float) -> None: ...

    # What workers say of themselves, and which workers an order is meant for. Optional in the
    # same way: a project without them has none, and can record the first one.

    def report(self, worker: str) -> ReportRecord | None: ...
    def set_report(self, worker: str, report: ReportRecord) -> None:
        """Replaces the worker's earlier one."""

    def route(self, order_id: str) -> tuple[str, ...]:
        """The only workers that may take the order. Empty is any."""

    def set_route(self, order_id: str, workers: tuple[str, ...]) -> None: ...

    # Results and reviews

    def submission(self, attempt_id: str) -> Submission | None: ...

    def unreviewed(self) -> list[tuple[AttemptRecord, str]]:
        """Submitted attempts and each order's creator. Current, uncancelled revisions only."""

    def add_submission(self, attempt_id: str, digest: str, at: float) -> None: ...
    def review(self, attempt_id: str) -> Review | None: ...
    def add_review(self, attempt_id: str, revision: int, review: Review) -> None: ...

    # Events and receipts

    def last_event(self) -> int:
        """The newest sequence number, or 0."""

    def events(self, scopes: Iterable[str], after: int, limit: int) -> list[Event]:
        """The next events visible to any of these scopes, each once and in sequence."""

    def add_event(
        self, at: float, kind: str, actor_id: str, data: Mapping[str, Any], scopes: Iterable[str]
    ) -> None:
        """Takes the next sequence number, which rises in commit order and is never reused."""

    def receipt(self, actor_id: str, op: str, subject: str) -> ReceiptRecord | None: ...

    def add_receipt(
        self, actor_id: str, op: str, subject: str, fingerprint: str, at: float,
        result: Mapping[str, Any],
    ) -> Receipt:
        """Returns what a later `receipt` will find."""


class ProjectStore(Protocol):
    """One project's storage. Safe to share between threads."""

    def initialize(
        self, project_id: str, policy: Policy, owner: Actor, token_hash: str
    ) -> None:
        """Record a new project at policy version 1 with its first owner, all or nothing.
        Raises `Conflict("exists")` and changes nothing if the place is already in use."""

    def transaction(self, *, write: bool) -> AbstractContextManager[ProjectTransaction]:
        """Leaving normally makes every change durable at once. Any exception discards them all.

        A write transaction excludes every other writer, in any process, from before its
        first read until it ends. A read transaction sees one committed state throughout."""

    def close(self) -> None:
        """May be called more than once."""
