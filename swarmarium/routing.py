"""Ordered delegation and mandatory review for explicitly governed SQLite orders."""

from __future__ import annotations

import hashlib
import json

from . import budgets
from .models import (
    AuthorizationError, ConflictError, ValidationError, validate_actor_id, validate_sha256,
)
from .workspace import validate_manifest


def initialize(store, conn, policy):
    """Freeze an explicit reviewer roster and the allowed execution families at creation."""
    if store.backend != "sqlite" or not store._has_project(conn):
        raise ValidationError("POLICY_UNSUPPORTED", "Resource policy requires enrolled SQLite")
    unit, _ = budgets._project(conn)
    if unit != "requests":
        raise ValidationError("UNIT_MISMATCH", "Governed checks require a request budget")
    if not isinstance(policy, dict) or set(policy) != {"workers", "reviewers", "input_sha256"}:
        raise ValidationError("INVALID_POLICY", "Specify workers, reviewers and the pinned input")
    validate_sha256(policy["input_sha256"], "input_sha256")
    members, families = set(), set()
    for role in ("workers", "reviewers"):
        routes = policy[role]
        if not isinstance(routes, list) or not 1 <= len(routes) <= 32:
            raise ValidationError("INVALID_POLICY", "Each role requires 1 to 32 named routes")
        for route in routes:
            if not isinstance(route, dict) or set(route) != {"agent_id", "model"}:
                raise ValidationError("INVALID_POLICY", "Each route needs an agent and model family")
            agent = validate_actor_id(route["agent_id"])
            budgets._label(route["model"])
            row = conn.execute("SELECT member_id FROM enrolled_devices WHERE agent_id=?", (agent,)).fetchone()
            if not row:
                raise ValidationError("INVALID_POLICY", "Enroll every named participant first")
            if role == "reviewers" and (row[0] in members or route["model"] in families):
                raise ValidationError("INDEPENDENCE_REQUIRED", "Review requires distinct members and model families")
            members.add(row[0])
            families.add(route["model"])
    # Keep the legacy single terminal verdict per revision. Earlier approvals
    # advance the version but neither finalize the order nor emit completion.
    conn.execute("""CREATE TABLE IF NOT EXISTS budget_approvals (
        review_id TEXT PRIMARY KEY, work_order_id TEXT NOT NULL, submission_revision INTEGER NOT NULL,
        artifact_sha256 TEXT NOT NULL, reviewer_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
        verdict TEXT NOT NULL CHECK(verdict='APPROVE'), notes TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
        UNIQUE(work_order_id, submission_revision, reviewer_actor_id),
        FOREIGN KEY(work_order_id, submission_revision) REFERENCES submissions(work_order_id,revision))""")


def _review_index(conn, wo):
    return conn.execute(
        "SELECT COUNT(*) FROM budget_approvals WHERE work_order_id=? AND submission_revision=?",
        (wo.work_order_id, wo.latest_submission_rev),
    ).fetchone()[0]


def _receipt(conn, wo):
    # A takeover advances the fence and version together. It must not repeat a
    # completed stage. Checkpoints, submissions and votes each start new stages.
    rows = conn.execute(
        "SELECT agent_id,request,actual FROM budget_operations WHERE work_order_id=? ORDER BY rowid DESC",
        (wo.work_order_id,),
    )
    for agent, raw, actual in rows:
        req = json.loads(raw)
        if actual is None:
            return "unknown", agent, req
        if actual and req["expected_version"] - req["fence_token"] == wo.version - wo.fence_token:
            return "completed", agent, req
    return None


def _checkpoint(conn, wo):
    return conn.execute(
        """SELECT version,fence_token,author_actor_id,successor_actor_id,manifest_json,manifest_sha256
           FROM work_checkpoints WHERE work_order_id=? ORDER BY version DESC LIMIT 1""",
        (wo.work_order_id,),
    ).fetchone()


def _check_manifest(manifest, digest):
    if any(e["status"] == "unknown" for e in manifest["progress"].get("effects", [])):
        raise ConflictError("UNKNOWN_EFFECT", "Reconcile uncertain effects before continuation")
    if not any(f["sha256"] == digest for f in manifest["files"]):
        raise ConflictError("INPUT_MISMATCH", "Checkpoint must contain the pinned input")


