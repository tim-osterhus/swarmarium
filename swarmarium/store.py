"""Transactional storage authority for Swarmarium (SQLite & PostgreSQL)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .auth import DEFAULT_TEST_ACTORS, DUMMY_TOKEN_HASH, hash_token, verify_token
from . import enrollment, routing
from .capabilities import validate_capabilities
from .models import (
    ALL_PERMISSIONS_SET,
    Actor,
    AuditEvent,
    AuditEventType,
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    LeaseInfo,
    MutationAction,
    MutationResult,
    NotFoundError,
    Review,
    ReviewVerdict,
    Submission,
    ValidationError,
    WorkOrder,
    WorkOrderStatus,
    canonical_json,
    hash_request,
    validate_actor_id,
    validate_idempotency_key,
    validate_lease_seconds,
    validate_non_empty_str,
    validate_optional_str,
    validate_payload_dict,
    validate_permissions,
    validate_sha256,
    validate_status_filter,
    validate_strict_int,
    validate_verdict,
)
from .workspace import validate_manifest

ClockFn = Callable[[], int]
ConnectFn = Callable[[str], Any]

_SQLITE_BUSY_TIMEOUT_MS = 5_000
_SQLITE_MAX_LOCK_RETRIES = 60
_PG_AUTHORITY_LOCK_NAMESPACE: int = 0x53574152  # "SWAR" signed INT4 namespace
_MAX_SAFE_SEQUENCE = (1 << 53) - 1
_URI_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_WIN_DRIVE_URI_PATH_RE = re.compile(r"^/[A-Za-z]:[\\/]")
_ENROLLMENT_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SESSION_TTL_MS = 300_000


def default_clock_ms() -> int:
    """Return current UTC epoch time in milliseconds."""
    return time.time_ns() // 1_000_000


def _load_postgres_connect() -> ConnectFn:
    """Lazily import psycopg (v3) or psycopg2 (v2) only when needed for PostgreSQL."""
    for mod_name in ("psycopg", "psycopg2"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        connect = getattr(mod, "connect", None)
        if callable(connect):
            return connect
    raise RuntimeError(
        "PostgreSQL DSN requires optional driver 'psycopg' (v3) or 'psycopg2' (v2). "
        "Install with: pip install 'psycopg[binary]>=3.1'"
    )


def _extract_uri_scheme(raw: str) -> str | None:
    match = _URI_SCHEME_RE.match(raw.lstrip())
    if match is None:
        return None
    return match.group(1).lower()


def _normalize_sqlite_path(dsn: str | os.PathLike[str]) -> str:
    raw = os.fspath(dsn)
    if not isinstance(raw, str):
        raise ValueError("SQLite path must be a string or path")
    if not raw or not raw.strip():
        raise ValueError("SQLite path must not be empty")
    scheme = _extract_uri_scheme(raw)
    if scheme is not None:
        if scheme != "sqlite":
            raise ValueError(
                f"Unsupported URI scheme '{scheme}' for SQLite store; "
                "expected a local path, ':memory:', or 'sqlite://' URI"
            )
        after_scheme = raw.lstrip()[len("sqlite://") :]
        if not after_scheme or not after_scheme.strip():
            raise ValueError("SQLite DSN path must not be empty")
        if after_scheme.startswith("/"):
            stripped_leading = after_scheme.lstrip("/")
            if not stripped_leading or not stripped_leading.strip():
                raise ValueError("SQLite DSN path must not be empty")
            if stripped_leading == ":memory:":
                return ":memory:"
            collapsed = "/" + stripped_leading
            if _WIN_DRIVE_URI_PATH_RE.match(collapsed) is not None:
                return collapsed[1:]
            return collapsed
        first_sep = len(after_scheme)
        for sep in ("/", "\\"):
            idx = after_scheme.find(sep)
            if idx != -1 and idx < first_sep:
                first_sep = idx
        if "@" in after_scheme[:first_sep]:
            raise ValueError(
                "SQLite URI must not include credentials or authority information"
            )
        return after_scheme
    return raw


@contextmanager
def _cursor(conn: Any) -> Iterator[Any]:
    cur = conn.cursor()
    try:
        yield cur
    finally:
        close_fn = getattr(cur, "close", None)
        if callable(close_fn):
            close_fn()


def _fetchone_dict(cur: Any) -> dict[str, Any] | None:
    row = cur.fetchone()
    if row is None:
        return None
    cols = [desc[0] for desc in cur.description]
    return dict(zip(cols, row))


def _fetchall_dicts(cur: Any) -> list[dict[str, Any]]:
    rows = cur.fetchall()
    if not rows:
        return []
    cols = [desc[0] for desc in cur.description]
    return [dict(zip(cols, row)) for row in rows]


def _is_sqlite_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class AuthorityStore:
    """Base transactional authority store implementing Swarmarium protocol invariants."""

    _placeholder: str = "?"
    _row_lock_clause: str = ""
    _audit_seq_column_ddl: str = "INTEGER PRIMARY KEY AUTOINCREMENT"

    def __init__(self, *, clock_fn: ClockFn | None = None) -> None:
        self._clock_fn: ClockFn = default_clock_ms if clock_fn is None else clock_fn

    @property
    def backend(self) -> str:
        raise NotImplementedError

    def _now_ms(self) -> int:
        now = self._clock_fn()
        if isinstance(now, bool) or not isinstance(now, int):
            raise RuntimeError("clock_fn must return an integer UTC epoch milliseconds value")
        return now

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[Any]:
        raise NotImplementedError

    def _is_unique_violation(self, exc: BaseException) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        """Close any persistent resources held by the store."""

    def __enter__(self) -> AuthorityStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _schema_statements(self) -> tuple[str, ...]:
        return (
            """
            CREATE TABLE IF NOT EXISTS actors (
                actor_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                permissions_json TEXT NOT NULL,
                active INTEGER NOT NULL CHECK (active IN (0, 1)),
                created_at_ms BIGINT NOT NULL,
                updated_at_ms BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS work_orders (
                work_order_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('OPEN', 'CLAIMED', 'SUBMITTED', 'APPROVED', 'CHANGES_REQUESTED')
                ),
                version INTEGER NOT NULL CHECK (version >= 1),
                fence_token INTEGER NOT NULL CHECK (fence_token >= 0),
                created_by TEXT NOT NULL REFERENCES actors(actor_id),
                active_holder_id TEXT NULL REFERENCES actors(actor_id),
                claimed_at_ms BIGINT NULL,
                lease_expires_at_ms BIGINT NULL,
                latest_submission_rev INTEGER NOT NULL CHECK (latest_submission_rev >= 0),
                created_at_ms BIGINT NOT NULL,
                updated_at_ms BIGINT NOT NULL,
                CHECK (
                    (
                        status = 'CLAIMED'
                        AND active_holder_id IS NOT NULL
                        AND claimed_at_ms IS NOT NULL
                        AND lease_expires_at_ms IS NOT NULL
                    )
                    OR (
                        status <> 'CLAIMED'
                        AND active_holder_id IS NULL
                        AND claimed_at_ms IS NULL
                        AND lease_expires_at_ms IS NULL
                    )
                )
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_work_orders_status ON work_orders (status)",
            "CREATE INDEX IF NOT EXISTS idx_work_orders_status_lease ON work_orders (status, lease_expires_at_ms)",
            """
            CREATE TABLE IF NOT EXISTS work_checkpoints (
                work_order_id TEXT NOT NULL REFERENCES work_orders(work_order_id),
                version INTEGER NOT NULL CHECK (version >= 1),
                fence_token INTEGER NOT NULL CHECK (fence_token >= 1),
                author_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                successor_actor_id TEXT NULL REFERENCES actors(actor_id),
                reviewer_actor_id TEXT NULL REFERENCES actors(actor_id),
                manifest_sha256 TEXT NOT NULL CHECK (LENGTH(manifest_sha256) = 64),
                manifest_json TEXT NOT NULL,
                created_at_ms BIGINT NOT NULL,
                PRIMARY KEY (work_order_id, version)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS submissions (
                submission_id TEXT PRIMARY KEY,
                work_order_id TEXT NOT NULL REFERENCES work_orders(work_order_id),
                revision INTEGER NOT NULL CHECK (revision >= 1),
                submitter_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                fence_token INTEGER NOT NULL CHECK (fence_token >= 1),
                artifact_ref TEXT NOT NULL,
                artifact_sha256 TEXT NOT NULL CHECK (LENGTH(artifact_sha256) = 64),
                test_evidence_json TEXT NOT NULL,
                created_at_ms BIGINT NOT NULL,
                UNIQUE (work_order_id, revision)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS reviews (
                review_id TEXT PRIMARY KEY,
                work_order_id TEXT NOT NULL REFERENCES work_orders(work_order_id),
                submission_revision INTEGER NOT NULL CHECK (submission_revision >= 1),
                artifact_sha256 TEXT NOT NULL CHECK (LENGTH(artifact_sha256) = 64),
                reviewer_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                verdict TEXT NOT NULL CHECK (verdict IN ('APPROVE', 'REQUEST_CHANGES')),
                notes TEXT NOT NULL,
                created_at_ms BIGINT NOT NULL,
                UNIQUE (work_order_id, submission_revision),
                FOREIGN KEY (work_order_id, submission_revision)
                    REFERENCES submissions(work_order_id, revision)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS audit_events (
                seq {self._audit_seq_column_ddl},
                event_type TEXT NOT NULL,
                work_order_id TEXT NOT NULL REFERENCES work_orders(work_order_id),
                actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                version INTEGER NOT NULL,
                fence_token INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_ms BIGINT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_audit_events_work_order_seq ON audit_events (work_order_id, seq)",
            """
            CREATE TABLE IF NOT EXISTS review_messages (
                message_id BIGINT PRIMARY KEY REFERENCES audit_events(seq),
                kind TEXT NOT NULL CHECK (kind IN ('REVIEW_REQUEST', 'REVIEW_COMPLETED')),
                sender_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                recipient_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                work_order_id TEXT NOT NULL,
                submission_revision INTEGER NOT NULL,
                context_ref_json TEXT NULL,
                verdict TEXT NULL CHECK (verdict IN ('APPROVE', 'REQUEST_CHANGES')),
                observed_at_ms BIGINT NULL,
                acknowledged_at_ms BIGINT NULL,
                UNIQUE (work_order_id, submission_revision, kind),
                FOREIGN KEY (work_order_id, submission_revision)
                    REFERENCES submissions(work_order_id, revision)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_review_messages_sender_seq "
            "ON review_messages (sender_actor_id, message_id)",
            "CREATE INDEX IF NOT EXISTS idx_review_messages_recipient_seq "
            "ON review_messages (recipient_actor_id, message_id)",
            """
            CREATE TABLE IF NOT EXISTS idempotency_records (
                actor_id TEXT NOT NULL REFERENCES actors(actor_id),
                action TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                response_status INTEGER NOT NULL,
                response_body_json TEXT NOT NULL,
                created_at_ms BIGINT NOT NULL,
                PRIMARY KEY (actor_id, action, idempotency_key)
            )
            """,
        )

    def init_schema(self) -> None:
        with self._transaction(write=True) as conn:
            with _cursor(conn) as cur:
                for stmt in self._schema_statements():
                    cur.execute(stmt.strip())

    def health_check(self) -> dict[str, Any]:
        with self._transaction(write=False) as conn:
            with _cursor(conn) as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {
            "status": "ok",
            "backend": self.backend,
            "server_time_ms": self._now_ms(),
        }

    # --- Row decoding helpers ---

    @staticmethod
    def _row_to_actor(row: dict[str, Any]) -> Actor:
        perms_raw = json.loads(row["permissions_json"])
        perms = tuple(sorted(str(p) for p in perms_raw))
        return Actor(
            actor_id=str(row["actor_id"]),
            display_name=str(row["display_name"]),
            permissions=perms,
            active=bool(int(row["active"])),
            token_hash=str(row["token_hash"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    @staticmethod
    def _row_to_work_order(row: dict[str, Any]) -> WorkOrder:
        return WorkOrder(
            work_order_id=str(row["work_order_id"]),
            title=str(row["title"]),
            description=str(row["description"]),
            payload=json.loads(row["payload_json"]),
            status=str(row["status"]),
            version=int(row["version"]),
            fence_token=int(row["fence_token"]),
            created_by=str(row["created_by"]),
            active_holder_id=(
                None if row["active_holder_id"] is None else str(row["active_holder_id"])
            ),
            claimed_at_ms=(
                None if row["claimed_at_ms"] is None else int(row["claimed_at_ms"])
            ),
            lease_expires_at_ms=(
                None
                if row["lease_expires_at_ms"] is None
                else int(row["lease_expires_at_ms"])
            ),
            latest_submission_rev=int(row["latest_submission_rev"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    @staticmethod
    def _row_to_submission(row: dict[str, Any]) -> Submission:
        return Submission(
            submission_id=str(row["submission_id"]),
            work_order_id=str(row["work_order_id"]),
            revision=int(row["revision"]),
            submitter_actor_id=str(row["submitter_actor_id"]),
            fence_token=int(row["fence_token"]),
            artifact_ref=str(row["artifact_ref"]),
            artifact_sha256=str(row["artifact_sha256"]),
            test_evidence=json.loads(row["test_evidence_json"]),
            created_at_ms=int(row["created_at_ms"]),
        )

    @staticmethod
    def _row_to_review(row: dict[str, Any]) -> Review:
        return Review(
            review_id=str(row["review_id"]),
            work_order_id=str(row["work_order_id"]),
            submission_revision=int(row["submission_revision"]),
            artifact_sha256=str(row["artifact_sha256"]),
            reviewer_actor_id=str(row["reviewer_actor_id"]),
            verdict=str(row["verdict"]),
            notes=str(row["notes"]),
            created_at_ms=int(row["created_at_ms"]),
        )

    @staticmethod
    def _row_to_audit_event(row: dict[str, Any]) -> AuditEvent:
        return AuditEvent(
            seq=int(row["seq"]),
            event_type=str(row["event_type"]),
            work_order_id=str(row["work_order_id"]),
            actor_id=str(row["actor_id"]),
            version=int(row["version"]),
            fence_token=int(row["fence_token"]),
            payload=json.loads(row["payload_json"]),
            created_at_ms=int(row["created_at_ms"]),
        )

    # --- Internal DB helpers ---

    def _authenticate_in_txn(self, conn: Any, token: str, *, now_ms: int | None = None) -> Actor:
        if not isinstance(token, str) or not token.strip():
            verify_token("", DUMMY_TOKEN_HASH)
            raise AuthenticationError("UNAUTHORIZED", "Missing or invalid bearer token")

        token_digest = hash_token(token)
        ph = self._placeholder
        with _cursor(conn) as cur:
            cur.execute(
                f"SELECT actor_id, display_name, token_hash, permissions_json, active, "
                f"created_at_ms, updated_at_ms "
                f"FROM actors WHERE token_hash = {ph}",
                (token_digest,),
            )
            row = _fetchone_dict(cur)

        if row is None:
            verify_token(token, DUMMY_TOKEN_HASH)
            raise AuthenticationError("UNAUTHORIZED", "Invalid bearer token")

        actor = self._row_to_actor(row)
        if not verify_token(token, actor.token_hash):
            raise AuthenticationError("UNAUTHORIZED", "Invalid bearer token")
        if not actor.active or not self._worker_is_current(conn, actor.actor_id, now_ms=now_ms):
            raise AuthenticationError(
                "ACTOR_INACTIVE",
                f"Actor '{actor.actor_id}' is inactive",
            )
        return actor

    def _worker_is_current(self, conn: Any, actor_id: str, *, now_ms: int | None = None) -> bool:
        """Check supplemental credentials if this backend enrolls workers."""
        return True

    @staticmethod
    def _require_pull_available(conn: Any, work_order_id: str, actor_id: str) -> None:
        """Only an enrolled SQLite project can have an unresolved launch."""
        if not isinstance(conn, sqlite3.Connection) or not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='launches'"
        ).fetchone():
            return
        if conn.execute(
            """SELECT 1 FROM launches WHERE unresolved=1 AND attempt_id IS NOT NULL
               AND (work_order_id=? OR active_builder=?)""", (work_order_id, actor_id),
        ).fetchone():
            raise ConflictError("LAUNCH_PENDING", "An admitted launch requires reconciliation")

    def _require_unmanaged_actor_admin(self, conn: Any) -> None:
        """Reject legacy actor writes when the backend uses enrollment."""

    @staticmethod
    def _require_permission(actor: Actor, permission: str) -> None:
        if not actor.has_permission(permission):
            raise AuthorizationError(
                "PERMISSION_DENIED",
                f"Actor '{actor.actor_id}' lacks required permission '{permission}'",
            )

    def _require_eligible_reviewer(
        self, conn: Any, submitter: Actor, reviewer_actor_id: str
    ) -> None:
        if not self._recipient_is_eligible(
            conn, reviewer_actor_id, submitter.actor_id, {"work:read", "work:review"}
        ):
            raise AuthorizationError(
                "INVALID_RECIPIENT",
                "Recipient must be another active actor with work:read and work:review",
            )

    def _require_eligible_checkpoint_recipients(
        self,
        conn: Any,
        author_id: str,
        successor_id: str | None,
        reviewer_id: str | None,
    ) -> None:
        recipients = (
            (successor_id, {"work:read", "work:claim", "work:submit"}),
            (reviewer_id, {"work:read", "work:review"}),
        )
        if successor_id is not None and successor_id == reviewer_id:
            raise AuthorizationError(
                "INVALID_RECIPIENT", "Successor and reviewer must be different actors"
            )
        for actor_id, required in recipients:
            if actor_id is not None and not self._recipient_is_eligible(
                conn, actor_id, author_id, required
            ):
                raise AuthorizationError(
                    "INVALID_RECIPIENT",
                    "Checkpoint recipients must be other active actors with the required permissions",
                )

    def _recipient_is_eligible(
        self, conn: Any, actor_id: str, sender_id: str, required: set[str]
    ) -> bool:
        ph = self._placeholder
        with _cursor(conn) as cur:
            cur.execute(
                f"SELECT permissions_json FROM actors "
                f"WHERE actor_id = {ph} AND actor_id <> {ph} AND active = 1",
                (actor_id, sender_id),
            )
            row = cur.fetchone()
        return (
            row is not None
            and required.issubset(json.loads(row[0]))
            and self._worker_is_current(conn, actor_id)
        )

    def _lookup_idempotency(
        self,
        conn: Any,
        actor_id: str,
        action: str,
        idempotency_key: str,
        request_hash: str,
    ) -> MutationResult | None:
        ph = self._placeholder
        with _cursor(conn) as cur:
            cur.execute(
                f"SELECT request_hash, response_status, response_body_json "
                f"FROM idempotency_records "
                f"WHERE actor_id = {ph} AND action = {ph} AND idempotency_key = {ph}",
                (actor_id, action, idempotency_key),
            )
            row = _fetchone_dict(cur)

        if row is None:
            return None
        if str(row["request_hash"]) != request_hash:
            raise ConflictError(
                "IDEMPOTENCY_KEY_MISMATCH",
                f"Idempotency-Key '{idempotency_key}' was already used with a different request payload or target",
            )
        return MutationResult(
            status_code=int(row["response_status"]),
            body=json.loads(row["response_body_json"]),
            replayed=True,
        )

    def _insert_idempotency(
        self,
        conn: Any,
        *,
        actor_id: str,
        action: str,
        idempotency_key: str,
        request_hash: str,
        response_status: int,
        response_body: dict[str, Any],
        created_at_ms: int,
    ) -> None:
        ph = self._placeholder
        with _cursor(conn) as cur:
            cur.execute(
                f"INSERT INTO idempotency_records "
                f"(actor_id, action, idempotency_key, request_hash, response_status, "
                f"response_body_json, created_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                (
                    actor_id,
                    action,
                    idempotency_key,
                    request_hash,
                    response_status,
                    canonical_json(response_body),
                    created_at_ms,
                ),
            )

    def _insert_audit_event(
        self,
        conn: Any,
        *,
        event_type: str,
        work_order_id: str,
        actor_id: str,
        version: int,
        fence_token: int,
        payload: dict[str, Any],
        created_at_ms: int,
    ) -> int:
        ph = self._placeholder
        with _cursor(conn) as cur:
            cur.execute(
                f"INSERT INTO audit_events "
                f"(event_type, work_order_id, actor_id, version, fence_token, "
                f"payload_json, created_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) RETURNING seq",
                (
                    event_type,
                    work_order_id,
                    actor_id,
                    version,
                    fence_token,
                    canonical_json(payload),
                    created_at_ms,
                ),
            )
            row = cur.fetchone()
        return int(row[0]) if row is not None else 0

    def _load_work_order(
        self,
        conn: Any,
        work_order_id: str,
        *,
        for_update: bool = False,
    ) -> WorkOrder:
        ph = self._placeholder
        lock_clause = self._row_lock_clause if for_update else ""
        with _cursor(conn) as cur:
            cur.execute(
                f"SELECT work_order_id, title, description, payload_json, status, version, "
                f"fence_token, created_by, active_holder_id, claimed_at_ms, "
                f"lease_expires_at_ms, latest_submission_rev, created_at_ms, updated_at_ms "
                f"FROM work_orders WHERE work_order_id = {ph}{lock_clause}",
                (work_order_id,),
            )
            row = _fetchone_dict(cur)
        if row is None:
            raise NotFoundError(
                "WORK_ORDER_NOT_FOUND",
                f"Work order '{work_order_id}' was not found",
            )
        return self._row_to_work_order(row)

    def _require_active_claim(
        self,
        wo: WorkOrder,
        actor: Actor,
        expected_version: int,
        fence_token: int,
        *,
        operation: str,
    ) -> int:
        wo_id = wo.work_order_id
        if wo.status != WorkOrderStatus.CLAIMED.value:
            raise ConflictError(
                "INVALID_STATE",
                f"Work order '{wo_id}' cannot be {operation} in status '{wo.status}'",
            )
        if wo.version != expected_version:
            raise ConflictError(
                "VERSION_CONFLICT",
                f"Expected version {expected_version}, but current version is {wo.version}",
            )
        if wo.fence_token != fence_token:
            raise ConflictError(
                "FENCE_TOKEN_MISMATCH",
                f"Expected fence_token {wo.fence_token}, got {fence_token}",
            )
        if wo.active_holder_id != actor.actor_id:
            raise AuthorizationError(
                "NOT_LEASE_HOLDER",
                f"Actor '{actor.actor_id}' is not the active lease holder for work order '{wo_id}'",
            )
        now_ms = self._now_ms()
        if wo.lease_expires_at_ms is None or now_ms >= wo.lease_expires_at_ms:
            raise ConflictError(
                "LEASE_EXPIRED",
                f"Lease on work order '{wo_id}' has expired",
            )
        return now_ms

    def _recover_idempotent_race(
        self,
        *,
        token: str,
        permission: str,
        action: str,
        idempotency_key: str,
        request_hash: str,
        requires_read: bool = False,
    ) -> MutationResult | None:
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, permission)
            if requires_read:
                self._require_permission(actor, "work:read")
            return self._lookup_idempotency(
                conn,
                actor.actor_id,
                action,
                idempotency_key,
                request_hash,
            )

    # --- Auth & store-only admin/test helpers (NOT exposed on HTTP) ---

    def authenticate(self, token: str) -> Actor:
        with self._transaction(write=False) as conn:
            return self._authenticate_in_txn(conn, token)

    def seed_default_test_actors(self, *, overwrite: bool = False) -> list[dict[str, Any]]:
        now_ms = self._now_ms()
        ph = self._placeholder
        if overwrite:
            sql = (
                f"INSERT INTO actors "
                f"(actor_id, display_name, token_hash, permissions_json, active, "
                f"created_at_ms, updated_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
                f"ON CONFLICT (actor_id) DO UPDATE SET "
                f"display_name = EXCLUDED.display_name, "
                f"token_hash = EXCLUDED.token_hash, "
                f"permissions_json = EXCLUDED.permissions_json, "
                f"active = EXCLUDED.active, "
                f"updated_at_ms = EXCLUDED.updated_at_ms"
            )
        else:
            sql = (
                f"INSERT INTO actors "
                f"(actor_id, display_name, token_hash, permissions_json, active, "
                f"created_at_ms, updated_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
                f"ON CONFLICT (actor_id) DO NOTHING"
            )

        seeded: list[dict[str, Any]] = []
        with self._transaction(write=True) as conn:
            self._require_unmanaged_actor_admin(conn)
            with _cursor(conn) as cur:
                for spec in DEFAULT_TEST_ACTORS:
                    perms = validate_permissions(spec["permissions"])
                    token = str(spec["token"])
                    cur.execute(
                        sql,
                        (
                            spec["actor_id"],
                            spec["display_name"],
                            hash_token(token),
                            canonical_json(list(perms)),
                            1,
                            now_ms,
                            now_ms,
                        ),
                    )
                    seeded.append(
                        {
                            "actor_id": spec["actor_id"],
                            "display_name": spec["display_name"],
                            "permissions": list(perms),
                            "token": token,
                        }
                    )
        return seeded

    def upsert_actor(
        self,
        actor_id: str,
        display_name: str,
        token: str,
        permissions: Iterable[str],
        *,
        active: bool = True,
    ) -> Actor:
        actor_id = validate_actor_id(actor_id)
        display_name = validate_non_empty_str(display_name, "display_name", max_length=256)
        if not isinstance(token, str) or not token.strip():
            raise ValidationError("VALIDATION_ERROR", "token must be a non-empty string")
        perms = validate_permissions(permissions)
        if not isinstance(active, bool):
            raise ValidationError("VALIDATION_ERROR", "active must be a boolean")

        token_digest = hash_token(token)
        now_ms = self._now_ms()
        ph = self._placeholder

        try:
            with self._transaction(write=True) as conn:
                self._require_unmanaged_actor_admin(conn)
                with _cursor(conn) as cur:
                    cur.execute(
                        f"INSERT INTO actors "
                        f"(actor_id, display_name, token_hash, permissions_json, active, "
                        f"created_at_ms, updated_at_ms) "
                        f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
                        f"ON CONFLICT (actor_id) DO UPDATE SET "
                        f"display_name = EXCLUDED.display_name, "
                        f"token_hash = EXCLUDED.token_hash, "
                        f"permissions_json = EXCLUDED.permissions_json, "
                        f"active = EXCLUDED.active, "
                        f"updated_at_ms = EXCLUDED.updated_at_ms",
                        (
                            actor_id,
                            display_name,
                            token_digest,
                            canonical_json(list(perms)),
                            1 if active else 0,
                            now_ms,
                            now_ms,
                        ),
                    )
                    cur.execute(
                        f"SELECT actor_id, display_name, token_hash, permissions_json, "
                        f"active, created_at_ms, updated_at_ms "
                        f"FROM actors WHERE actor_id = {ph}",
                        (actor_id,),
                    )
                    row = _fetchone_dict(cur)
        except Exception as exc:
            if self._is_unique_violation(exc):
                raise ConflictError(
                    "TOKEN_CONFLICT",
                    "Bearer token is already assigned to another actor",
                ) from exc
            raise

        assert row is not None
        return self._row_to_actor(row)

    def get_actor(self, actor_id: str) -> Actor:
        ph = self._placeholder
        with self._transaction(write=False) as conn:
            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT actor_id, display_name, token_hash, permissions_json, "
                    f"active, created_at_ms, updated_at_ms "
                    f"FROM actors WHERE actor_id = {ph}",
                    (actor_id,),
                )
                row = _fetchone_dict(cur)
        if row is None:
            raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
        return self._row_to_actor(row)

    def list_actors(self) -> list[Actor]:
        with self._transaction(write=False) as conn:
            with _cursor(conn) as cur:
                cur.execute(
                    "SELECT actor_id, display_name, token_hash, permissions_json, "
                    "active, created_at_ms, updated_at_ms "
                    "FROM actors ORDER BY actor_id ASC"
                )
                rows = _fetchall_dicts(cur)
        return [self._row_to_actor(r) for r in rows]

    def snapshot_actor_permissions(self) -> dict[str, list[str]]:
        return {actor.actor_id: list(actor.permissions) for actor in self.list_actors()}

    def set_actor_permissions(
        self,
        actor_id: str,
        permissions: Iterable[str],
    ) -> Actor:
        perms = validate_permissions(permissions)
        now_ms = self._now_ms()
        ph = self._placeholder
        with self._transaction(write=True) as conn:
            self._require_unmanaged_actor_admin(conn)
            with _cursor(conn) as cur:
                cur.execute(
                    f"UPDATE actors SET permissions_json = {ph}, updated_at_ms = {ph} "
                    f"WHERE actor_id = {ph}",
                    (canonical_json(list(perms)), now_ms, actor_id),
                )
                cur.execute(
                    f"SELECT actor_id, display_name, token_hash, permissions_json, "
                    f"active, created_at_ms, updated_at_ms "
                    f"FROM actors WHERE actor_id = {ph}",
                    (actor_id,),
                )
                row = _fetchone_dict(cur)
            if row is None:
                raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
            return self._row_to_actor(row)

    def revoke_actor_permission(self, actor_id: str, permission: str) -> Actor:
        if not isinstance(permission, str) or permission not in ALL_PERMISSIONS_SET:
            raise ValidationError("VALIDATION_ERROR", f"Invalid permission: {permission!r}")
        now_ms = self._now_ms()
        ph = self._placeholder
        with self._transaction(write=True) as conn:
            self._require_unmanaged_actor_admin(conn)
            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT actor_id, display_name, token_hash, permissions_json, "
                    f"active, created_at_ms, updated_at_ms "
                    f"FROM actors WHERE actor_id = {ph}{self._row_lock_clause}",
                    (actor_id,),
                )
                row = _fetchone_dict(cur)
                if row is None:
                    raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
                actor = self._row_to_actor(row)
                remaining = tuple(sorted(p for p in actor.permissions if p != permission))
                cur.execute(
                    f"UPDATE actors SET permissions_json = {ph}, updated_at_ms = {ph} "
                    f"WHERE actor_id = {ph}",
                    (canonical_json(list(remaining)), now_ms, actor_id),
                )
                return Actor(
                    actor_id=actor.actor_id,
                    display_name=actor.display_name,
                    permissions=remaining,
                    active=actor.active,
                    token_hash=actor.token_hash,
                    created_at_ms=actor.created_at_ms,
                    updated_at_ms=now_ms,
                )

    def set_actor_active(self, actor_id: str, active: bool) -> Actor:
        if not isinstance(active, bool):
            raise ValidationError("VALIDATION_ERROR", "active must be a boolean")
        now_ms = self._now_ms()
        ph = self._placeholder
        with self._transaction(write=True) as conn:
            self._require_unmanaged_actor_admin(conn)
            with _cursor(conn) as cur:
                cur.execute(
                    f"UPDATE actors SET active = {ph}, updated_at_ms = {ph} "
                    f"WHERE actor_id = {ph}",
                    (1 if active else 0, now_ms, actor_id),
                )
                cur.execute(
                    f"SELECT actor_id, display_name, token_hash, permissions_json, "
                    f"active, created_at_ms, updated_at_ms "
                    f"FROM actors WHERE actor_id = {ph}",
                    (actor_id,),
                )
                row = _fetchone_dict(cur)
            if row is None:
                raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
            return self._row_to_actor(row)

    # --- Read operations (require work:read) ---

    def list_work_orders(
        self,
        token: str,
        *,
        status: str | None = None,
        available: bool | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")

            status_filter = validate_status_filter(status)
            if available is not None and not isinstance(available, bool):
                raise BadRequestError(
                    "INVALID_QUERY_PARAM",
                    "available must be a boolean or None",
                )
            limit_val = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=500,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )

            now_ms = self._now_ms()
            ph = self._placeholder
            where_clauses: list[str] = []
            params: list[Any] = []

            if status_filter is not None:
                where_clauses.append(f"status = {ph}")
                params.append(status_filter)

            if available is not None:
                claimable = (
                    f"(status IN ('OPEN', 'CHANGES_REQUESTED') "
                    f"OR (status = 'CLAIMED' AND lease_expires_at_ms <= {ph}))"
                )
                if isinstance(conn, sqlite3.Connection) and conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='launches'"
                ).fetchone():
                    # Match claim_work_order: supervised rows never enter the ordinary pull queue,
                    # even while awaiting approval or blocked before reservation.
                    claimable += (
                        " AND NOT EXISTS (SELECT 1 FROM launches WHERE launches.work_order_id=work_orders.work_order_id "
                        "AND ((unresolved=1 AND attempt_id IS NOT NULL) OR json_type(record,'$.supervised') IS NOT NULL))"
                    )
                where_clauses.append(claimable if available else f"NOT ({claimable})")
                params.append(now_ms)

            where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            params.append(limit_val)

            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT work_order_id, title, description, payload_json, status, "
                    f"version, fence_token, created_by, active_holder_id, claimed_at_ms, "
                    f"lease_expires_at_ms, latest_submission_rev, created_at_ms, updated_at_ms "
                    f"FROM work_orders{where_sql} "
                    f"ORDER BY created_at_ms ASC, work_order_id ASC LIMIT {ph}",
                    tuple(params),
                )
                rows = _fetchall_dicts(cur)

        work_orders = [self._row_to_work_order(r).to_dict() for r in rows]
        return {"work_orders": work_orders, "server_time_ms": now_ms}

    def get_work_order(self, token: str, work_order_id: str) -> dict[str, Any]:
        ph = self._placeholder
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")

            now_ms = self._now_ms()
            wo = self._load_work_order(conn, work_order_id, for_update=False)

            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT submission_id, work_order_id, revision, submitter_actor_id, "
                    f"fence_token, artifact_ref, artifact_sha256, test_evidence_json, "
                    f"created_at_ms "
                    f"FROM submissions WHERE work_order_id = {ph} ORDER BY revision ASC",
                    (work_order_id,),
                )
                sub_rows = _fetchall_dicts(cur)

                cur.execute(
                    f"SELECT review_id, work_order_id, submission_revision, artifact_sha256, "
                    f"reviewer_actor_id, verdict, notes, created_at_ms "
                    f"FROM reviews WHERE work_order_id = {ph} "
                    f"ORDER BY submission_revision ASC",
                    (work_order_id,),
                )
                rev_rows = _fetchall_dicts(cur)
                resource = {}
                if "resource_policy" in wo.payload:
                    cur.execute("SELECT * FROM budget_approvals WHERE work_order_id=? ORDER BY rowid", (work_order_id,))
                    rev_rows = sorted(_fetchall_dicts(cur) + rev_rows, key=lambda r: r["submission_revision"])
                    resource["resource_status"] = routing.plan(self, conn, wo, actor.actor_id, now_ms)

        lease = wo.lease_info(now_ms)
        return {
            **resource,
            "work_order": wo.to_dict(),
            "lease": None if lease is None else lease.to_dict(),
            "submissions": [self._row_to_submission(r).to_dict() for r in sub_rows],
            "reviews": [self._row_to_review(r).to_dict() for r in rev_rows],
            "server_time_ms": now_ms,
        }

    def get_checkpoint(
        self, token: str, work_order_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        ph = self._placeholder
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")
            wo_id = validate_non_empty_str(work_order_id, "work_order_id", max_length=128)
            if version is None:
                selector = "ORDER BY version DESC LIMIT 1"
                params = (wo_id,)
            else:
                version = validate_strict_int(
                    version,
                    "version",
                    min_value=1,
                    max_value=_MAX_SAFE_SEQUENCE,
                    error_cls=BadRequestError,
                    error_code="INVALID_QUERY_PARAM",
                )
                selector = f"AND version = {ph}"
                params = (wo_id, version)

            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT work_order_id, version, fence_token, author_actor_id, "
                    f"successor_actor_id, reviewer_actor_id, manifest_sha256, created_at_ms, "
                    f"manifest_json FROM work_checkpoints WHERE work_order_id = {ph} {selector}",
                    params,
                )
                checkpoint = _fetchone_dict(cur)
            if checkpoint is None:
                raise NotFoundError("CHECKPOINT_NOT_FOUND", "Checkpoint was not found")

            audience = (
                (checkpoint["author_actor_id"], {"work:submit"}),
                (checkpoint["successor_actor_id"], {"work:claim", "work:submit"}),
                (checkpoint["reviewer_actor_id"], {"work:review"}),
            )
            if not any(
                actor.actor_id == actor_id and required.issubset(actor.permissions)
                for actor_id, required in audience
            ):
                raise AuthorizationError(
                    "CHECKPOINT_ACCESS_DENIED", "Actor cannot access this checkpoint"
                )
            manifest = json.loads(checkpoint.pop("manifest_json"))
            return {"checkpoint": checkpoint, "manifest": manifest}

    def list_audit_events(
        self,
        token: str,
        *,
        work_order_id: str | None = None,
        after_seq: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        ph = self._placeholder
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")

            after_seq_val = validate_strict_int(
                after_seq,
                "after_seq",
                min_value=0,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            limit_val = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=1000,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )

            with _cursor(conn) as cur:
                if work_order_id is not None:
                    cur.execute(
                        f"SELECT 1 FROM work_orders WHERE work_order_id = {ph}",
                        (work_order_id,),
                    )
                    if cur.fetchone() is None:
                        raise NotFoundError(
                            "WORK_ORDER_NOT_FOUND",
                            f"Work order '{work_order_id}' was not found",
                        )
                    cur.execute(
                        f"SELECT seq, event_type, work_order_id, actor_id, version, "
                        f"fence_token, payload_json, created_at_ms "
                        f"FROM audit_events "
                        f"WHERE work_order_id = {ph} AND seq > {ph} "
                        f"ORDER BY seq ASC LIMIT {ph}",
                        (work_order_id, after_seq_val, limit_val),
                    )
                else:
                    cur.execute(
                        f"SELECT seq, event_type, work_order_id, actor_id, version, "
                        f"fence_token, payload_json, created_at_ms "
                        f"FROM audit_events "
                        f"WHERE seq > {ph} ORDER BY seq ASC LIMIT {ph}",
                        (after_seq_val, limit_val),
                    )
                rows = _fetchall_dicts(cur)

        return {"events": [self._row_to_audit_event(r).to_dict() for r in rows]}

    def list_inbox(
        self, token: str, *, after_seq: int = 0, limit: int = 100, sent: bool = False
    ) -> dict[str, Any]:
        return self._list_inbox(token, after_seq=after_seq, limit=limit, sent=sent)

    def _list_inbox(
        self, token: str, *, after_seq: int, limit: int, sent: bool, pending_only: bool = False
    ) -> dict[str, Any]:
        ph = self._placeholder
        with self._transaction(write=False) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")
            after_seq_val = validate_strict_int(
                after_seq,
                "after_seq",
                min_value=0,
                max_value=_MAX_SAFE_SEQUENCE,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            limit_val = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=500,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            if not isinstance(sent, bool):
                raise BadRequestError("INVALID_QUERY_PARAM", "sent must be a boolean")

            actor_column = "sender_actor_id" if sent else "recipient_actor_id"
            can_request = actor.has_permission("work:submit" if sent else "work:review")
            can_complete = actor.has_permission("work:review" if sent else "work:submit")
            pending_filter = "AND m.acknowledged_at_ms IS NULL" if pending_only else ""
            with _cursor(conn) as cur:
                cur.execute(
                    f"""
                    SELECT m.message_id, m.kind, m.sender_actor_id, m.recipient_actor_id,
                           m.work_order_id, m.submission_revision, s.artifact_ref,
                           s.artifact_sha256, m.context_ref_json AS context_ref, m.verdict,
                           a.created_at_ms, m.observed_at_ms, m.acknowledged_at_ms,
                           CASE
                               WHEN w.latest_submission_rev > m.submission_revision THEN 'SUPERSEDED'
                               WHEN m.kind = 'REVIEW_REQUEST' AND w.status = 'SUBMITTED' THEN 'PENDING'
                               ELSE 'COMPLETED'
                           END AS status
                    FROM review_messages m
                    JOIN work_orders w ON w.work_order_id = m.work_order_id
                    JOIN submissions s ON s.work_order_id = m.work_order_id
                                      AND s.revision = m.submission_revision
                    JOIN audit_events a ON a.seq = m.message_id
                    WHERE m.{actor_column} = {ph} AND m.message_id > {ph}
                      {pending_filter}
                      AND ((m.kind = 'REVIEW_REQUEST' AND {ph})
                           OR (m.kind = 'REVIEW_COMPLETED' AND {ph}))
                    ORDER BY m.message_id ASC LIMIT {ph}
                    """,
                    (actor.actor_id, after_seq_val, can_request, can_complete, limit_val),
                )
                messages = _fetchall_dicts(cur)

        for message in messages:
            if message["context_ref"] is not None:
                message["context_ref"] = json.loads(message["context_ref"])
        return {
            "messages": messages,
            "next_after_seq": messages[-1]["message_id"] if messages else after_seq_val,
        }

    def record_receipt(self, token: str, message_id: int, stage: str) -> MutationResult:
        ph = self._placeholder
        with self._transaction(write=True) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:read")
            msg_id = validate_strict_int(
                message_id,
                "message_id",
                min_value=1,
                max_value=_MAX_SAFE_SEQUENCE,
                error_cls=BadRequestError,
                error_code="BAD_REQUEST",
            )
            if not isinstance(stage, str) or stage not in ("OBSERVED", "ACKNOWLEDGED"):
                raise BadRequestError(
                    "BAD_REQUEST", "stage must be OBSERVED or ACKNOWLEDGED"
                )

            with _cursor(conn) as cur:
                cur.execute(
                    f"SELECT kind, observed_at_ms, acknowledged_at_ms FROM review_messages "
                    f"WHERE message_id = {ph} AND recipient_actor_id = {ph}",
                    (msg_id, actor.actor_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise NotFoundError("MESSAGE_NOT_FOUND", "Message was not found")

                kind, observed_at_ms, acknowledged_at_ms = row
                self._require_permission(
                    actor, "work:review" if kind == "REVIEW_REQUEST" else "work:submit"
                )
                replayed = (
                    observed_at_ms is not None
                    if stage == "OBSERVED"
                    else acknowledged_at_ms is not None
                )
                if not replayed:
                    now_ms = self._now_ms()
                    if observed_at_ms is None:
                        observed_at_ms = now_ms
                    if stage == "ACKNOWLEDGED":
                        acknowledged_at_ms = now_ms
                    cur.execute(
                        f"UPDATE review_messages SET observed_at_ms = {ph}, acknowledged_at_ms = {ph} "
                        f"WHERE message_id = {ph}",
                        (observed_at_ms, acknowledged_at_ms, msg_id),
                    )

            return MutationResult(
                status_code=200,
                body={
                    "message_id": msg_id,
                    "observed_at_ms": observed_at_ms,
                    "acknowledged_at_ms": acknowledged_at_ms,
                },
                replayed=replayed,
            )

    # --- Atomic Mutations ---

    def create_work_order(
        self,
        token: str,
        *,
        title: str,
        description: str = "",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        action = MutationAction.CREATE_WORK_ORDER.value
        idem_key_out: str | None = None
        req_hash_out: str | None = None

        try:
            with self._transaction(write=True) as conn:
                actor = self._authenticate_in_txn(conn, token)
                self._require_permission(actor, "work:create")

                idem_key = validate_idempotency_key(idempotency_key)
                valid_title = validate_non_empty_str(title, "title")
                valid_desc = validate_optional_str(
                    description, "description"
                )
                valid_payload = validate_payload_dict(
                    payload, "payload", allow_none=True, allow_empty=True
                )

                req_hash = hash_request(
                    {
                        "action": action,
                        "title": valid_title,
                        "description": valid_desc,
                        "payload": valid_payload,
                    }
                )
                idem_key_out = idem_key
                req_hash_out = req_hash

                if idem_key is not None:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                body, now_ms = self._create_in_txn(
                    conn, actor, valid_title, valid_desc, valid_payload,
                )

                if idem_key is not None:
                    self._insert_idempotency(
                        conn,
                        actor_id=actor.actor_id,
                        action=action,
                        idempotency_key=idem_key,
                        request_hash=req_hash,
                        response_status=201,
                        response_body=body,
                        created_at_ms=now_ms,
                    )
                return MutationResult(status_code=201, body=body, replayed=False)
        except Exception as exc:
            if (
                idem_key_out is not None
                and req_hash_out is not None
                and self._is_unique_violation(exc)
            ):
                recovered = self._recover_idempotent_race(
                    token=token,
                    permission="work:create",
                    action=action,
                    idempotency_key=idem_key_out,
                    request_hash=req_hash_out,
                )
                if recovered is not None:
                    return recovered
            raise

    def _create_in_txn(
        self, conn, actor, valid_title, valid_desc, valid_payload,
    ) -> tuple[dict, int]:
        ph = self._placeholder
        now_ms = self._now_ms()
        if "resource_policy" in valid_payload:
            routing.initialize(self, conn, valid_payload["resource_policy"])
        work_order_id = f"wo-{uuid.uuid4().hex}"
        wo = WorkOrder(
            work_order_id=work_order_id,
            title=valid_title,
            description=valid_desc,
            payload=valid_payload,
            status=WorkOrderStatus.OPEN.value,
            version=1,
            fence_token=0,
            created_by=actor.actor_id,
            active_holder_id=None,
            claimed_at_ms=None,
            lease_expires_at_ms=None,
            latest_submission_rev=0,
            created_at_ms=now_ms,
            updated_at_ms=now_ms,
        )

        with _cursor(conn) as cur:
            cur.execute(
                f"INSERT INTO work_orders "
                f"(work_order_id, title, description, payload_json, status, "
                f"version, fence_token, created_by, active_holder_id, "
                f"claimed_at_ms, lease_expires_at_ms, latest_submission_rev, "
                f"created_at_ms, updated_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, "
                f"{ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                (
                    wo.work_order_id,
                    wo.title,
                    wo.description,
                    canonical_json(wo.payload),
                    wo.status,
                    wo.version,
                    wo.fence_token,
                    wo.created_by,
                    None,
                    None,
                    None,
                    wo.latest_submission_rev,
                    wo.created_at_ms,
                    wo.updated_at_ms,
                ),
            )

        self._insert_audit_event(
            conn,
            event_type=AuditEventType.WORK_ORDER_CREATED.value,
            work_order_id=wo.work_order_id,
            actor_id=actor.actor_id,
            version=wo.version,
            fence_token=wo.fence_token,
            payload={"title": wo.title},
            created_at_ms=now_ms,
        )

        body = {"work_order": wo.to_dict()}
        return body, now_ms

    def claim_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        lease_seconds: int = 300,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        action = MutationAction.CLAIM_WORK_ORDER.value
        idem_key_out: str | None = None
        req_hash_out: str | None = None

        try:
            with self._transaction(write=True) as conn:
                actor = self._authenticate_in_txn(conn, token)
                self._require_permission(actor, "work:claim")

                idem_key = validate_idempotency_key(idempotency_key)
                wo_id = validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                )
                exp_ver = validate_strict_int(
                    expected_version, "expected_version", min_value=1
                )
                lease_sec = validate_lease_seconds(lease_seconds)

                req_hash = hash_request(
                    {
                        "action": action,
                        "work_order_id": wo_id,
                        "expected_version": exp_ver,
                        "lease_seconds": lease_sec,
                    }
                )
                idem_key_out = idem_key
                req_hash_out = req_hash

                if idem_key is not None:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                wo = self._load_work_order(conn, wo_id, for_update=True)

                if idem_key is not None and self._row_lock_clause:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                if isinstance(conn, sqlite3.Connection):
                    from .supervised import manages
                    if manages(conn, wo):
                        raise ConflictError("SUPERVISED_ONLY", "Dispatcher approval required")
                self._require_pull_available(conn, wo_id, actor.actor_id)
                body, now_ms = self._claim_in_txn(
                    conn, actor, wo, exp_ver, lease_sec,
                )

                if idem_key is not None:
                    self._insert_idempotency(
                        conn,
                        actor_id=actor.actor_id,
                        action=action,
                        idempotency_key=idem_key,
                        request_hash=req_hash,
                        response_status=200,
                        response_body=body,
                        created_at_ms=now_ms,
                    )
                return MutationResult(status_code=200, body=body, replayed=False)
        except Exception as exc:
            if (
                idem_key_out is not None
                and req_hash_out is not None
                and self._is_unique_violation(exc)
            ):
                recovered = self._recover_idempotent_race(
                    token=token,
                    permission="work:claim",
                    action=action,
                    idempotency_key=idem_key_out,
                    request_hash=req_hash_out,
                )
                if recovered is not None:
                    return recovered
            raise

    def _claim_in_txn(
        self, conn, actor, wo, exp_ver, lease_sec,
    ) -> tuple[dict, int]:
        ph = self._placeholder
        wo_id = wo.work_order_id
        if wo.version != exp_ver:
            raise ConflictError(
                "VERSION_CONFLICT",
                f"Expected version {exp_ver}, but current version is {wo.version}",
            )

        now_ms = self._now_ms()
        takeover = False
        previous_holder_id: str | None = None
        previous_fence_token: int | None = None

        if wo.status in (
            WorkOrderStatus.OPEN.value,
            WorkOrderStatus.CHANGES_REQUESTED.value,
        ):
            pass
        elif wo.status == WorkOrderStatus.CLAIMED.value:
            if wo.lease_expires_at_ms is not None and now_ms >= wo.lease_expires_at_ms:
                takeover = True
                previous_holder_id = wo.active_holder_id
                previous_fence_token = wo.fence_token
            else:
                raise ConflictError(
                    "ACTIVE_LEASE_CONFLICT",
                    f"Work order '{wo_id}' currently has an active lease held by '{wo.active_holder_id}'",
                )
        else:
            raise ConflictError(
                "INVALID_STATE",
                f"Work order '{wo_id}' cannot be claimed in status '{wo.status}'",
            )

        new_version = wo.version + 1
        new_fence_token = wo.fence_token + 1
        if "resource_policy" in wo.payload:
            routing.require_claim(self, conn, wo, actor.actor_id, now_ms)
        lease_expires_at_ms = now_ms + lease_sec * 1000

        with _cursor(conn) as cur:
            cur.execute(
                f"UPDATE work_orders "
                f"SET status = {ph}, version = {ph}, fence_token = {ph}, "
                f"active_holder_id = {ph}, claimed_at_ms = {ph}, "
                f"lease_expires_at_ms = {ph}, updated_at_ms = {ph} "
                f"WHERE work_order_id = {ph}",
                (
                    WorkOrderStatus.CLAIMED.value,
                    new_version,
                    new_fence_token,
                    actor.actor_id,
                    now_ms,
                    lease_expires_at_ms,
                    now_ms,
                    wo_id,
                ),
            )

        audit_payload: dict[str, Any] = {
            "lease_seconds": lease_sec,
            "lease_expires_at_ms": lease_expires_at_ms,
            "takeover": takeover,
        }
        if takeover:
            audit_payload["previous_holder_id"] = previous_holder_id
            audit_payload["previous_fence_token"] = previous_fence_token

        self._insert_audit_event(
            conn,
            event_type=AuditEventType.WORK_ORDER_CLAIMED.value,
            work_order_id=wo_id,
            actor_id=actor.actor_id,
            version=new_version,
            fence_token=new_fence_token,
            payload=audit_payload,
            created_at_ms=now_ms,
        )

        updated_wo = WorkOrder(
            work_order_id=wo.work_order_id,
            title=wo.title,
            description=wo.description,
            payload=wo.payload,
            status=WorkOrderStatus.CLAIMED.value,
            version=new_version,
            fence_token=new_fence_token,
            created_by=wo.created_by,
            active_holder_id=actor.actor_id,
            claimed_at_ms=now_ms,
            lease_expires_at_ms=lease_expires_at_ms,
            latest_submission_rev=wo.latest_submission_rev,
            created_at_ms=wo.created_at_ms,
            updated_at_ms=now_ms,
        )
        lease = LeaseInfo(
            holder_id=actor.actor_id,
            fence_token=new_fence_token,
            claimed_at_ms=now_ms,
            lease_expires_at_ms=lease_expires_at_ms,
            status="ACTIVE",
            is_active=True,
            is_expired=False,
        )
        body = {"work_order": updated_wo.to_dict(), "lease": lease.to_dict()}
        return body, now_ms

    def publish_checkpoint(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        fence_token: int,
        manifest: dict,
        successor_actor_id: str | None = None,
        reviewer_actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        action = "publish_checkpoint"
        ph = self._placeholder
        with self._transaction(write=True) as conn:
            actor = self._authenticate_in_txn(conn, token)
            self._require_permission(actor, "work:submit")
            self._require_permission(actor, "work:read")

            idem_key = validate_idempotency_key(idempotency_key)
            if idem_key is None:
                raise BadRequestError(
                    "IDEMPOTENCY_KEY_REQUIRED", "Checkpoint publication requires an Idempotency-Key"
                )
            wo_id = validate_non_empty_str(work_order_id, "work_order_id", max_length=128)
            exp_ver = validate_strict_int(expected_version, "expected_version", min_value=1)
            fence = validate_strict_int(fence_token, "fence_token", min_value=1)
            try:
                if successor_actor_id is not None:
                    successor_actor_id = validate_actor_id(successor_actor_id)
                if reviewer_actor_id is not None:
                    reviewer_actor_id = validate_actor_id(reviewer_actor_id)
            except ValidationError as exc:
                raise AuthorizationError("INVALID_RECIPIENT", exc.message) from exc

            manifest_json = validate_manifest(manifest)
            manifest_sha256 = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
            req_hash = hash_request(
                {
                    "action": action,
                    "work_order_id": wo_id,
                    "expected_version": exp_ver,
                    "fence_token": fence,
                    "manifest_sha256": manifest_sha256,
                    "successor_actor_id": successor_actor_id,
                    "reviewer_actor_id": reviewer_actor_id,
                }
            )
            cached = self._lookup_idempotency(conn, actor.actor_id, action, idem_key, req_hash)
            if cached is not None:
                return cached

            self._require_eligible_checkpoint_recipients(
                conn, actor.actor_id, successor_actor_id, reviewer_actor_id
            )
            wo = self._load_work_order(conn, wo_id, for_update=True)
            self._require_pull_available(conn, wo_id, actor.actor_id)
            now_ms = self._require_active_claim(wo, actor, exp_ver, fence, operation="checkpointed")
            if "resource_policy" in wo.payload:
                routing.require_checkpoint(conn, wo, actor.actor_id, manifest, successor_actor_id, reviewer_actor_id)
            new_version = wo.version + 1
            checkpoint = {
                "work_order_id": wo_id,
                "version": new_version,
                "fence_token": fence,
                "author_actor_id": actor.actor_id,
                "successor_actor_id": successor_actor_id,
                "reviewer_actor_id": reviewer_actor_id,
                "manifest_sha256": manifest_sha256,
                "created_at_ms": now_ms,
            }
            with _cursor(conn) as cur:
                cur.execute(
                    f"INSERT INTO work_checkpoints "
                    f"(work_order_id, version, fence_token, author_actor_id, successor_actor_id, "
                    f"reviewer_actor_id, manifest_sha256, created_at_ms, manifest_json) "
                    f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                    (
                        wo_id, new_version, fence, actor.actor_id, successor_actor_id,
                        reviewer_actor_id, manifest_sha256, now_ms, manifest_json,
                    ),
                )
                cur.execute(
                    f"UPDATE work_orders SET version = {ph}, updated_at_ms = {ph} "
                    f"WHERE work_order_id = {ph}",
                    (new_version, now_ms, wo_id),
                )

            self._insert_audit_event(
                conn,
                event_type="WORK_CHECKPOINT_PUBLISHED",
                work_order_id=wo_id,
                actor_id=actor.actor_id,
                version=new_version,
                fence_token=fence,
                payload={"manifest_sha256": manifest_sha256},
                created_at_ms=now_ms,
            )
            body = {"checkpoint": checkpoint}
            self._insert_idempotency(
                conn,
                actor_id=actor.actor_id,
                action=action,
                idempotency_key=idem_key,
                request_hash=req_hash,
                response_status=201,
                response_body=body,
                created_at_ms=now_ms,
            )
            return MutationResult(status_code=201, body=body, replayed=False)

    def submit_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        fence_token: int,
        artifact_ref: str,
        artifact_sha256: str,
        test_evidence: dict[str, Any],
        idempotency_key: str | None = None,
        reviewer_actor_id: str | None = None,
        context_ref: str | None = None,
    ) -> MutationResult:
        action = MutationAction.SUBMIT_WORK_ORDER.value
        idem_key_out: str | None = None
        req_hash_out: str | None = None

        try:
            with self._transaction(write=True) as conn:
                actor = self._authenticate_in_txn(conn, token)
                self._require_permission(actor, "work:submit")
                if reviewer_actor_id is not None:
                    self._require_permission(actor, "work:read")

                idem_key = validate_idempotency_key(idempotency_key)
                wo_id = validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                )
                exp_ver = validate_strict_int(
                    expected_version, "expected_version", min_value=1
                )
                fence = validate_strict_int(fence_token, "fence_token", min_value=1)
                art_ref = validate_non_empty_str(
                    artifact_ref, "artifact_ref", max_length=2048
                )
                art_sha = validate_sha256(artifact_sha256, "artifact_sha256")
                evidence = validate_payload_dict(
                    test_evidence,
                    "test_evidence",
                    allow_none=False,
                    allow_empty=False,
                )

                try:
                    if reviewer_actor_id is not None:
                        reviewer_actor_id = validate_actor_id(reviewer_actor_id)
                    if context_ref is not None:
                        if reviewer_actor_id is None:
                            raise BadRequestError(
                                "BAD_REQUEST", "context_ref requires reviewer_actor_id"
                            )
                        context_ref = validate_non_empty_str(
                            context_ref, "context_ref", max_length=2048
                        )
                        context_ref.encode("utf-8")
                except ValidationError as exc:
                    raise BadRequestError("BAD_REQUEST", exc.message) from exc
                except UnicodeEncodeError as exc:
                    raise BadRequestError(
                        "BAD_REQUEST", "context_ref must contain valid Unicode"
                    ) from exc

                request = {
                    "action": action,
                    "work_order_id": wo_id,
                    "expected_version": exp_ver,
                    "fence_token": fence,
                    "artifact_ref": art_ref,
                    "artifact_sha256": art_sha,
                    "test_evidence": evidence,
                }
                if reviewer_actor_id is not None:
                    request["reviewer_actor_id"] = reviewer_actor_id
                if context_ref is not None:
                    request["context_ref"] = context_ref
                req_hash = hash_request(request)
                idem_key_out = idem_key
                req_hash_out = req_hash

                if idem_key is not None:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                if reviewer_actor_id is not None:
                    self._require_eligible_reviewer(conn, actor, reviewer_actor_id)

                wo = self._load_work_order(conn, wo_id, for_update=True)

                if idem_key is not None and self._row_lock_clause:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                self._require_pull_available(conn, wo_id, actor.actor_id)
                body, now_ms = self._submit_in_txn(
                    conn, actor, wo, exp_ver, fence, art_ref, art_sha, evidence, reviewer_actor_id, context_ref,
                )

                if idem_key is not None:
                    self._insert_idempotency(
                        conn,
                        actor_id=actor.actor_id,
                        action=action,
                        idempotency_key=idem_key,
                        request_hash=req_hash,
                        response_status=201,
                        response_body=body,
                        created_at_ms=now_ms,
                    )
                return MutationResult(status_code=201, body=body, replayed=False)
        except Exception as exc:
            if (
                idem_key_out is not None
                and req_hash_out is not None
                and self._is_unique_violation(exc)
            ):
                recovered = self._recover_idempotent_race(
                    token=token,
                    permission="work:submit",
                    action=action,
                    idempotency_key=idem_key_out,
                    request_hash=req_hash_out,
                    requires_read=reviewer_actor_id is not None,
                )
                if recovered is not None:
                    return recovered
            raise

    def _submit_in_txn(
        self, conn, actor, wo, exp_ver, fence, art_ref, art_sha, evidence, reviewer_actor_id, context_ref,
    ) -> tuple[dict, int]:
        ph = self._placeholder
        wo_id = wo.work_order_id
        now_ms = self._require_active_claim(
            wo, actor, exp_ver, fence, operation="submitted"
        )
        if "resource_policy" in wo.payload:
            routing.require_submission(conn, wo, actor.actor_id, reviewer_actor_id, evidence)

        submission_id = f"sub-{uuid.uuid4().hex}"
        new_rev = wo.latest_submission_rev + 1
        new_version = wo.version + 1

        submission = Submission(
            submission_id=submission_id,
            work_order_id=wo_id,
            revision=new_rev,
            submitter_actor_id=actor.actor_id,
            fence_token=wo.fence_token,
            artifact_ref=art_ref,
            artifact_sha256=art_sha,
            test_evidence=evidence,
            created_at_ms=now_ms,
        )

        with _cursor(conn) as cur:
            cur.execute(
                f"INSERT INTO submissions "
                f"(submission_id, work_order_id, revision, submitter_actor_id, "
                f"fence_token, artifact_ref, artifact_sha256, test_evidence_json, "
                f"created_at_ms) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                (
                    submission.submission_id,
                    submission.work_order_id,
                    submission.revision,
                    submission.submitter_actor_id,
                    submission.fence_token,
                    submission.artifact_ref,
                    submission.artifact_sha256,
                    canonical_json(submission.test_evidence),
                    submission.created_at_ms,
                ),
            )
            cur.execute(
                f"UPDATE work_orders "
                f"SET status = {ph}, version = {ph}, active_holder_id = NULL, "
                f"claimed_at_ms = NULL, lease_expires_at_ms = NULL, "
                f"latest_submission_rev = {ph}, updated_at_ms = {ph} "
                f"WHERE work_order_id = {ph}",
                (
                    WorkOrderStatus.SUBMITTED.value,
                    new_version,
                    new_rev,
                    now_ms,
                    wo_id,
                ),
            )

        audit_seq = self._insert_audit_event(
            conn,
            event_type=AuditEventType.WORK_ORDER_SUBMITTED.value,
            work_order_id=wo_id,
            actor_id=actor.actor_id,
            version=new_version,
            fence_token=wo.fence_token,
            payload={
                "submission_id": submission.submission_id,
                "revision": submission.revision,
                "artifact_ref": submission.artifact_ref,
                "artifact_sha256": submission.artifact_sha256,
            },
            created_at_ms=now_ms,
        )
        if reviewer_actor_id is not None:
            with _cursor(conn) as cur:
                cur.execute(
                    f"INSERT INTO review_messages "
                    f"(message_id, kind, sender_actor_id, recipient_actor_id, work_order_id, "
                    f"submission_revision, context_ref_json) "
                    f"VALUES ({ph}, 'REVIEW_REQUEST', {ph}, {ph}, {ph}, {ph}, {ph})",
                    (
                        audit_seq,
                        actor.actor_id,
                        reviewer_actor_id,
                        wo_id,
                        new_rev,
                        json.dumps(context_ref) if context_ref is not None else None,
                    ),
                )

        updated_wo = WorkOrder(
            work_order_id=wo.work_order_id,
            title=wo.title,
            description=wo.description,
            payload=wo.payload,
            status=WorkOrderStatus.SUBMITTED.value,
            version=new_version,
            fence_token=wo.fence_token,
            created_by=wo.created_by,
            active_holder_id=None,
            claimed_at_ms=None,
            lease_expires_at_ms=None,
            latest_submission_rev=new_rev,
            created_at_ms=wo.created_at_ms,
            updated_at_ms=now_ms,
        )
        body = {
            "work_order": updated_wo.to_dict(),
            "submission": submission.to_dict(),
        }
        return body, now_ms

    def review_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        submission_revision: int,
        artifact_sha256: str,
        verdict: str,
        notes: str = "",
        idempotency_key: str | None = None,
    ) -> MutationResult:
        action = MutationAction.REVIEW_WORK_ORDER.value
        ph = self._placeholder
        idem_key_out: str | None = None
        req_hash_out: str | None = None

        try:
            with self._transaction(write=True) as conn:
                # Fresh DB authentication & permission check ALWAYS runs before idempotency replay.
                actor = self._authenticate_in_txn(conn, token)
                self._require_permission(actor, "work:review")

                idem_key = validate_idempotency_key(idempotency_key)
                wo_id = validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                )
                exp_ver = validate_strict_int(
                    expected_version, "expected_version", min_value=1
                )
                sub_rev = validate_strict_int(
                    submission_revision, "submission_revision", min_value=1
                )
                art_sha = validate_sha256(artifact_sha256, "artifact_sha256")
                valid_verdict = validate_verdict(verdict)
                valid_notes = validate_optional_str(notes, "notes")

                req_hash = hash_request(
                    {
                        "action": action,
                        "work_order_id": wo_id,
                        "expected_version": exp_ver,
                        "submission_revision": sub_rev,
                        "artifact_sha256": art_sha,
                        "verdict": valid_verdict,
                        "notes": valid_notes,
                    }
                )
                idem_key_out = idem_key
                req_hash_out = req_hash

                if idem_key is not None:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                wo = self._load_work_order(conn, wo_id, for_update=True)

                if idem_key is not None and self._row_lock_clause:
                    cached = self._lookup_idempotency(
                        conn, actor.actor_id, action, idem_key, req_hash
                    )
                    if cached is not None:
                        return cached

                if wo.status != WorkOrderStatus.SUBMITTED.value:
                    raise ConflictError(
                        "INVALID_STATE",
                        f"Work order '{wo_id}' cannot be reviewed in status '{wo.status}'",
                    )

                with _cursor(conn) as cur:
                    cur.execute(
                        f"SELECT submission_id, work_order_id, revision, submitter_actor_id, "
                        f"fence_token, artifact_ref, artifact_sha256, test_evidence_json, "
                        f"created_at_ms "
                        f"FROM submissions "
                        f"WHERE work_order_id = {ph} AND revision = {ph}",
                        (wo_id, wo.latest_submission_rev),
                    )
                    sub_row = _fetchone_dict(cur)

                if sub_row is None:
                    raise ConflictError(
                        "INVALID_STATE",
                        f"Latest submission revision {wo.latest_submission_rev} not found for '{wo_id}'",
                    )
                latest_sub = self._row_to_submission(sub_row)
                if isinstance(conn, sqlite3.Connection):
                    from .supervised import check_review, manages
                    if manages(conn, wo):
                        check_review(self, conn, wo, actor, latest_sub)

                if latest_sub.submitter_actor_id == actor.actor_id:
                    raise AuthorizationError(
                        "SELF_REVIEW_FORBIDDEN",
                        f"Actor '{actor.actor_id}' cannot review their own submission",
                    )
                if wo.version != exp_ver:
                    raise ConflictError(
                        "VERSION_CONFLICT",
                        f"Expected version {exp_ver}, but current version is {wo.version}",
                    )
                if sub_rev != wo.latest_submission_rev:
                    raise ConflictError(
                        "SUBMISSION_REVISION_MISMATCH",
                        f"Expected submission_revision {wo.latest_submission_rev}, got {sub_rev}",
                    )
                if art_sha != latest_sub.artifact_sha256:
                    raise ConflictError(
                        "ARTIFACT_SHA256_MISMATCH",
                        "Review artifact_sha256 does not match submitted artifact_sha256",
                    )

                now_ms = self._now_ms()
                review_id = f"rev-{uuid.uuid4().hex}"
                terminal = ("resource_policy" not in wo.payload or
                            routing.review_is_terminal(conn, wo, actor.actor_id, valid_verdict))
                new_status = (
                    WorkOrderStatus.APPROVED.value
                    if valid_verdict == ReviewVerdict.APPROVE.value
                    else WorkOrderStatus.CHANGES_REQUESTED.value
                )
                if not terminal:
                    new_status = WorkOrderStatus.SUBMITTED.value
                new_version = wo.version + 1

                review = Review(
                    review_id=review_id,
                    work_order_id=wo_id,
                    submission_revision=sub_rev,
                    artifact_sha256=art_sha,
                    reviewer_actor_id=actor.actor_id,
                    verdict=valid_verdict,
                    notes=valid_notes,
                    created_at_ms=now_ms,
                )

                with _cursor(conn) as cur:
                    table = "reviews" if terminal else "budget_approvals"
                    cur.execute(
                        f"INSERT INTO {table} "
                        f"(review_id, work_order_id, submission_revision, artifact_sha256, "
                        f"reviewer_actor_id, verdict, notes, created_at_ms) "
                        f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})",
                        (
                            review.review_id,
                            review.work_order_id,
                            review.submission_revision,
                            review.artifact_sha256,
                            review.reviewer_actor_id,
                            review.verdict,
                            review.notes,
                            review.created_at_ms,
                        ),
                    )
                    cur.execute(
                        f"UPDATE work_orders "
                        f"SET status = {ph}, version = {ph}, updated_at_ms = {ph} "
                        f"WHERE work_order_id = {ph}",
                        (new_status, new_version, now_ms, wo_id),
                    )

                audit_seq = self._insert_audit_event(
                    conn,
                    event_type=AuditEventType.WORK_ORDER_REVIEWED.value,
                    work_order_id=wo_id,
                    actor_id=actor.actor_id,
                    version=new_version,
                    fence_token=wo.fence_token,
                    payload={
                        "review_id": review.review_id,
                        "submission_revision": review.submission_revision,
                        "artifact_sha256": review.artifact_sha256,
                        "verdict": review.verdict,
                    },
                    created_at_ms=now_ms,
                )
                with _cursor(conn) as cur:
                    cur.execute(
                        f"INSERT INTO review_messages "
                        f"(message_id, kind, sender_actor_id, recipient_actor_id, work_order_id, "
                        f"submission_revision, verdict) "
                        f"SELECT {ph}, 'REVIEW_COMPLETED', {ph}, sender_actor_id, work_order_id, "
                        f"submission_revision, {ph} FROM review_messages "
                        f"WHERE work_order_id = {ph} AND submission_revision = {ph} "
                        f"AND kind = 'REVIEW_REQUEST' AND {ph}=1",
                        (audit_seq, actor.actor_id, valid_verdict, wo_id, sub_rev, int(terminal)),
                    )
                if new_status == WorkOrderStatus.CHANGES_REQUESTED.value and isinstance(conn, sqlite3.Connection):
                    from .standing import changes_requested
                    changes_requested(self, conn, wo_id)

                updated_wo = WorkOrder(
                    work_order_id=wo.work_order_id,
                    title=wo.title,
                    description=wo.description,
                    payload=wo.payload,
                    status=new_status,
                    version=new_version,
                    fence_token=wo.fence_token,
                    created_by=wo.created_by,
                    active_holder_id=None,
                    claimed_at_ms=None,
                    lease_expires_at_ms=None,
                    latest_submission_rev=wo.latest_submission_rev,
                    created_at_ms=wo.created_at_ms,
                    updated_at_ms=now_ms,
                )
                body = {
                    "work_order": updated_wo.to_dict(),
                    "review": review.to_dict(),
                }

                if idem_key is not None:
                    self._insert_idempotency(
                        conn,
                        actor_id=actor.actor_id,
                        action=action,
                        idempotency_key=idem_key,
                        request_hash=req_hash,
                        response_status=201,
                        response_body=body,
                        created_at_ms=now_ms,
                    )
                return MutationResult(status_code=201, body=body, replayed=False)
        except Exception as exc:
            if (
                idem_key_out is not None
                and req_hash_out is not None
                and self._is_unique_violation(exc)
            ):
                recovered = self._recover_idempotent_race(
                    token=token,
                    permission="work:review",
                    action=action,
                    idempotency_key=idem_key_out,
                    request_hash=req_hash_out,
                )
                if recovered is not None:
                    return recovered
            raise


