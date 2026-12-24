"""Scoped API dispatch and local owner interface for enrolled SQLite projects."""
from .auth import hash_token
from .models import (
    AuthorizationError, ValidationError, hash_request, validate_idempotency_key,
    validate_non_empty_str, validate_optional_str, validate_payload_dict,
)
from .scoped_grants import (
    EXECUTION, LAUNCH, ORCHESTRATOR, _enabled, _grant, _owned, _unauthorized,
    issue_orchestrator, revoke_grant,
)
from .store import SqliteStore

# Local process interface. None of these functions are scoped HTTP operations.
from .launch_authority import (
    _exists as _has_launches, abort, admit, authorize_runtime, begin_dispatch, begin_hint, cancel_local, close_launch,
    decide_launch, hold, inspect_launch, ready, reconcile_launch, record_thread, record_turn,
)

_FIELDS = {
    "me": "", "create_work_order": "title description idempotency_key", "work_status": "work_order_id",
    "request_worker": "work_order_id expected_version builder_id model idempotency_key",
    "launch_status": "launch_id", "cancel_launch": "launch_id idempotency_key",
    "pickup": "", "get_work_order": "work_order_id", "record_receipt": "message_id stage",
    "submit_work_order": "work_order_id expected_version fence_token artifact_ref artifact_sha256 "
                         "test_evidence idempotency_key",
}


def _status(conn, wo):
    pending = _has_launches(conn) and conn.execute(
        "SELECT 1 FROM launches WHERE work_order_id=? AND unresolved=1 AND attempt_id IS NOT NULL",
        (wo.work_order_id,),
    ).fetchone()
    review_state = None
    if wo.latest_submission_rev:
        review = conn.execute(
            "SELECT verdict FROM reviews WHERE work_order_id=? AND submission_revision=?",
            (wo.work_order_id, wo.latest_submission_rev),
        ).fetchone()
        review_state = "PENDING"
        if review:
            review_state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[review[0]]
    return {
        "work_order_id": wo.work_order_id, "version": wo.version, "status": wo.status,
        "revision": wo.latest_submission_rev,
        "review_state": review_state,
        "blocker_code": "LAUNCH_PENDING" if pending else None,
    }


def _orchestrate(store, conn, actor, grant_id, me, operation, data):
    if operation == "work_status":
        from .research import creator_status
        wo = _owned(store, conn, actor, data["work_order_id"])
        return creator_status(store, conn, wo, grant_id, _status(conn, wo))
    key = data.get("idempotency_key")
    if key:
        action = "scoped:" + operation
        digest = hash_request(data)
        cached = store._lookup_idempotency(conn, actor.actor_id, action, key, digest)
        if cached:
            return cached.body
    if operation == "create_work_order":
        title = validate_non_empty_str(data["title"], "title")
        if not isinstance(data["description"], str):
            raise ValidationError("VALIDATION_ERROR", "Expected a description string")
        description = validate_optional_str(data["description"], "description")
        payload = validate_payload_dict(data["payload"],allow_none=False,allow_empty=False) if "payload" in data else {}
        if {"resource_policy","supervised_v1"}.intersection(payload):
            raise ValidationError("INVALID_FIELDS", "Reserved coordination fields")
        body, _ = store._create_in_txn(conn, actor, title, description, payload)
        oid = body["work_order"]["work_order_id"]
        conn.execute("INSERT INTO scoped_orders VALUES (?, ?)", (oid, actor.actor_id))
        from .research import record_origin
        record_origin(conn, oid, grant_id)
        from .standing import created
        wo = store._load_work_order(conn, oid)
        created(store,conn,grant_id,actor,me,wo)
        result = _status(conn, wo)
    else:
        from .launch_authority import request_operation
        result = request_operation(store, conn, actor, grant_id, me, operation, data)
    if key:
        store._insert_idempotency(
            conn, actor_id=actor.actor_id, action=action, idempotency_key=key,
            request_hash=digest, response_status=200, response_body=result, created_at_ms=store._now_ms(),
        )
    return result


def scoped_call(store, token, operation, data):
    """Authenticate and enforce the operation's entire scope within one transaction."""
    if not isinstance(store, SqliteStore) or not isinstance(token, str) or not token:
        raise _unauthorized()
    if operation in ("supervised_intake", "supervised_outcome", "supervised_read"):
        from .supervised import scoped_creator
        return scoped_creator(store, token, operation, data)
    from . import attention, creator_access
    write = operation not in ("work_status", "launch_status", "get_work_order", "me", *creator_access.READS)
    with store._transaction(write=write) as conn:
        _enabled(store, conn)
        row = conn.execute("SELECT grant_id FROM scoped_grants WHERE token_hash=?", (hash_token(token),)).fetchone()
        if not row:
            raise _unauthorized()
        grant_id = row[0]
        actor, me = _grant(store, conn, grant_id)
        if operation == "me" or operation in creator_access.READS:
            me = creator_access.identity(store, conn, grant_id, actor, me)
        if operation not in me["tools"]:
            raise AuthorizationError("PERMISSION_DENIED", "Operation outside this profile")
        if operation in creator_access.READS:
            with attention.reading(store, conn):
                return creator_access.read(store, conn, grant_id, actor, me, operation, data)
        if me["profile"] == "participant" and operation == "peer":
            from .peer import action
            return action(store, conn, grant_id, actor, me, data)
        if isinstance(data, dict) and operation == "create_work_order":
            data = {"description": ""} | data
        fields=set(_FIELDS[operation].split())
        if operation=="create_work_order" and isinstance(data,dict) and "payload" in data:
            fields.add("payload")
        if not isinstance(data, dict) or set(data) != fields:
            raise ValidationError("INVALID_FIELDS", "Unexpected or missing scoped fields")
        if "idempotency_key" in data and not validate_idempotency_key(data["idempotency_key"]):
            raise ValidationError("INVALID_IDEMPOTENCY_KEY", "A stable request key is required")
        if me["profile"] == "execution":
            from .launch_authority import execution_operation
            return execution_operation(store, conn, actor, me, operation, data)
        if operation == "me":
            return me
        return _orchestrate(store, conn, actor, grant_id, me, operation, data)


if __name__ == "__main__":
    from .orchestration_cli import main
    raise SystemExit(main())
