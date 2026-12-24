"""Owner decisions and one-attempt launch state. No transport or provider calls."""
from __future__ import annotations

import json
import uuid

from . import budgets
from . import scoped_grants as auth
from .models import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
    canonical_json,
    hash_request,
    validate_actor_id,
    validate_non_empty_str,
    validate_payload_dict,
    validate_sha256,
    validate_strict_int,
)

_FINAL = {"expired", "declined", "cancelled", "closed"}
_RUNTIME = {"dispatching", "connected", "ready", "hinting", "running"}
_POLICY_TEXT = {"account", "daemon", "profile", "workspace", "generation", "reviewer_actor_id", "pool", "unit"}


def _require(ok, code="LAUNCH_CONFLICT", message="Launch cannot proceed in its current state"):
    if not ok:
        raise ConflictError(code, message)


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='launches'").fetchone()


def _get(conn, launch_id, attempt_id=None):
    row = _exists(conn) and conn.execute(
        "SELECT record FROM launches WHERE launch_id=?", (validate_actor_id(launch_id),),
    ).fetchone()
    if not row:
        raise NotFoundError("NOT_FOUND", "Unknown launch")
    launch = json.loads(row[0])
    if attempt_id is not None:
        _require(launch["attempt_id"] == validate_actor_id(attempt_id), "WRONG_ATTEMPT")
    return launch


def history(conn, order_id):
    """Every launch record of one order, oldest first."""
    if not _exists(conn):
        return []
    return [json.loads(raw) for (raw,) in conn.execute(
        "SELECT record FROM launches WHERE work_order_id=? ORDER BY rowid", (order_id,),
    )]


def latest(conn, order_id):
    return next(reversed(history(conn, order_id)), None)


def _superseded(conn, row):
    """A peer request that never got an attempt and can no longer be authorized by any policy."""
    spec = row.get("supervised", {})
    if row["attempt_id"] or "peer_id" not in spec.get("route", {}):
        return False
    if row["state"] == "requested" and row["evaluation"]["decision"] == "exception":
        return True
    current = conn.execute("SELECT route FROM supervised_route").fetchone()
    return not current or json.loads(current[0]) != spec["route"]


def startable(store, conn, order_id):
    """(True, "READY") only if no launch of this order is live, unsettled or already used its turn."""
    for row in history(conn, order_id):
        state = _view(store, row)["state"]
        if state in _FINAL:
            if row["turn_id"] and not row.get("submission"):
                return False, "ALREADY_STARTED"
        elif not row["attempt_id"]:
            if not _superseded(conn, row):
                return False, "LAUNCH_PENDING"
        elif state in _RUNTIME | {"admitted"} and not row.get("uncertain"):
            return False, "ALREADY_STARTED"
        else:
            return False, "RECONCILE"
    ready = store._load_work_order(conn, order_id).status in ("OPEN", "CHANGES_REQUESTED")
    return ready, "READY" if ready else "WORK_UNAVAILABLE"


def _put(conn, launch):
    """Update a field that is not an event of its own."""
    conn.execute("UPDATE launches SET record=? WHERE launch_id=?",
                 (canonical_json(launch), launch["launch_id"]))


def _attempt(conn, launch_id, attempt_id):
    return _get(conn, launch_id, validate_actor_id(attempt_id))


def builder_id(launch):
    if launch.get("choice"):
        return launch["choice"]["worker"]["builder"]
    return launch["request"]["builder_id"]


def _save(store, conn, launch, state, **changes):
    launch.update(changes, state=state)
    entry = {"at_ms": store._now_ms(), "state": state}
    if "supervised" in launch:
        for field in ("identified", "probed", "observed_at_ms", "acknowledged_at_ms"):
            if field in changes:
                entry["receipt"] = field.removesuffix("_at_ms")
        if "choice" in launch and state == "approved":
            entry["selection_sha256"] = launch["choice"]["pin"]
            entry["proof_revision"] = launch["choice"]["proof_revision"]
            entry["valid_until"] = launch["route_until"]
            if "candidate_lost" in changes:
                entry["receipt"] = "candidate_lost"
            if "reselected" in changes:
                entry["receipt"] = "reselected"
        if "recovered_from" in changes:
            entry["receipt"] = "recovered"
        if "read_intents" in changes:
            entry["receipt"] = "simulation_read_intent"
        if "tool_trace" in changes:
            entry["receipt"] = "simulation_observed"
        if "evaluation" in changes:
            entry["receipt"] = (
                "waiting" if changes["evaluation"]["decision"] == "waiting" else "policy_exception")
        elif "t3_sends" in changes:
            entry["receipt"] = "send_intent"
        elif "t3_pickup" in changes:
            entry["receipt"] = "worker_pickup"
        elif "t3_interrupt" in changes:
            entry["receipt"] = "interrupt_intent"
        elif state == "running" and not changes and launch.get("t3_sends"):
            entry["receipt"] = "send_confirmed"
    launch["history"].append(entry)
    conn.execute(
        """INSERT INTO launches VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(launch_id) DO UPDATE SET unresolved=excluded.unresolved,
           attempt_id=excluded.attempt_id, active_builder=excluded.active_builder, record=excluded.record""",
        (launch["launch_id"], launch["request"]["work_order_id"], 1 if state not in _FINAL else None,
         launch["attempt_id"], builder_id(launch) if launch["attempt_id"] and state not in _FINAL else None,
         canonical_json(launch)),
    )
    return launch


