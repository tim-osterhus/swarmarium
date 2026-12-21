"""Read-only activation metadata for enrolled SQLite workers. Never dispatch from the authority."""

import sqlite3

from . import routing
from .models import ConflictError, SwarmariumError, ValidationError


PRIORITIES = ("informational", "normal", "high", "critical")


def set_priority(store, priority, *, message_id=None, order_id=None, version=None, agent_id=None, revoked=None):
    """Local project owner only. No bearer or MCP mutation surface."""
    if priority not in PRIORITIES or (priority == "critical") != (revoked is not None):
        raise ValidationError("INVALID_PRIORITY", "Critical requires a confirmed restriction")
    with store._transaction(write=True) as db:
        store._project_in_txn(db)
        now = store._now_ms()
        if message_id is not None:
            if type(message_id) is not int or not 0 < message_id < 2**63 or any(
                    x is not None for x in (order_id, version, agent_id)):
                raise ValidationError("INVALID_TARGET", "Specify one addressed message")
            row = db.execute("""SELECT m.sender_actor_id FROM review_messages m
                JOIN work_orders w ON w.work_order_id=m.work_order_id
                WHERE m.message_id=? AND m.acknowledged_at_ms IS NULL
                  AND m.submission_revision=w.latest_submission_rev
                  AND (m.kind='REVIEW_COMPLETED' OR w.status='SUBMITTED')""", (message_id,)).fetchone()
            if not row:
                raise ConflictError("INVALID_TARGET", "Expected a current unacknowledged message")
            if revoked is not None and (row[0] != revoked or not db.execute(
                    "SELECT 1 FROM enrolled_devices WHERE agent_id=? AND agent_revoked_at_ms IS NOT NULL",
                    (revoked,)).fetchone()):
                raise ConflictError("RESTRICTION_REQUIRED", "Expect a revoked sender on this exact message")
            key = f"message:{message_id}"
        else:
            if not order_id or not agent_id or type(version) is not int or revoked is not None:
                raise ValidationError("INVALID_TARGET", "Specify order, version and assigned agent")
            wo = store._load_work_order(db, order_id)
            if wo.version != version or "resource_policy" not in wo.payload:
                raise ConflictError("INVALID_TARGET", "Expected the exact governed order version")
            plan = routing.plan(store, db, wo, agent_id, now)
            if (plan.get("agent_id") != agent_id or plan["state"] not in _READY
                    or db.execute("""SELECT 1 FROM review_messages WHERE work_order_id=? AND recipient_actor_id=?
                               AND submission_revision=? AND kind='REVIEW_REQUEST' AND ?='SUBMITTED'""",
                                  (order_id, agent_id, wo.latest_submission_rev, wo.status)).fetchone()):
                raise ConflictError("INVALID_TARGET", "Expected a selected assignment without an inbox request")
            key = f"assignment:{order_id}:{version}:{agent_id}"
        db.execute("""CREATE TABLE IF NOT EXISTS activation_priorities(
            event_key TEXT PRIMARY KEY, priority TEXT NOT NULL, updated_at_ms INTEGER NOT NULL)""")
        db.execute("""INSERT INTO activation_priorities VALUES (?,?,?) ON CONFLICT(event_key)
                   DO UPDATE SET priority=excluded.priority,updated_at_ms=excluded.updated_at_ms
                   WHERE activation_priorities.priority!='critical'""", (key, priority, now))
        return {"event": key, "priority": _priority(db, key)}


_READY = ("claim", "execute", "ready_to_submit", "ready_to_review")


def _priority(db, key):
    row = db.execute("SELECT priority FROM activation_priorities WHERE event_key=?", (key,)).fetchone()
    return row[0] if row else "normal"


def revoke_and_alert(store, *, agent_id=None, device_id=None, message_id=None):
    # The denial commits independently. Invalid or unavailable alerting cannot roll it back.
    result = store.revoke_access(agent_id=agent_id, device_id=device_id)
    if message_id is not None:
        try:
            if device_id is not None:
                with store._transaction() as db:
                    row = db.execute("SELECT agent_id FROM enrolled_devices WHERE device_id=?", (device_id,)).fetchone()
                    agent_id = row[0] if row else None
            result["alert"] = set_priority(store, "critical", message_id=message_id, revoked=agent_id)
        except (SwarmariumError, sqlite3.Error):
            result["alert"] = {"state": "not_marked"}
    return result


