"""The runner's private SQLite journal: evidence of local effects, nothing more.

It records an intent before each step whose outcome could be lost, and holds the
one definition of which local step may follow which. The hub alone decides the
project outcome.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .protocol import new_id, sha256_hex

SCHEMA_VERSION = "1"

# state -> states that may follow. A state with no successor is final.
TRANSITIONS: dict[str, frozenset[str]] = {
    "claiming": frozenset({"claimed", "refused"}),
    "claimed": frozenset({"beginning", "released", "rejected"}),
    "beginning": frozenset({"sending", "released", "conflict"}),
    "sending": frozenset({"running", "released", "uncertain"}),
    "uncertain": frozenset({"running", "released"}),
    # released only if "sent" was never reported, because the hub does not take that back
    "running": frozenset({"captured", "failed", "released"}),
    # settled only from the hub's receipt for a submit made before a recovery
    "captured": frozenset({"submitting", "settled", "withheld", "conflict"}),
    "submitting": frozenset({"settled", "withheld", "conflict"}),
    # captured only through a newly recovered share, settled only from the hub's receipt
    "withheld": frozenset({"captured", "settled", "conflict"}),
    "refused": frozenset(),  # the hub declined the claim
    "released": frozenset(),  # proven unsent; the hub may offer it again
    "rejected": frozenset(),  # proven unsent; the input did not suit this share
    "failed": frozenset(),  # the provider ended without a result
    "conflict": frozenset(),  # hub evidence contradicts this journal
    "settled": frozenset(),  # the hub acknowledged these exact bytes
}
OPEN = tuple(s for s, following in TRANSITIONS.items() if following)
UNUSED = ("refused", "released", "rejected")  # proven unsent, however often it happens
OCCUPYING = ("claiming", "claimed", "beginning", "sending", "uncertain", "running")


def _in(states: Iterable[str]) -> str:
    return "(" + ",".join(f"'{s}'" for s in states) + ")"


# Attempts that leave their revision free for a new one. This journal sent nothing in an
# `already_begun` conflict, and the hub offers the order again only once whoever did begin
# it has proven that nothing was sent. Every other attempt may have been sent.
_FREE = f"(state IN {_in(UNUSED)} OR (state = 'conflict' AND reason IS 'already_begun'))"

_SCHEMA = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE attempts (
    attempt_id    TEXT PRIMARY KEY,
    project       TEXT NOT NULL,
    order_id      TEXT NOT NULL,
    revision      INTEGER NOT NULL,
    input_digest  TEXT NOT NULL,
    kind          TEXT NOT NULL,
    needs         TEXT NOT NULL,
    requester     TEXT NOT NULL,
    share_id      TEXT NOT NULL,
    harness       TEXT NOT NULL,
    state         TEXT NOT NULL,
    reason        TEXT,
    spec          BLOB,
    refs          TEXT NOT NULL DEFAULT '{{}}',
    result        BLOB,
    result_digest TEXT,
    units         INTEGER,
    receipt_id    TEXT,
    denied        TEXT,
    withdrawal    TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE reports (
    seq        INTEGER PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES attempts,
    outcome    TEXT NOT NULL,
    delivered  TEXT,
    UNIQUE (attempt_id, outcome)
);
CREATE TABLE events (
    seq        INTEGER PRIMARY KEY,
    at         REAL NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES attempts,
    event      TEXT NOT NULL,
    detail     TEXT
);
"""

# Indexes hold no evidence, so a journal from an earlier release gets these when it is opened.
# The one dropped here kept a rejected revision locked for good.
_INDEXES = (
    "DROP INDEX IF EXISTS one_attempt_per_revision",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_possible_send_per_revision"
    f" ON attempts (project, order_id, revision) WHERE NOT {_FREE}",
    "CREATE INDEX IF NOT EXISTS attempts_by_revision ON attempts (project, order_id, revision)",
    "CREATE INDEX IF NOT EXISTS events_by_attempt ON events (attempt_id)",
)


class JournalBusy(Exception):
    """Another live runner holds this journal."""