def _view(store, launch):
    if launch["state"] in ("requested", "approved") and store._now_ms() >= launch["expires_at_ms"]:
        return launch | {"state": "expired"}
    return launch


def inspect_launch(store, launch_id):
    with store._transaction() as conn:
        return _view(store, _get(conn, launch_id))


def _available(wo, expected):
    _require(wo.version == expected, "VERSION_CONFLICT")
    _require("resource_policy" not in wo.payload, "GOVERNED_LAUNCH_UNSUPPORTED")
    _require(wo.status in ("OPEN", "CHANGES_REQUESTED"), "WORK_UNAVAILABLE")


def request_operation(store, conn, actor, grant_id, me, operation, data, *, supervised=None):
    if operation == "request_worker":
        wo = auth._owned(store, conn, actor, data["work_order_id"])
        _available(wo, validate_strict_int(data["expected_version"], "expected_version", min_value=1))
        from .supervised import manages, policy_only
        _require(supervised is not None or not manages(conn, wo), "SUPERVISED_ONLY")
        if "supervised_v1" not in wo.payload and supervised is not None and "selection" not in supervised:
            raise ConflictError("SUPERVISED_ONLY", "Expected a supervised order")
        budgets._label(data["model"])
        budgets._label(data["builder_id"])
        _require(data["builder_id"] != actor.actor_id, "DEDICATED_BUILDER_REQUIRED")
        conn.execute("""CREATE TABLE IF NOT EXISTS launches (
            launch_id TEXT PRIMARY KEY, work_order_id TEXT NOT NULL REFERENCES work_orders,
            unresolved INTEGER, attempt_id TEXT UNIQUE, active_builder TEXT UNIQUE, record TEXT NOT NULL,
            UNIQUE(work_order_id,unresolved))""")
        previous = conn.execute(
            "SELECT record FROM launches WHERE work_order_id=? AND unresolved=1", (wo.work_order_id,),
        ).fetchone()
        if previous:
            prior = json.loads(previous[0])
            expired = _view(store, prior)["state"] == "expired"
            _require(expired or _superseded(conn, prior), "LAUNCH_PENDING")
            _save(store, conn, prior, "expired" if expired else "cancelled")
        frozen = {
            "launch_id": uuid.uuid4().hex, "request": data, "requester": actor.actor_id,
            "grant_id": grant_id, "amount": 1, "unit": "requests",
            "expires_at_ms": me["expires_at_ms"],
            "installation_id": me["installation_id"], "project_id": me["project_id"],
        }
        if supervised is not None:
            frozen["supervised"] = supervised
            frozen["expires_at_ms"] = min(me["expires_at_ms"], supervised["route"]["reset_at_ms"])
            if normal := supervised["route"].get("agent"):
                frozen["expires_at_ms"] = min(me["expires_at_ms"], normal["proof_until_ms"],
                                              supervised["route"]["reset_at_ms"])
            if "t3" in supervised["route"]:
                frozen["amount"] = 2
        initial = {} if not supervised else {"evaluation": {
            "mode": "policy" if policy_only(supervised) else "manual",
            "decision": "pending", "reason": "NO_POLICY", "policy_revision": None,
        }}
        launch = _save(store, conn, {
            **initial, **frozen, "digest": hash_request(frozen), "policy": None, "attempt_id": None,
            "thread_id": None, "delivery_id": None, "turn_id": None, "execution_id": None,
            "observed_at_ms": None, "acknowledged_at_ms": None, "history": [],
        }, "requested")
    else:
        launch = _get(conn, data["launch_id"])
        if launch["requester"] != actor.actor_id:
            raise NotFoundError("NOT_FOUND", "Unknown launch")
        if operation == "cancel_launch":
            _cancel_by(store, conn, launch, "creator")
    current = _view(store, launch)
    return {key: current[key] for key in ("launch_id", "state", "expires_at_ms")}


