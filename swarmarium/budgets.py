"""Opt-in admission ledger for an enrolled SQLite project. Never invokes a provider."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import TYPE_CHECKING

from swarmarium.models import (
    AuthorizationError, ConflictError, NotFoundError, ValidationError, canonical_json,
    validate_actor_id, validate_strict_int,
)
if TYPE_CHECKING:
    from swarmarium.store import SqliteStore

_MAX = (1 << 53) - 1
UNLIMITED = _MAX  # A contribution without its own cap. The project budget still applies.
_OFFER = {"pool", "unit", "agents", "models", "parallel", "reset_at_ms", "expires_at_ms"}
_WINDOW = {"pool", "reset_at_ms"}
_RESERVE = _WINDOW | {"unit", "operation_id", "work_order_id", "expected_version", "fence_token", "model", "amount"}
_DEVICE = {
    "offer": _OFFER | {"capacity"},
    "status": _WINDOW,
    "withdraw": _WINDOW,
    "settle": {"operation_id", "actual"},
}


def _fields(data: dict, expected: set[str]) -> None:
    if set(data) != expected:
        raise ValidationError("VALIDATION_ERROR", "Invalid budget fields")


def _label(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ValidationError("VALIDATION_ERROR", "Invalid budget identifier")


def _amount(value: int, field: str, minimum: int = 0) -> int:
    return validate_strict_int(value, field, min_value=minimum, max_value=_MAX)


def _validate_offer(data: dict) -> None:
    _label(data["pool"])
    if data["unit"] not in ("tokens", "requests"):
        raise ValidationError("VALIDATION_ERROR", "Expected tokens or requests")
    for field in ("agents", "models"):
        values = data[field]
        if not isinstance(values, list) or not values:
            raise ValidationError("VALIDATION_ERROR", "Specify eligible agents and models")
        for value in values:
            if field == "agents":
                validate_actor_id(value)
            else:
                _label(value)
    _amount(data["parallel"], "parallel", 1)
    reset = _amount(data["reset_at_ms"], "reset_at_ms", 1)
    if _amount(data["expires_at_ms"], "expires_at_ms", 1) > reset:
        raise ValidationError("VALIDATION_ERROR", "Offer cannot outlive the allowance window")
    _amount(data["capacity"], "capacity")


def contribution(profile: dict, now_ms: int) -> dict:
    """Only these explicitly shared fields leave the contributor's machine."""
    _fields(profile, _OFFER | {
        "limit", "used", "reserved", "share", "source", "observed_at_ms", "time_zone",
    })
    if profile["source"] not in ("owner", "provider"):
        raise ValidationError("CAPACITY_UNKNOWN", "Require an owner or provider observation")
    if not isinstance(profile["time_zone"], str) or not profile["time_zone"].strip():
        raise ValidationError("VALIDATION_ERROR", "Specify the reset time zone")
    for field in ("limit", "used", "reserved", "share", "observed_at_ms"):
        _amount(profile[field], field)
    available = max(0, profile["limit"] - profile["used"] - profile["reserved"])
    offer = {key: profile[key] for key in _OFFER}
    offer["capacity"] = min(profile["share"], available)
    _validate_offer(offer)
    if not profile["observed_at_ms"] <= now_ms < offer["expires_at_ms"]:
        raise ValidationError("STALE_OFFER", "Observation is in the future or consent has expired")
    return offer


