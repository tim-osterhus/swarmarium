"""Project storage in one SQLite file. No permission rules live here.

This is the hub's only module that knows about SQL. `_storage.py` says what it must promise.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from ._storage import (
    ActorRecord, AttemptRecord, LaunchRecord, OrderRecord, ReceiptRecord, ReportRecord,
    RevisionRecord, Settlement, Viewer,
)
from .policy import Usage
from .protocol import (
    Actor, Conflict, Event, NotFound, Policy, Receipt, Review, Share, Submission, Terms, canonical,
)

APPLICATION_ID = 0x53574D31  # "SWM1"
SCHEMA_VERSION = 1

# The invariants that matter most are constraints, not just code:
#   one_execution        at most one unreleased attempt per order revision
#   settlements' key     an attempt is settled once
#   submissions' key     an attempt has one result
_SCHEMA = """
CREATE TABLE project (
    one INTEGER PRIMARY KEY CHECK (one = 1),
    id TEXT NOT NULL,
    policy_version INTEGER NOT NULL,
    policy TEXT NOT NULL
);
CREATE TABLE actors (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    roles TEXT NOT NULL,
    code_hash TEXT UNIQUE,
    token_hash TEXT UNIQUE,
    retired_at REAL
);
CREATE TABLE shares (
    id TEXT PRIMARY KEY,
    worker TEXT NOT NULL REFERENCES actors(id),
    offered TEXT NOT NULL,
    consented TEXT,
    withdrawn_by TEXT,
    withdrawn_at REAL
);
CREATE INDEX shares_by_worker ON shares(worker);
CREATE TABLE blobs (
    digest TEXT PRIMARY KEY,
    content BLOB NOT NULL
);
CREATE TABLE orders (
    id TEXT PRIMARY KEY,
    creator TEXT NOT NULL REFERENCES actors(id),
    revision INTEGER NOT NULL,
    cancelled_at REAL
);
CREATE TABLE revisions (
    order_id TEXT NOT NULL REFERENCES orders(id),
    revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    manifest TEXT NOT NULL,
    PRIMARY KEY (order_id, revision)
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    input_digest TEXT NOT NULL,
    worker TEXT NOT NULL REFERENCES actors(id),
    share_id TEXT NOT NULL REFERENCES shares(id),
    delivery_share_id TEXT NOT NULL REFERENCES shares(id),
    units INTEGER,
    begin_by REAL,
    state TEXT NOT NULL CHECK (state IN ('claimed', 'started', 'running', 'uncertain',
                                         'finished', 'failed', 'submitted', 'released')),
    result_digest TEXT,
    FOREIGN KEY (order_id, revision) REFERENCES revisions(order_id, revision)
);
CREATE UNIQUE INDEX one_execution ON attempts(order_id, revision) WHERE state != 'released';
CREATE INDEX attempts_by_share ON attempts(share_id);
CREATE INDEX attempts_by_worker ON attempts(worker);
CREATE TABLE settlements (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    units INTEGER,
    measured INTEGER NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE submissions (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    digest TEXT NOT NULL REFERENCES blobs(digest),
    at REAL NOT NULL
);
CREATE TABLE reviews (
    attempt_id TEXT PRIMARY KEY REFERENCES submissions(attempt_id),
    revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    reviewer TEXT NOT NULL REFERENCES actors(id),
    verdict TEXT NOT NULL CHECK (verdict IN ('approved', 'changes')),
    note TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE audience (
    scope TEXT NOT NULL,
    seq INTEGER NOT NULL REFERENCES events(seq),
    PRIMARY KEY (scope, seq)
) WITHOUT ROWID;
CREATE TABLE receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL REFERENCES actors(id),
    op TEXT NOT NULL,
    subject TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    at REAL NOT NULL,
    result TEXT NOT NULL,
    UNIQUE (actor, op, subject)
);
"""

# Projects made before launch requests lack this table. It is added with their first request, so
# opening one changes nothing. The schema version stays, because older code ignores the table.
_LAUNCHES = """
CREATE TABLE IF NOT EXISTS launches (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    requester TEXT NOT NULL REFERENCES actors(id),
    builder TEXT NOT NULL,
    model TEXT NOT NULL,
    at REAL NOT NULL,
    expires_at_ms INTEGER,
    decision TEXT CHECK (decision IN ('approved', 'declined')),
    decided_by TEXT REFERENCES actors(id),
    decided_at REAL,
    note TEXT NOT NULL DEFAULT '',
    cancelled_at REAL,
    FOREIGN KEY (order_id, revision) REFERENCES revisions(order_id, revision)
);
CREATE TRIGGER IF NOT EXISTS launches_fixed BEFORE UPDATE OF
    id, order_id, revision, requester, builder, model, at, expires_at_ms ON launches
BEGIN SELECT RAISE(ABORT, 'a launch request cannot be rewritten'); END;
CREATE TRIGGER IF NOT EXISTS launches_no_delete BEFORE DELETE ON launches
BEGIN SELECT RAISE(ABORT, 'launches cannot be deleted'); END;
"""

# Added in the same way, each with its first use.
_REPORTS = """
CREATE TABLE IF NOT EXISTS reports (
    worker TEXT PRIMARY KEY REFERENCES actors(id),
    sequence INTEGER NOT NULL,
    at REAL NOT NULL,
    valid_until REAL NOT NULL,
    work TEXT
);
"""
_ROUTES = """
CREATE TABLE IF NOT EXISTS routes (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    workers TEXT NOT NULL
);
"""

_APPEND_ONLY = (
    "blobs", "revisions", "settlements", "submissions", "reviews", "events", "audience", "receipts",
)


def _split(script: str) -> Iterator[str]:
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ""


def _statements() -> Iterator[str]:
    yield from _split(_SCHEMA + _LAUNCHES + _REPORTS + _ROUTES)
    for table in _APPEND_ONLY:
        for change in ("UPDATE", "DELETE"):
            yield (
                f"CREATE TRIGGER {table}_no_{change.lower()} BEFORE {change} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
            )
    yield f"PRAGMA application_id = {APPLICATION_ID}"
    yield f"PRAGMA user_version = {SCHEMA_VERSION}"


def _actor(row: sqlite3.Row) -> ActorRecord:
    actor = Actor(row["id"], row["principal"], frozenset(json.loads(row["roles"])))
    return ActorRecord(actor, row["token_hash"], row["retired_at"])


def _share(row: sqlite3.Row) -> Share:
    consented = row["consented"]
    return Share(
        row["id"], row["worker"], Terms(**json.loads(row["offered"])),
        Terms(**json.loads(consented)) if consented else None, row["withdrawn_by"],
    )


def _order(row: sqlite3.Row) -> OrderRecord:
    return OrderRecord(row["id"], row["creator"], row["revision"], row["cancelled_at"])


def _attempt(row: sqlite3.Row) -> AttemptRecord:
    return AttemptRecord(
        row["id"], row["order_id"], row["revision"], row["input_digest"], row["worker"],
        row["share_id"], row["delivery_share_id"], row["units"], row["begin_by"], row["state"],
        row["result_digest"],
    )


def _launch(row: sqlite3.Row) -> LaunchRecord:
    return LaunchRecord(
        row["id"], row["order_id"], row["revision"], row["requester"], row["builder"],
        row["model"], row["at"], row["expires_at_ms"], row["decision"], row["decided_by"],
        row["decided_at"], row["note"], row["cancelled_at"],
    )


def _submission(row: sqlite3.Row) -> Submission:
    return Submission(
        row["id"], row["order_id"], row["revision"], row["input_digest"], row["digest"],
        row["worker"], row["at"],
    )


def _marks(values: tuple[Any, ...]) -> str:
    return ",".join("?" * len(values))


class SQLiteTransaction:
    """`ProjectTransaction` on an open SQLite transaction. The schema enforces its promises."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def _one(self, statement: str, *args: Any) -> sqlite3.Row | None:
        return self._db.execute(statement, args).fetchone()

    def _all(self, statement: str, *args: Any) -> list[sqlite3.Row]:
        return self._db.execute(statement, args).fetchall()

    # Project and people

    def project_id(self) -> str:
        return self._one("SELECT id FROM project")["id"]

    def policy(self) -> tuple[int, Policy]:
        row = self._one("SELECT policy_version, policy FROM project")
        return row["policy_version"], Policy(**json.loads(row["policy"]))

    def set_policy(self, version: int, policy: Policy) -> None:
        self._db.execute(
            "UPDATE project SET policy_version = ?, policy = ?",
            (version, canonical(asdict(policy))),
        )

    def actor(self, actor_id: str) -> ActorRecord | None:
        row = self._one("SELECT * FROM actors WHERE id = ?", actor_id)
        return _actor(row) if row else None

    def actor_by_code(self, code_hash: str) -> ActorRecord | None:
        row = self._one("SELECT * FROM actors WHERE code_hash = ?", code_hash)
        return _actor(row) if row else None

    def actor_by_token(self, token_hash: str) -> ActorRecord | None:
        row = self._one("SELECT * FROM actors WHERE token_hash = ?", token_hash)
        return _actor(row) if row else None

    def actors_of(self, principal: str) -> list[ActorRecord]:
        rows = self._all("SELECT * FROM actors WHERE principal = ? ORDER BY rowid", principal)
        return [_actor(row) for row in rows]

    def add_actor(
        self, actor: Actor, *, code_hash: str | None = None, token_hash: str | None = None
    ) -> None:
        self._db.execute(
            "INSERT INTO actors (id, principal, roles, code_hash, token_hash)"
            " VALUES (?, ?, ?, ?, ?)",
            (actor.actor_id, actor.principal, canonical(sorted(actor.roles)), code_hash,
             token_hash),
        )

    def set_token(self, actor_id: str, token_hash: str) -> None:
        self._db.execute("UPDATE actors SET token_hash = ? WHERE id = ?", (token_hash, actor_id))

    def retire_actor(self, actor_id: str, at: float) -> None:
        self._db.execute("UPDATE actors SET retired_at = ? WHERE id = ?", (at, actor_id))

    # Shares

    def share(self, share_id: str) -> Share | None:
        row = self._one("SELECT * FROM shares WHERE id = ?", share_id)
        return _share(row) if row else None

    def shares(self, viewer: Viewer) -> list[Share]:
        return [_share(row) for row in self._all(
            "SELECT s.* FROM shares s JOIN actors a ON a.id = s.worker"
            " WHERE ? OR a.id = ? OR a.principal = ? ORDER BY s.rowid",
            viewer.everything, viewer.actor_id, viewer.principal,
        )]

    def live_shares(self) -> list[Share]:
        return [_share(row) for row in self._all(
            "SELECT s.* FROM shares s JOIN actors a ON a.id = s.worker"
            " WHERE s.withdrawn_by IS NULL AND s.consented IS NOT NULL AND a.retired_at IS NULL"
            " ORDER BY s.rowid"
        )]

    def usage(self, share_id: str, open_states: Iterable[str]) -> Usage:
        states = tuple(open_states)
        return Usage(*self._one(
            f"SELECT COUNT(*), COALESCE(SUM(a.state IN ({_marks(states)})), 0),"
            " COALESCE(SUM(COALESCE(s.units, a.units, 0)), 0)"
            " FROM attempts a LEFT JOIN settlements s ON s.attempt_id = a.id"
            " WHERE a.share_id = ? AND a.state != 'released'",
            *states, share_id,
        ))

    def add_share(self, share_id: str, worker: str, offered: Terms) -> None:
        self._db.execute(
            "INSERT INTO shares (id, worker, offered) VALUES (?, ?, ?)",
            (share_id, worker, canonical(asdict(offered))),
        )

    def set_consent(self, share_id: str, terms: Terms) -> None:
        self._db.execute(
            "UPDATE shares SET consented = ? WHERE id = ?", (canonical(asdict(terms)), share_id)
        )

    def withdraw_share(self, share_id: str, by: str, at: float) -> None:
        self._db.execute(
            "UPDATE shares SET withdrawn_by = ?, withdrawn_at = ? WHERE id = ?", (by, at, share_id)
        )

    # Orders

    def order(self, order_id: str) -> OrderRecord | None:
        row = self._one("SELECT * FROM orders WHERE id = ?", order_id)
        return _order(row) if row else None

    def orders(self, viewer: Viewer) -> list[OrderRecord]:
        return [_order(row) for row in self._all(
            "SELECT * FROM orders WHERE ? OR creator = ? ORDER BY rowid",
            viewer.everything, viewer.actor_id,
        )]

    def claimable_orders(self) -> list[OrderRecord]:
        return [_order(row) for row in self._all(
            "SELECT o.* FROM orders o LEFT JOIN attempts a ON a.order_id = o.id"
            " AND a.revision = o.revision AND a.state != 'released'"
            " WHERE o.cancelled_at IS NULL AND (a.id IS NULL OR a.state = 'claimed')"
            " ORDER BY o.rowid"
        )]

    def add_order(self, order_id: str, creator: str) -> None:
        self._db.execute(
            "INSERT INTO orders (id, creator, revision) VALUES (?, ?, 1)", (order_id, creator)
        )

    def set_revision(self, order_id: str, revision: int) -> None:
        self._db.execute("UPDATE orders SET revision = ? WHERE id = ?", (revision, order_id))

    def cancel_order(self, order_id: str, at: float) -> None:
        self._db.execute("UPDATE orders SET cancelled_at = ? WHERE id = ?", (at, order_id))

    def revision(self, order_id: str, revision: int) -> RevisionRecord | None:
        row = self._one(
            "SELECT digest, manifest FROM revisions WHERE order_id = ? AND revision = ?",
            order_id, revision,
        )
        return RevisionRecord(row["digest"], row["manifest"]) if row else None

    def add_revision(self, order_id: str, revision: int, digest: str, manifest: str) -> None:
        self._db.execute(
            "INSERT INTO revisions VALUES (?, ?, ?, ?)", (order_id, revision, digest, manifest)
        )

    def content(self, digest: str) -> bytes | None:
        row = self._one("SELECT content FROM blobs WHERE digest = ?", digest)
        return row["content"] if row else None

    def put_content(self, digest: str, content: bytes) -> None:
        self._db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (digest, content))

    # Attempts

    def attempt(self, attempt_id: str) -> AttemptRecord | None:
        row = self._one("SELECT * FROM attempts WHERE id = ?", attempt_id)
        return _attempt(row) if row else None

    def holder(self, order_id: str, revision: int) -> AttemptRecord | None:
        row = self._one(
            "SELECT * FROM attempts WHERE order_id = ? AND revision = ? AND state != 'released'",
            order_id, revision,
        )
        return _attempt(row) if row else None

    def attempts(self, viewer: Viewer) -> list[AttemptRecord]:
        return [_attempt(row) for row in self._all(
            "SELECT t.* FROM attempts t JOIN actors a ON a.id = t.worker"
            " JOIN orders o ON o.id = t.order_id"
            " WHERE ? OR a.id = ? OR o.creator = ? OR a.principal = ?"
            " ORDER BY t.rowid",
            viewer.everything, viewer.actor_id, viewer.actor_id, viewer.principal,
        )]

    def worker_attempts(self, worker: str, states: Iterable[str]) -> list[AttemptRecord]:
        wanted = tuple(states)
        return [_attempt(row) for row in self._all(
            f"SELECT * FROM attempts WHERE worker = ? AND state IN ({_marks(wanted)})"
            " ORDER BY rowid",
            worker, *wanted,
        )]

    def delivering_attempts(self, share_id: str, states: Iterable[str]) -> list[AttemptRecord]:
        wanted = tuple(states)
        return [_attempt(row) for row in self._all(
            f"SELECT * FROM attempts WHERE delivery_share_id = ? AND state IN ({_marks(wanted)})"
            " ORDER BY rowid",
            share_id, *wanted,
        )]

    def share_claims(self, share_id: str) -> list[AttemptRecord]:
        return [_attempt(row) for row in self._all(
            "SELECT * FROM attempts WHERE state = 'claimed' AND share_id = ? ORDER BY rowid",
            share_id,
        )]

    def order_claims(self, order_id: str) -> list[AttemptRecord]:
        return [_attempt(row) for row in self._all(
            "SELECT * FROM attempts WHERE state = 'claimed' AND order_id = ? ORDER BY rowid",
            order_id,
        )]

    def add_attempt(self, attempt: AttemptRecord) -> None:
        self._db.execute(
            "INSERT INTO attempts (id, order_id, revision, input_digest, worker, share_id,"
            " delivery_share_id, units, begin_by, state, result_digest)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (attempt.attempt_id, attempt.order_id, attempt.revision, attempt.input_digest,
             attempt.worker, attempt.share_id, attempt.delivery_share_id, attempt.units,
             attempt.begin_by, attempt.state, attempt.result_digest),
        )

    def set_state(self, attempt_id: str, state: str) -> None:
        self._db.execute("UPDATE attempts SET state = ? WHERE id = ?", (state, attempt_id))

    def set_result(self, attempt_id: str, digest: str) -> None:
        self._db.execute(
            "UPDATE attempts SET result_digest = ? WHERE id = ?", (digest, attempt_id)
        )

    def set_delivery_share(self, attempt_id: str, share_id: str) -> None:
        self._db.execute(
            "UPDATE attempts SET delivery_share_id = ? WHERE id = ?", (share_id, attempt_id)
        )

    def settlement(self, attempt_id: str) -> Settlement | None:
        row = self._one("SELECT * FROM settlements WHERE attempt_id = ?", attempt_id)
        if row is None:
            return None
        return Settlement(attempt_id, row["units"], bool(row["measured"]), row["at"])

    def add_settlement(self, settlement: Settlement) -> None:
        self._db.execute(
            "INSERT INTO settlements VALUES (?, ?, ?, ?)",
            (settlement.attempt_id, settlement.units, settlement.measured, settlement.at),
        )

    # Launch requests

    def _has(self, table: str) -> bool:
        return self._one(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", table
        ) is not None

    def _add(self, table: str, script: str) -> None:
        if not self._has(table):
            for statement in _split(script):
                self._db.execute(statement)

    def _has_launches(self) -> bool:
        return self._has("launches")

    def launch(self, launch_id: str) -> LaunchRecord | None:
        if not self._has_launches():
            return None
        row = self._one("SELECT * FROM launches WHERE id = ?", launch_id)
        return _launch(row) if row else None

    def launches(self) -> list[LaunchRecord]:
        if not self._has_launches():
            return []
        return [_launch(row) for row in self._all("SELECT * FROM launches ORDER BY rowid")]

    def preferred_revisions(self, worker: str, at_ms: float) -> set[tuple[str, int]]:
        if not self._has_launches():
            return set()
        return {(row["order_id"], row["revision"]) for row in self._all(
            "SELECT l.order_id, l.revision FROM launches l JOIN actors a ON l.requester = a.id"
            " WHERE l.builder = ? AND l.decision = 'approved' AND l.cancelled_at IS NULL"
            " AND a.retired_at IS NULL AND (l.expires_at_ms IS NULL OR l.expires_at_ms > ?)",
            worker, at_ms,
        )}

    def add_launch(self, launch: LaunchRecord) -> None:
        self._add("launches", _LAUNCHES)
        self._db.execute(
            "INSERT INTO launches (id, order_id, revision, requester, builder, model, at,"
            " expires_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (launch.launch_id, launch.order_id, launch.revision, launch.requester,
             launch.builder_id, launch.model, launch.at, launch.expires_at_ms),
        )

    def decide_launch(self, launch_id: str, decision: str, by: str, at: float, note: str) -> None:
        self._db.execute(
            "UPDATE launches SET decision = ?, decided_by = ?, decided_at = ?, note = ?"
            " WHERE id = ?",
            (decision, by, at, note, launch_id),
        )

    def cancel_launch(self, launch_id: str, at: float) -> None:
        self._db.execute("UPDATE launches SET cancelled_at = ? WHERE id = ?", (at, launch_id))

    # Reports and routes

    def report(self, worker: str) -> ReportRecord | None:
        if not self._has("reports"):
            return None
        row = self._one("SELECT * FROM reports WHERE worker = ?", worker)
        return ReportRecord(
            row["sequence"], row["at"], row["valid_until"], row["work"]) if row else None

    def set_report(self, worker: str, report: ReportRecord) -> None:
        self._add("reports", _REPORTS)
        self._db.execute(
            "INSERT OR REPLACE INTO reports VALUES (?, ?, ?, ?, ?)",
            (worker, report.sequence, report.at, report.valid_until, report.work),
        )

    def route(self, order_id: str) -> tuple[str, ...]:
        if not self._has("routes"):
            return ()
        row = self._one("SELECT workers FROM routes WHERE order_id = ?", order_id)
        return tuple(json.loads(row["workers"])) if row else ()

    def set_route(self, order_id: str, workers: tuple[str, ...]) -> None:
        self._add("routes", _ROUTES)
        self._db.execute("INSERT OR REPLACE INTO routes VALUES (?, ?)",
                         (order_id, canonical(workers)))

    # Results and reviews

    def submission(self, attempt_id: str) -> Submission | None:
        row = self._one(
            "SELECT t.*, s.digest, s.at FROM submissions s JOIN attempts t ON t.id = s.attempt_id"
            " WHERE s.attempt_id = ?",
            attempt_id,
        )
        return _submission(row) if row else None

    def unreviewed(self) -> list[tuple[AttemptRecord, str]]:
        return [(_attempt(row), row["creator"]) for row in self._all(
            "SELECT t.*, o.creator FROM attempts t"
            " JOIN orders o ON o.id = t.order_id AND o.revision = t.revision"
            " LEFT JOIN reviews r ON r.attempt_id = t.id"
            " WHERE t.state = 'submitted' AND o.cancelled_at IS NULL AND r.attempt_id IS NULL"
            " ORDER BY t.rowid"
        )]

    def add_submission(self, attempt_id: str, digest: str, at: float) -> None:
        self._db.execute("INSERT INTO submissions VALUES (?, ?, ?)", (attempt_id, digest, at))

    def review(self, attempt_id: str) -> Review | None:
        row = self._one("SELECT * FROM reviews WHERE attempt_id = ?", attempt_id)
        if row is None:
            return None
        return Review(row["reviewer"], row["verdict"], row["note"], row["digest"], row["at"])

    def add_review(self, attempt_id: str, revision: int, review: Review) -> None:
        self._db.execute(
            "INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
            (attempt_id, revision, review.digest, review.reviewer, review.verdict, review.note,
             review.at),
        )

    # Events and receipts

    def last_event(self) -> int:
        return self._one("SELECT COALESCE(MAX(seq), 0) FROM events")[0]

    def events(self, scopes: Iterable[str], after: int, limit: int) -> list[Event]:
        wanted = tuple(scopes)
        return [
            Event(row["seq"], row["at"], row["kind"], row["actor"], json.loads(row["data"]))
            for row in self._all(
                "SELECT * FROM events WHERE seq IN (SELECT DISTINCT seq FROM audience"
                f" WHERE scope IN ({_marks(wanted)}) AND seq > ? ORDER BY seq LIMIT ?)"
                " ORDER BY seq",
                *wanted, after, limit,
            )
        ]

    def add_event(
        self, at: float, kind: str, actor_id: str, data: Mapping[str, Any], scopes: Iterable[str]
    ) -> None:
        seq = self._db.execute(
            "INSERT INTO events (at, kind, actor, data) VALUES (?, ?, ?, ?)",
            (at, kind, actor_id, canonical(data)),
        ).lastrowid
        self._db.executemany(
            "INSERT INTO audience VALUES (?, ?)", [(scope, seq) for scope in sorted(set(scopes))]
        )

    def receipt(self, actor_id: str, op: str, subject: str) -> ReceiptRecord | None:
        row = self._one(
            "SELECT * FROM receipts WHERE actor = ? AND op = ? AND subject = ?",
            actor_id, op, subject,
        )
        if row is None:
            return None
        return ReceiptRecord(
            row["fingerprint"],
            Receipt(row["id"], op, subject, row["at"], json.loads(row["result"])),
        )

    def add_receipt(
        self, actor_id: str, op: str, subject: str, fingerprint: str, at: float,
        result: Mapping[str, Any],
    ) -> Receipt:
        text = canonical(result)
        receipt_id = self._db.execute(
            "INSERT INTO receipts (actor, op, subject, fingerprint, at, result)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (actor_id, op, subject, fingerprint, at, text),
        ).lastrowid
        return Receipt(receipt_id, op, subject, at, json.loads(text))


