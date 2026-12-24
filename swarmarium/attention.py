"""Read-only, one-order projection of existing records. Never a delivery or decision."""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from . import standing, supervised
from .models import (
    ConflictError,
    NotFoundError,
    ValidationError,
    canonical_json,
    hash_request,
    validate_strict_int,
)


def _waiting(status):
    reason = status["blocker_code"]
    ended = status["launch_state"] in ("closed", "declined", "cancelled", "expired")
    if status["status"] == "CHANGES_REQUESTED" and ended:
        return "creator"
    if (
        status["launch_state"] in ("declined", "cancelled", "expired")
        or status["review_state"] == "APPROVED"
    ):
        return None
    if reason == "DISPATCH_REQUIRED":
        return "dispatcher"
    if reason == "REVIEW_REQUIRED":
        return "reviewer"
    if reason in {"RECONCILE", "HELD", "CANCEL_REQUESTED", "ROUTE_REPLACED", "MODEL_REROUTED"}:
        return "controller"
    return "contributor"


def _advice(owner):
    return {
        "dispatcher": (
            "Check the exact revision and limits before deciding.",
            ["approve", "decline"],
            "No work can start.",
        ),
        "contributor": (
            "Check current consent, availability and the budget window.",
            [],
            "Pickup depends on current eligibility.",
        ),
        "reviewer": (
            "Verify the submitted bytes on the review surface.",
            ["approve", "request_changes"],
            "The creator cannot read an unreviewed result.",
        ),
        "controller": (
            "Reconcile the original attempt. Do not relaunch.",
            [],
            "An uncertain reservation stays held.",
        ),
        "creator": (
            "Prepare a fresh intake for changed work.",
            [],
            "The prior decision cannot authorize a new revision.",
        ),
        None: ("Inspect the recorded outcome.", [], "No more work is scheduled for this request."),
    }[owner]


# What an owner's pickup listener last said about each order. State -> (reason, who acts).
_PICKUP = {
    "unrouted": ("NOT_ROUTED", "owner"),
    "waiting": ("PICKUP_WAITING", "controller"),
    "held": ("PICKUP_HELD", "owner"),
    "paused": ("PICKUP_PAUSED", "owner"),
    "offline": ("LISTENER_OFFLINE", "owner"),
    "awaiting approval": ("OWNER_INPUT_REQUIRED", "owner"),
    "uncertain": ("RECONCILE", "controller"),
}
# creator_access.read() does not pass its transaction to undispatched(). See reading().
_READING = ContextVar("swarmarium_attention_read", default=None)


@contextmanager
def reading(store, conn):
    """The transaction a creator's read runs in, for undispatched()."""
    token = _READING.set((store, conn))
    try:
        yield
    finally:
        _READING.reset(token)


_OFFLINE = "The listener is offline. Nothing is lost while it is away. "


def offline(detail):
    return _OFFLINE + "Its last report: " + detail


def moved_on(wo, current):
    """What the order's own record still proves once it contradicts a report that it has not started, or None.

    The listener can stop between the claim and its next report. A claim alone does not prove a send.
    """
    if wo.status == "CLAIMED":
        if current:
            return dict(state="running", detail="Picked up. Whether it was sent is not confirmed yet.")
        return dict(state="offline", detail=_OFFLINE + "The order was already picked up. Whether it was sent or finished is not confirmed.")
    if wo.status == "SUBMITTED":
        if current:
            return dict(state="awaiting review", detail="Finished. Waiting for the independent review.")
        return dict(state="offline", detail=_OFFLINE + "The result is recorded and waits for the independent review.")
    return None