def _consent(store, conn, launch):
    actor, me = auth._grant(store, conn, launch["grant_id"])
    allowed = "request_worker" in me["tools"] or (
        "supervised" in launch and "supervised_intake" in me["tools"]
    ) or ("selection" in launch.get("supervised", {}) and "work_status" in me["tools"])
    _require(actor.actor_id == launch["requester"] and allowed)
    _require(store._now_ms() < launch["expires_at_ms"], "LAUNCH_EXPIRED")
    return auth._owned(store, conn, actor, launch["request"]["work_order_id"])


def _validate_policy(policy):
    fields = _POLICY_TEXT | {"reset_at_ms", "min_ram_mb", "max_seconds", "max_turns", "tools"}
    if not isinstance(policy, dict) or policy.keys() != fields:
        raise ValidationError("INVALID_POLICY", "Unexpected or missing launch policy fields")
    for name in _POLICY_TEXT:
        validate_non_empty_str(policy[name], name, max_length=None)
    validate_actor_id(policy["reviewer_actor_id"])
    budgets._label(policy["pool"])
    budgets._amount(policy["reset_at_ms"], "reset_at_ms", 1)
    budgets._amount(policy["min_ram_mb"], "min_ram_mb", 0 if policy["profile"] == "owner-agent-v1" else 1)
    validate_strict_int(policy["max_seconds"], "max_seconds", min_value=1)
    validate_strict_int(policy["max_turns"], "max_turns", min_value=1)
    _require(policy["unit"] == "requests" and policy["tools"] == list(auth.EXECUTION), "INVALID_POLICY")


def _verify_host(store, launch):
    profile = launch.get("supervised", {}).get("route", {}).get("agent")
    if profile is not None:
        from .owner_agent import authorize
        authorize(store, profile)


def _route(store, conn, launch):
    _verify_host(store, launch)
    return _recorded_route(store, conn, launch)


def _recorded_route(store, conn, launch):
    """Database checks for status projections. This alone never authorizes execution."""
    request, policy = launch["request"], launch["policy"]
    builder, row = auth._actor(store, conn, builder_id(launch))
    _require(set(builder.permissions) == {"work:read", "work:claim", "work:submit"}, "DEDICATED_BUILDER_REQUIRED")
    store._require_eligible_reviewer(conn, builder, policy["reviewer_actor_id"])
    session = store._has_session_directory(conn) and conn.execute(
        "SELECT session_id,capabilities_json FROM worker_sessions WHERE agent_id=? AND expires_at_ms>?",
        (builder.actor_id, store._now_ms()),
    ).fetchone()
    _require(session, "SESSION_UNAVAILABLE")
    capabilities = json.loads(session[1])
    if "supervised" in launch:
        from .supervised import check_route
        check_route(store, conn, launch, session[0], capabilities)
    else:
        _require(capabilities["harness"] == "codex", "CAPABILITY_UNAVAILABLE")
    _require(capabilities.get("ram_mib", 0) >= policy["min_ram_mb"], "CAPABILITY_UNAVAILABLE")
    _, key, offer = budgets.active_offer(conn, builder, policy | {"model": request["model"]}, store._now_ms())
    if "supervised" in launch:
        from .standing import check_live
        check_live(store, conn, launch, capabilities, offer)
    issuer = budgets._window(conn, key)[0]
    _require(issuer == row["device_id"], "WRONG_DEVICE")
    binding = hash_request({"session": session, "issuer": issuer, "offer": offer, "parent": builder.token_hash})
    if "binding" in launch:
        _require(binding == launch["binding"], "ROUTE_CHANGED")
    return builder, row, key, offer, binding


def decide_launch(store, launch_id, digest, *, approve, policy=None):
    with store._transaction(write=True) as conn:
        launch = _get(conn, launch_id)
        _require("supervised" not in launch, "DISPATCHER_REQUIRED")
        _require(launch["state"] == "requested" and launch["digest"] == digest and type(approve) is bool)
        if _view(store, launch)["state"] == "expired":
            return _save(store, conn, launch, "expired")
        if not approve:
            return _save(store, conn, launch, "declined")
        _validate_policy(policy)
        _available(_consent(store, conn, launch), launch["request"]["expected_version"])
        launch["policy"] = policy
        *_, binding = _route(store, conn, launch)
        return _save(store, conn, launch, "approved", binding=binding)