class SQLiteStore:
    """`ProjectStore` as one connection behind a lock. SQLite coordinates others on the file."""

    def __init__(self, path: str | Path, *, create: bool = False):
        self._lock = threading.RLock()
        uri = f"{Path(path).resolve().as_uri()}?mode={'rwc' if create else 'rw'}"
        try:
            self._db = sqlite3.connect(
                uri, uri=True, timeout=30, isolation_level=None, check_same_thread=False
            )
        except sqlite3.OperationalError:
            raise NotFound("project", f"cannot open {path}") from None
        try:
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            if not create:
                self._check()
        except BaseException:
            self._db.close()
            raise

    def _check(self) -> None:
        found = [self._db.execute(f"PRAGMA {name}").fetchone()[0]
                 for name in ("application_id", "user_version")]
        if found != [APPLICATION_ID, SCHEMA_VERSION]:
            raise Conflict("not_a_project", "unrecognized file or schema version")
        self._db.execute("PRAGMA journal_mode = WAL")

    def initialize(
        self, project_id: str, policy: Policy, owner: Actor, token_hash: str
    ) -> None:
        with self.transaction(write=True) as records:
            if self._db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise Conflict("exists", "that file is already in use")
            for statement in _statements():
                self._db.execute(statement)
            self._db.execute(
                "INSERT INTO project VALUES (1, ?, 1, ?)", (project_id, canonical(asdict(policy)))
            )
            records.add_actor(owner, token_hash=token_hash)
        with self._lock:
            self._check()

    @contextmanager
    def transaction(self, *, write: bool) -> Iterator[SQLiteTransaction]:
        """Writers take SQLite's single write lock up front, so checks and changes are atomic."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield SQLiteTransaction(self._db)
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._db.close()