def configure(store: SqliteStore, unit: str, limit: int) -> dict:
    """Local administrator only. Changing the cap never resets consumption."""
    if unit not in ("tokens", "requests"):
        raise ValidationError("VALIDATION_ERROR", "Expected tokens or requests")
    _amount(limit, "limit")
    with store._transaction(write=True) as conn:
        store._project_in_txn(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS budget_project (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1), unit TEXT NOT NULL, cap INTEGER NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS budget_windows (
            member_id TEXT NOT NULL, pool TEXT NOT NULL, reset_at_ms INTEGER NOT NULL,
            issuer TEXT NOT NULL REFERENCES enrolled_devices(device_id),
            offer TEXT NOT NULL, created_ms INTEGER NOT NULL, withdrawn_ms INTEGER,
            PRIMARY KEY (member_id, pool, reset_at_ms))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS budget_operations (
            operation_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, pool TEXT NOT NULL, reset_at_ms INTEGER NOT NULL,
            agent_id TEXT NOT NULL REFERENCES enrolled_devices(agent_id),
            work_order_id TEXT NOT NULL REFERENCES work_orders(work_order_id),
            request TEXT NOT NULL, amount INTEGER NOT NULL, created_ms INTEGER NOT NULL,
            actual INTEGER, settled_ms INTEGER,
            FOREIGN KEY (member_id, pool, reset_at_ms) REFERENCES budget_windows)""")
        conn.execute("INSERT OR IGNORE INTO budget_project VALUES (1, ?, ?)", (unit, limit))
        if _project(conn)[0] != unit:
            raise ConflictError("UNIT_MISMATCH", "Cannot change the accounting unit")
        conn.execute("UPDATE budget_project SET cap = ?", (limit,))
        return {"unit": unit, "limit": limit, **_totals(conn)}


def _project(conn: sqlite3.Connection) -> tuple[str, int]:
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='budget_project'").fetchone():
        raise NotFoundError("BUDGET_DISABLED", "Project budget has not been configured")
    return conn.execute("SELECT unit, cap FROM budget_project").fetchone()


def _totals(conn: sqlite3.Connection, window: tuple = ()) -> dict[str, int]:
    # Sum integers in Python so even a reported overrun cannot overflow SQLite SUM.
    where = " WHERE member_id=? AND pool=? AND reset_at_ms=?" if window else ""
    used = held = 0
    for amount, actual in conn.execute("SELECT amount, actual FROM budget_operations" + where, window):
        if actual is None:
            held += amount
        else:
            used += actual
    return {"used": used, "reserved": held}


def _window(conn: sqlite3.Connection, key: tuple):
    return conn.execute(
        "SELECT issuer, offer, withdrawn_ms FROM budget_windows WHERE member_id=? AND pool=? AND reset_at_ms=?",
        key,
    ).fetchone()


def device_action(store: SqliteStore, token: str, action: str, data: dict) -> dict:
    """Only the original contributing device may inspect, withdraw or reconcile its offer."""
    _fields(data, _DEVICE[action] | {"installation_id"})
    with store._transaction(write=action != "status") as conn:
        project = store._project_in_txn(conn)
        grant = store._device_in_txn(conn, token, validate_actor_id(data["installation_id"]), project)
        return _device_action(store, conn, grant, action, data)


def _device_action(store, conn, grant, action, data, *, reason="WITHDRAWN"):
    """Inside the caller's transaction, after verifying the exact contributing device."""
    unit, _ = _project(conn)
    now = store._now_ms()
    issuer = grant["device_id"]
    if action == "settle":
        _label(data["operation_id"])
        actual = _amount(data["actual"], "actual")
        row = conn.execute(
            """SELECT actual FROM budget_operations JOIN budget_windows USING (member_id,pool,reset_at_ms)
               WHERE operation_id=? AND issuer=?""", (data["operation_id"], issuer),
        ).fetchone()
        if row is None:
            raise NotFoundError("UNKNOWN_OPERATION", "No matching reservation")
        if row[0] is None:
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='launches'").fetchone() and conn.execute(
                "SELECT 1 FROM launches WHERE attempt_id=? AND unresolved=1", (data["operation_id"],),
            ).fetchone():
                raise ConflictError("LAUNCH_PENDING", "Only confirmed launch closure can settle this operation")
            conn.execute("UPDATE budget_operations SET actual=?, settled_ms=? WHERE operation_id=?",
                         (actual, now, data["operation_id"]))
        elif row[0] != actual:
            raise ConflictError("SETTLEMENT_CONFLICT", "Actual usage already recorded")
        return {"actual": actual, "replayed": row[0] is not None}

    _label(data["pool"])
    key = (grant["member_id"], data["pool"], _amount(data["reset_at_ms"], "reset_at_ms", 1))
    row = _window(conn, key)
    if action == "offer":
        _validate_offer(data)
        if data["unit"] != unit:
            raise ConflictError("UNIT_MISMATCH", "Use the project accounting unit")
        if data["expires_at_ms"] <= now:
            raise ConflictError("OFFER_EXPIRED", "Consent has expired")
        offer = canonical_json({k: data[k] for k in _DEVICE["offer"]})
        if row is None:
            if conn.execute(
                "SELECT 1 FROM budget_windows WHERE member_id=? AND pool=? AND reset_at_ms>?",
                (*key[:2], now),
            ).fetchone():
                raise ConflictError("WINDOW_OVERLAP", "An existing window has not reset")
            conn.execute("INSERT INTO budget_windows VALUES (?, ?, ?, ?, ?, ?, NULL)",
                         (*key, issuer, offer, now))
        elif row != (issuer, offer, None):
            raise ConflictError("WINDOW_CONFLICT", "Cannot replace an existing contribution")
        return {"capacity": data["capacity"], "replayed": row is not None}

    if row is None or row[0] != issuer:
        raise NotFoundError("UNKNOWN_WINDOW", "No matching contribution")
    if action == "withdraw":
        conn.execute("""UPDATE budget_windows SET withdrawn_ms=? WHERE member_id=? AND pool=?
                        AND reset_at_ms=? AND withdrawn_ms IS NULL""", (now, *key))
        from .supervised import stop_affected
        stop_affected(store, conn, reason, window=key)
        return {"withdrawn": True}
    offer = json.loads(row[1])
    totals = _totals(conn, key)
    active = row[2] is None and now < offer["expires_at_ms"]
    return {"active": active, **totals, "remaining": max(0, offer["capacity"] - sum(totals.values())) if active else 0}