def _eligible(conn, store, route, reviewing, now):
    agent = route["agent_id"]
    row = conn.execute(
        """SELECT e.member_id, e.agent_expires_at_ms, a.permissions_json
           FROM enrolled_devices e JOIN actors a ON e.agent_id=a.actor_id
           WHERE e.agent_id=? AND e.device_revoked_at_ms IS NULL AND e.agent_revoked_at_ms IS NULL
           AND a.active=1 AND e.agent_expires_at_ms>?""", (agent, now),
    ).fetchone()
    required = {"work:read", "work:review"} if reviewing else {"work:read", "work:claim", "work:submit"}
    if not row or not required.issubset(json.loads(row[2])):
        return {"reason": "GRANT_UNAVAILABLE"}
    session = store._has_session_directory(conn) and conn.execute(
        "SELECT expires_at_ms FROM worker_sessions WHERE agent_id=? AND expires_at_ms>?", (agent, now),
    ).fetchone()
    if not session:
        return {"reason": "OFFLINE"}
    result = {"reason": "NO_OFFER"}
    for pool, reset, raw in conn.execute(
        """SELECT w.pool,w.reset_at_ms,w.offer FROM budget_windows w
           JOIN enrolled_devices e ON e.device_id=w.issuer JOIN actors a ON a.actor_id=e.agent_id
           WHERE w.member_id=? AND w.withdrawn_ms IS NULL AND w.reset_at_ms>?
           AND e.device_revoked_at_ms IS NULL AND e.agent_revoked_at_ms IS NULL AND a.active=1
           ORDER BY w.reset_at_ms,w.pool""", (row[0], now),
    ):
        offer = json.loads(raw)
        if (agent not in offer["agents"] or route["model"] not in offer["models"]
                or now >= offer["expires_at_ms"]):
            continue
        try:
            budgets.check_capacity(conn, (row[0], pool, reset), offer, 1)
        except ConflictError as exc:
            if result["reason"] == "NO_OFFER":
                result = {"reason": exc.code, "retry_at_ms": reset if exc.code == "CONTRIBUTION_EXHAUSTED" else None}
            continue
        return {"pool": pool, "reset_at_ms": reset, "expires_at_ms": min(row[1], session[0], offer["expires_at_ms"])}
    return result


def plan(store, conn, wo, viewer, now):
    """Public routing result, with only the selected worker receiving admission inputs."""
    policy = wo.payload["resource_policy"]
    reviewing = wo.status == "SUBMITTED"
    if wo.status == "APPROVED":
        return {"state": "complete"}
    receipt = _receipt(conn, wo)
    if receipt:
        state, agent, req = receipt
        recovery = {"receipt_request": req} if viewer == agent else {}
        if state == "unknown":
            return {"state": "deferred", "reason": "UNRECONCILED_OPERATION", "retry_at_ms": None, **recovery}
        if not reviewing:
            recipient = policy["reviewers"][-1]["agent_id"]
            if not store._recipient_is_eligible(conn, recipient, agent, {"work:read", "work:review"}):
                return {"state": "deferred", "role": "review", "reason": "GRANT_UNAVAILABLE",
                        "retry_at_ms": None, "agent_id": recipient, **recovery}
        return {"state": "ready_to_review" if reviewing else "ready_to_submit", "agent_id": agent,
                "model": req["model"], **recovery}
    if reviewing:
        index = _review_index(conn, wo)
        routes = [policy["reviewers"][index]]
        digest = conn.execute("SELECT artifact_sha256 FROM submissions WHERE work_order_id=? AND revision=?",
                              (wo.work_order_id, wo.latest_submission_rev)).fetchone()[0]
        status = {"role": "review", "approved": index, "required": len(policy["reviewers"]),
                  "agent_id": routes[0]["agent_id"], "model": routes[0]["model"]}
    else:
        routes, digest = policy["workers"], policy["input_sha256"]
        status = {"role": "work"}
        checkpoint = _checkpoint(conn, wo)
        if checkpoint:
            version, fence, author, successor, raw, pin = checkpoint
            if wo.version - version == wo.fence_token - fence:
                manifest = json.loads(raw)
                if hashlib.sha256(validate_manifest(manifest).encode()).hexdigest() != pin:
                    raise ConflictError("CHECKPOINT_CORRUPT", "Checkpoint digest does not match")
                _check_manifest(manifest, digest)
                routes = [r for r in routes if r["agent_id"] in (author, successor)]
                status["checkpoint_version"] = version
            elif wo.status == "CLAIMED" and wo.latest_submission_rev == 0:
                raise ConflictError("STALE_CHECKPOINT", "A newer state supersedes the checkpoint")
    blocked = None
    live = wo.status == "CLAIMED" and now < wo.lease_expires_at_ms
    for route in routes:
        availability = _eligible(conn, store, route, reviewing, now)
        if "reason" in availability:
            blocked = blocked or availability
            continue
        agent = route["agent_id"]
        if live and agent != wo.active_holder_id:
            # Prefer an allowed route of the active holder while its lease is live.
            blocked = {"reason": "LEASE_ACTIVE", "retry_at_ms": wo.lease_expires_at_ms}
            continue
        if not reviewing and not live:
            return {**status, **route, "state": "claim"}
        if live:
            availability["expires_at_ms"] = min(availability["expires_at_ms"], wo.lease_expires_at_ms)
        result = {**status, **route, "state": "execute"}
        if viewer == agent:
            result["request"] = {
                "work_order_id": wo.work_order_id, "expected_version": wo.version, "fence_token": wo.fence_token,
                "pool": availability["pool"], "reset_at_ms": availability["reset_at_ms"],
                "model": route["model"], "amount": 1, "unit": "requests", "input_sha256": digest,
            }
            result["expires_at_ms"] = availability["expires_at_ms"]
        return result
    return {**status, "state": "deferred", "retry_at_ms": None, **(blocked or {"reason": "NO_ROUTE"})}