class SqliteStore(AuthorityStore):
    """SQLite-backed AuthorityStore with WAL, synchronous=FULL, and BEGIN IMMEDIATE."""

    _placeholder = "?"
    _row_lock_clause = ""
    _audit_seq_column_ddl = "INTEGER PRIMARY KEY AUTOINCREMENT"

    def __init__(
        self,
        dsn: str | os.PathLike[str],
        *,
        clock_fn: ClockFn | None = None,
        init_schema: bool = True,
    ) -> None:
        super().__init__(clock_fn=clock_fn)
        raw_path = _normalize_sqlite_path(dsn)
        self._is_memory = raw_path == ":memory:"
        self._path = raw_path if self._is_memory else str(Path(raw_path).resolve())
        self._mem_lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None

        if not self._is_memory:
            parent = Path(self._path).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = self._open_raw_connection()

        if init_schema:
            self.init_schema()

    @property
    def backend(self) -> str:
        return "sqlite"

    @property
    def path(self) -> str:
        return self._path

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path,
            timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _enable_wal(self) -> None:
        if self._is_memory:
            return
        for attempt in range(_SQLITE_MAX_LOCK_RETRIES):
            conn = self._open_raw_connection()
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if _is_sqlite_busy_error(exc) and attempt + 1 < _SQLITE_MAX_LOCK_RETRIES:
                    time.sleep(0.005 + random.random() * 0.015)
                    continue
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        self._enable_wal()
        super().init_schema()

    def _schema_statements(self) -> tuple[str, ...]:
        return super()._schema_statements() + (
            "CREATE INDEX IF NOT EXISTS idx_review_messages_pending_recipient_seq "
            "ON review_messages (recipient_actor_id, message_id) WHERE acknowledged_at_ms IS NULL",
        )

    def list_pending_inbox(self, token: str) -> dict[str, Any]:
        page = self._list_inbox(token, after_seq=0, limit=100, sent=False, pending_only=True)
        return {"messages": page["messages"]}

    # --- Owner-managed project enrollment ---

    @staticmethod
    def _has_project(conn: sqlite3.Connection) -> bool:
        # This table is created atomically with its project row. Legacy stores
        # can be used without migrating their schema.
        return conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_installation'"
        ).fetchone() is not None

    def _project_in_txn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        if not self._has_project(conn):
            raise NotFoundError("PROJECT_NOT_INITIALIZED", "No owner-managed project is initialized")
        with _cursor(conn) as cur:
            cur.execute(
                "SELECT installation_id, project_id, owner_id FROM owner_installation WHERE singleton = 1"
            )
            project = _fetchone_dict(cur)
        if project is None:
            raise NotFoundError("PROJECT_NOT_INITIALIZED", "No owner-managed project is initialized")
        return project

    @staticmethod
    def _participant_binding(conn, agent_id):
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='participant_bindings'").fetchone():
            return conn.execute("SELECT workspace, verifier FROM participant_bindings WHERE agent_id=?",
                                (agent_id,)).fetchone()
        return None

    def _authenticate_in_txn(self, conn, token, *, now_ms=None):
        actor = super()._authenticate_in_txn(conn, token, now_ms=now_ms)
        if self._participant_binding(conn, actor.actor_id):
            raise AuthenticationError("UNAUTHORIZED", "Scoped participant required")
        return actor

    def _worker_is_current(
        self, conn: sqlite3.Connection, actor_id: str, *, now_ms: int | None = None
    ) -> bool:
        if not self._has_project(conn):
            return True
        return conn.execute(
            """SELECT 1 FROM enrolled_devices
               WHERE agent_id = ? AND agent_expires_at_ms > ?
               AND device_revoked_at_ms IS NULL AND agent_revoked_at_ms IS NULL""",
            (actor_id, self._now_ms() if now_ms is None else now_ms),
        ).fetchone() is not None

    def _require_unmanaged_actor_admin(self, conn: sqlite3.Connection) -> None:
        if self._has_project(conn):
            raise ConflictError("MANAGED_PROJECT", "Use owner enrollment to manage project actors")

    @staticmethod
    def _validate_enrollment_id(value: Any, field: str) -> str:
        try:
            return validate_actor_id(value)
        except ValidationError:
            raise ValidationError(
                "VALIDATION_ERROR",
                f"{field} must contain 1 to 128 printable, non-whitespace ASCII characters",
            ) from None

    @staticmethod
    def _enrollment_token_hash(value: str, field: str, *, bearer: bool = False) -> str:
        if not isinstance(value, str) or _ENROLLMENT_SECRET_RE.fullmatch(value) is None:
            if bearer:
                raise AuthenticationError("UNAUTHORIZED", "Invalid enrollment credential")
            raise ValidationError(
                "VALIDATION_ERROR", f"{field} must be a 43-character URL-safe token"
            )
        return hash_token(value)

    def _reserve_enrollment_hashes(self, conn: sqlite3.Connection, *token_hashes: str) -> None:
        try:
            conn.executemany(
                "INSERT INTO enrollment_token_hashes (token_hash) VALUES (?)",
                ((token_hash,) for token_hash in token_hashes),
            )
        except sqlite3.IntegrityError as exc:
            if self._is_unique_violation(exc):
                raise ConflictError(
                    "TOKEN_CONFLICT", "Enrollment credentials cannot be reused"
                ) from None
            raise

    @staticmethod
    def _enrollment_metadata(
        project: dict[str, Any], grant: dict[str, Any], expires_at_ms: int
    ) -> dict[str, Any]:
        return {
            "installation_id": project["installation_id"],
            "project_id": project["project_id"],
            "member_id": grant["member_id"],
            "device_id": grant["device_id"],
            "agent_id": grant["agent_id"],
            "permissions": json.loads(grant["permissions_json"]),
            "expires_at_ms": expires_at_ms,
        }

    def initialize_project(self, owner_id: str, project_id: str) -> dict[str, Any]:
        owner_id = self._validate_enrollment_id(owner_id, "owner_id")
        project_id = self._validate_enrollment_id(project_id, "project_id")
        installation_id = uuid.uuid4().hex
        with self._transaction(write=True) as conn:
            if self._has_project(conn) or conn.execute(
                "SELECT EXISTS (SELECT 1 FROM actors) OR EXISTS (SELECT 1 FROM work_orders)"
            ).fetchone()[0]:
                raise ConflictError(
                    "PROJECT_NOT_EMPTY", "Authority is initialized or contains project data"
                )
            conn.execute(
                """CREATE TABLE owner_installation (
                       singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                       installation_id TEXT NOT NULL,
                       project_id TEXT NOT NULL,
                       owner_id TEXT NOT NULL,
                       created_at_ms INTEGER NOT NULL
                   )"""
            )
            conn.execute(
                """CREATE TABLE enrollment_invitations (
                       invitation_hash TEXT PRIMARY KEY,
                       member_id TEXT NOT NULL,
                       device_id TEXT NOT NULL,
                       agent_id TEXT NOT NULL,
                       permissions_json TEXT NOT NULL,
                       agent_ttl INTEGER NOT NULL,
                       created_at_ms INTEGER NOT NULL,
                       expires_at_ms INTEGER NOT NULL,
                       paired_at_ms INTEGER,
                       revoked_at_ms INTEGER
                   )"""
            )
            conn.execute(
                """CREATE TABLE enrolled_devices (
                       device_id TEXT PRIMARY KEY,
                       agent_id TEXT NOT NULL UNIQUE REFERENCES actors(actor_id),
                       member_id TEXT NOT NULL,
                       device_hash TEXT NOT NULL UNIQUE,
                       agent_ttl INTEGER NOT NULL,
                       paired_at_ms INTEGER NOT NULL,
                       agent_expires_at_ms INTEGER NOT NULL,
                       renewed_at_ms INTEGER,
                       device_revoked_at_ms INTEGER,
                       agent_revoked_at_ms INTEGER
                   )"""
            )
            # Retain hashes after rotation so a spent bearer cannot be reused,
            # including in another credential role.
            conn.execute("CREATE TABLE enrollment_token_hashes (token_hash TEXT PRIMARY KEY)")
            conn.execute(
                """INSERT INTO owner_installation
                   (singleton, installation_id, project_id, owner_id, created_at_ms)
                   VALUES (1, ?, ?, ?, ?)""",
                (installation_id, project_id, owner_id, self._now_ms()),
            )
        return {"installation_id": installation_id, "project_id": project_id, "owner_id": owner_id}

    def project_info(self) -> dict[str, Any]:
        with self._transaction() as conn:
            return self._project_in_txn(conn)

    @staticmethod
    def _enrollment_tables(conn: sqlite3.Connection) -> None:
        # Also upgrade existing managed authorities without touching their grants.
        conn.execute("""CREATE TABLE IF NOT EXISTS enrollment_requests (
            invitation_hash TEXT PRIMARY KEY REFERENCES enrollment_invitations(invitation_hash),
            device_hash TEXT NOT NULL, worker_hash TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE,
            decision TEXT, decided_at_ms INTEGER
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS enrollment_events (
            event_id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL,
            action TEXT NOT NULL, details_json TEXT NOT NULL
        )""")

    @staticmethod
    def _enrollment_event(conn: sqlite3.Connection, now: int, action: str, **details: Any) -> None:
        conn.execute("INSERT INTO enrollment_events (at_ms, action, details_json) VALUES (?, ?, ?)",
                     (now, action, canonical_json(details)))

    def enrollment_history(self) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            self._project_in_txn(conn)
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='enrollment_events'").fetchone():
                return []
            return [dict(event_id=i, at_ms=t, action=a, **json.loads(details))
                    for i, t, a, details in conn.execute(
                        "SELECT event_id, at_ms, action, details_json FROM enrollment_events ORDER BY event_id")]

    def create_invitation(
        self,
        *,
        device_id: str,
        agent_id: str,
        member_id: str,
        permissions: list[str],
        invite_ttl: int = enrollment.INVITE_TTL,
        agent_ttl: int = enrollment.AGENT_TTL,
    ) -> dict[str, Any]:
        device_id = self._validate_enrollment_id(device_id, "device_id")
        agent_id = self._validate_enrollment_id(agent_id, "agent_id")
        member_id = self._validate_enrollment_id(member_id, "member_id")
        if not isinstance(permissions, list) or any(
            not isinstance(p, str) or p not in ALL_PERMISSIONS_SET for p in permissions
        ):
            raise ValidationError(
                "VALIDATION_ERROR", "permissions must be a list of known work permissions"
            )
        if "work:read" not in permissions:
            raise ValidationError("VALIDATION_ERROR", "permissions must include work:read")
        perms = list(validate_permissions(permissions))
        invite_ttl = enrollment.invitation_seconds(invite_ttl)
        agent_ttl = enrollment.worker_seconds(agent_ttl)

        invitation = secrets.token_urlsafe(32)
        invitation_hash = hash_token(invitation)
        with self._transaction(write=True) as conn:
            project = self._project_in_txn(conn)
            now_ms = self._now_ms()
            self._enrollment_tables(conn)
            expires_at_ms = now_ms + invite_ttl * 1000
            conflict = conn.execute(
                """SELECT EXISTS (SELECT 1 FROM actors WHERE actor_id = ?)
                   OR EXISTS (SELECT 1 FROM enrolled_devices WHERE device_id = ?)
                   OR EXISTS (
                       SELECT 1 FROM enrollment_invitations
                       WHERE (device_id = ? OR agent_id = ?) AND expires_at_ms > ?
                       AND revoked_at_ms IS NULL AND (paired_at_ms IS NULL OR invitation_hash IN
                           (SELECT invitation_hash FROM enrollment_requests WHERE decision IS NULL))
                   )""",
                (agent_id, device_id, device_id, agent_id, now_ms),
            ).fetchone()[0]
            if conflict:
                raise ConflictError(
                    "ENROLLMENT_CONFLICT", "Device or agent already has a pairing or active invitation"
                )
            self._reserve_enrollment_hashes(conn, invitation_hash)
            self._enrollment_event(conn, now_ms, "invited", member_id=member_id, device_id=device_id,
                                   agent_id=agent_id, permissions=perms, agent_ttl=agent_ttl,
                                   expires_at_ms=expires_at_ms)
            conn.execute(
                """INSERT INTO enrollment_invitations (
                       invitation_hash, member_id, device_id, agent_id, permissions_json, agent_ttl,
                       created_at_ms, expires_at_ms
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    invitation_hash, member_id, device_id, agent_id, canonical_json(perms),
                    agent_ttl, now_ms, expires_at_ms,
                ),
            )
        return {
            "installation_id": project["installation_id"],
            "project_id": project["project_id"],
            "member_id": member_id,
            "device_id": device_id,
            "agent_id": agent_id,
            "permissions": perms,
            "expires_at_ms": expires_at_ms,
            "agent_ttl": agent_ttl,
            "invitation": invitation,
        }

    def pair_device(
        self, invitation: str, *, installation_id: str, device_key: str, agent_token: str
    ) -> dict[str, Any]:
        installation_id = self._validate_enrollment_id(installation_id, "installation_id")
        invitation_hash = self._enrollment_token_hash(invitation, "invitation", bearer=True)
        device_hash = self._enrollment_token_hash(device_key, "device_key")
        worker_hash = self._enrollment_token_hash(agent_token, "agent_token")
        with self._transaction(write=True) as conn:
            project = self._project_in_txn(conn)
            if installation_id != project["installation_id"]:
                raise AuthenticationError("UNAUTHORIZED", "Invalid enrollment credential")
            now_ms = self._now_ms()
            with _cursor(conn) as cur:
                cur.execute(
                    """SELECT invitation_hash, member_id, device_id, agent_id, permissions_json, agent_ttl, expires_at_ms
                       FROM enrollment_invitations WHERE invitation_hash = ? AND expires_at_ms > ?
                       AND paired_at_ms IS NULL AND revoked_at_ms IS NULL""",
                    (invitation_hash, now_ms),
                )
                grant = _fetchone_dict(cur)
            if grant is None or not verify_token(invitation, grant["invitation_hash"]):
                raise AuthenticationError("UNAUTHORIZED", "Invalid enrollment credential")

            self._enrollment_tables(conn)
            self._reserve_enrollment_hashes(conn, device_hash, worker_hash)
            confirmation = enrollment.fingerprint(
                {**self._enrollment_metadata(project, grant, grant["expires_at_ms"]),
                 "agent_ttl": grant["agent_ttl"], "invitation": invitation}, device_key, agent_token,
            )
            conn.execute(
                """INSERT INTO enrollment_requests (invitation_hash, device_hash, worker_hash, fingerprint)
                   VALUES (?, ?, ?, ?)""", (invitation_hash, device_hash, worker_hash, confirmation),
            )
            # Consume immediately, even on loss of the response. Neither bearer is active.
            conn.execute("UPDATE enrollment_invitations SET paired_at_ms=? WHERE invitation_hash=?",
                         (now_ms, invitation_hash))
            self._enrollment_event(conn, now_ms, "requested", device_id=grant["device_id"],
                                   agent_id=grant["agent_id"], fingerprint=confirmation)
        return {**self._enrollment_metadata(project, grant, grant["expires_at_ms"]),
                "status": "pending", "fingerprint": confirmation, "agent_ttl": grant["agent_ttl"]}

    _PENDING_SQL = """
        SELECT i.*, r.fingerprint, r.worker_hash, r.device_hash FROM enrollment_requests r
        JOIN enrollment_invitations i USING (invitation_hash)
        WHERE r.decision IS NULL AND i.revoked_at_ms IS NULL AND i.expires_at_ms > ?
    """

    def pending_devices(self) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            project = self._project_in_txn(conn)
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='enrollment_requests'").fetchone():
                return []
            with _cursor(conn) as cur:
                cur.execute(self._PENDING_SQL + " ORDER BY i.paired_at_ms", (self._now_ms(),))
                pending = []
                while (grant := _fetchone_dict(cur)) is not None:
                    pending.append({**self._enrollment_metadata(project, grant, grant["expires_at_ms"]),
                                    "fingerprint": grant["fingerprint"], "agent_ttl": grant["agent_ttl"]})
                return pending

    def decide_device(self, device_id: str, fingerprint: str, *, approve: bool,
                      peer_binding: dict | None = None) -> dict[str, Any]:
        """Owner-local only. An exact, still pending request must win the write transaction."""
        device_id = self._validate_enrollment_id(device_id, "device_id")
        fingerprint = validate_sha256(fingerprint, "fingerprint")
        if type(approve) is not bool:
            raise ValidationError("VALIDATION_ERROR", "Expected an explicit owner decision")
        with self._transaction(write=True) as conn:
            project = self._project_in_txn(conn)
            self._enrollment_tables(conn)
            now_ms = self._now_ms()
            with _cursor(conn) as cur:
                cur.execute(self._PENDING_SQL + " AND i.device_id=? AND r.fingerprint=?",
                            (now_ms, device_id, fingerprint))
                grant = _fetchone_dict(cur)
            if grant is None:
                raise ConflictError("NO_PENDING_DEVICE", "No matching unexpired pending enrollment")
            action = "approved" if approve else "declined"
            conn.execute("UPDATE enrollment_requests SET decision=?, decided_at_ms=? WHERE fingerprint=?",
                         (action, now_ms, fingerprint))
            self._enrollment_event(conn, now_ms, action, device_id=device_id, agent_id=grant["agent_id"],
                                   fingerprint=fingerprint, agent_ttl=grant["agent_ttl"])
            if not approve:
                return {"device_id": device_id, "status": action}
            if peer_binding is not None:
                from .peer import restrict_device

                restrict_device(conn, grant, peer_binding)
            worker_hash, device_hash = grant["worker_hash"], grant["device_hash"]
            expires_at_ms = now_ms + grant["agent_ttl"] * 1000
            conn.execute(
                """INSERT INTO actors (
                       actor_id, display_name, token_hash, permissions_json, active, created_at_ms, updated_at_ms
                   ) VALUES (?, ?, ?, ?, 1, ?, ?)""",
                (
                    grant["agent_id"], grant["agent_id"], worker_hash,
                    grant["permissions_json"], now_ms, now_ms,
                ),
            )
            conn.execute(
                """INSERT INTO enrolled_devices (
                       device_id, agent_id, member_id, device_hash, agent_ttl, paired_at_ms, agent_expires_at_ms
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    grant["device_id"], grant["agent_id"], grant["member_id"], device_hash,
                    grant["agent_ttl"], now_ms, expires_at_ms,
                ),
            )
        return self._enrollment_metadata(project, grant, expires_at_ms)

    def _device_in_txn(
        self, conn: sqlite3.Connection, device_key: str, installation_id: str, project: dict[str, Any],
    ) -> dict[str, Any]:
        device_hash = self._enrollment_token_hash(device_key, "device_key", bearer=True)
        if installation_id != project["installation_id"]:
            raise AuthenticationError("UNAUTHORIZED", "Invalid enrollment credential")
        with _cursor(conn) as cur:
            cur.execute(
                """SELECT e.device_hash, e.member_id, e.device_id, e.agent_id, a.permissions_json, e.agent_ttl
                   FROM enrolled_devices AS e JOIN actors AS a ON a.actor_id = e.agent_id
                   WHERE e.device_hash = ? AND a.active = 1
                   AND e.device_revoked_at_ms IS NULL AND e.agent_revoked_at_ms IS NULL""",
                (device_hash,),
            )
            grant = _fetchone_dict(cur)
        if (grant is None or not verify_token(device_key, grant["device_hash"])
                or self._participant_binding(conn, grant["agent_id"])):
            raise AuthenticationError("UNAUTHORIZED", "Invalid enrollment credential")
        return grant

    def renew_agent(
        self, device_key: str, *, installation_id: str, agent_token: str, agent_ttl: int | None = None,
    ) -> dict[str, Any]:
        installation_id = self._validate_enrollment_id(installation_id, "installation_id")
        worker_hash = self._enrollment_token_hash(agent_token, "agent_token")
        with self._transaction(write=True) as conn:
            project = self._project_in_txn(conn)
            grant = self._device_in_txn(conn, device_key, installation_id, project)

            now_ms = self._now_ms()
            lifetime = grant["agent_ttl"] if agent_ttl is None else enrollment.worker_seconds(agent_ttl)
            if lifetime > grant["agent_ttl"]:
                raise AuthorizationError("TTL_NOT_GRANTED", "Requested duration exceeds the owner grant")
            self._reserve_enrollment_hashes(conn, worker_hash)
            expires_at_ms = self._renew_term(conn, grant["device_id"], grant["agent_id"], now_ms, lifetime)
            conn.execute(
                "UPDATE actors SET token_hash = ?, updated_at_ms = ? WHERE actor_id = ?",
                (worker_hash, now_ms, grant["agent_id"]),
            )
            self._invalidate_session(conn, grant["agent_id"])
        return self._enrollment_metadata(project, grant, expires_at_ms)

    def _renew_term(self, conn: sqlite3.Connection, device_id: str, agent_id: str, now_ms: int, lifetime: int) -> int:
        """The caller has already verified who asks, and that nothing here was revoked."""
        self._enrollment_tables(conn)
        expires_at_ms = now_ms + lifetime * 1000
        self._enrollment_event(conn, now_ms, "renewed", device_id=device_id,
                               agent_id=agent_id, agent_ttl=lifetime, expires_at_ms=expires_at_ms)
        conn.execute(
            "UPDATE enrolled_devices SET agent_expires_at_ms = ?, renewed_at_ms = ? WHERE agent_id = ?",
            (expires_at_ms, now_ms, agent_id),
        )
        return expires_at_ms

    def revoke_access(
        self, *, device_id: str | None = None, agent_id: str | None = None
    ) -> dict[str, Any]:
        if (device_id is None) == (agent_id is None):
            raise ValidationError("VALIDATION_ERROR", "Specify exactly one device_id or agent_id")
        selector, supplied_id = ("device_id", device_id) if device_id is not None else ("agent_id", agent_id)
        selected_id = self._validate_enrollment_id(supplied_id, selector)
        with self._transaction(write=True) as conn:
            self._project_in_txn(conn)
            now_ms = self._now_ms()
            self._enrollment_tables(conn)
            invitations = conn.execute(
                f"""UPDATE enrollment_invitations SET revoked_at_ms = ?
                    WHERE {selector} = ? AND revoked_at_ms IS NULL AND (paired_at_ms IS NULL OR
                        invitation_hash IN (SELECT invitation_hash FROM enrollment_requests WHERE decision IS NULL))""",
                (now_ms, selected_id),
            ).rowcount
            revoked_agent = conn.execute(
                f"""UPDATE enrolled_devices SET agent_revoked_at_ms = ?
                    WHERE {selector} = ? AND agent_revoked_at_ms IS NULL RETURNING agent_id""",
                (now_ms, selected_id),
            ).fetchone()
            if revoked_agent is not None:
                conn.execute(
                    "UPDATE actors SET active = 0, updated_at_ms = ? WHERE actor_id = ?",
                    (now_ms, revoked_agent[0]),
                )
                self._invalidate_session(conn, revoked_agent[0])
                from .supervised import stop_affected
                stop_affected(self, conn, "REVOKED", actor_id=revoked_agent[0])
            devices = 0
            if device_id is not None:
                devices = conn.execute(
                    """UPDATE enrolled_devices SET device_revoked_at_ms = ?
                       WHERE device_id = ? AND device_revoked_at_ms IS NULL""",
                    (now_ms, selected_id),
                ).rowcount
            if invitations or revoked_agent or devices:
                self._enrollment_event(conn, now_ms, "revoked", **{selector: selected_id})
        return {
            selector: selected_id,
            "revoked_invitations": invitations,
            "revoked_agents": int(revoked_agent is not None),
            "revoked_devices": devices,
        }

    # --- Enrolled worker session directory ---

    @staticmethod
    def _has_session_directory(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'worker_sessions'"
        ).fetchone() is not None

    def _invalidate_session(self, conn: sqlite3.Connection, agent_id: str) -> None:
        if self._has_session_directory(conn):
            conn.execute("DELETE FROM worker_sessions WHERE agent_id = ?", (agent_id,))

    def _session_access_in_txn(
        self, conn: sqlite3.Connection, token: str
    ) -> tuple[dict[str, Any], Actor, int]:
        project = self._project_in_txn(conn)
        now_ms = self._now_ms()
        actor = self._authenticate_in_txn(conn, token, now_ms=now_ms)
        self._require_permission(actor, "work:read")
        return project, actor, now_ms

    @staticmethod
    def _validate_session_id(session_id: str) -> None:
        if not isinstance(session_id, str) or _SESSION_ID_RE.fullmatch(session_id) is None:
            raise ValidationError("VALIDATION_ERROR", "Invalid session_id")

    def publish_session(
        self, token: str, session_id: str, capabilities: dict[str, Any]
    ) -> dict[str, Any]:
        with self._transaction(write=True) as conn:
            project, actor, now_ms = self._session_access_in_txn(conn, token)
            self._validate_session_id(session_id)
            capabilities = validate_capabilities(capabilities)
            profile_json = canonical_json(capabilities)
            if token in session_id or token in profile_json:
                raise ValidationError("INVALID_PROFILE", "Do not publish the worker credential")
            return self._publish_session(conn, project, actor, session_id, capabilities, now_ms)

    def _publish_session(self, conn, project, actor, session_id, capabilities, now_ms):
        """The actor and profile have already been verified inside this transaction."""
        profile_json = canonical_json(capabilities)
        member_id, device_id, worker_expires_at_ms = conn.execute(
            "SELECT member_id, device_id, agent_expires_at_ms FROM enrolled_devices WHERE agent_id = ?",
            (actor.actor_id,),
        ).fetchone()
        expires_at_ms = min(now_ms + _SESSION_TTL_MS, worker_expires_at_ms)
        # The first publish also upgrades existing managed databases.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS worker_sessions (
                   agent_id TEXT PRIMARY KEY REFERENCES enrolled_devices(agent_id),
                   session_id TEXT NOT NULL,
                   capabilities_json TEXT NOT NULL,
                   updated_at_ms INTEGER NOT NULL,
                   expires_at_ms INTEGER NOT NULL
               )"""
        )
        conn.execute(
            """INSERT INTO worker_sessions
               (agent_id, session_id, capabilities_json, updated_at_ms, expires_at_ms)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (agent_id) DO UPDATE SET
                   session_id = excluded.session_id,
                   capabilities_json = excluded.capabilities_json,
                   updated_at_ms = excluded.updated_at_ms,
                   expires_at_ms = excluded.expires_at_ms""",
            (actor.actor_id, session_id, profile_json, now_ms, expires_at_ms),
        )
        return {"session": {
            "installation_id": project["installation_id"],
            "project_id": project["project_id"],
            "member_id": member_id,
            "device_id": device_id,
            "agent_id": actor.actor_id,
            "session_id": session_id,
            "capabilities": capabilities,
            "updated_at_ms": now_ms,
            "expires_at_ms": expires_at_ms,
        }}

    def list_sessions(self, token: str) -> dict[str, Any]:
        with self._transaction() as conn:
            project, _, now_ms = self._session_access_in_txn(conn, token)
            if not self._has_session_directory(conn):
                return {"sessions": []}
            with _cursor(conn) as cur:
                cur.execute(
                    """SELECT s.agent_id, s.session_id, s.capabilities_json, s.updated_at_ms,
                              s.expires_at_ms, e.member_id, e.device_id, a.permissions_json
                       FROM worker_sessions AS s
                       JOIN enrolled_devices AS e ON e.agent_id = s.agent_id
                       JOIN actors AS a ON a.actor_id = s.agent_id
                       WHERE s.expires_at_ms > ? AND e.agent_expires_at_ms > ?
                         AND e.device_revoked_at_ms IS NULL AND e.agent_revoked_at_ms IS NULL
                         AND a.active = 1
                       ORDER BY s.agent_id""",
                    (now_ms, now_ms),
                )
                rows = _fetchall_dicts(cur)
        sessions = []
        for row in rows:
            if "work:read" in json.loads(row.pop("permissions_json")):
                row["capabilities"] = json.loads(row.pop("capabilities_json"))
                row.update(installation_id=project["installation_id"], project_id=project["project_id"])
                sessions.append(row)
        return {"sessions": sessions}

    def withdraw_session(self, token: str, session_id: str) -> dict[str, Any]:
        with self._transaction(write=True) as conn:
            _, actor, now_ms = self._session_access_in_txn(conn, token)
            self._validate_session_id(session_id)
            if not self._has_session_directory(conn):
                return {"withdrawn": False}
            withdrawn = conn.execute(
                """DELETE FROM worker_sessions
                   WHERE agent_id = ? AND session_id = ? AND expires_at_ms > ?""",
                (actor.actor_id, session_id, now_ms),
            ).rowcount
            if withdrawn:
                from .supervised import stop_affected
                stop_affected(self, conn, "PAUSED", actor_id=actor.actor_id)
            return {"withdrawn": bool(withdrawn)}

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        begin_sql = "BEGIN IMMEDIATE" if write else "BEGIN"

        if self._is_memory:
            with self._mem_lock:
                if self._mem_conn is None:
                    raise RuntimeError("SqliteStore (:memory:) has been closed")
                conn = self._mem_conn
                conn.execute(begin_sql)
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            return

        conn = self._open_raw_connection()
        try:
            for attempt in range(_SQLITE_MAX_LOCK_RETRIES):
                try:
                    conn.execute(begin_sql)
                    break
                except sqlite3.OperationalError as exc:
                    if _is_sqlite_busy_error(exc) and attempt + 1 < _SQLITE_MAX_LOCK_RETRIES:
                        time.sleep(0.005 + random.random() * 0.020)
                        continue
                    raise
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _is_unique_violation(self, exc: BaseException) -> bool:
        if not isinstance(exc, sqlite3.IntegrityError):
            return False
        errcode = getattr(exc, "sqlite_errorcode", None)
        if errcode in (1555, 2067):  # SQLITE_CONSTRAINT_PRIMARYKEY / UNIQUE
            return True
        msg = str(exc).lower()
        return "unique constraint failed" in msg or "primary key" in msg

    def close(self) -> None:
        with self._mem_lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None


class PostgresStore(AuthorityStore):
    """PostgreSQL-backed AuthorityStore with lazy psycopg/psycopg2 loading & FOR UPDATE."""

    _placeholder = "%s"
    _row_lock_clause = " FOR UPDATE"
    _audit_seq_column_ddl = "BIGSERIAL PRIMARY KEY"

    def __init__(
        self,
        dsn: str,
        *,
        clock_fn: ClockFn | None = None,
        init_schema: bool = True,
        connect_fn: ConnectFn | None = None,
    ) -> None:
        super().__init__(clock_fn=clock_fn)
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("PostgreSQL DSN must be a non-empty string")
        self._dsn = dsn
        self._connect_fn = connect_fn
        if init_schema:
            self.init_schema()

    @property
    def backend(self) -> str:
        return "postgres"

    @property
    def dsn(self) -> str:
        return self._dsn

    def _resolve_connect(self) -> ConnectFn:
        if self._connect_fn is None:
            self._connect_fn = _load_postgres_connect()
        return self._connect_fn

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[Any]:
        connect = self._resolve_connect()
        conn = connect(self._dsn)
        try:
            if getattr(conn, "autocommit", True) is not False:
                conn.autocommit = False
            try:
                with _cursor(conn) as cur:
                    if write:
                        cur.execute(
                            "SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE"
                        )
                        cur.execute(
                            "SELECT pg_advisory_xact_lock(%s, hashtext(COALESCE(current_schema(), '')))",
                            (_PG_AUTHORITY_LOCK_NAMESPACE,),
                        )
                        cur.fetchone()
                    else:
                        cur.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                        )
                yield conn
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
        finally:
            close_fn = getattr(conn, "close", None)
            if callable(close_fn):
                close_fn()

    def _is_unique_violation(self, exc: BaseException) -> bool:
        return (
            getattr(exc, "sqlstate", None) == "23505"
            or getattr(exc, "pgcode", None) == "23505"
        )


def open_store(
    dsn: str | os.PathLike[str],
    *,
    clock_fn: ClockFn | None = None,
    init_schema: bool = True,
) -> AuthorityStore:
    """Open a SqliteStore, PostgresStore, or SpacetimeStore based on DSN scheme."""
    raw = os.fspath(dsn)
    if not isinstance(raw, str):
        raise ValueError("Store DSN must be a string or path")
    scheme = _extract_uri_scheme(raw)
    if scheme is not None:
        if scheme in ("postgres", "postgresql"):
            return PostgresStore(raw, clock_fn=clock_fn, init_schema=init_schema)
        if scheme == "sqlite":
            return SqliteStore(raw, clock_fn=clock_fn, init_schema=init_schema)
        if scheme == "spacetimedb":
            from .spacetime_store import SpacetimeStore

            return SpacetimeStore(raw, clock_fn=clock_fn, init_schema=init_schema)
        raise ValueError(
            f"Unsupported DSN URI scheme '{scheme}'; "
            "expected 'sqlite://', 'postgres://', 'postgresql://', 'spacetimedb://', or a local SQLite path"
        )
    return SqliteStore(raw, clock_fn=clock_fn, init_schema=init_schema)