def check_idle(conn, builder, now):
    _require(not conn.execute(
        """SELECT 1 FROM work_orders WHERE active_holder_id=? AND lease_expires_at_ms>?
           UNION ALL SELECT 1 FROM launches WHERE active_builder=?
           UNION ALL SELECT 1 FROM budget_operations WHERE agent_id=? AND actual IS NULL""",
        (builder, now, builder, builder),
    ).fetchone(), "BUILDER_BUSY")


def admit(store, launch_id, policy, *, available_ram_mb, capable, contributor_key=None):
    """Atomic claim, one-unit reservation and issue. A lost response grants no retry."""
    with store._transaction(write=True) as conn:
        return _admit(store, conn, launch_id, policy, available_ram_mb, capable, contributor_key)


def _admit(store, conn, launch_id, policy, available_ram_mb, capable, contributor_key=None, *, peer_id=None):
    launch = _get(conn, launch_id)
    _require(launch["state"] == "approved" and canonical_json(policy) == canonical_json(launch["policy"]))
    _require(capable is True and budgets._amount(available_ram_mb, "available_ram_mb") >= policy["min_ram_mb"],
             "CAPABILITY_UNAVAILABLE")
    request = launch["request"]
    wo = _consent(store, conn, launch)
    _available(wo, request["expected_version"])
    actor, row, key, offer, _ = _route(store, conn, launch)
    remote = launch.get("supervised", {}).get("route", {}).get("peer_id")
    _require(peer_id == remote, "WRONG_ROUTE")
    if "supervised" in launch and not remote:
        from .supervised import check_device
        check_device(store, conn, launch, contributor_key, "builder")
    now = store._now_ms()
    check_idle(conn,actor.actor_id,now)
    deadline = min(launch["expires_at_ms"], now + policy["max_seconds"] * 1000,
                   row["agent_expires_at_ms"], offer["expires_at_ms"])
    deadline = min(deadline, launch.get("route_until", deadline))
    seconds = (deadline - now) // 1000
    _require(seconds >= 1, "LAUNCH_EXPIRED")
    result, _ = store._claim_in_txn(conn, actor, wo, wo.version, seconds)
    claimed = result["work_order"]
    amount = policy["max_turns"]
    budgets.check_capacity(conn, key, offer, amount)
    attempt = uuid.uuid4().hex
    reservation = {
        "operation_id": attempt, "work_order_id": wo.work_order_id, "model": request["model"],
        "unit": "requests", "amount": amount, "pool": key[1], "reset_at_ms": key[2],
        "expected_version": claimed["version"], "fence_token": claimed["fence_token"],
    }
    conn.execute("INSERT INTO budget_operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                 (attempt, *key, actor.actor_id, wo.work_order_id, canonical_json(reservation), amount, now))
    expires = min(deadline, claimed["lease_expires_at_ms"])
    grant = auth._issue(store, conn, actor, expires, auth.EXECUTION, {
        "member_id": row["member_id"], "device_id": row["device_id"], "launch_id": launch_id,
    })
    _save(store, conn, launch, "admitted", attempt_id=attempt, execution_id=grant["grant_id"],
          expected_me=grant["me"], expires_at_ms=expires, version=claimed["version"],
          fence_token=claimed["fence_token"], prior_status=wo.status)
    return launch | {"token": grant["token"], "me": grant["me"]}


def _runtime(store, conn, launch):
    _verify_host(store, launch)
    return _recorded_runtime(store, conn, launch)


def _recorded_runtime(store, conn, launch):
    """Read back the exact active claim, route and reservation without contacting the host."""
    _require(launch["state"] in _RUNTIME | {"admitted"}, "RUNTIME_INACTIVE")
    wo = _consent(store, conn, launch)
    builder, _, key, offer, _ = _recorded_route(store, conn, launch)
    _, me = auth._grant(store, conn, launch["execution_id"])
    _require(me == launch["expected_me"])
    store._require_active_claim(wo, builder, launch["version"], launch["fence_token"], operation="launched")
    _require(conn.execute(
        "SELECT 1 FROM budget_operations WHERE operation_id=? AND actual IS NULL",
        (launch["attempt_id"],),
    ).fetchone(), "RESERVATION_INACTIVE")
    _require(sum(budgets._totals(conn).values()) <= budgets._project(conn)[1]
             and sum(budgets._totals(conn, key).values()) <= offer["capacity"], "BUDGET_EXCEEDED")
    return wo


def authorize_runtime(store, launch_id, attempt_id, thread_id=None):
    with store._transaction() as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["state"] in _RUNTIME and launch["thread_id"] == thread_id)
        _runtime(store, conn, launch)
        return launch


