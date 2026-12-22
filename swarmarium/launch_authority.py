"""Owner decisions and one-attempt launch state. No transport or provider calls."""
from __future__ import annotations

import json
import uuid

from . import budgets, scoped_grants as auth
from .models import (
    AuthorizationError, ConflictError, NotFoundError, ValidationError, canonical_json,
    hash_request, validate_actor_id, validate_non_empty_str, validate_payload_dict,
    validate_sha256, validate_strict_int,
)

_FINAL = {"expired", "declined", "cancelled", "closed"}
_RUNTIME = {"dispatching", "connected", "ready", "hinting", "running"}
_POLICY_TEXT = {"account", "daemon", "profile", "workspace", "generation", "reviewer_actor_id", "pool", "unit"}


def _require(ok, code="LAUNCH_CONFLICT"):
    if not ok:
        raise ConflictError(code, "Launch cannot proceed in its current state")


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


def _attempt(conn, launch_id, attempt_id):
    return _get(conn, launch_id, validate_actor_id(attempt_id))


def _save(store, conn, launch, state, **changes):
    launch.update(changes, state=state)
    launch["history"].append({"at_ms": store._now_ms(), "state": state})
    conn.execute(
        """INSERT INTO launches VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(launch_id) DO UPDATE SET unresolved=excluded.unresolved,
           attempt_id=excluded.attempt_id, active_builder=excluded.active_builder, record=excluded.record""",
        (launch["launch_id"], launch["request"]["work_order_id"], 1 if state not in _FINAL else None,
         launch["attempt_id"], launch["request"]["builder_id"] if launch["attempt_id"] and state not in _FINAL else None,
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


def request_operation(store, conn, actor, grant_id, me, operation, data):
    if operation == "request_worker":
        wo = auth._owned(store, conn, actor, data["work_order_id"])
        _available(wo, validate_strict_int(data["expected_version"], "expected_version", min_value=1))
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
            _require(_view(store, prior)["state"] == "expired", "LAUNCH_PENDING")
            _save(store, conn, prior, "expired")
        frozen = {
            "launch_id": uuid.uuid4().hex, "request": data, "requester": actor.actor_id,
            "grant_id": grant_id, "amount": 1, "unit": "requests",
            "expires_at_ms": min(me["expires_at_ms"], store._now_ms() + 300000),
            "installation_id": me["installation_id"], "project_id": me["project_id"],
        }
        launch = _save(store, conn, {
            **frozen, "digest": hash_request(frozen), "policy": None, "attempt_id": None,
            "thread_id": None, "delivery_id": None, "turn_id": None, "execution_id": None,
            "observed_at_ms": None, "acknowledged_at_ms": None, "history": [],
        }, "requested")
    else:
        launch = _get(conn, data["launch_id"])
        if launch["requester"] != actor.actor_id:
            raise NotFoundError("NOT_FOUND", "Unknown launch")
        if operation == "cancel_launch":
            _cancel(store, conn, launch)
    current = _view(store, launch)
    return {key: current[key] for key in ("launch_id", "state", "expires_at_ms")}


def _consent(store, conn, launch):
    actor, me = auth._grant(store, conn, launch["grant_id"])
    _require(actor.actor_id == launch["requester"] and "request_worker" in me["tools"])
    _require(store._now_ms() < launch["expires_at_ms"], "LAUNCH_EXPIRED")
    return auth._owned(store, conn, actor, launch["request"]["work_order_id"])


def _validate_policy(policy):
    fields = _POLICY_TEXT | {"reset_at_ms", "min_ram_mb", "max_seconds", "max_turns", "tools"}
    if not isinstance(policy, dict) or policy.keys() != fields:
        raise ValidationError("INVALID_POLICY", "Unexpected or missing launch policy fields")
    for name in _POLICY_TEXT:
        validate_non_empty_str(policy[name], name, max_length=2048)
    validate_actor_id(policy["reviewer_actor_id"])
    budgets._label(policy["pool"])
    budgets._amount(policy["reset_at_ms"], "reset_at_ms", 1)
    budgets._amount(policy["min_ram_mb"], "min_ram_mb", 1)
    validate_strict_int(policy["max_seconds"], "max_seconds", min_value=1, max_value=300)
    # The opt-in T3 owner may fund up to two additional ordinary messages.
    ceiling = 3 if policy["profile"] == "t3-local-v1" else 1
    validate_strict_int(policy["max_turns"], "max_turns", min_value=1, max_value=ceiling)
    _require(policy["unit"] == "requests" and policy["tools"] == list(auth.EXECUTION), "INVALID_POLICY")


def _route(store, conn, launch):
    request, policy = launch["request"], launch["policy"]
    builder, row = auth._actor(store, conn, request["builder_id"])
    _require(set(builder.permissions) == {"work:read", "work:claim", "work:submit"}, "DEDICATED_BUILDER_REQUIRED")
    store._require_eligible_reviewer(conn, builder, policy["reviewer_actor_id"])
    session = store._has_session_directory(conn) and conn.execute(
        "SELECT session_id,capabilities_json FROM worker_sessions WHERE agent_id=? AND expires_at_ms>?",
        (builder.actor_id, store._now_ms()),
    ).fetchone()
    _require(session, "SESSION_UNAVAILABLE")
    capabilities = json.loads(session[1])
    _require(capabilities["harness"] == "codex" and capabilities.get("ram_mib", 0) >= policy["min_ram_mb"],
             "CAPABILITY_UNAVAILABLE")
    _, key, offer = budgets.active_offer(conn, builder, policy | {"model": request["model"]}, store._now_ms())
    issuer = budgets._window(conn, key)[0]
    _require(issuer == row["device_id"], "WRONG_DEVICE")
    binding = hash_request({"session": session, "issuer": issuer, "offer": offer, "parent": builder.token_hash})
    if "binding" in launch:
        _require(binding == launch["binding"], "ROUTE_CHANGED")
    return builder, row, key, offer, binding


def decide_launch(store, launch_id, digest, *, approve, policy=None):
    with store._transaction(write=True) as conn:
        launch = _get(conn, launch_id)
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


def admit(store, launch_id, policy, *, available_ram_mb, capable):
    """Atomic claim, one-unit reservation and issue. A lost response grants no retry."""
    with store._transaction(write=True) as conn:
        launch = _get(conn, launch_id)
        _require(launch["state"] == "approved" and canonical_json(policy) == canonical_json(launch["policy"]))
        _require(capable is True and budgets._amount(available_ram_mb, "available_ram_mb") >= policy["min_ram_mb"],
                 "CAPABILITY_UNAVAILABLE")
        request = launch["request"]
        wo = _consent(store, conn, launch)
        _available(wo, request["expected_version"])
        actor, row, key, offer, _ = _route(store, conn, launch)
        now = store._now_ms()
        _require(not conn.execute(
            """SELECT 1 FROM work_orders WHERE active_holder_id=? AND lease_expires_at_ms>?
               UNION ALL SELECT 1 FROM launches WHERE active_builder=?
               UNION ALL SELECT 1 FROM budget_operations WHERE agent_id=? AND actual IS NULL""",
            (actor.actor_id, now, actor.actor_id, actor.actor_id),
        ).fetchone(), "BUILDER_BUSY")
        deadline = min(launch["expires_at_ms"], now + policy["max_seconds"] * 1000,
                       row["agent_expires_at_ms"], offer["expires_at_ms"])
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
    _require(launch["state"] in _RUNTIME | {"admitted"}, "RUNTIME_INACTIVE")
    wo = _consent(store, conn, launch)
    builder, _, key, offer, _ = _route(store, conn, launch)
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
        (launch["prior_status"], now, request["work_order_id"], request["builder_id"],
         launch["version"], launch["fence_token"]),
    ).rowcount
    if released:
        store._insert_audit_event(
            conn, event_type="LAUNCH_LEASE_RELEASED", work_order_id=request["work_order_id"],
            actor_id=request["builder_id"], version=launch["version"] + 1,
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


def cancel_local(store, launch_id):
    with store._transaction(write=True) as conn:
        return _cancel(store, conn, _get(conn, launch_id))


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


def close_launch(store, launch_id, attempt_id, thread_id, *, actual):
    """Caller must prove closure and usage of this exact owned native thread."""
    with store._transaction(write=True) as conn:
        launch = _attempt(conn, launch_id, attempt_id)
        _require(launch["thread_id"] == validate_actor_id(thread_id), "WRONG_THREAD")
        return _finish(store, conn, launch, actual)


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
        field = data["stage"].lower() + "_at_ms"
        if launch[field] is None:
            _save(store, conn, launch, state, **{field: store._now_ms()})
        return {key: launch[key] for key in ("observed_at_ms", "acknowledged_at_ms")} | {
            "message_id": launch["delivery_id"],
        }
    if data["work_order_id"] != wo.work_order_id:
        raise NotFoundError("NOT_FOUND", "Unknown assignment")
    if operation == "get_work_order":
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
