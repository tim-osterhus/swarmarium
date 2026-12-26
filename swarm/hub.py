"""The project authority. `Hub` opens a project; `Access` is what one actor may do in it.

Every change runs in one write transaction that authenticates the caller, checks the
rules, changes state, records events and stores the receipt. A crash leaves all or none.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, TypeVar

from . import discovery
from . import policy as rules
from ._storage import (
    ActorRecord, AttemptRecord, LaunchRecord, OrderRecord, ProjectStore, ProjectTransaction,
    ReportRecord, Settlement, Viewer,
)
from ._store import SQLiteStore
from .protocol import (
    ROLES, Actor, Agent, AgentReport, AgentScope, Announcement, Attempt, Conflict, Decision,
    Denied, Event, EventPage, Invalid, Launch, LaunchRequest, NotFound, Offer, Order, OrderAgents,
    OrderSpec, Outcome, Permit, Policy, Receipt, Result, Resume, Review, ReviewPacket, Share,
    Stale, Submission, SwarmError, Terms, Verdict, _names, canonical, check_count, check_digest,
    check_id, check_secret, check_text, new_id, sha256_hex,
)

Clock = Callable[[], float]
T = TypeVar("T")

BEGUN = ("started", "running", "uncertain")
UNRESOLVED = ("claimed", *BEGUN, "finished")
ACCEPTS_RESULT = (*BEGUN, "finished")
OPEN_LAUNCH = ("requested", "approved", "picked_up")  # nothing reopens the others

# outcome: (states it may follow, state it leads to)
REPORTS: dict[str, tuple[tuple[str, ...], str]] = {
    "unbegun": (("claimed", "released"), "released"),  # never ends an attempt that has begun
    "unsent": (("claimed", "started", "uncertain", "released"), "released"),
    "sent": (("started", "uncertain"), "running"),
    "uncertain": (("started",), "uncertain"),
    "finished": (BEGUN, "finished"),
    "failed": (BEGUN, "failed"),
}

STATUS = {
    "claimed": "claimed", "started": "working", "running": "working", "uncertain": "uncertain",
    "finished": "withheld", "failed": "failed", "submitted": "in_review",
}


def _refused(reason: str) -> SwarmError:
    if reason == "superseded":
        return Stale(reason, "the order has a newer revision")
    return Denied(reason)


def _allow(reason: str | None) -> None:
    if reason is not None:
        raise _refused(reason)


def _revision(value: int) -> int:
    if type(value) is not int or value < 1:
        raise Invalid("bad_revision", "revisions are integers from 1")
    return value


def _stored_text(value: str, what: str) -> str:
    """SQLite TEXT must be encodable as UTF-8."""
    try:
        check_text(value, what).encode()
    except UnicodeEncodeError:
        raise Invalid("bad_text", f"{what} must be valid Unicode") from None
    return value


def _key(value: str) -> str:
    """An idempotency key as it is remembered. Any text will do, because it is only hashed."""
    if not check_text(value, "idempotency_key"):
        raise Invalid("bad_text", "idempotency_key must not be empty")
    return sha256_hex(canonical(value).encode())


def _hash(secret: str) -> str:
    return sha256_hex(secret.encode())


def _found(value: T | None, what: str) -> T:
    if value is None:
        raise NotFound(what)
    return value


def _viewer(actor: Actor, *, everything: bool = False) -> Viewer:
    """An actor's own records, and for a participant also those of their workers."""
    principal = actor.principal if "participant" in actor.roles else None
    return Viewer(actor.actor_id, principal, everything)