def begin_dispatch(store, launch_id, attempt_id):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["state"] == "admitted")
        _runtime(store, conn, launch)
        return _save(store, conn, launch, "dispatching", dispatched=True)


def record_thread(store, launch_id, attempt_id, thread_id):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch.get("dispatched") and launch["state"] in ("dispatching", "cancel_requested", "held")
                 and launch["thread_id"] is None)
        state = "connected" if launch["state"] == "dispatching" else launch["state"]
        return _save(store, conn, launch, state, thread_id=validate_actor_id(thread_id))


def ready(store, launch_id, attempt_id, thread_id, generation, me, pickup):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["state"] == "connected" and launch["thread_id"] == thread_id
                 and launch["policy"]["generation"] == generation and launch.get("probed")
                 and canonical_json(launch["expected_me"]) == canonical_json(me)
                 and pickup == {"messages": []}, "PROOF_MISMATCH")
        _runtime(store, conn, launch)
        return _save(store, conn, launch, "ready", delivery_id=uuid.uuid4().hex)


def begin_hint(store, launch_id, attempt_id, thread_id, delivery_id):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["state"] == "ready" and launch["thread_id"] == thread_id
                 and launch["delivery_id"] == delivery_id)
        _runtime(store, conn, launch)
        return _save(store, conn, launch, "hinting", hint_intent=True)


def record_turn(store, launch_id, attempt_id, thread_id, delivery_id, turn_id):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch.get("hint_intent") and launch["thread_id"] == thread_id
                 and launch["delivery_id"] == delivery_id and launch["state"] not in _FINAL
                 and launch["turn_id"] in (None, turn_id))
        if launch["turn_id"]:
            return launch
        state = "running" if launch["state"] == "hinting" else launch["state"]
        return _save(store, conn, launch, state, turn_id=validate_actor_id(turn_id))


def _revoke(store, conn, launch):
    conn.execute("UPDATE scoped_grants SET revoked_ms=COALESCE(revoked_ms,?) WHERE grant_id=?",
                 (store._now_ms(), launch["execution_id"]))


def _finish(store, conn, launch, actual):
    validate_strict_int(actual, "actual", min_value=0, max_value=launch["policy"]["max_turns"])
    if launch["policy"]["profile"] == "t3-local-v1":
        sends = launch.get("t3_sends", [])
        _require(actual == len(sends) and all(s.get("run") for s in sends), "USAGE_MISMATCH")
        _require((sends[0]["run"] if sends else None) == launch["turn_id"], "USAGE_MISMATCH")
    else:
        _require(actual == int(launch["turn_id"] is not None), "USAGE_MISMATCH")
    _require(not launch.get("submission") or actual >= 1, "USAGE_MISMATCH")
    if launch["state"] in _FINAL:
        _require(launch.get("actual") == actual, "SETTLEMENT_CONFLICT")
        return launch
    _revoke(store, conn, launch)
    now = store._now_ms()
    _require(conn.execute(
        "UPDATE budget_operations SET actual=?,settled_ms=? WHERE operation_id=? AND actual IS NULL",
        (actual, now, launch["attempt_id"]),
    ).rowcount, "SETTLEMENT_CONFLICT")
    request = launch["request"]
    released = conn.execute(
        """UPDATE work_orders SET status=?, version=version+1, updated_at_ms=?,
           active_holder_id=NULL,claimed_at_ms=NULL,lease_expires_at_ms=NULL
           WHERE work_order_id=? AND status='CLAIMED' AND active_holder_id=? AND version=? AND fence_token=?""",
        (launch["prior_status"], now, request["work_order_id"], builder_id(launch),
         launch["version"], launch["fence_token"]),
    ).rowcount
    if released:
        store._insert_audit_event(
            conn, event_type="LAUNCH_LEASE_RELEASED", work_order_id=request["work_order_id"],
            actor_id=builder_id(launch), version=launch["version"] + 1,
            fence_token=launch["fence_token"], payload={"status": launch["prior_status"]},
            created_at_ms=now,
        )
    return _save(store, conn, launch, "closed" if launch.get("submission") else "cancelled", actual=actual)