def require_claim(store, conn, wo, actor_id, now):
    pick = plan(store, conn, wo, actor_id, now)
    if pick["state"] == "ready_to_submit" and pick["agent_id"] == actor_id:
        return  # renew custody of a completed stage without re-executing
    if pick["state"] != "claim" or pick["agent_id"] != actor_id:
        raise ConflictError("ROUTE_UNAVAILABLE", "No eligible claim for this worker. Refresh the work order")


def require_execution(conn, wo, actor_id):
    receipt = _receipt(conn, wo)
    if not receipt or receipt[0] != "completed" or receipt[1] != actor_id:
        raise ConflictError("RECEIPT_REQUIRED", "The designated operation must be settled for this stage")
    return receipt[2]


def require_checkpoint(conn, wo, actor_id, manifest, successor, reviewer):
    req = require_execution(conn, wo, actor_id)
    policy = wo.payload["resource_policy"]
    _check_manifest(manifest, policy["input_sha256"])
    if not any(effect["reference"] == req["operation_id"] for effect in manifest["progress"].get("effects", [])):
        raise ConflictError("RECEIPT_REQUIRED", "Reference the settled operation in the checkpoint")
    if successor is not None and successor not in {r["agent_id"] for r in policy["workers"]}:
        raise AuthorizationError("ROUTE_DENIED", "Successor is outside the order's policy")
    if reviewer is not None and reviewer not in {r["agent_id"] for r in policy["reviewers"]}:
        raise AuthorizationError("ROUTE_DENIED", "Reviewer is outside the order's policy")


def require_submission(conn, wo, actor_id, reviewer, evidence):
    req = require_execution(conn, wo, actor_id)
    if evidence.get("operation_id") != req["operation_id"]:
        raise ConflictError("RECEIPT_REQUIRED", "Submission evidence must identify the settled operation")
    if reviewer != wo.payload["resource_policy"]["reviewers"][-1]["agent_id"]:
        raise AuthorizationError("REVIEWER_REQUIRED", "Address the mandatory final reviewer")


def review_is_terminal(conn, wo, actor_id, verdict):
    roster = wo.payload["resource_policy"]["reviewers"]
    index = _review_index(conn, wo)
    if roster[index]["agent_id"] != actor_id:
        raise AuthorizationError("REVIEWER_REQUIRED", "This decision belongs to another reviewer")
    require_execution(conn, wo, actor_id)
    return verdict != "APPROVE" or index + 1 == len(roster)