def record_pickup(store, orders, *, project=None, ttl_ms):
    """Owner-local. Keep the listener's current view beside the orders it describes. Grants and decides nothing.

    orders maps an order to its state and detail, and deferred=True while its review request has not gone out.
    project is the state and detail of any order not listed.
    """
    with store._transaction(write=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS pickup_view (id INTEGER PRIMARY KEY CHECK(id=1), record TEXT NOT NULL)")
        record = dict(orders=orders, project=project, until_ms=store._now_ms() + ttl_ms)
        conn.execute(
            "INSERT INTO pickup_view VALUES (1,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
            (json.dumps(record),),
        )


def clear_pickup(store):
    """Owner-local. The listener no longer looks after this project, so it says nothing about it."""
    with store._transaction(write=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pickup_view'").fetchone():
            conn.execute("DELETE FROM pickup_view")


def _saved_view(conn):
    """The recorded view, or None if there is none or it is damaged. Reading an order never depends on it."""
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pickup_view'").fetchone():
        return None
    row = conn.execute("SELECT record FROM pickup_view").fetchone()
    try:
        record = json.loads(row[0])
        entries = [*record["orders"].values(), *([record["project"]] if record["project"] is not None else [])]
        if type(record["until_ms"]) is int and all(
            isinstance(e[k], str) and e[k].strip() for e in entries for k in ("state", "detail")
        ):
            return record
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def pickup_view(store, conn, wo, *, listed=True):
    """The listener's view of one unfinished order, or None where no listener looks after it.

    listed: only an order the listener names. Another route may be handling any other one.
    """
    if wo.status == "APPROVED" or not (record := _saved_view(conn)):
        return None
    found = record["orders"].get(wo.work_order_id)
    if not found:
        if listed:
            return None
        found = record["project"] or dict(state="waiting", detail="Not started yet. Waiting for pickup.")
    current = store._now_ms() < record["until_ms"]
    if found["state"] in ("unrouted", "waiting", "held") and (moved := moved_on(wo, current)):
        return moved
    if current:
        return found
    return dict(state="offline", detail=offline(found["detail"]))


def _picked(item, pickup):
    """Add the listener's view to an item. Where it says why an unfinished order is not running, it is the one reason."""
    if not pickup:
        return
    item["pickup"] = {k: pickup[k] for k in ("state", "detail")}
    if item["status"] == "SUBMITTED":
        # The review stays the open step. Say so when nobody has been asked for it yet, or nobody can tell.
        if pickup["state"] in ("paused", "offline", "review uncertain") or pickup.get("deferred"):
            item["recommendation"] = pickup["detail"]
    elif pickup["state"] in _PICKUP and item["status"] in ("OPEN", "CLAIMED", "CHANGES_REQUESTED"):
        reason, owner = _PICKUP[pickup["state"]]
        item.update(
            state="open", kind="approval" if reason == "OWNER_INPUT_REQUIRED" else "blocker", waiting_on=owner,
            reason=reason, recommendation=pickup["detail"], options=[], actions=[], decision_surface=None,
            dependencies=[reason], consequence="The order and any earlier attempt stay unchanged.",
        )


def _cutoff(item, events):
    return {
        "item_id": item["item_id"],
        "revision": item["revision"],
        "seq": len(events),
        "prefix": hash_request(events),
    }


def _since(previous, item, events):
    if previous is None:
        return 0
    if not isinstance(previous, dict) or set(previous) != {"item_id", "revision", "seq", "prefix"}:
        raise ValidationError("INVALID_CUTOFF", "Use a cutoff from this order")
    n = validate_strict_int(previous["seq"], "seq", min_value=0, max_value=len(events))
    if previous["item_id"] != item["item_id"] or previous["prefix"] != hash_request(events[:n]):
        raise ConflictError("STALE_CUTOFF", "Changed or unrelated history")
    return n


def project(
    store,
    conn,
    wo,
    row,
    audience,
    operation,
    *,
    reference=None,
    since=None,
    limit=50,
    kind=None,
    state=None,
    workstream=None,
):
    """Caller holds a single scoped SQLite snapshot. No historical grants are inferred."""
    if operation not in (
        "list_attention",
        "get_attention",
        "list_activity",
        "project_snapshot",
        "get_evidence",
        "get_briefing",
    ):
        raise ValidationError("UNKNOWN_READ", "Read operation required")
    limit = validate_strict_int(limit, "limit", min_value=1, max_value=100)
    events = supervised._events(conn, wo, row)
    status = supervised._status(store, conn, wo, row)
    evidence = status.pop("evidence")
    owner = _waiting(status)
    reason = status["blocker_code"]
    authorization = standing.view(store, conn, row, status)
    if authorization and authorization["decision"] == "exception":
        owner, reason = "dispatcher", authorization["reason"]
    if (
        authorization
        and authorization["mode"] == "policy"
        and authorization["decision"] == "invalidated"
        and authorization["next"] == "renew"
    ):
        owner, reason = "dispatcher", authorization["reason"]
    policy_only = supervised.policy_only(row["supervised"])
    waiting = authorization and authorization["decision"] == "waiting" and authorization["next"] == "wait"
    if policy_only and row["state"] == "requested":
        owner = "contributor" if waiting else "dispatcher"
    advice, options, consequence = _advice(owner)
    if waiting:
        advice = "The order is queued until the participant checks in."
        consequence = "The next check-in repeats every authorization check before pickup."
    if reason == "REVISION_REQUIRED":
        advice = "Authorize a revision of this order with the recorded review notes."
        consequence = "The original input and the prior submission stay unchanged."
    if reason == "QUEUED":
        advice, consequence = "Wait for the earlier assignment.", "Pickup will recheck authority and capacity."
    if authorization and authorization["next"] == "renew":
        advice, options = "Reconcile the original order and renew consent separately.", []
    if row["state"] in {"requested", "approved"} and supervised.peer_kind_blocker(row["supervised"]):
        owner, reason = "creator", status["blocker_code"]
        expected = row["supervised"]["route"].get("peer_task", supervised.RESULT)
        advice = f"Use a fresh intake only if the intended result is {expected}."
        options, consequence = [], "No participant can start this request."
    from .capability import project as capability_view

    capability = capability_view(store, conn, row, status)
    if policy_only and owner == "dispatcher":
        advice, options = "Check the standing policy and eligibility for this order.", []
    key = supervised._launches(conn, wo.work_order_id)[0]["launch_id"]  # Stable across revisions.
    rev = hash_request([key, events, status, authorization] if authorization else [key, events, status])
    if capability:
        rev = hash_request([rev, capability])
    from .creator_access import _binding

    if binding := _binding(conn, wo.work_order_id):
        rev = hash_request([rev, binding["generation"], binding["active"]])
    pickup = pickup_view(store, conn, wo)
    if pickup:
        rev = hash_request([rev, pickup])
    independent = []
    if owner and audience == "creator":
        independent.append({"action": "verify_input", "sha256": row["supervised"]["input_sha256"]})
    if owner and row["acknowledged_at_ms"] is not None:
        independent.append({"action": "inspect_receipt", "delivery_id": row["delivery_id"]})
    item = {
        "item_id": key,
        "revision": rev,
        "project_id": row["project_id"],
        "work_order_id": wo.work_order_id,
        "workstream": "controlled",
        "source_revision": wo.version,
        "submission_revision": wo.latest_submission_rev,
        "state": "resolved" if owner is None else "open",
        "kind": "approval" if owner in {"dispatcher", "reviewer"} else ("blocker" if owner else "fyi"),
        "waiting_on": owner,
        "reason": reason,
        "recommendation": advice,
        "consequence": consequence,
        "options": options if owner == audience else [],
        "actions": [],
        "decision_surface": owner if options else None,
        "dependencies": [reason] if owner and reason else [],
        "independent_work": independent,
        "last_recorded_ms": events[-1]["at_ms"],
        "status": status["status"],
        "review_state": status["review_state"],
    }
    ref = {"item_id": key, "revision": rev}
    evidence_ref = None
    if audience == "creator" and evidence:
        evidence_ref = dict(ref, submission_revision=evidence["revision"], sha256=evidence["sha256"])
    item["evidence_ref"] = evidence_ref
    if policy_only and owner == "dispatcher":
        item["kind"] = "blocker"
    _picked(item, pickup)
    if "listener" in status:
        item["listener"] = status["listener"]
    if "execution" in status:
        item["execution"] = status["execution"]
    if authorization:
        item["authorization"] = authorization
    if capability:
        item["capability"] = capability
    present = ["order", "launch"]
    if row.get("actual") is not None:
        present.append("settlement")
    if status["review_state"] in ("APPROVED", "CHANGES_REQUESTED"):
        present.append("review")
    return _render(operation, item, events, present, evidence, reference, since, limit, kind, state, workstream)


def undispatched(wo, project_id, record, operation, *, reference=None, since=None):
    events = [dict(seq=1, kind="created", at_ms=wo.created_at_ms, revision=1, input_sha256=record["input_sha256"])]
    item = dict(
        item_id=wo.work_order_id, revision=hash_request([wo.work_order_id, events, record["generation"]]),
        project_id=project_id, work_order_id=wo.work_order_id, workstream="controlled",
        source_revision=wo.version, submission_revision=wo.latest_submission_rev,
        state="open", kind="fyi", waiting_on=None, reason="NOT_DISPATCHED",
        recommendation="No dispatch is recorded.", consequence="No assignment has started.",
        options=[], actions=[], decision_surface=None, dependencies=[], independent_work=[],
        last_recorded_ms=wo.created_at_ms, status=wo.status, review_state=None, evidence_ref=None,
    )
    current = _READING.get()
    if current and (pickup := pickup_view(*current, wo, listed=False)):
        item["revision"] = hash_request([item["revision"], pickup])
        _picked(item, pickup)
    return _render(operation, item, events, ["order"], None, reference, since)


def _render(operation, item, events, present, evidence, reference, since, limit=50, kind=None, state=None, workstream=None):
    ref = {"item_id": item["item_id"], "revision": item["revision"]}
    evidence_ref = item["evidence_ref"]
    cutoff = _cutoff(item, events)
    start = _since(since, item, events)
    if operation == "get_evidence":
        if not evidence_ref or canonical_json(reference) != canonical_json(evidence_ref):
            raise NotFoundError("EVIDENCE_UNAVAILABLE", "No authorized evidence at that revision")
        return dict(ref, evidence=evidence)
    if operation == "get_attention":
        if reference != ref:
            raise ConflictError("STALE_ITEM", "Refresh the scoped attention item")
        return item
    if operation == "list_attention":
        show = all(
            value is None or value == item[k]
            for k, value in (("state", state), ("kind", kind), ("workstream", workstream))
        )
        return {"items": [item] if show else [], "cutoff": cutoff}
    if operation == "list_activity":
        stop = min(start + limit, len(events))
        return {
            "events": events[start:stop],
            "cursor": _cutoff(item, events[:stop]),
            "more": stop < len(events),
            "cutoff": cutoff,
        }

    summary = {k: item[k] for k in (
        "project_id", "work_order_id", "source_revision", "status", "review_state",
        "waiting_on", "reason", "independent_work", "last_recorded_ms", "evidence_ref",
        "authorization", "capability", "execution", "listener", "pickup",
    ) if k in item}
    summary.update(
        scope="single_order", cutoff=cutoff, attention=ref,
        coverage=dict(present=present, unknown=["other_workstreams", "team_reports"], knowledge_exchange="off"),
    )
    if operation == "project_snapshot":
        return summary
    return dict(
        summary,
        changes=events[start:],
        superseded=bool(since and since["revision"] != ref["revision"]),
        summary=f"Order version {item['source_revision']} is {item['status'].lower()}. {item['recommendation']} Coverage is limited to this order. Independent work outside it is unknown.",
    )