def reconcile_launch(store, launch_id):
    """Owner re-entry may release only an expired admission that never acquired dispatch."""
    with store._transaction(write=True) as conn:
        launch = _get(conn, launch_id)
        if (launch["state"] == "admitted" and store._now_ms() >= launch["expires_at_ms"]
                and not launch.get("dispatched") and not launch.get("uncertain") and launch["thread_id"] is None):
            return _finish(store, conn, launch, 0)
        return _view(store, launch)


def _cancel(store, conn, launch):
    if launch["state"] in _FINAL | {"cancel_requested", "submitted"}:
        return launch
    if launch["state"] == "admitted":
        return _finish(store, conn, launch, 0)
    if not launch["attempt_id"]:
        state = "expired" if _view(store, launch)["state"] == "expired" else "cancelled"
        return _save(store, conn, launch, state)
    _revoke(store, conn, launch)
    return _save(store, conn, launch, "cancel_requested")


def _cancel_by(store, conn, launch, who):
    launch = _cancel(store, conn, launch)
    if launch["state"] == "cancel_requested" and not launch.get("cancelled_by"):
        # An explicit stop outlives the reason of an earlier automatic one.
        launch["cancelled_by"] = who
        _put(conn, launch)
    return launch


def cancel_local(store, launch_id):
    with store._transaction(write=True) as conn:
        return _cancel_by(store, conn, _get(conn, launch_id), "owner")


def hold(store, launch_id, attempt_id, *, pending_t3_request=None):
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        if pending_t3_request is not None:
            # A late receipt or cancellation may have won the transaction.
            last = launch["t3_sends"][-1]
            if launch["state"] != "running" or last.get("run") or last["request"] != pending_t3_request:
                return launch
        _require(launch["state"] not in _FINAL)
        _revoke(store, conn, launch)
        if launch.get("uncertain"):
            return launch
        state = launch["state"] if launch["state"] in ("cancel_requested", "submitted") else "held"
        return _save(store, conn, launch, state, uncertain=True)


def abort(store, launch_id, attempt_id):
    """Dispatch owner only, with affirmative proof that transport was never entered."""
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["state"] in ("admitted", "dispatching", "cancel_requested", "cancelled")
                 and launch["thread_id"] is None and not launch.get("uncertain"))
        return _finish(store, conn, launch, 0)


def unsent(store, launch_id, attempt_id, request):
    """Owner-local only, with affirmative proof that this recorded turn never entered the transport.

    An unclear send has no such proof and stays as it is. So does an attempt that someone cancelled.
    """
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require("agent" in launch.get("supervised", {}).get("route", {}), "WRONG_ROUTE")
        _require(request and launch["turn_id"] == request and launch["state"] not in _FINAL
                 and not launch.get("cancelled_by") and not launch.get("submission")
                 and not launch.get("owner_receipt") and not launch.get("progress_count"))
        launch.update(turn_id=None, unsent_request=request)
        return _finish(store, conn, launch, 0)


def close_launch(store, launch_id, attempt_id, thread_id, *, actual):
    """Caller must prove closure and usage of this exact owned native thread."""
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["thread_id"] == validate_actor_id(thread_id), "WRONG_THREAD")
        return _finish(store, conn, launch, actual)


ROUTE_REPLACED = "ROUTE_REPLACED"


def renew_reviewer(store, launch_id, grant_id):
    """Owner-local only. Another term of its enrolled length for the reviewer of one answer that is still to be reviewed.

    A review can come later than the end of the reviewer's enrollment. grant_id is the creator's current access to
    this order. The identity, credential and rights stay the same, and nothing revoked or withdrawn comes back.
    """
    from . import creator_access, owner_agent as owner

    with store._transaction(write=True) as conn:
        launch = _get(conn, launch_id)
        route = launch.get("supervised", {}).get("route", {})
        _require("agent" in route and owner.scope(route["agent"]) == "owner", "PROJECT_BOUNDARY")
        creator, _ = auth._grant(store, conn, grant_id)
        wo = auth._owned(store, conn, creator, launch["request"]["work_order_id"])
        _require(creator_access.check(store, conn, wo, grant_id, launch), "WRONG_CREATOR_GRANT")
        if submission := launch.get("submission"):
            due = wo.status == "SUBMITTED" and submission["revision"] == wo.latest_submission_rev
        else:  # An uncertain attempt whose answer recover() may still record.
            due = (launch["state"] == "cancel_requested" and launch.get("stop_reason") == ROUTE_REPLACED
                   and not launch.get("cancelled_by"))
        _require(due, "NO_REVIEW_DUE")
        reviewer, row = auth._actor(store, conn, route["reviewer"], now_ms=0)  # Whenever its term ended.
        _require(row["device_id"] == route["reviewer_device"] and row["member_id"] == route["reviewer_member"],
                 "DEVICE_CHANGED")
        (lifetime,) = conn.execute("SELECT agent_ttl FROM enrolled_devices WHERE agent_id=?",
                                   (reviewer.actor_id,)).fetchone()
        return store._renew_term(conn, row["device_id"], reviewer.actor_id, store._now_ms(), lifetime)