def snapshot(store, token, body):
    # Track receipts even after ACK removes an item from pending work.
    watch = body.get("watch")
    if (set(body) != {"watch"} or not isinstance(watch, list) or len(watch) > 100
            or any(not isinstance(k, str) or not 0 < len(k) <= 128 for k in watch)):
        raise ValidationError("INVALID_WATCH", "Expected at most 100 tracked work order IDs")
    with store._transaction() as db:
        project, actor, now = store._session_access_in_txn(db, token)
        agent = actor.actor_id
        member, device, expires = db.execute(
            "SELECT member_id,device_id,agent_expires_at_ms FROM enrolled_devices WHERE agent_id=?", (agent,)
        ).fetchone()
        result = dict(project_id=project["project_id"], installation_id=project["installation_id"],
                      member_id=member, device_id=device, agent_id=agent, server_time_ms=now,
                      expires_at_ms=expires, events=[], orders={})
        # No payload, artifact, sender, title or local target is part of the response.
        tracked = ",".join("?" for _ in watch) or "NULL"
        rows = db.execute(f"""
            SELECT work_order_id,submission_revision,message_id,kind,observed_at_ms,acknowledged_at_ms
            FROM review_messages WHERE recipient_actor_id=?
              AND ((kind='REVIEW_REQUEST' AND ?) OR (kind='REVIEW_COMPLETED' AND ?))
              AND (acknowledged_at_ms IS NULL OR work_order_id IN ({tracked}))
            ORDER BY message_id DESC LIMIT 101""",
            (agent, actor.has_permission("work:review"), actor.has_permission("work:submit"), *watch)
        ).fetchall()
        assigned = db.execute("""
            SELECT work_order_id FROM work_orders w
            WHERE status!='APPROVED' AND json_type(payload_json,'$.resource_policy')='object'
            AND EXISTS (SELECT 1 FROM json_each(w.payload_json, CASE WHEN w.status='SUBMITTED'
                THEN '$.resource_policy.reviewers' ELSE '$.resource_policy.workers' END) AS route
                WHERE json_extract(route.value,'$.agent_id')=?)
            ORDER BY created_at_ms,work_order_id LIMIT 101""", (agent,)).fetchall()
        if len(rows) > 100 or len(assigned) > 100:
            raise ConflictError("ACTIVATION_LIMIT", "Use manual pickup for a large watch set")
        has_priority = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='activation_priorities'").fetchone()

        def priority(key):
            return _priority(db, key) if has_priority else "normal"

        plans = {}
        for oid in sorted(set(watch) | {r[0] for r in rows + assigned}):
            wo = store._load_work_order(db, oid)
            result["orders"][oid] = {"revision": wo.latest_submission_rev, "status": wo.status, "version": wo.version}
            if "resource_policy" in wo.payload:
                plans[oid] = routing.plan(store, db, wo, agent, now)

        def selected(oid):
            plan = plans[oid]
            return (plan.get("agent_id") == agent
                    and plan["state"] in _READY)

        covered = set()
        for oid, rev, mid, kind, seen, ack in reversed(rows):
            order = result["orders"][oid]
            review = kind == "REVIEW_REQUEST"
            current = rev == order["revision"]
            if review and current:
                covered.add(oid)
            ready = current and ack is None
            if review:
                ready = ready and order["status"] == "SUBMITTED" and (oid not in plans or selected(oid))
            result["events"].append(dict(
                key=f"message:{mid}", priority=priority(f"message:{mid}"), kind="review" if review else "completion", order=oid, revision=rev,
                model=plans.get(oid, {}).get("model") if review and ready else None,
                eligible=ready, observed_at_ms=seen, acknowledged_at_ms=ack,
            ))
        for (oid,) in assigned:
            if oid in covered or not selected(oid):
                continue
            order = result["orders"][oid]
            kind = "review" if order["status"] == "SUBMITTED" else "work"
            if not actor.has_permission("work:review" if kind == "review" else "work:claim"):
                continue
            rev = order["revision"]
            result["events"].append(dict(key=f"{kind}:{oid}:{rev}", kind=kind, order=oid,
                                         priority=priority(f"assignment:{oid}:{order['version']}:{agent}"),
                                         revision=rev, model=plans[oid]["model"], eligible=True))
        return result