class Hub:
    """One project. Safe to share between threads, and to open from several processes."""

    # The one place that chooses storage. Private, and a class that makes a `ProjectStore`.
    _store_class = SQLiteStore

    def __init__(self, path: str | Path, *, clock: Clock = time.time):
        self._store: ProjectStore = self._store_class(path)
        self._clock = clock
        self._sizes: dict[str, int] = {}  # of contents by digest, once they had to be read

    @classmethod
    def create(
        cls, path: str | Path, project_id: str, owner_id: str, principal: str, token: str,
        *, policy: Policy = Policy(), clock: Clock = time.time,
    ) -> Hub:
        for value in (project_id, owner_id, principal):
            check_id(value)
        check_secret(token)
        store: ProjectStore = cls._store_class(path, create=True)
        try:
            owner = Actor(owner_id, principal, frozenset({"owner"}))
            store.initialize(project_id, policy, owner, _hash(token))
        finally:
            store.close()
        return cls(path, clock=clock)

    def join(self, code: str, token: str) -> Actor:
        """Redeem an enrollment code by setting your own token. Safe to retry."""
        check_secret(code)
        check_secret(token)
        with self._store.transaction(write=True) as records:
            found = records.actor_by_code(_hash(code))
            if (
                found is None or found.retired_at is not None
                or found.token_hash not in (None, _hash(token))
            ):
                raise Denied("bad_code", "unknown, withdrawn or already used")
            actor = found.actor
            if found.token_hash is None:
                if records.actor_by_token(_hash(token)) is not None:
                    raise Conflict("token_in_use", "use a new token for each actor")
                records.set_token(actor.actor_id, _hash(token))
                _Tx(records, self._clock(), actor).event(
                    "actor.joined", ["role:owner", f"principal:{actor.principal}"],
                    actor_id=actor.actor_id,
                )
            return actor

    def access(self, token: str) -> Access:
        access = Access(self, token)
        access.me()
        return access

    def project_id(self) -> str:
        """The name given to `create`. It never changes."""
        with self._store.transaction(write=False) as records:
            return records.project_id()

    def close(self) -> None:
        self._store.close()

    def __enter__(self) -> Hub:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class _Tx:
    """Lookups and the few writes shared by several operations, inside one transaction."""

    def __init__(self, records: ProjectTransaction, now: float, me: Actor):
        self.records, self.now, self.me = records, now, me

    def actor_record(self, actor_id: str) -> ActorRecord:
        return _found(self.records.actor(check_id(actor_id)), "actor")

    def share_record(self, share_id: str) -> Share:
        return _found(self.records.share(check_id(share_id)), "share")

    def order_record(self, order_id: str) -> OrderRecord:
        return _found(self.records.order(check_id(order_id)), "order")

    def attempt_record(self, attempt_id: str) -> AttemptRecord:
        return _found(self.records.attempt(check_id(attempt_id)), "attempt")

    def role(self, *roles: str) -> None:
        if not self.me.roles & set(roles):
            raise Denied("role_required", " or ".join(roles))

    def is_owner(self) -> bool:
        return "owner" in self.me.roles

    def viewer(self) -> Viewer:
        return _viewer(self.me, everything=self.is_owner())

    def policy(self) -> Policy:
        return self.records.policy()[1]

    def actor(self, actor_id: str) -> Actor:
        return self.actor_record(actor_id).actor

    def share(self, share_id: str) -> Share:
        """A share this caller may know about."""
        share = self.share_record(share_id)
        if not (
            self.is_owner()
            or share.worker == self.me.actor_id
            or rules.speaks_for(self.me, self.actor(share.worker))
        ):
            raise NotFound("share")
        return share

    # Orders

    def manifest(self, order_id: str, revision: int) -> dict[str, Any]:
        found = _found(self.records.revision(order_id, revision), "revision")
        return {**json.loads(found.manifest), "digest": found.digest}

    def spec(self, order_id: str, revision: int) -> OrderSpec:
        found = self.manifest(order_id, revision)
        spec = OrderSpec(
            found["kind"], found["instructions"], found["acceptance"],
            {name: self.blob(digest) for name, digest in found["inputs"].items()},
            tuple(found["needs"]), found["units"],
        )
        if spec.digest != found["digest"]:
            raise Conflict("corrupt", "stored order does not match its digest")
        return spec

    def put_blob(self, content: bytes) -> str:
        digest = sha256_hex(content)
        self.records.put_content(digest, content)
        return digest

    def blob(self, digest: str) -> bytes:
        content = self.records.content(digest)
        if content is None or sha256_hex(content) != digest:
            raise Conflict("corrupt", "stored bytes do not match their digest")
        return content

    def write_revision(self, order_id: str, revision: int, spec: OrderSpec) -> None:
        for content in spec.inputs.values():
            self.put_blob(content)
        self.records.add_revision(order_id, revision, spec.digest, spec.manifest())

    def order(self, record: OrderRecord) -> Order:
        found = self.manifest(record.order_id, record.revision)
        attempt = self.records.holder(record.order_id, record.revision)
        status, review = "open", None
        if attempt is not None:
            status = STATUS[attempt.state]
            review = self.records.review(attempt.attempt_id)
            if review is not None:
                status = review.verdict
        if record.cancelled_at is not None:
            status = "cancelled"
        return Order(
            record.order_id, record.creator, record.revision, found["digest"], found["kind"],
            status, attempt.attempt_id if attempt else None, review,
        )

    def submission(self, attempt_id: str) -> Submission:
        return _found(self.records.submission(attempt_id), "submission")

    def for_review(self, attempt: AttemptRecord, creator: str) -> Submission:
        """The submission, with what a reviewer needs to know before asking for its content."""
        authors = (self.actor(creator), self.actor(attempt.worker))
        sent = self.records.receipt(attempt.worker, "report", f"{attempt.attempt_id}/sent")
        return replace(
            self.submission(attempt.attempt_id),
            kind=self.manifest(attempt.order_id, attempt.revision)["kind"],
            own_work=all(author.principal == self.me.principal for author in authors),
            producer=sent.receipt.result["evidence"].get("session", "") if sent else "",
        )

    # Attempts

    def own_attempt(self, attempt_id: str) -> AttemptRecord:
        attempt = self.attempt_record(attempt_id)
        if attempt.worker != self.me.actor_id:
            raise NotFound("attempt")
        return attempt

    def refusal(self, attempt: AttemptRecord, share: Share | None = None) -> str | None:
        """Why this attempt has no authority to begin or deliver right now."""
        order = self.order_record(attempt.order_id)
        if order.cancelled_at is not None:
            return "cancelled"
        if order.revision != attempt.revision:
            return "superseded"
        found = self.manifest(attempt.order_id, attempt.revision)
        share = share or self.share_record(attempt.delivery_share_id)
        return rules.execution_refusal(
            self.policy(), share, found["kind"], tuple(found["needs"]), self.now
        )

    def begin_refusal(self, attempt: AttemptRecord, share: Share | None = None) -> str | None:
        if attempt.begin_by is not None and self.now >= attempt.begin_by:
            return "begin_late"
        return self.refusal(attempt, share)

    def lapsed(self, attempt: AttemptRecord) -> bool:
        """An unbegun claim that can never begin. Safe to release: no send was permitted."""
        return attempt.state == "claimed" and self.begin_refusal(attempt) is not None

    def attempt(self, record: AttemptRecord) -> Attempt:
        settlement = self.records.settlement(record.attempt_id)
        blocked = None
        if record.state == "claimed":
            blocked = self.begin_refusal(record)
        elif record.state in ACCEPTS_RESULT:
            blocked = self.refusal(record)
        return Attempt(
            record.attempt_id, record.order_id, record.revision, record.input_digest,
            record.delivery_share_id, record.worker, record.state, record.units,
            settlement is not None, settlement.units if settlement else None, blocked,
        )

    def usage(self, share_id: str) -> rules.Usage:
        return self.records.usage(share_id, ("claimed", *BEGUN))

    def move(self, attempt: AttemptRecord, state: str, event: str, **data: Any) -> None:
        self.records.set_state(attempt.attempt_id, state)
        order = self.order_record(attempt.order_id)
        audience = [
            "role:owner", f"actor:{order.creator}", f"actor:{attempt.worker}",
            f"principal:{self.actor(attempt.worker).principal}",
        ]
        if state == "submitted":
            audience.append("role:reviewer")
        if state == "released":
            audience += self.eligible_workers(order)
        self.event(
            event, audience, attempt_id=attempt.attempt_id, order_id=attempt.order_id,
            revision=attempt.revision, **data,
        )

    def settle(self, attempt: AttemptRecord, units: int | None) -> Settlement:
        """Charge the reservation once. Storage makes a second charge impossible."""
        settlement = Settlement(
            attempt.attempt_id, attempt.units if units is None else units,
            units is not None, self.now,
        )
        self.records.add_settlement(settlement)
        return settlement

    def release_claims(self, claims: Iterable[AttemptRecord], reason: str) -> None:
        for attempt in claims:
            self.move(attempt, "released", "attempt.released", reason=reason)

    def withdraw(self, share: Share) -> None:
        self.records.withdraw_share(share.share_id, self.me.actor_id, self.now)
        said = self.records.report(share.worker)
        if said is not None and said.work is not None:  # its labels end with the share
            self.records.set_report(share.worker, replace(
                said, work=discovery.without(said.work, share.share_id)))
        self.event("share.withdrawn", self.share_audience(share.worker), share_id=share.share_id)
        self.release_claims(self.records.share_claims(share.share_id), "withdrawn")

    # Launch requests

    def launch_record(self, launch_id: str) -> LaunchRecord:
        """A request this caller may know about: their own, or any for the owner."""
        found = self.records.launch(check_id(launch_id))
        if found is None or not (self.is_owner() or found.requester == self.me.actor_id):
            raise NotFound("launch")
        return found

    def live_holder(self, order_id: str, revision: int) -> AttemptRecord | None:
        """The attempt that keeps everyone else from claiming this revision."""
        holder = self.records.holder(order_id, revision)
        return None if holder is None or self.lapsed(holder) else holder

    def launch(self, record: LaunchRecord) -> Launch:
        order = self.order_record(record.order_id)
        holder = self.live_holder(record.order_id, record.revision)
        # Worked out on every read, so nothing that ends a request has to find and update it.
        if record.cancelled_at is not None:
            status = "cancelled"
        elif record.decision == "declined":
            status = "declined"
        elif order.cancelled_at is not None:
            status = "order_cancelled"
        elif order.revision != record.revision:
            status = "superseded"
        elif self.actor_record(record.requester).retired_at is not None:
            status = "requester_retired"
        elif record.expires_at_ms is not None and self.now * 1000 >= record.expires_at_ms:
            status = "expired"
            # A later deadline cannot expire a request the work already closed.
            # A different worker can also pick up an order after a request expires.
            if holder is not None and holder.state not in ("claimed", *BEGUN):
                settled = self.records.settlement(holder.attempt_id)
                if settled is not None and settled.at * 1000 < record.expires_at_ms:
                    status = "closed"
        elif holder is not None:
            status = "picked_up" if holder.state in ("claimed", *BEGUN) else "closed"
        else:
            status = record.decision or "requested"
        return Launch(
            record.launch_id, status, record.order_id, record.revision, record.builder_id,
            record.model, record.requester, record.at, record.expires_at_ms, record.decision,
            record.decided_by, record.decided_at, record.note,
            holder.attempt_id if holder else None, holder.worker if holder else None,
        )

    def builder_refusal(self, record: LaunchRecord) -> str | None:
        """Why no share would let the named builder take this version now. For the owner only."""
        builder = self.records.actor(record.builder_id)
        if builder is None or "worker" not in builder.actor.roles:
            return "not_a_worker"
        if builder.retired_at is not None:
            return "retired"
        if not self.routed(record.order_id, record.builder_id):
            return "not_routed"
        item, policy = self.manifest(record.order_id, record.revision), self.policy()
        reasons = [
            rules.execution_refusal(policy, share, item["kind"], tuple(item["needs"]), self.now)
            or rules.limit_refusal(share, self.usage(share.share_id), item["units"])
            for share in self.records.shares(_viewer(builder.actor)) if share.withdrawn_by is None
        ]
        return None if None in reasons else next(iter(reasons), "no_live_share")

    def launch_event(self, kind: str, record: LaunchRecord) -> None:
        """Ids only. The builder and model are the requester's words, so they stay out."""
        self.event(
            kind, ["role:owner", f"actor:{record.requester}"], launch_id=record.launch_id,
            order_id=record.order_id, revision=record.revision,
        )

    # Discovery and routes

    def agents(
        self, kind: str | None, needs: tuple[str, ...], units: int | None,
        among: tuple[str, ...] = (),
    ) -> tuple[Agent, ...]:
        """The workers this caller may know, each with those of its shares that cover this."""
        policy = self.policy()
        found: dict[str, tuple[bool, ReportRecord | None, list[AgentScope]]] = {}
        for share in self.records.live_shares():
            if among and share.worker not in among:
                continue
            own = self.actor(share.worker).principal == self.me.principal
            said = self.records.report(share.worker)
            if said is None or said.work is None:
                # Others learn of a worker only from what it chose to tell them.
                if not (own or self.is_owner()):
                    continue
                said = work = None
            else:
                work = next((item for item in discovery.read(said.work)
                             if (item.share_id, item.own_work) == (share.share_id, own)), None)
                if work is None:  # by its own account it takes no such work
                    continue
            scope = discovery.scope(
                policy, share, self.usage(share.share_id), work,
                said is not None and self.now < said.valid_until, self.now, kind, needs, units)
            if scope is not None:
                found.setdefault(share.worker, (own, said, []))[2].append(scope)
        return tuple(
            Agent(worker, own,
                  "unreported" if said is None else
                  "live" if self.now < said.valid_until else "offline",
                  said.at if said is not None and (own or self.is_owner()) else None,
                  tuple(scopes))
            for worker, (own, said, scopes) in found.items())

    def routed(self, order_id: str, worker: str) -> bool:
        """May this worker take the order, as far as its creator is concerned?"""
        route = self.records.route(order_id)
        return not route or worker in route

    def route(self, order_id: str, revision: int, agents: tuple[str, ...]) -> None:
        """Only to agents this caller may know that cover the order. Any other is not found."""
        if agents:
            item = self.manifest(order_id, revision)
            known = self.agents(item["kind"], tuple(item["needs"]), item["units"], agents)
            if {agent.agent_id for agent in known} != set(agents):
                raise NotFound("agent", "unknown to you, or no share of it covers this order")
        self.records.set_route(order_id, agents)

    # Events

    def eligible_workers(self, order: OrderRecord) -> list[str]:
        if order.cancelled_at is not None:
            return []
        found = self.manifest(order.order_id, order.revision)
        policy, needs = self.policy(), tuple(found["needs"])
        return [
            f"actor:{share.worker}" for share in self.records.live_shares()
            if rules.execution_refusal(policy, share, found["kind"], needs, self.now) is None
            and self.routed(order.order_id, share.worker)
        ]

    def order_audience(self, order: OrderRecord) -> list[str]:
        return ["role:owner", f"actor:{order.creator}", *self.eligible_workers(order)]

    def share_audience(self, worker: str) -> list[str]:
        return ["role:owner", f"actor:{worker}", f"principal:{self.actor(worker).principal}"]

    def event(self, kind: str, audience: Iterable[str], **data: Any) -> None:
        self.records.add_event(
            self.now, kind, self.me.actor_id, data, {*audience, f"actor:{self.me.actor_id}"}
        )

    def events(self, after: int, limit: int) -> tuple[tuple[Event, ...], int]:
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 5000:
            raise Invalid("bad_cursor", "after is a cursor from 0, limit is 1 to 5000")
        head = self.records.last_event()
        if after > head:
            raise Conflict("cursor_ahead", "the hub is older than your cursor")
        scopes = [f"actor:{self.me.actor_id}"]
        scopes += [f"role:{role}" for role in ("owner", "reviewer") if role in self.me.roles]
        if "participant" in self.me.roles:
            scopes.append(f"principal:{self.me.principal}")
        found = tuple(self.records.events(scopes, after, limit))
        return found, found[-1].seq if len(found) == limit else head