def recover(store, launch_id, attempt_id, *, text, receipt):
    """Owner-local only. Record an exact answer read back after the route was replaced.

    Settles the original reservation. Never issues a unit, launch or grant.
    """
    from . import creator_access, owner_agent as owner, supervised

    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        route = launch.get("supervised", {}).get("route", {})
        _require("agent" in route and "peer_id" in route, "WRONG_ROUTE", "Only a configured agent can be recovered")
        _require(owner.scope(route["agent"]) == "owner", "PROJECT_BOUNDARY",
                 "Another owner's work cannot be recovered locally")
        if launch.get("submission"):
            _require(launch["state"] == "closed" and launch.get("artifact") == text
                     and canonical_json(launch["owner_receipt"]) == canonical_json(receipt),
                     "ARTIFACT_MISMATCH", "A different result is already recorded for this attempt")
            return launch["submission"]
        _require(launch["turn_id"] and launch["state"] not in _FINAL, "NOT_STARTED",
                 "There is no unresolved started turn to recover")
        _require(not launch.get("cancelled_by"), "CANCELLED", "This attempt was cancelled")
        reason = launch.get("stop_reason") or launch["state"].upper()
        _require(launch["state"] == "cancel_requested" and reason == ROUTE_REPLACED, reason,
                 f"This attempt was stopped as {reason}, not by a recorded route replacement")
        _require(conn.execute("SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NOT NULL",
                              (route["peer_id"],)).fetchone(), "PEER_ACTIVE", "The original route is still active")

        oid = launch["request"]["work_order_id"]
        binding = creator_access._binding(conn, oid)
        gid = binding["grant_id"] if binding else launch["grant_id"]
        creator, _ = auth._grant(store, conn, gid)
        _require(creator.actor_id == launch["requester"], "WRONG_CREATOR_GRANT")
        wo = auth._owned(store, conn, creator, oid)
        creator_access.check(store, conn, wo, gid, launch)
        supervised._intent(wo, launch)

        # Nothing runs under the builder's enrollment here. It had to be current when the turn started.
        builder, enrolled = auth._actor(store, conn, route["builder"], now_ms=launch.get("execution_ms"))
        _require(enrolled["device_id"] == route["builder_device"]
                 and enrolled["member_id"] == route["builder_member"], "DEVICE_CHANGED")
        store._require_eligible_reviewer(conn, builder, route["reviewer"])
        _require(wo.status == "CLAIMED" and wo.active_holder_id == builder.actor_id
                 and wo.version == launch["version"] and wo.fence_token == launch["fence_token"],
                 "CLAIM_CHANGED", "The order was claimed or changed after this attempt")
        _require(conn.execute("SELECT 1 FROM budget_operations WHERE operation_id=? AND actual IS NULL",
                              (attempt_id,)).fetchone(), "RESERVATION_INACTIVE")

        launch.update(return_ms=store._now_ms(), owner_receipt=receipt)
        owner.validate_receipt(launch, text)
        launch["owner_verified"] = owner.attested(store, route["agent"], receipt)
        launch.pop("stop_reason")
        _save(store, conn, launch, "running", recovered_from=reason)
        # Nobody took over the claim. Reopen its lapsed lease for this transaction only.
        conn.execute("UPDATE work_orders SET lease_expires_at_ms=? WHERE work_order_id=?",
                     (store._now_ms() + 60_000, oid))
        result = _submit(store, conn, launch, builder, store._load_work_order(conn, oid), {
            "expected_version": launch["version"], "fence_token": launch["fence_token"],
            "artifact_ref": supervised._ref(launch), "artifact_sha256": supervised._sha(text),
        }, {"text": text, "digest": launch["digest"]})
        _finish(store, conn, launch, 1)
        return result