class JournalMismatch(Exception):
    """The journal belongs to another runner, owner or schema."""


class StaleTransition(Exception):
    """The attempt was not in the state the caller acted on."""


@dataclass(frozen=True)
class LocalAttempt:
    attempt_id: str
    project: str
    order_id: str
    revision: int
    input_digest: str
    kind: str
    needs: tuple[str, ...]
    requester: str  # the principal whose work this is
    share_id: str
    harness: str
    state: str
    reason: str | None
    spec: bytes | None
    refs: Mapping[str, str]
    result: bytes | None
    result_digest: str | None
    units: int | None
    receipt_id: str | None
    denied: str | None  # why the current share may no longer export
    withdrawal: str | None  # what the harness said when the current share ended
    created_at: float
    updated_at: float


class Journal:
    """One runner's journal. Holds an exclusive lease for as long as it is open.

    The lease is an open transaction on a sibling SQLite file, so the operating
    system drops it if the process dies. Without it, a second runner could look
    up a send that the first is still making and wrongly conclude it never was.
    """

    def __init__(self, path: Path, *, runner_id: str, owner: str,
                 clock: Callable[[], float] = time.time):
        self.path, self.owner, self._clock = Path(path), owner, clock
        self._db: sqlite3.Connection | None = None
        self._lease = sqlite3.connect(
            self.path.with_name(self.path.name + ".lease"), timeout=0, isolation_level=None)
        try:
            self._lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self._lease.close()
            raise JournalBusy(str(self.path)) from exc
        try:
            self._db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._bind({"schema": SCHEMA_VERSION, "runner_id": runner_id, "owner": owner})
        except BaseException:
            self.close()
            raise

    def _bind(self, expected: dict[str, str]) -> None:
        with self._write():
            if not self._db.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
                for statement in _SCHEMA.split(";\n"):
                    if statement.strip():
                        self._db.execute(statement)
                for key, value in expected.items():
                    self._set(key, value)
            found = {key: self._meta(key) for key in expected}
        if found != expected:
            raise JournalMismatch(f"journal is bound to {found}, not {expected}")
        with self._write():
            for statement in _INDEXES:
                self._db.execute(statement)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
        self._lease.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _write(self) -> "_Transaction":
        return _Transaction(self._db)

    def _meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row and row[0]

    def _set(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    # --- position in each project's hub history ---

    def cursor(self, project: str) -> int:
        return int(self._meta(f"cursor:{project}") or 0)

    def save_cursor(self, project: str, cursor: int) -> None:
        if cursor != self.cursor(project):
            with self._write():
                self._set(f"cursor:{project}", str(cursor))

    def halted(self, project: str) -> str | None:
        return self._meta(f"halted:{project}")

    def halt(self, project: str, reason: str) -> None:
        with self._write():
            self._set(f"halted:{project}", reason)

    def clear_halt(self, project: str, *, cursor: int) -> None:
        """Owner action, after reconciling by hand. The runner never calls this."""
        with self._write():
            self._db.execute("DELETE FROM meta WHERE key=?", (f"halted:{project}",))
            self._set(f"cursor:{project}", str(cursor))

    # --- attempts ---

    def intend(self, *, project: str, order_id: str, revision: int, input_digest: str,
               kind: str, needs: tuple[str, ...], requester: str, share_id: str,
               harness: str) -> LocalAttempt | None:
        """Record the intent to claim. None if an attempt here may have sent this revision,
        or still might. Attempts proven unsent never stand in the way, however many."""
        attempt_id, now = new_id(), self._clock()
        with self._write():
            if self._db.execute(
                    "SELECT 1 FROM attempts WHERE project=? AND order_id=? AND revision=?"
                    f" AND NOT {_FREE}", (project, order_id, revision)).fetchone():
                return None
            self._db.execute(
                "INSERT INTO attempts (attempt_id, project, order_id, revision, input_digest,"
                " kind, needs, requester, share_id, harness, state, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,'claiming',?,?)",
                (attempt_id, project, order_id, revision, input_digest, kind,
                 json.dumps(needs), requester, share_id, harness, now, now))
            self._event(attempt_id, "claiming")
        return self.get(attempt_id)

    def get(self, attempt_id: str) -> LocalAttempt:
        row = self._db.execute(
            "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise KeyError(attempt_id)
        return _attempt(row)

    def attempts(self, project: str, *, open_only: bool = False) -> list[LocalAttempt]:
        only = f"AND state IN {_in(OPEN)}" if open_only else ""
        return [_attempt(r) for r in self._db.execute(
            f"SELECT * FROM attempts WHERE project=? {only} ORDER BY created_at, rowid",
            (project,))]

    def known(self, project: str, attempt_ids: Iterable[str]) -> list[LocalAttempt]:
        """Those of these attempts that are in this journal."""
        rows = (self._db.execute("SELECT * FROM attempts WHERE project=? AND attempt_id=?",
                                 (project, attempt_id)).fetchone() for attempt_id in attempt_ids)
        return [_attempt(row) for row in rows if row is not None]

    def note_input_bytes(self, attempt: LocalAttempt, size: int) -> None:
        with self._write():
            self._event(attempt.attempt_id, "input_bytes", str(size))

    def input_bytes(self, project: str, order_id: str, revision: int,
                    input_digest: str) -> int | None:
        """The size measured here when these exact inputs were found too large."""
        row = self._db.execute(
            "SELECT e.detail FROM attempts a JOIN events e USING (attempt_id)"
            " WHERE a.project=? AND a.order_id=? AND a.revision=? AND a.input_digest=?"
            " AND e.event='input_bytes' ORDER BY e.seq DESC LIMIT 1",
            (project, order_id, revision, input_digest)).fetchone()
        return row and int(row[0])

    def non_sends(self, project: str, order_id: str, revision: int,
                  reasons: Iterable[str]) -> dict[str, int]:
        """How often each harness was released from this revision for one of these reasons."""
        return dict(self._db.execute(
            "SELECT harness, COUNT(*) FROM attempts WHERE project=? AND order_id=? AND revision=?"
            f" AND state='released' AND reason IN {_in(reasons)} GROUP BY harness",
            (project, order_id, revision)).fetchall())

    def usage(self, project: str, share_id: str, *, excluding: str = "") -> tuple[int, int]:
        """(attempts occupying a worker, attempts counted against the total).
        An attempt whose permission has ended no longer occupies a slot."""
        return tuple(self._db.execute(
            f"SELECT COALESCE(SUM(state IN {_in(OCCUPYING)} AND denied IS NULL), 0),"
            f" COALESCE(SUM(state NOT IN {_in(UNUSED)}), 0)"
            " FROM attempts WHERE project=? AND share_id=? AND attempt_id<>?",
            (project, share_id, excluding)).fetchone())

    def move(self, attempt: LocalAttempt, to: str, *, reason: str | None = None,
             report: str | None = None, refs: Mapping[str, str] | None = None,
             spec: bytes | None = None, result: bytes | None = None,
             units: int | None = None, receipt_id: str | None = None) -> LocalAttempt:
        """Compare-and-set one step, with its evidence and hub report, atomically. An attempt
        proven unsent keeps no copy of its input: it needs none, and there may be many."""
        if to not in TRANSITIONS[attempt.state]:
            raise StaleTransition(f"{attempt.state} -> {to} is not a transition")
        if (attempt.state, to) == ("running", "released") and self.reported(attempt, "sent"):
            raise StaleTransition("this attempt was reported as sent")
        columns: dict[str, object] = {"state": to, "reason": reason, "updated_at": self._clock()}
        if refs:
            columns["refs"] = json.dumps({**attempt.refs, **refs}, sort_keys=True)
        if result is not None:
            columns |= {"result": result, "result_digest": sha256_hex(result)}
        if units is not None:
            columns["units"] = units
        if spec is not None or to in UNUSED:
            columns["spec"] = spec
        if receipt_id is not None:
            columns["receipt_id"] = receipt_id
        with self._write():
            changed = self._db.execute(
                f"UPDATE attempts SET {', '.join(f'{c}=?' for c in columns)}"
                " WHERE attempt_id=? AND state=?",
                (*columns.values(), attempt.attempt_id, attempt.state)).rowcount
            if changed != 1:
                raise StaleTransition(f"{attempt.attempt_id} is no longer {attempt.state}")
            self._event(attempt.attempt_id, to, reason)
            if report:
                self._db.execute("INSERT OR IGNORE INTO reports (attempt_id, outcome)"
                                 " VALUES (?,?)", (attempt.attempt_id, report))
        return self.get(attempt.attempt_id)

    def deny(self, attempt: LocalAttempt, reason: str) -> LocalAttempt:
        """End export under the current share, for good. The first reason stays."""
        with self._write():
            if self._db.execute("UPDATE attempts SET denied=? WHERE attempt_id=?"
                                " AND denied IS NULL", (reason, attempt.attempt_id)).rowcount:
                self._event(attempt.attempt_id, "denied", reason)
        return self.get(attempt.attempt_id)

    def rebind(self, attempt: LocalAttempt, share_id: str) -> LocalAttempt:
        """Follow the hub's explicit recovery onto a different share. The denial and
        withdrawal belonged to the old one, and stay in this attempt's events."""
        if share_id == attempt.share_id:
            raise StaleTransition("recovery needs a different share")
        with self._write():
            self._db.execute("UPDATE attempts SET share_id=?, denied=NULL, withdrawal=NULL"
                             " WHERE attempt_id=?", (share_id, attempt.attempt_id))
            self._event(attempt.attempt_id, "recovered", share_id)
        return self.get(attempt.attempt_id)

    def note_withdrawal(self, attempt: LocalAttempt, status: str) -> LocalAttempt:
        with self._write():
            self._db.execute("UPDATE attempts SET withdrawal=? WHERE attempt_id=?",
                             (status, attempt.attempt_id))
            self._event(attempt.attempt_id, "withdrawal", status)
        return self.get(attempt.attempt_id)

    # --- hub reports: committed with the state change, delivered later in order ---

    def pending_reports(self, project: str) -> list[tuple[int, str, LocalAttempt]]:
        rows = self._db.execute(
            "SELECT r.seq, r.outcome, r.attempt_id FROM reports r JOIN attempts USING (attempt_id)"
            " WHERE delivered IS NULL AND project=? ORDER BY r.seq", (project,)).fetchall()
        return [(seq, outcome, self.get(attempt_id)) for seq, outcome, attempt_id in rows]

    def reported(self, attempt: LocalAttempt, outcome: str) -> bool:
        """Was this report ever recorded here, whether or not the hub has it yet?"""
        return self._db.execute("SELECT 1 FROM reports WHERE attempt_id=? AND outcome=?",
                                (attempt.attempt_id, outcome)).fetchone() is not None

    def close_report(self, seq: int, answer: str) -> None:
        with self._write():
            self._db.execute("UPDATE reports SET delivered=? WHERE seq=?", (answer, seq))

    # --- audit ---

    def events(self, attempt_id: str) -> list[tuple[str, str | None]]:
        return [tuple(r) for r in self._db.execute(
            "SELECT event, detail FROM events WHERE attempt_id=? ORDER BY seq", (attempt_id,))]

    def _event(self, attempt_id: str, event: str, detail: str | None = None) -> None:
        self._db.execute("INSERT INTO events (at, attempt_id, event, detail) VALUES (?,?,?,?)",
                         (self._clock(), attempt_id, event, detail))


class _Transaction:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind: object, *_: object) -> None:
        self._db.execute("COMMIT" if kind is None else "ROLLBACK")


def _attempt(row: sqlite3.Row) -> LocalAttempt:
    values = dict(row)
    values["needs"] = tuple(json.loads(values["needs"]))
    values["refs"] = json.loads(values["refs"])
    return LocalAttempt(**values)