class Access:
    """Everything one authenticated actor can ask for. Satisfies `RunnerPort`."""

    def __init__(self, hub: Hub, token: str):
        self._hub = hub
        self._token_hash = _hash(check_secret(token))

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[_Tx]:
        with self._hub._store.transaction(write=write) as records:
            caller = records.actor_by_token(self._token_hash)
            if caller is None or caller.retired_at is not None:
                raise Denied("unauthenticated")
            # Read the clock after taking the write lock, so waiting cannot stretch a permission.
            yield _Tx(records, self._hub._clock(), caller.actor)

    def _commit(
        self, op: str, subject: str, args: Any, apply: Callable[[_Tx], Mapping[str, Any]]
    ) -> Receipt:
        """Run a change once per (actor, op, subject), and return its receipt ever after."""
        with self._open(write=True) as tx:
            return self._once(tx, op, subject, args, apply)

    @staticmethod
    def _once(
        tx: _Tx, op: str, subject: str, args: Any, apply: Callable[[_Tx], Mapping[str, Any]]
    ) -> Receipt:
        fingerprint = sha256_hex(canonical(args).encode())
        saved = tx.records.receipt(tx.me.actor_id, op, subject)
        if saved is not None:
            if saved.fingerprint != fingerprint:
                raise Conflict("different_request", f"{op} {subject} was already recorded")
            return replace(saved.receipt, replayed=True)
        result = apply(tx)
        return tx.records.add_receipt(tx.me.actor_id, op, subject, fingerprint, tx.now, result)

    # Anyone

    def me(self) -> Actor:
        with self._open() as tx:
            return tx.me

    def connector_identity(self) -> Actor:
        """`me`, for a creator that several people act through. Refused if its principal has an
        active actor that is more than a creator, because work ordered here would then count as
        that person's own. `enroll` lets nobody add such an actor to a principal of creators."""
        with self._open() as tx:
            if tx.me.roles != {"creator"}:
                raise Denied("role_required", "creator and nothing else")
            if any(known.retired_at is None and known.actor.roles != {"creator"}
                   for known in tx.records.actors_of(tx.me.principal)):
                raise Denied("personal_identity", "use a creator with a principal of its own")
            return tx.me

    def events(self, after: int = 0, limit: int = 500) -> EventPage:
        with self._open() as tx:
            return EventPage(*tx.events(after, limit))

    # People and devices

    def enroll(
        self, actor_id: str, principal: str, roles: Iterable[str], code: str
    ) -> Receipt:
        check_id(actor_id)
        check_id(principal)
        check_secret(code)
        wanted = frozenset(roles)
        if not wanted or not wanted <= ROLES:
            raise Invalid("bad_roles", "choose from " + ", ".join(sorted(ROLES)))

        def apply(tx: _Tx) -> Mapping[str, Any]:
            # An unused code that was withdrawn does not make its principal a person here.
            exists = any(
                known.retired_at is None or known.token_hash is not None
                for known in tx.records.actors_of(principal)
            )
            _allow(rules.enroll_refusal(tx.me, principal, wanted, exists))
            if tx.records.actor(actor_id) is not None:
                raise Conflict("id_taken", "that actor already exists")
            if tx.records.actor_by_code(_hash(code)) is not None:
                raise Conflict("code_in_use", "use a new code for each actor")
            tx.records.add_actor(Actor(actor_id, principal, wanted), code_hash=_hash(code))
            tx.event("actor.enrolled", ["role:owner", f"principal:{principal}"], actor_id=actor_id)
            return {"actor_id": actor_id, "principal": principal, "roles": sorted(wanted)}

        return self._commit(
            "enroll", actor_id, [principal, sorted(wanted), _hash(code)], apply
        )

    def retire(self, actor_id: str) -> Receipt:
        """End an actor's access and every share that depends on it."""

        def apply(tx: _Tx) -> Mapping[str, Any]:
            record = tx.actor_record(actor_id)
            actor = record.actor
            own_device = "worker" in actor.roles and rules.speaks_for(tx.me, actor)
            if not (tx.is_owner() or own_device):
                raise NotFound("actor")
            if actor.actor_id == tx.me.actor_id:
                raise Denied("self_retirement", "another owner must do this")
            if record.retired_at is None:
                for share in tx.records.shares(_viewer(actor)):
                    if share.withdrawn_by is None:
                        tx.withdraw(share)
                tx.records.retire_actor(actor_id, tx.now)
                tx.event(
                    "actor.retired", ["role:owner", f"principal:{actor.principal}"],
                    actor_id=actor_id,
                )
            return {"actor_id": actor_id}

        return self._commit("retire", actor_id, [], apply)

    # Permission

    def policy(self) -> tuple[int, Policy]:
        with self._open() as tx:
            tx.role("owner")
            return tx.records.policy()

    def set_policy(self, expected_version: int, policy: Policy) -> Receipt:
        value = canonical(asdict(policy))

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("owner")
            if tx.records.policy()[0] != expected_version:
                raise Stale("policy_changed", "read the current policy and try again")
            version = expected_version + 1
            tx.records.set_policy(version, policy)
            tx.event(
                "policy.changed",
                ["role:owner", *(f"actor:{share.worker}" for share in tx.records.live_shares())],
                version=version,
            )
            return {"version": version}

        return self._commit("set_policy", str(expected_version), [value], apply)

    def offer_share(self, share_id: str, worker_id: str, terms: Terms) -> Receipt:
        check_id(share_id)
        value = canonical(asdict(terms))

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("owner")
            worker = tx.actor_record(worker_id)
            if worker.retired_at is not None or "worker" not in worker.actor.roles:
                raise Denied("not_a_worker", worker_id)
            if tx.records.share(share_id) is not None:
                raise Conflict("id_taken", "that share already exists")
            tx.records.add_share(share_id, worker_id, terms)
            tx.event("share.offered", tx.share_audience(worker_id), share_id=share_id)
            return {"share_id": share_id, "worker": worker_id}

        return self._commit("offer_share", share_id, [worker_id, value], apply)

    def consent(self, share_id: str, terms: Terms) -> Receipt:
        value = canonical(asdict(terms))

        def apply(tx: _Tx) -> Mapping[str, Any]:
            share = tx.share(share_id)
            if not rules.speaks_for(tx.me, tx.actor(share.worker)):
                raise Denied("not_yours", "only the worker's own principal may consent")
            if share.withdrawn_by is not None:
                raise Denied("withdrawn")
            if share.consented is not None:
                raise Conflict("already_consented", "withdraw it and agree a new share")
            tx.records.set_consent(share_id, terms)
            tx.event("share.consented", tx.share_audience(share.worker), share_id=share_id)
            return {"share_id": share_id, "worker": share.worker}

        return self._commit("consent", share_id, [value], apply)

    def withdraw(self, share_id: str) -> Receipt:
        """End a share for good. Begun attempts stay visible until reported."""

        def apply(tx: _Tx) -> Mapping[str, Any]:
            share = tx.share(share_id)
            if share.withdrawn_by is None:
                tx.withdraw(share)
            unresolved = tx.records.delivering_attempts(share_id, BEGUN)
            return {"share_id": share_id, "unresolved": [a.attempt_id for a in unresolved]}

        return self._commit("withdraw", share_id, [], apply)

    def recover(self, attempt_id: str, share_id: str) -> Receipt:
        """Let a begun attempt deliver under a new share. Never permits another send."""

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("owner")
            attempt, share = tx.attempt_record(attempt_id), tx.share(share_id)
            if attempt.state not in ACCEPTS_RESULT:
                raise Conflict("wrong_state", attempt.state)
            if share.worker != attempt.worker:
                raise Conflict("wrong_worker", "the share is for a different worker")
            _allow(tx.refusal(attempt, share))
            tx.records.set_delivery_share(attempt_id, share_id)
            tx.move(attempt, attempt.state, "attempt.recovered", share_id=share_id)
            return {"attempt_id": attempt_id, "share_id": share_id}

        return self._commit("recover", f"{attempt_id}/{share_id}", [], apply)

    def shares(self) -> tuple[Share, ...]:
        with self._open() as tx:
            return tuple(tx.records.shares(tx.viewer()))

    def contributor_shares(self, principal: str) -> tuple[Share, ...]:
        """An owner's local inventory for withdrawal, across all of one person's devices."""
        check_id(principal, "principal")
        with self._open() as tx:
            tx.role("owner")
            if principal == tx.me.principal:
                return ()
            workers = {record.actor.actor_id for record in tx.records.actors_of(principal)
                       if "worker" in record.actor.roles}
            return tuple(s for s in tx.records.shares(tx.viewer()) if s.worker in workers)

    def attempts(self) -> tuple[Attempt, ...]:
        with self._open() as tx:
            return tuple(tx.attempt(record) for record in tx.records.attempts(tx.viewer()))

    # Discovery. A report describes the worker, and never grants or refuses it anything.

    def announce(self, sequence: int, report: AgentReport | None) -> Announcement:
        """A worker's own word about itself, in place of its earlier one. None takes it back.
        One that is not newer than what is recorded changes nothing, so a delayed or repeated
        call cannot bring back an old state. There is no receipt and no event."""
        if check_count(sequence, "sequence") is None:
            raise Invalid("bad_count", "sequence must be an integer")
        with self._open(write=True) as tx:
            tx.role("worker")
            worker = tx.me.actor_id
            said = tx.records.report(worker)
            recorded = said is None or sequence > said.sequence
            if recorded:
                shares = [s for s in tx.records.live_shares() if s.worker == worker]
                said = ReportRecord(
                    sequence, tx.now, tx.now + (report.valid_for if report else 0),
                    discovery.keep(report.work, shares) if report else None)
                tx.records.set_report(worker, said)
            return Announcement(
                said.sequence, recorded, None if said.work is None else said.valid_until)

    def agents(
        self, kind: str | None = None, needs: tuple[str, ...] = (), units: int | None = None,
    ) -> tuple[Agent, ...]:
        """The agents that could do the caller's work here. With a `kind`, only what covers a
        whole order of that kind with these needs and units, also if it is busy or away."""
        wanted = OrderSpec("any" if kind is None else kind, "", needs=needs, units=units)
        with self._open() as tx:
            tx.role("owner", "creator")
            return tx.agents(kind, wanted.needs, units)

    # Orders

    def create_order(self, order_id: str, spec: OrderSpec) -> Receipt:
        return self._create("create_order", order_id, spec, (), [spec.digest])

    def create_order_for(
        self, order_id: str, spec: OrderSpec, agents: tuple[str, ...]
    ) -> Receipt:
        """`create_order` that only these agents may take, from the first moment. This asks
        nobody and permits nothing: each still needs its share, and picks it up as usual."""
        agents = _names(agents, "agents")
        return self._create("create_order_for", order_id, spec, agents, [spec.digest, agents])

    def _create(
        self, op: str, order_id: str, spec: OrderSpec, agents: tuple[str, ...], args: Any
    ) -> Receipt:
        check_id(order_id)

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("creator")
            if tx.records.order(order_id) is not None:
                raise Conflict("id_taken", "that order already exists")
            tx.records.add_order(order_id, tx.me.actor_id)
            tx.write_revision(order_id, 1, spec)
            if agents:
                tx.route(order_id, 1, agents)
            return self._announce(tx, order_id, "order.created")

        return self._commit(op, order_id, args, apply)

    def route_order(
        self, order_id: str, expected_revision: int, agents: tuple[str, ...],
        idempotency_key: str,
    ) -> Receipt:
        """Say anew which agents may take your order, now and after later revisions. Empty is
        any. Not while an agent holds this revision, because that would not stop it."""
        _revision(expected_revision)
        agents, key = _names(agents, "agents"), _key(idempotency_key)

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("creator")
            order = tx.order_record(order_id)
            if order.creator != tx.me.actor_id:
                raise NotFound("order")
            if order.cancelled_at is not None:
                raise Denied("cancelled")
            if order.revision != expected_revision:
                raise Stale("superseded", f"current revision is {order.revision}")
            holder = tx.live_holder(order_id, expected_revision)
            if holder is not None and holder.state in ("claimed", *BEGUN):
                raise Conflict("already_claimed", tx.order(order).status)
            tx.route(order_id, expected_revision, agents)
            if holder is None:  # one that lapsed must not come back to life past this route
                tx.release_claims(tx.records.order_claims(order_id), "lapsed")
            tx.event("order.routed", tx.order_audience(order), order_id=order_id,
                     revision=expected_revision)
            return {"order_id": order_id, "revision": expected_revision}

        return self._commit(
            "route_order", key, [order_id, expected_revision, agents], apply)

    def order_agents(self, order_id: str) -> OrderAgents:
        """Which agents your order is meant for, and who could take it as it stands."""
        with self._open() as tx:
            order = tx.order_record(order_id)
            if order.creator != tx.me.actor_id:
                raise NotFound("order")
            route, candidates = tx.records.route(order_id), ()
            if order.cancelled_at is None and tx.live_holder(order_id, order.revision) is None:
                item = tx.manifest(order_id, order.revision)
                candidates = tx.agents(item["kind"], tuple(item["needs"]), item["units"], route)
            return OrderAgents(order_id, order.revision, route, candidates)

    def revise(self, order_id: str, expected_revision: int, spec: OrderSpec) -> Receipt:
        """Replace the current revision. Earlier work can no longer be delivered or approved."""
        _revision(expected_revision)

        def apply(tx: _Tx) -> Mapping[str, Any]:
            order = tx.order_record(order_id)
            if order.creator != tx.me.actor_id:
                raise NotFound("order")
            if order.cancelled_at is not None:
                raise Denied("cancelled")
            if order.revision != expected_revision:
                raise Stale("superseded", f"current revision is {order.revision}")
            revision = expected_revision + 1
            tx.write_revision(order_id, revision, spec)
            tx.records.set_revision(order_id, revision)
            replaced = [
                claim for claim in tx.records.order_claims(order_id)
                if claim.revision == expected_revision
            ]
            tx.release_claims(replaced, "superseded")
            return self._announce(tx, order_id, "order.revised")

        return self._commit("revise", f"{order_id}/{expected_revision}", [spec.digest], apply)

    @staticmethod
    def _announce(tx: _Tx, order_id: str, kind: str) -> Mapping[str, Any]:
        order = tx.order_record(order_id)
        facts = {
            "order_id": order_id, "revision": order.revision,
            "input_digest": tx.manifest(order_id, order.revision)["digest"],
        }
        tx.event(kind, tx.order_audience(order), **facts)
        return facts

    def cancel(self, order_id: str) -> Receipt:
        def apply(tx: _Tx) -> Mapping[str, Any]:
            record = tx.order_record(order_id)
            if not (tx.is_owner() or record.creator == tx.me.actor_id):
                raise NotFound("order")
            if tx.order(record).status == "approved":
                raise Conflict("already_approved")
            if record.cancelled_at is None:
                audience = tx.order_audience(record)
                tx.records.cancel_order(order_id, tx.now)
                tx.event("order.cancelled", audience, order_id=order_id, revision=record.revision)
                tx.release_claims(tx.records.order_claims(order_id), "cancelled")
            return {"order_id": order_id, "revision": record.revision}

        return self._commit("cancel", order_id, [], apply)

    def order(self, order_id: str) -> Order:
        with self._open() as tx:
            record = tx.order_record(order_id)
            order = tx.order(record)
            if not self._may_read(tx, order):
                raise NotFound("order")
            return order

    @staticmethod
    def _may_read(tx: _Tx, order: Order) -> bool:
        return (
            tx.is_owner()
            or order.creator == tx.me.actor_id
            or "reviewer" in tx.me.roles and order.status in ("in_review", "approved", "changes")
        )

    def orders(self) -> tuple[Order, ...]:
        with self._open() as tx:
            return tuple(tx.order(record) for record in tx.records.orders(tx.viewer()))

    def brief(self, order_id: str, revision: int) -> OrderSpec:
        """The exact order. Workers need a live attempt on it."""
        _revision(revision)
        with self._open() as tx:
            record = tx.order_record(order_id)
            if tx.is_owner() or record.creator == tx.me.actor_id:
                return tx.spec(order_id, revision)
            attempt = tx.records.holder(order_id, revision)
            if attempt is not None and attempt.worker == tx.me.actor_id:
                _allow(tx.refusal(attempt))
            elif record.revision != revision or not self._may_read(tx, tx.order(record)):
                raise NotFound("order")
            return tx.spec(order_id, revision)

    def result(self, order_id: str, revision: int) -> Result:
        """The exact approved bytes of the current revision."""
        _revision(revision)
        with self._open() as tx:
            record = tx.order_record(order_id)
            if not (tx.is_owner() or record.creator == tx.me.actor_id):
                raise NotFound("order")
            if record.revision != revision:
                raise Stale("superseded", f"current revision is {record.revision}")
            order = tx.order(record)
            if order.status != "approved" or order.attempt_id is None or order.review is None:
                raise Conflict("not_approved", order.status)
            submission = tx.submission(order.attempt_id)
            if order.review.digest != submission.digest:
                raise Conflict("corrupt", "approval does not match the submission")
            return Result(
                order_id, revision, order.input_digest, order.attempt_id, submission.digest,
                tx.blob(submission.digest), order.review,
            )

    # Only the owner can give a request priority. Claims and shares never depend on it.

    def request_worker(
        self, work_order_id: str, expected_version: int, builder_id: str, model: str,
        idempotency_key: str, expires_at_ms: int | None = None,
    ) -> Launch:
        """Ask the owner to consider a worker for the current version of your own order.
        A repeat with the same key returns the same request with its status now."""
        check_id(work_order_id)
        _revision(expected_version)
        check_id(builder_id, "builder_id")
        if not _stored_text(model, "model"):
            raise Invalid("bad_text", "model must not be empty")
        key = _key(idempotency_key)
        check_count(expires_at_ms, "expires_at_ms")

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("creator")
            order = tx.order_record(work_order_id)
            if order.creator != tx.me.actor_id:
                raise NotFound("order")
            if order.cancelled_at is not None:
                raise Denied("cancelled")
            if order.revision != expected_version:
                raise Stale("superseded", f"current revision is {order.revision}")
            if tx.live_holder(work_order_id, expected_version) is not None:
                raise Conflict("already_claimed", tx.order(order).status)
            if expires_at_ms is not None and tx.now * 1000 >= expires_at_ms:
                raise Denied("expired")
            launch_id = "launch-" + new_id()
            record = LaunchRecord(
                launch_id, work_order_id, expected_version, tx.me.actor_id, builder_id, model,
                tx.now, expires_at_ms,
            )
            tx.records.add_launch(record)
            tx.launch_event("launch.requested", record)
            return {"launch_id": launch_id}

        with self._open(write=True) as tx:
            args = [work_order_id, expected_version, builder_id, model, expires_at_ms]
            receipt = self._once(tx, "request_worker", key, args, apply)
            return self._launch(tx, receipt)

    @staticmethod
    def _launch(tx: _Tx, receipt: Receipt) -> Launch:
        launch_id = receipt.result["launch_id"]
        return replace(tx.launch(tx.launch_record(launch_id)), replayed=receipt.replayed)

    def launch_status(self, launch_id: str) -> Launch:
        """Your own request as it stands now. The owner may read any."""
        with self._open() as tx:
            return tx.launch(tx.launch_record(launch_id))

    def cancel_launch(self, launch_id: str, idempotency_key: str) -> Launch:
        """Take back your own request, also after approval. One that has ended for good stays as
        it is, so read `status`. The order and any attempt on it are not touched."""
        check_id(launch_id)
        key = _key(idempotency_key)

        def apply(tx: _Tx) -> Mapping[str, Any]:
            record = tx.launch_record(launch_id)
            if record.requester != tx.me.actor_id:
                raise NotFound("launch")
            # A request that was picked up would apply again if that claim were released.
            if tx.launch(record).status in OPEN_LAUNCH:
                tx.records.cancel_launch(launch_id, tx.now)
                tx.launch_event("launch.cancelled", record)
            return {"launch_id": launch_id}

        with self._open(write=True) as tx:
            receipt = self._once(tx, "cancel_launch", key, [launch_id], apply)
            return self._launch(tx, receipt)

    def launch_requests(self) -> tuple[LaunchRequest, ...]:
        """Every request in the project, oldest first, for its owner."""
        with self._open() as tx:
            tx.role("owner")
            return tuple(
                LaunchRequest(
                    tx.launch(record), tx.actor(record.requester).principal,
                    tx.manifest(record.order_id, record.revision)["kind"],
                    tx.builder_refusal(record),
                )
                for record in tx.records.launches()
            )

    def decide_launch(self, launch_id: str, decision: Decision, note: str = "") -> Launch:
        """Prefer this revision in the named worker's eligible offers, or decline it.
        The requester sees the note. A decline can withdraw approval and is final."""
        check_id(launch_id)
        if decision not in ("approved", "declined"):
            raise Invalid("bad_decision", "choose approved or declined")
        _stored_text(note, "note")

        def apply(tx: _Tx) -> Mapping[str, Any]:
            tx.role("owner")
            record = tx.launch_record(launch_id)
            status = tx.launch(record).status
            if status == "superseded":
                raise Stale(status, "the order has a newer revision")
            if status not in (OPEN_LAUNCH if decision == "declined" else ("requested",)):
                raise Conflict("wrong_state", status)
            tx.records.decide_launch(launch_id, decision, tx.me.actor_id, tx.now, note)
            tx.launch_event(f"launch.{decision}", record)
            return {"launch_id": launch_id, "decision": decision}

        with self._open(write=True) as tx:
            receipt = self._once(tx, "decide_launch", f"{launch_id}/{decision}", [note], apply)
            return self._launch(tx, receipt)

    # Execution (RunnerPort)

    def offers(self) -> tuple[Offer, ...]:
        """Work this actor could claim now, once per covering share. Owner preferences
        first, then other orders. Each group and each order's shares are oldest first."""
        with self._open() as tx:
            policy = tx.policy()
            shares = [
                (share, tx.usage(share.share_id)) for share in tx.records.live_shares()
                if share.worker == tx.me.actor_id
            ]
            if not shares:
                return ()
            project_id = tx.records.project_id()
            found = []
            for order in tx.records.claimable_orders():
                if not tx.routed(order.order_id, tx.me.actor_id):
                    continue
                if tx.live_holder(order.order_id, order.revision) is not None:
                    continue
                item = tx.manifest(order.order_id, order.revision)
                needs = tuple(item["needs"])
                covering = [
                    share for share, usage in shares
                    if not rules.execution_refusal(policy, share, item["kind"], needs, tx.now)
                    and not rules.limit_refusal(share, usage, item["units"])
                ]
                if not covering:
                    continue
                requester = tx.actor(order.creator).principal
                input_bytes = self._size(tx, item["inputs"].values())
                found += [
                    Offer(
                        order.order_id, order.revision, item["digest"], share.share_id,
                        item["kind"], needs, item["units"], project_id, requester,
                        tx.me.principal, input_bytes,
                    )
                    for share in covering
                ]
            # Apply the owner's preference only after all normal eligibility checks.
            if len(found) > 1:
                preferred = tx.records.preferred_revisions(tx.me.actor_id, tx.now * 1000)
                if preferred:
                    found.sort(key=lambda offer: (offer.order_id, offer.revision) not in preferred)
            return tuple(found)

    def _size(self, tx: _Tx, digests: Iterable[str]) -> int | None:
        """The size of these contents together. Each is read once in the life of this hub."""
        sizes, total = self._hub._sizes, 0
        for digest in digests:
            if digest not in sizes:
                content = tx.records.content(digest)
                if content is None:  # `brief` refuses such an order
                    return None
                sizes[digest] = len(content)
            total += sizes[digest]
        return total

    def claim(
        self, attempt_id: str, order_id: str, revision: int, input_digest: str, share_id: str
    ) -> Receipt:
        """Reserve one order revision. Does not permit a send; see `begin`."""
        check_id(attempt_id)
        _revision(revision)
        check_digest(input_digest)

        def apply(tx: _Tx) -> Mapping[str, Any]:
            share = tx.share(share_id)
            if share.worker != tx.me.actor_id:
                raise NotFound("share")
            order = tx.order_record(order_id)
            current = tx.manifest(order_id, order.revision)
            policy = tx.policy()
            _allow(rules.execution_refusal(
                policy, share, current["kind"], tuple(current["needs"]), tx.now
            ))
            if order.cancelled_at is not None:
                raise Denied("cancelled")
            if order.revision != revision:
                raise Stale("superseded", f"current revision is {order.revision}")
            if current["digest"] != input_digest:
                raise Conflict("digest_mismatch", "that is not the content of this revision")
            if not tx.routed(order_id, tx.me.actor_id):
                raise Denied("not_routed", "its creator chose other agents")
            holder = tx.records.holder(order_id, revision)
            if holder is not None:
                if not tx.lapsed(holder):
                    raise Conflict("already_claimed")
                tx.move(holder, "released", "attempt.released", reason="lapsed")
            _allow(rules.limit_refusal(share, tx.usage(share_id), current["units"]))
            if tx.records.attempt(attempt_id) is not None:
                raise Conflict("id_taken", "use new_id() for each attempt")
            begin_by = None if policy.begin_within is None else tx.now + policy.begin_within
            attempt = AttemptRecord(
                attempt_id, order_id, revision, input_digest, tx.me.actor_id, share_id, share_id,
                current["units"], begin_by, "claimed",
            )
            tx.records.add_attempt(attempt)
            tx.move(attempt, "claimed", "attempt.claimed")
            return {
                "attempt_id": attempt_id, "order_id": order_id, "revision": revision,
                "input_digest": input_digest, "share_id": share_id,
                "reserved_units": current["units"], "begin_by": begin_by,
            }

        return self._commit(
            "claim", attempt_id, [order_id, revision, input_digest, share_id], apply
        )

    def begin(self, attempt_id: str) -> Permit:
        """Permission for one send, granted once. A repeat is refused, never replayed."""
        with self._open(write=True) as tx:
            attempt = tx.own_attempt(attempt_id)
            if attempt.state == "released":
                raise Denied("released")
            if attempt.state != "claimed":
                raise Denied("already_begun", "check your journal; do not send again")
            share = tx.share_record(attempt.share_id)
            _allow(tx.begin_refusal(attempt, share))
            assert share.consented is not None
            tx.move(attempt, "started", "attempt.begun")
            return Permit(
                attempt_id, attempt.order_id, attempt.revision, attempt.input_digest,
                rules.expiry(share), frozenset(share.offered.capabilities).intersection(
                    share.consented.capabilities),
            )

    def report(
        self, attempt_id: str, outcome: Outcome, *, units: int | None = None,
        digest: str | None = None, evidence: Mapping[str, str] | None = None,
    ) -> Receipt:
        """Record what happened. Accepted without live permission, and grants none."""
        if outcome not in REPORTS:
            raise Invalid("bad_outcome", "choose from " + ", ".join(REPORTS))
        settles = outcome in ("finished", "failed")
        check_count(units, "units")
        if units is not None and not settles:
            raise Invalid("bad_report", "units belong to finished or failed")
        if (digest is not None) != (outcome == "finished"):
            raise Invalid("bad_report", "finished, and only finished, needs a digest")
        if digest is not None:
            check_digest(digest)
        facts = dict(evidence or {})
        for key, value in facts.items():
            check_text(key, "evidence key")
            check_text(value, "evidence value")

        def apply(tx: _Tx) -> Mapping[str, Any]:
            attempt = tx.own_attempt(attempt_id)
            allowed, state = REPORTS[outcome]
            if attempt.state not in allowed:
                raise Conflict("wrong_state", f"{outcome} cannot follow {attempt.state}")
            if settles:
                tx.settle(attempt, units)
            if digest is not None:
                tx.records.set_result(attempt_id, digest)
            if attempt.state != state:
                tx.move(attempt, state, f"attempt.{state}", outcome=outcome, evidence=facts)
            return {"attempt_id": attempt_id, "state": state, "evidence": facts}

        return self._commit("report", f"{attempt_id}/{outcome}", [units, digest, facts], apply)

    def submit(
        self, attempt_id: str, content: bytes, digest: str, *, units: int | None = None
    ) -> Receipt:
        """Deliver the exact result for review. Needs live permission the first time."""
        if not isinstance(content, bytes):
            raise Invalid("bad_content", "content must be bytes")
        check_count(units, "units")
        if sha256_hex(content) != check_digest(digest):
            raise Conflict("digest_mismatch", "the bytes received are not the bytes described")

        def apply(tx: _Tx) -> Mapping[str, Any]:
            attempt = tx.own_attempt(attempt_id)
            if attempt.state in ("claimed", "released"):
                raise Denied("not_begun", attempt.state)
            if attempt.state not in ACCEPTS_RESULT:
                raise Conflict("wrong_state", attempt.state)
            _allow(tx.refusal(attempt))
            if attempt.result_digest not in (None, digest):
                raise Conflict("different_result", "another result was reported as finished")
            settlement = tx.records.settlement(attempt_id)
            if settlement is None:
                settlement = tx.settle(attempt, units)
            elif units not in (None, settlement.units):
                raise Conflict("already_settled", "use was already recorded")
            tx.put_blob(content)
            tx.records.add_submission(attempt_id, digest, tx.now)
            tx.move(attempt, "submitted", "submission.recorded", digest=digest)
            return {
                "attempt_id": attempt_id, "order_id": attempt.order_id,
                "revision": attempt.revision, "input_digest": attempt.input_digest,
                "digest": digest, "settled_units": settlement.units,
            }

        # Units are not part of the request's identity: the same bytes get the same receipt,
        # which states the units that were actually settled.
        return self._commit("submit", attempt_id, [digest], apply)

    def submission_receipt(self, attempt_id: str) -> Receipt:
        """This actor's own recorded `submit`, even after its share ended. Changes nothing."""
        check_id(attempt_id)
        with self._open() as tx:
            saved = _found(tx.records.receipt(tx.me.actor_id, "submit", attempt_id), "receipt")
            return replace(saved.receipt, replayed=True)

    def resume(self, after: int = 0, limit: int = 500) -> Resume:
        """Catch up after a disconnect: missed events and attempts still needing an answer."""
        with self._open() as tx:
            events, cursor = tx.events(after, limit)
            unresolved = tx.records.worker_attempts(tx.me.actor_id, UNRESOLVED)
            return Resume(events, cursor, tuple(tx.attempt(record) for record in unresolved))

    # Review

    def review_queue(self) -> tuple[Submission, ...]:
        """Submissions this reviewer is allowed to decide."""
        with self._open() as tx:
            tx.role("reviewer")
            policy = tx.policy()
            return tuple(
                tx.for_review(attempt, creator)
                for attempt, creator in tx.records.unreviewed()
                if not rules.review_refusal(policy, tx.me, tx.actor(attempt.worker), creator)
            )

    def _reviewable(self, tx: _Tx, attempt_id: str) -> tuple[AttemptRecord, Submission]:
        tx.role("reviewer")
        attempt = tx.attempt_record(attempt_id)
        order = tx.order_record(attempt.order_id)
        submission = tx.for_review(attempt, order.creator)
        if order.cancelled_at is not None:
            raise Denied("cancelled")
        if order.revision != attempt.revision:
            raise Stale("superseded", f"current revision is {order.revision}")
        _allow(rules.review_refusal(
            tx.policy(), tx.me, tx.actor(attempt.worker), order.creator
        ))
        return attempt, submission

    def submission(self, attempt_id: str) -> ReviewPacket:
        with self._open() as tx:
            _, found = self._reviewable(tx, attempt_id)
            return ReviewPacket(
                found, tx.spec(found.order_id, found.revision), tx.blob(found.digest),
                found.own_work,
            )

    def review(
        self, attempt_id: str, revision: int, digest: str, verdict: Verdict, note: str = ""
    ) -> Receipt:
        """Decide one exact submission. The first verdict is final."""
        _revision(revision)
        check_digest(digest)
        check_text(note, "note")
        if verdict not in ("approved", "changes"):
            raise Invalid("bad_verdict", "choose approved or changes")

        def apply(tx: _Tx) -> Mapping[str, Any]:
            attempt, found = self._reviewable(tx, attempt_id)
            if (found.revision, found.digest) != (revision, digest):
                raise Conflict("digest_mismatch", "that is not the submission being reviewed")
            if tx.records.review(attempt_id) is not None:
                raise Conflict("already_reviewed")
            tx.records.add_review(
                attempt_id, revision, Review(tx.me.actor_id, verdict, note, digest, tx.now)
            )
            tx.move(attempt, "submitted", f"review.{verdict}", digest=digest)
            return {
                "attempt_id": attempt_id, "order_id": found.order_id, "revision": revision,
                "digest": digest, "verdict": verdict,
            }

        return self._commit("review", attempt_id, [revision, digest, verdict, note], apply)