def execution_operation(store, conn, actor, me, operation, data):
    launch = _get(conn, me["launch_id"])
    _require(me["execution_id"] == launch["execution_id"])
    wo = _runtime(store, conn, launch)
    state = launch["state"]
    if operation == "me":
        if state == "connected" and not launch.get("identified"):
            _save(store, conn, launch, state, identified=True)
        return me
    if state not in ("ready", "hinting", "running"):
        if operation != "pickup":
            raise AuthorizationError("NOT_READY", "No assignment available")
        if state == "connected" and launch.get("identified") and not launch.get("probed"):
            _save(store, conn, launch, state, probed=True)
        return {"messages": []}
    assignment = {
        "message_id": launch["delivery_id"], "work_order_id": wo.work_order_id,
        "version": wo.version, "fence_token": wo.fence_token,
    }
    if operation == "pickup":
        return {"messages": [assignment]}
    if operation == "record_receipt":
        if data["message_id"] != launch["delivery_id"]:
            raise NotFoundError("NOT_FOUND", "Unknown assignment")
        if data["stage"] not in ("OBSERVED", "ACKNOWLEDGED"):
            raise ValidationError("INVALID_STAGE", "Invalid receipt stage")
        if "supervised" in launch and data["stage"] == "ACKNOWLEDGED":
            _require(launch["observed_at_ms"] is not None, "OBSERVATION_REQUIRED")
        field = data["stage"].lower() + "_at_ms"
        if launch[field] is None:
            _save(store, conn, launch, state, **{field: store._now_ms()})
        return {key: launch[key] for key in ("observed_at_ms", "acknowledged_at_ms")} | {
            "message_id": launch["delivery_id"],
        }
    if data["work_order_id"] != wo.work_order_id:
        raise NotFoundError("NOT_FOUND", "Unknown assignment")
    if operation == "get_work_order":
        if "supervised" in launch:
            if "t3" in launch["supervised"]["route"]:
                from .supervised import stock_task
                _require(launch["observed_at_ms"] and launch.get("t3_pickup")
                         and launch["t3_pickup"]["run"] == launch["turn_id"], "PICKUP_REQUIRED")
                if "selection" in launch["supervised"]:
                    from .research import assignment as research_task
                    return {"work_order": assignment | {"title": "Public research", "description": research_task(launch)}}
                return {"work_order": assignment | {"title": "Stock check", "description": stock_task(launch)}}
            _require(launch["acknowledged_at_ms"] is not None, "ACK_REQUIRED")
            if "capability" in launch["supervised"]:
                spec = launch["supervised"]
                return {
                    "work_order": assignment | {"description": spec["input"], "profile": spec["capability"]}
                }
            return {"work_order": assignment | {"title": wo.title, "description": launch["supervised"]["input"]}}
        return {"work_order": assignment | {"title": wo.title, "description": wo.description}}
    _require(state in ("hinting", "running"), "HINT_REQUIRED")
    evidence = validate_payload_dict(data["test_evidence"], "test_evidence", allow_none=False, allow_empty=False)
    if launch["policy"]["profile"] == "t3-local-v1":
        # Under the same write lock as send reservation and the submission.
        # Steering can change the transcript without changing the run ID.
        sends = launch.get("t3_sends", [])
        proof = evidence.get("worker")
        _require(isinstance(proof, dict) and sends and sends[-1].get("run")
                 and proof.get("run") == sends[-1]["run"]
                 and proof.get("send_history") == hash_request({"sends": sends}), "T3_SEND_CHANGED")
    return _submit(store, conn, launch, actor, wo, data, evidence)


def _submit(store, conn, launch, actor, wo, data, evidence):
    if "supervised" in launch:
        from .supervised import bind_artifact
        evidence = bind_artifact(launch, data, evidence)
    reviewer = launch["policy"]["reviewer_actor_id"]
    result, _ = store._submit_in_txn(
        conn, actor, wo, validate_strict_int(data["expected_version"], "expected_version", min_value=1),
        validate_strict_int(data["fence_token"], "fence_token", min_value=1),
        validate_non_empty_str(data["artifact_ref"], "artifact_ref", max_length=2048),
        validate_sha256(data["artifact_sha256"]),
        evidence,
        reviewer, None,
    )
    receipt = {key: result["submission"][key] for key in ("work_order_id", "revision", "artifact_sha256")}
    _revoke(store, conn, launch)
    _save(store, conn, launch, "submitted", submission=receipt, submission_digest=hash_request(data))
    return receipt
