"""Scoped credentials and order ownership on an enrolled SQLite authority."""
from __future__ import annotations

import json
import secrets
import uuid

from .auth import hash_token
from .models import (
    AuthenticationError, NotFoundError, ValidationError,
    canonical_json, validate_actor_id, validate_strict_int,
)
from .store import SqliteStore, _fetchone_dict

ORCHESTRATOR = ("me", "create_work_order", "work_status")
LAUNCH = ("request_worker", "launch_status", "cancel_launch")
SUPERVISED = ("me", "supervised_intake", "supervised_outcome", "supervised_read")
EXECUTION = ("me", "pickup", "get_work_order", "record_receipt", "submit_work_order")


def _unauthorized():
    return AuthenticationError("UNAUTHORIZED", "Invalid or expired scoped credential")


def _actor(store, conn, agent_id, *, now_ms=None):
    """An enrolled actor that is current, or was at now_ms. A revocation counts whenever it came."""
    row = _fetchone_dict(conn.execute(
        """SELECT a.*, e.member_id, e.device_id, e.agent_expires_at_ms
           FROM actors a JOIN enrolled_devices e ON e.agent_id=a.actor_id
           WHERE a.actor_id=? AND a.active=1""", (agent_id,),
    ))
    if not row or not store._worker_is_current(conn, agent_id, now_ms=now_ms):
        raise _unauthorized()
    return store._row_to_actor(row), row


def _issue(store, conn, actor, expires, tools, execution=None):
    project = store._project_in_txn(conn)
    token = secrets.token_urlsafe(32)
    digest = hash_token(token)
    store._reserve_enrollment_hashes(conn, digest)
    grant_id = uuid.uuid4().hex
    me = {
        "profile": "execution" if execution else "orchestrator", "active": True,
        "installation_id": project["installation_id"], "project_id": project["project_id"],
        "actor_id": actor.actor_id, "expires_at_ms": expires, "tools": list(tools),
    }
    if execution:
        me.update(execution, role="builder", execution_id=grant_id)
    conn.execute("INSERT INTO scoped_grants VALUES (?, ?, ?, ?, NULL)",
                 (grant_id, digest, actor.token_hash, canonical_json(me)))
    return {"grant_id": grant_id, "token": token, "me": me, "expires_at_ms": expires}


def issue_orchestrator(store, agent_id, *, allow_launch=False, ttl_seconds=3600, supervised_only=False):
    """Local owner only. Return the bearer exactly once, for protected storage."""
    validate_actor_id(agent_id)
    # The current enrolled parent is the effective ceiling. No extension on renewal.
    validate_strict_int(ttl_seconds, "ttl_seconds", min_value=1)
    if (not isinstance(store, SqliteStore) or type(allow_launch) is not bool
            or type(supervised_only) is not bool or (allow_launch and supervised_only)):
        raise ValidationError("INVALID_GRANT", "Expected enrolled SQLite and explicit grant options")
    with store._transaction(write=True) as conn:
        store._project_in_txn(conn)
        actor, row = _actor(store, conn, agent_id)
        store._require_permission(actor, "work:create")
        conn.execute("""CREATE TABLE IF NOT EXISTS scoped_grants (
            grant_id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, parent_hash TEXT NOT NULL,
            identity_json TEXT NOT NULL, revoked_ms INTEGER)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS scoped_orders (
            work_order_id TEXT PRIMARY KEY REFERENCES work_orders, creator TEXT NOT NULL REFERENCES actors)""")
        expires = min(row["agent_expires_at_ms"], store._now_ms() + ttl_seconds * 1000)
        tools = SUPERVISED if supervised_only else ORCHESTRATOR + (LAUNCH if allow_launch else ())
        return _issue(store, conn, actor, expires, tools)


def revoke_grant(store, grant_id):
    with store._transaction(write=True) as conn:
        _enabled(store, conn)
        if not conn.execute("UPDATE scoped_grants SET revoked_ms=COALESCE(revoked_ms,?) WHERE grant_id=?",
                            (store._now_ms(), validate_actor_id(grant_id))).rowcount:
            raise NotFoundError("UNKNOWN_GRANT", "Unknown scoped grant")
        me = json.loads(conn.execute("SELECT identity_json FROM scoped_grants WHERE grant_id=?",
                                     (grant_id,)).fetchone()[0])
        if me["profile"] == "participant":
            from .peer import stop
            route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
            stop(store, conn, route, me, "REVOKED")
        else:
            from .supervised import stop_affected
            stop_affected(store, conn, "REVOKED", grant_id=grant_id)
        return {"grant_id": grant_id, "revoked": True}


def _enabled(store, conn):
    if not store._has_project(conn) or not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='scoped_grants'"
    ).fetchone():
        raise _unauthorized()


def _grant(store, conn, grant_id):
    row = conn.execute(
        "SELECT identity_json,parent_hash FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL",
        (grant_id,),
    ).fetchone()
    if not row:
        raise _unauthorized()
    me = json.loads(row[0])
    project = store._project_in_txn(conn)
    if store._now_ms() >= me["expires_at_ms"] or any(
        me[k] != project[k] for k in ("installation_id", "project_id")
    ):
        raise _unauthorized()
    actor, _ = _actor(store, conn, me["actor_id"])
    if actor.token_hash != row[1]:
        raise _unauthorized()
    if me["profile"] == "orchestrator":
        store._require_permission(actor, "work:create")
    return actor, me


def _owned(store, conn, actor, oid):
    if not conn.execute("SELECT 1 FROM scoped_orders WHERE creator=? AND work_order_id=?",
                        (actor.actor_id, validate_actor_id(oid))).fetchone():
        raise NotFoundError("NOT_FOUND", "Unknown scoped work order")
    return store._load_work_order(conn, oid)