def check_coverage(conn, key, offer, amount):
    _, cap = _project(conn)
    if sum(_totals(conn, key).values()) + amount > offer["capacity"]:
        raise ConflictError("CONTRIBUTION_EXHAUSTED", "Insufficient contributed units in this window")
    if sum(_totals(conn).values()) + amount > cap:
        raise ConflictError("PROJECT_EXHAUSTED", "Insufficient project budget")


def check_capacity(conn, key, offer, amount):
    check_coverage(conn, key, offer, amount)
    # Unknown outcomes remain in flight, even across an allowance reset.
    in_flight = conn.execute(
        "SELECT COUNT(*) FROM budget_operations WHERE member_id=? AND pool=? AND actual IS NULL", key[:2],
    ).fetchone()[0]
    if in_flight >= offer["parallel"]:
        raise ConflictError("CONCURRENCY_LIMIT", "Contributor concurrency limit reached")


def reserve(store: SqliteStore, token: str, data: dict) -> dict:
    """Reserve once for the current holder. A replay is never permission to run again."""
    from . import routing

    _fields(data, _RESERVE | ({"input_sha256"} if "input_sha256" in data else set()))
    for name in ("operation_id", "work_order_id", "pool", "model"):
        _label(data[name])
    for name in ("expected_version", "fence_token", "amount", "reset_at_ms"):
        _amount(data[name], name, 1)
    with store._transaction(write=True) as conn:
        _, actor, _ = store._session_access_in_txn(conn, token)
        wo = store._load_work_order(conn, data["work_order_id"])
        store._require_pull_available(conn, wo.work_order_id, actor.actor_id)
        governed = "resource_policy" in wo.payload
        if governed != ("input_sha256" in data):
            raise ValidationError("INVALID_REQUEST", "Only governed orders require an input digest")
        if governed and wo.status == "SUBMITTED":
            store._require_permission(actor, "work:review")
            now = store._now_ms()
            if wo.version != data["expected_version"] or wo.fence_token != data["fence_token"]:
                raise ConflictError("STALE_REVIEW", "Review version or fence changed")
        else:
            store._require_permission(actor, "work:claim")
            now = store._require_active_claim(
                wo, actor, data["expected_version"], data["fence_token"], operation="budgeted",
            )
        unit, key, offer = active_offer(conn, actor, data, now)

        operation = data["operation_id"]
        request = canonical_json(data)
        previous = conn.execute(
            "SELECT agent_id, request, actual FROM budget_operations WHERE operation_id=?", (operation,),
        ).fetchone()
        if previous:
            if previous[:2] != (actor.actor_id, request):
                raise ConflictError("OPERATION_CONFLICT", "Operation already reserved with different inputs")
            return {"replayed": True, "unit": unit, "state": "settled" if previous[2] is not None else "held"}

        expires = None
        if governed:
            plan = routing.plan(store, conn, wo, actor.actor_id, now)
            if plan.get("request") != {k: v for k, v in data.items() if k != "operation_id"}:
                raise ConflictError("ROUTE_UNAVAILABLE", "No matching admission. Refresh the work order")
            expires = plan["expires_at_ms"]
        else:
            check_capacity(conn, key, offer, data["amount"])
        amount = data["amount"]
        conn.execute(
            "INSERT INTO budget_operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (operation, *key, actor.actor_id, wo.work_order_id, request, amount, now),
        )
        result = {"replayed": False, "unit": unit, "state": "held"}
        if governed:
            result.update(actor_id=actor.actor_id, expires_at_ms=expires)
        return result


def active_offer(conn, actor, data, now):
    """Shared authorization check for ordinary reservations and scoped admissions."""
    unit, _ = _project(conn)
    if data["unit"] != unit:
        raise ConflictError("UNIT_MISMATCH", "Use the project accounting unit")
    member = conn.execute("SELECT member_id FROM enrolled_devices WHERE agent_id=?",
                          (actor.actor_id,)).fetchone()[0]
    key = (member, data["pool"], data["reset_at_ms"])
    row = _window(conn, key)
    if row is None or not conn.execute(
        """SELECT 1 FROM enrolled_devices e JOIN actors a ON e.agent_id=a.actor_id
           WHERE e.device_id=? AND e.device_revoked_at_ms IS NULL
           AND e.agent_revoked_at_ms IS NULL AND a.active=1""", (row[0],),
    ).fetchone():
        raise AuthorizationError("NO_CONTRIBUTION", "No authorized contribution")
    offer = json.loads(row[1])
    if actor.actor_id not in offer["agents"] or data["model"] not in offer["models"]:
        raise AuthorizationError("ROUTE_DENIED", "Route outside contributor consent")
    if row[2] is not None or now >= offer["expires_at_ms"]:
        raise ConflictError("OFFER_EXPIRED", "Consent has ended")
    return unit, key, offer
