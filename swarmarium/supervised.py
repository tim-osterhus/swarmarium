"""Private supervised SQLite protocol. Only the local dispatcher can approve work.

A dedicated worker either transforms local text or checks synthetic stock via
an explicitly approved T3 session. There is no ambient launch permission.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import budgets, orchestration, research, t3
from . import capability_proof as proof, owner_agent as owner
from . import launch_authority as ledger
from . import scoped_grants as grants
from .auth import hash_token
from .models import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    SwarmariumError,
    ValidationError,
    canonical_json,
    hash_request,
    validate_actor_id,
    validate_idempotency_key,
    validate_strict_int,
)

from . import agent_review, lot_plan

MODEL = "local-upper-v1"
PROFILE = "supervised-local-v1"
RESULT = "ascii-uppercase"
_MISSING = object()
_require = ledger._require
STOCK = "stock-shortfall-v1"
_LINE = re.compile(r"[A-Z]:(?:0|[1-9][0-9]?):(?:0|[1-9][0-9]?)")
_STOCK_PROMPT = (
    "Calculate shortages from SKU:on-hand:required rows. For each SKU with required > on-hand, "
    "return SKU=required-minus-on-hand using the integer difference. Sort by SKU, comma separated "
    "without spaces, no newline. Return NONE for no shortages. Use that exact string in the text "
    "field of the required submit JSON. Rows: "
)


def shortfalls(text):
    rows = text.split(",")
    if not all(_LINE.fullmatch(r) for r in rows) or len({r[0] for r in rows}) != len(rows):
        raise ValidationError("INVALID_STOCK", "Expected unique SKU:stock:required rows")
    shortage = []
    for row in sorted(rows):
        sku, stock, required = row.split(":")
        if int(required) > int(stock):
            shortage.append(f"{sku}={int(required) - int(stock)}")
    return ",".join(shortage) or "NONE"


def stock_task(row):
    return _STOCK_PROMPT + row["supervised"]["input"]


def _stock(row):
    return "t3" in row["supervised"]["route"]


def local_model(route):
    if "t3" in route:
        return route["t3"].get("model", t3.MODEL)
    if "agent" in route:
        return route["agent"]["model"]
    if route.get("peer_task") in agent_review.PROFILES:
        return t3.MODEL  # Compatibility with archived simulation receipts only.
    return lot_plan.MODEL if route.get("peer_task") == lot_plan.TASK else MODEL


def _expected(row):
    if row["supervised"]["result"] == owner.TASK:
        return owner.validate_receipt(row, row.get("artifact"))
    if row["supervised"]["result"] in agent_review.PROFILES:
        return agent_review.verify(row, row.get("artifact"))
    if row["supervised"]["result"] == lot_plan.TASK:
        return lot_plan.report(row["supervised"]["input"])
    if "capability" in row["supervised"]:
        return proof.validate_report(row, row.get("artifact"))
    if "selection" in row["supervised"]:
        return research.validate_result(row, row.get("artifact"))
    text = row["supervised"]["input"]
    return shortfalls(text) if _stock(row) else text.upper()


def _ref(row):
    if row["supervised"]["result"] == owner.TASK:
        return "inline:owner-result.txt"
    if row["supervised"]["result"] == agent_review.GENERAL:
        return "inline:offline-answer.txt"
    if row["supervised"]["result"] == agent_review.TASK:
        return "inline:offline-text-review.json"
    if row["supervised"]["result"] == lot_plan.TASK:
        return "inline:lot-plan.csv"
    if "capability" in row["supervised"]:
        return "inline:capability-report"
    return "inline:t3-text" if _stock(row) else "inline:controlled-text"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def workspace_id(path, *, configured=False):
    """Bind the directory identity without reading the agent's project contents."""
    p = Path(path)
    if not p.is_absolute() or p.resolve() != p or not p.is_dir():
        raise ConflictError("WORKSPACE_UNAVAILABLE", "A known workspace is required")
    st = p.stat()
    if os.name == "posix" and not configured:
        _require(st.st_uid == os.getuid() and not st.st_mode & 0o077, "WORKSPACE_UNAVAILABLE")
    return hash_request([str(p), st.st_dev, st.st_ino])


def _roles(store, conn, route):
    actors = [
        grants._actor(store, conn, route[k]) for k in ("creator", "dispatcher", "builder", "reviewer")
    ]
    if "agent" in route:
        # One owner can operate distinct enrolled devices and principals.
        _require(len({a.actor_id for a, _ in actors}) == len({d["device_id"] for _,d in actors}) == 4,
                 "DISTINCT_ROLES_REQUIRED")
        _require(route["reviewer_member"] not in {route["creator_member"],route["builder_member"],
                 route["dispatcher_member"]}, "INDEPENDENT_REVIEW_REQUIRED")
        if owner.scope(route["agent"]) == "project":
            _require(route["builder_member"] not in {route["creator_member"],route["dispatcher_member"]},
                     "DISTINCT_MEMBERS_REQUIRED")
    else:
        _require(len({row["member_id"] for _, row in actors}) == 4, "DISTINCT_MEMBERS_REQUIRED")
    for (_, row), name in zip(actors, ("creator", "dispatcher", "builder", "reviewer")):
        _require(
            row["device_id"] == route[name + "_device"] and row["member_id"] == route[name + "_member"],
            "DEVICE_CHANGED",
        )
    store._require_permission(actors[0][0], "work:create")
    store._require_eligible_reviewer(conn, actors[2][0], route["reviewer"])


def current_peer(store):
    """Owner-local compare-and-swap handle. Never returns a credential."""
    with store._transaction() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone():
            return None
        prior = conn.execute("SELECT route FROM supervised_route").fetchone()
        return json.loads(prior[0]).get("peer_id") if prior else None


def configure(
    store,
    *,
    creator,
    dispatcher,
    builder,
    reviewer,
    workspace,
    reset_at_ms,
    t3_target=None,
    peer_token_sha256=None,
    peer_task=None,
    agent_profile=None,
    profile_sha256=None,
    replace_peer_id=None,
):
    """Local owner only. Replacing a retired peer never transfers its consent or grant."""
    if peer_token_sha256 is not None:
        from .models import validate_sha256

        _require(t3_target is None, "WRONG_ROUTE")
        validate_sha256(workspace)
    roles = {"creator": creator, "dispatcher": dispatcher, "builder": builder, "reviewer": reviewer}
    route = dict(
        roles,
        workspace=workspace_id(workspace) if peer_token_sha256 is None else workspace,
        reset_at_ms=validate_strict_int(reset_at_ms, "reset_at_ms", min_value=store._now_ms() + 1),
    )
    if peer_task == owner.TASK:
        _require(owner.profile(agent_profile) == profile_sha256, "PROFILE_MISMATCH")
        route["agent"] = agent_profile
    else:
        _require(agent_profile is None and profile_sha256 is None, "WRONG_ROUTE")
    if peer_task is not None:
        _require(peer_token_sha256 is not None and peer_task in (lot_plan.TASK, owner.TASK, *agent_review.PROFILES), "WRONG_ROUTE")
        route["peer_task"] = peer_task
        if peer_task in agent_review.PROFILES:
            route["review_profile"] = agent_review.profile(peer_task)
    if t3_target is not None:
        if not isinstance(t3_target, dict) or set(t3_target) - {"model", "effort", "server_version"} != {
            "environment",
            "project",
            "account",
        }:
            raise ValidationError("INVALID_TARGET", "Supply only nonsecret T3 target labels")
        for label in t3_target.values():
            if not isinstance(label, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", label):
                raise ValidationError("INVALID_TARGET", "Use opaque target labels")
        route["t3"] = dict(t3_target, workspace=str(workspace))
        route["task_sha256"] = _sha(_STOCK_PROMPT)
    with store._transaction(write=True) as conn:
        project = store._project_in_txn(conn)
        for name, actor_id in roles.items():
            _, enrolled = grants._actor(store, conn, validate_actor_id(actor_id))
            route[name + "_device"] = enrolled["device_id"]
            route[name + "_member"] = enrolled["member_id"]
        _roles(store, conn, route)
        if agent_profile:
            _require(all(project[k] == agent_profile[k] for k in ("project_id", "installation_id"))
                     and all(route[k] == agent_profile[k] for k in ("creator_member", "builder_member")), "WRONG_OWNER")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS supervised_route (singleton INTEGER PRIMARY KEY, route TEXT NOT NULL)"
        )
        prior = conn.execute("SELECT route FROM supervised_route").fetchone()
        if prior or replace_peer_id is not None:
            from . import standing

            _require(prior and agent_profile and replace_peer_id, "ALREADY_CONFIGURED")
            old = json.loads(prior[0])
            _require(old.get("peer_id") == replace_peer_id, "WRONG_ROUTE")
            previous = standing._latest(conn)
            _require(not previous or standing._state(store,previous,previous["revision"]) != "active",
                     "POLICY_ACTIVE")
            _require(conn.execute(
                "SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NOT NULL", (replace_peer_id,)
            ).fetchone(), "PEER_ACTIVE")
            # Earlier attempts keep their launch record and reservation until they are reconciled.
            conn.execute("DELETE FROM supervised_route WHERE singleton=1")
        if peer_token_sha256 is not None:
            from .peer import register

            route["peer_id"] = register(store, conn, route, peer_token_sha256)
        conn.execute("INSERT INTO supervised_route VALUES (1,?)", (canonical_json(route),))
        return {
            **({"peer_id":route["peer_id"]} if agent_profile else {}),
            "installation_id": project["installation_id"],
            "pool": route["workspace"],
            "reset_at_ms": reset_at_ms,
        }


def _creator(store, conn, token, project_id):
    grants._enabled(store, conn)
    found = (
        isinstance(token, str)
        and conn.execute(
            "SELECT grant_id FROM scoped_grants WHERE token_hash=?",
            (hash_token(token),),
        ).fetchone()
    )
    if not found:
        raise grants._unauthorized()
    actor, me = grants._grant(store, conn, found[0])
    if (
        me["profile"] != "orchestrator"
        or not {"request_worker", "supervised_intake"}.intersection(me["tools"])
        or me["project_id"] != project_id
    ):
        raise AuthorizationError("CREATOR_REQUIRED", "Current scoped creator required")
    return actor, me, found[0]


def scoped_creator(store, token, operation, data):
    """Opt-in project client operations. Every target rechecks the same immutable grant."""
    with store._transaction() as conn:
        _, me, _ = _creator(
            store,
            conn,
            token,
            data.get("project_id") if isinstance(data, dict) else None,
        )
    if operation not in me["tools"]:
        raise AuthorizationError("PERMISSION_DENIED", "Supervised creator required")
    fields = {
        "supervised_intake": {"project_id", "input_text", "idempotency_key"},
        "supervised_outcome": {"project_id", "work_order_id"},
        "supervised_read": {"project_id", "work_order_id", "operation", "options"},
    }
    if operation == "supervised_intake" and isinstance(data, dict) and "expected_result" in data:
        fields[operation].add("expected_result")
    if operation == "supervised_intake" and isinstance(data, dict) and "research_profile" in data:
        proof.validate_profile(data["research_profile"])
        fields[operation].add("research_profile")
    if not isinstance(data, dict) or set(data) != fields[operation]:
        raise ValidationError("INVALID_FIELDS", "Expected the exact operation fields")
    if operation == "supervised_intake":
        return intake(store, token, **data)
    validate_actor_id(data["work_order_id"])
    if operation == "supervised_outcome":
        return outcome(store, token, **data)
    opts = data["options"]
    if not isinstance(opts, dict) or opts.keys() - {
        "since",
        "limit",
        "state",
        "workstream",
        "kind",
        "reference",
    }:
        raise ValidationError("INVALID_FIELDS", "Invalid read options")
    return read(
        store,
        token,
        data["operation"],
        project_id=data["project_id"],
        work_order_id=data["work_order_id"],
        **opts,
    )


def policy_only(spec):
    """Use the same route boundary for dispatch, intake and operator reads."""
    return "selection" in spec or "capability" in spec or "peer_id" in spec["route"]


def projected_evaluation(row):
    """Older policy-only requests recorded the generic manual fallback. Preserve the decision."""
    evaluation = row["evaluation"].copy()
    if policy_only(row["supervised"]):
        evaluation["mode"] = "policy"
    return evaluation


def _execution(row):
    """Expose the contracted route, never upgrade a provider claim from worker metadata."""
    spec = row["supervised"]
    if spec["result"] == owner.TASK:
        return {"execution": owner.execution(row)}
    if "peer_id" not in spec["route"]:
        return {}
    task = spec["result"]
    return {"execution": {
        "task": task,
        "mode": "local" if task == lot_plan.TASK else "simulation",
        "intake": "exact_selection" if "selection" in spec else "supervised_intake",
        "provider_verified": False,
    }}


def peer_kind_blocker(spec):
    """Only the caller can choose the fixture. Never infer a kind from input bytes."""
    if "peer_id" in spec["route"]:
        if spec.get("expected_result") is None:
            return "EXPECTED_RESULT_REQUIRED"
        if not spec["expected_result"] == spec["result"] == spec["route"].get("peer_task", RESULT):
            return "RESULT_KIND_MISMATCH"
    return None


def intake(
    store,
    creator_token,
    *,
    project_id,
    input_text,
    idempotency_key,
    research_profile=None,
    expected_result=_MISSING,
):
    if not (
        isinstance(input_text, str)
        and input_text.strip()
        and validate_idempotency_key(idempotency_key)
    ):
        raise ValidationError("INVALID_INTAKE", "Provide nonempty text and a stable request key")
    with store._transaction(write=True) as conn:
        actor, me, gid = _creator(store, conn, creator_token, project_id)
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone():
            raise ConflictError("NO_ROUTE", "Configure a local route first")
        route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
        if actor.actor_id != route["creator"]:
            raise AuthorizationError("CREATOR_REQUIRED", "Not the configured creator")
        action = "supervised:intake"
        peer = "peer_id" in route
        if expected_result is not _MISSING and not (
            peer
            and isinstance(expected_result, str)
            and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", expected_result)
        ):
            raise ValidationError("INVALID_EXPECTED_RESULT", "Expected a participant result identifier")
        result = STOCK if "t3" in route else route.get("peer_task", RESULT)
        if result == owner.TASK:
            _require(expected_result == owner.TASK and "supervised_intake" in me["tools"], "WRONG_TASK")
            size = owner.limit(route["agent"], "max_input_bytes")
            _require(size is None or len(input_text.encode()) <= size, "INPUT_OUT_OF_SCOPE")
        if result == lot_plan.TASK and expected_result == result:
            lot_plan.validate(input_text)
        if result == STOCK:
            shortfalls(input_text)
        if research_profile is not None:
            _require("peer_id" not in route, "WRONG_RESEARCH_ROUTE")
            _require("supervised_intake" in me["tools"] and "t3" not in route, "WRONG_RESEARCH_ROUTE")
            proof.validate_profile(research_profile)
            result = proof.TASK
        identity = [gid, project_id, input_text, result]
        if research_profile is not None:
            identity.append(research_profile)
        if peer:
            kind = None if expected_result is _MISSING else expected_result
            identity.append({"expected_result": kind})
        digest = hash_request(identity)
        cached = store._lookup_idempotency(conn, actor.actor_id, action, idempotency_key, digest)
        if cached:
            return cached.body
        spec = {
            "route": route,
            "input": input_text,
            "input_sha256": _sha(input_text),
            "result": result,
        }
        if research_profile is not None:
            spec["capability"] = research_profile
        if peer:
            spec["expected_result"] = kind
        # Keep input bytes out of the ordinary project work-order listing.
        created, now = store._create_in_txn(
            conn,
            actor,
            "Controlled text task",
            "",
            {"supervised_v1": hash_request(spec)},
        )
        oid = created["work_order"]["work_order_id"]
        conn.execute("INSERT INTO scoped_orders VALUES (?,?)", (oid, actor.actor_id))
        request = {
            "work_order_id": oid,
            "expected_version": 1,
            "builder_id": route["builder"],
            "model": research_profile["model"] if result == proof.TASK else local_model(route),
            "idempotency_key": idempotency_key,
        }
        status = ledger.request_operation(
            store, conn, actor, gid, me, "request_worker", request, supervised=spec
        )
        row = ledger._get(conn, status["launch_id"])
        from .standing import evaluate

        evaluate(store, conn, row)
        reply = dict(
            status,
            project_id=project_id,
            work_order_id=oid,
            revision=1,
            input_sha256=spec["input_sha256"],
            digest=row["digest"],
            result=result,
            limit=row["amount"],
            unit="requests",
        )
        if peer:
            reply.update(
                expected_result=kind,
                **_execution(row),
                state=row["state"],
                blocker_code=row["evaluation"]["reason"] if row["state"] == "requested" else None,
            )
        store._insert_idempotency(
            conn,
            actor_id=actor.actor_id,
            action=action,
            idempotency_key=idempotency_key,
            request_hash=digest,
            response_status=200,
            response_body=reply,
            created_at_ms=now,
        )
        return reply


def _launches(conn, oid):
    return [row for row in ledger.history(conn, oid) if "supervised" in row]


def _launch(conn, oid, revision=None):
    """The newest launch, or the one that produced an exact submission revision."""
    for row in reversed(_launches(conn, oid)):
        if revision is None or (row.get("submission") or {}).get("revision") == revision:
            return row
    raise NotFoundError("NOT_FOUND", "Unknown supervised assignment")


def manages(conn, wo):
    """A legacy user payload alone cannot opt a project into this protocol."""
    return bool(_launches(conn, wo.work_order_id))


def _intent(wo, row):
    spec = row["supervised"]
    if "capability" in spec:
        from .capability import check_intent

        return check_intent(wo, row)
    if "selection" in spec:
        if spec["result"] == owner.TASK:
            return owner.intent(wo, row)
        selected = spec["selection"]
        if spec["route"].get("peer_task") == lot_plan.TASK:
            _require(
                spec["result"] == spec["expected_result"] == wo.title == lot_plan.TASK
                and selected["expected_result"] == lot_plan.TASK
                and row["amount"] == 1 and row["request"]["model"] == lot_plan.MODEL
                and row["request"]["expected_version"] == selected["version"]
                and selected["work_order_id"] == row["request"]["work_order_id"] == wo.work_order_id
                and wo.created_by == row["requester"]
                and selected["input_sha256"] == _sha(research.order_input(wo))
                and wo.description == spec["input"] and _sha(wo.description) == spec["input_sha256"],
                "INTENT_CHANGED",
            )
            return
        _require(
            _stock(row)
            and spec["result"] == research.TASK
            and row["amount"] == 2
            and row["request"]["model"] == local_model(spec["route"])
            and row["request"]["expected_version"] == selected["version"]
            and selected["work_order_id"] == row["request"]["work_order_id"] == wo.work_order_id
            and wo.created_by == row["requester"]
            and research.order_input(wo) == spec["input"]
            and selected["input_sha256"] == spec["input_sha256"] == _sha(spec["input"])
            and selected["instructions"] in (research.LEGACY, hash_request(research.PROMPT)),
            "STALE_INPUT",
        )
        return
    _require(
        wo.payload.get("supervised_v1") == hash_request(spec)
        and _sha(spec["input"]) == spec["input_sha256"]
        and wo.work_order_id == row["request"]["work_order_id"]
        and row["request"]["model"] == local_model(spec["route"])
        and spec["result"] == (STOCK if _stock(row) else spec["route"].get("peer_task", RESULT))
        and row["amount"] == (2 if _stock(row) else 1)
        and (not _stock(row) or spec["route"]["task_sha256"] == _sha(_STOCK_PROMPT)),
        "INTENT_CHANGED",
    )


def effective_route(row):
    if row.get("choice"):
        from .capability import route

        return route(row)
    return row["supervised"]["route"]


def check_device(store, conn, row, key, role):
    project = store._project_in_txn(conn)
    if not isinstance(key, str) or not key:
        raise grants._unauthorized()
    device = store._device_in_txn(conn, key, row["installation_id"], project)
    route = effective_route(row)
    if device["device_id"] != route[role + "_device"] or device["agent_id"] != route[role]:
        raise AuthorizationError("WRONG_DEVICE", "Use the designated device")
    grants._actor(store, conn, route[role])


def _policy(row):
    r = effective_route(row)
    seconds = max(1, (row.get("requested_until", row["expires_at_ms"]) - row["history"][0]["at_ms"] + 999) // 1000)
    if _stock(row):
        binding = t3.T3(None, None, **r["t3"]).binding(row)
        return dict(
            binding,
            pool=r["workspace"],
            unit="requests",
            reset_at_ms=r["reset_at_ms"],
            min_ram_mb=1,
            max_seconds=seconds,
            max_turns=2,
            reviewer_actor_id=r["reviewer"],
        )
    return {
        "profile": owner.TASK if "agent" in r else ("capability-fixture" if row.get("choice") else PROFILE),
        "daemon": "local",
        "account": r["builder"],
        "workspace": r["workspace"],
        "generation": row["choice"]["pin"] if row.get("choice") else row["digest"],
        "tools": list(grants.EXECUTION),
        "pool": r["workspace"],
        "unit": "requests",
        "reset_at_ms": r["reset_at_ms"],
        "min_ram_mb": 0 if "agent" in r else (512 if row.get("choice") else 1),
        "max_seconds": ("agent" in r and owner.limit(r["agent"], "max_seconds")) or seconds,
        "max_turns": 1,
        "reviewer_actor_id": r["reviewer"],
    }


def check_route(store, conn, row, session_id, capabilities):
    r = effective_route(row)
    _roles(store, conn, r)
    _intent(store._load_work_order(conn, row["request"]["work_order_id"]), row)
    if "peer_id" in r:
        if reason := peer_kind_blocker(row["supervised"]):
            raise ConflictError(reason, "Participant task and expected result must match")
        _require(
            row.get("standing_revision") == r.get("peer_revision", 1)
            and row["policy"] == _policy(row)
            and session_id == r["workspace"],
            "PEER_POLICY_ONLY",
        )
        return
    if "capability" in row["supervised"]:
        _require(
            row.get("choice")
            and row.get("standing_revision")
            and row["policy"] == _policy(row)
            and session_id == r["workspace"],
            "ROUTE_MISMATCH",
        )
        return
    _require(
        row["policy"] == _policy(row)
        and session_id == r["workspace"]
        and capabilities["harness"] == ("codex" if _stock(row) else PROFILE)
        and capabilities["delivery"] == "pull"
        and capabilities["tools"]
        == ([t3.PROFILE, row["supervised"]["result"]] if _stock(row) else [RESULT]),
        "CAPABILITY_UNAVAILABLE",
    )


def prepare_approval(store, conn, row, *, pending=0):
    wo = ledger._consent(store, conn, row)
    _intent(wo, row)
    ledger._available(wo, row["request"]["expected_version"])
    row["policy"] = _policy(row)
    ledger._validate_policy(row["policy"])
    _, _, key, offer, row["binding"] = ledger._route(store, conn, row)
    # Pending intents consume policy headroom, never a slot. Claim still checks both.
    check = budgets.check_coverage if "agent" in row["supervised"]["route"] else budgets.check_capacity
    check(conn, key, offer, row["amount"] + pending)
    return offer["expires_at_ms"]


def dispatch(store, dispatcher_key, request, *, approve):
    """A dedicated device makes the local decision on the exact creator receipt."""
    if not isinstance(request, dict) or type(approve) is not bool:
        raise ValidationError("INVALID_DECISION", "An exact receipt and explicit decision are required")
    with store._transaction(write=True) as conn:
        row = _launch(conn, validate_actor_id(request.get("work_order_id")))
        check_device(store, conn, row, dispatcher_key, "dispatcher")
        _require("peer_id" not in row["supervised"]["route"], "PEER_POLICY_ONLY")
        _require(not policy_only(row["supervised"]), "POLICY_ONLY")
        expected = {
            "project_id": row["project_id"],
            "work_order_id": row["request"]["work_order_id"],
            "launch_id": row["launch_id"],
            "digest": row["digest"],
            "revision": row["request"]["expected_version"],
            "expires_at_ms": row.get("requested_until", row["expires_at_ms"]),
            "input_sha256": row["supervised"]["input_sha256"],
            "result": row["supervised"]["result"],
            "limit": row["amount"],
            "unit": "requests",
            "state": "requested",
        }
        _require(canonical_json(request) == canonical_json(expected), "STALE_DECISION")
        decision = "approved" if approve else "declined"
        if row.get("decision"):
            _require(row["decision"] == decision, "DECISION_CONFLICT")
            return {"launch_id": row["launch_id"], "decision": decision, "digest": row["digest"]}
        _require(row["state"] == "requested", "STALE_DECISION")
        if approve:
            prepare_approval(store, conn, row)
        else:
            wo = ledger._consent(store, conn, row)
            _intent(wo, row)
            ledger._available(wo, request["revision"])
        ledger._save(
            store,
            conn,
            row,
            decision,
            decision=decision,
            requested_until=row["expires_at_ms"],
        )
        return {
            "launch_id": row["launch_id"],
            "decision": decision,
            "digest": row["digest"],
        }


def bind_artifact(row, data, evidence):
    """Inside the existing submission transaction. Public evidence gets only a reference."""
    if row["supervised"]["result"] in agent_review.PROFILES:
        _require(
            row["supervised"]["route"].get("review_profile") == agent_review.profile(row["supervised"]["result"]),
            "PROFILE_MISMATCH",
        )
        evidence = dict(evidence)
        row["review_receipt"] = evidence.pop("receipt", None)
        row["artifact"] = evidence.get("text")
    if row["supervised"]["result"] == owner.TASK:
        # A recovered result may lack a live witness. Then it stays visibly unverified for the reviewer.
        _require(row.get("owner_verified") is True or "recovered_from" in row, "NO_PROOF")
        row["artifact"] = evidence.get("text")
    if "capability" in row["supervised"]:
        from .capability import bind

        bind(row, data, evidence)
        return _evidence(row)
    text = evidence.get("text")
    if _stock(row):
        proof = evidence.get("worker")
        sends = row.get("t3_sends", [])
        _require(
            isinstance(proof, dict)
            and proof.get("operation") == "submit"
            and set(evidence) == {"text", "worker"}
            and row.get("t3_pickup")
            and [entry["key"] for entry in sends] == ["initial", "assignment"]
            and proof.get("run") != row["turn_id"],
            "ARTIFACT_MISMATCH",
        )
        row["t3_submit"] = proof
    _require(
        row["state"] == "running"
        and row["turn_id"]
        and row["acknowledged_at_ms"]
        and isinstance(text, str)
        and text
        == (research.validate_result(row, text) if row["supervised"]["result"] == research.TASK else _expected(row))
        and data["artifact_sha256"] == _sha(text)
        and data["artifact_ref"] == _ref(row)
        and (_stock(row) or evidence == {"text": text, "digest": row["digest"]}),
        "ARTIFACT_MISMATCH",
    )
    row["artifact"] = text
    return _evidence(row)


def _evidence(row):
    pin = {"digest": row["digest"], "input_sha256": row["supervised"]["input_sha256"]}
    if row["supervised"]["result"] in agent_review.PROFILES:
        pin["offline_review_sha256"] = hash_request(row["review_receipt"])
    if row["supervised"]["result"] == owner.TASK:
        pin["owner_receipt_sha256"] = hash_request(row["owner_receipt"])
    if "capability" in row["supervised"]:
        pin["route_sha256"] = row["choice"]["pin"]
        pin["trace_sha256"] = hash_request([row["read_intents"], row["tool_trace"]])
    if "selection" in row["supervised"]:
        pin["selection_sha256"] = hash_request(row["supervised"]["selection"])
    if _stock(row):
        pin["transport_sha256"] = hash_request([row.get("t3_pickup"), row.get("t3_submit")])
    return pin


def _check_transport(row):
    sends = row.get("t3_sends", [])
    pickup, submit = row.get("t3_pickup", {}), row.get("t3_submit", {})
    return (
        [s["key"] for s in sends] == ["initial", "assignment"]
        and sends[0].get("run") == row["turn_id"] == pickup.get("run")
        and sends[1].get("run") == submit.get("run") != row["turn_id"]
        and (
            "selection" not in row["supervised"]
            or sends[1]["digest"] == _sha(canonical_json({"assignment": research.assignment(row)}))
        )
        and submit.get("send_history") == hash_request({"sends": sends})
    )


def _verified(wo, row, sub):
    _intent(wo, row)
    text = row.get("artifact")
    _require(
        row["state"] == "closed"
        and row["actual"] == row["amount"]
        and isinstance(text, str)
        and row["submission"]
        == {"work_order_id": wo.work_order_id, "revision": sub.revision, "artifact_sha256": _sha(text)}
        and sub.artifact_sha256 == _sha(text)
        and sub.artifact_ref == _ref(row)
        and sub.test_evidence == _evidence(row)
        and sub.submitter_actor_id == ledger.builder_id(row)
        and sub.fence_token == row["fence_token"]
        and sub.revision == wo.latest_submission_rev
        and text == _expected(row)
        and (not _stock(row) or _check_transport(row)),
        "ARTIFACT_MISMATCH",
    )
    return {"text": text, "sha256": _sha(text), "ref": sub.artifact_ref, "revision": sub.revision}


def check_review(store, conn, wo, actor, sub):
    row = _launch(conn, wo.work_order_id, sub.revision)
    if actor.actor_id != row["supervised"]["route"]["reviewer"]:
        raise AuthorizationError("WRONG_REVIEWER", "Only the assigned reviewer can decide")
    return _verified(wo, row, sub)


def _submission(store, conn, wo):
    cur = conn.execute(
        "SELECT * FROM submissions WHERE work_order_id=? AND revision=?",
        (wo.work_order_id, wo.latest_submission_rev),
    )
    fields = [d[0] for d in cur.description]
    data = cur.fetchone()
    _require(data, "ARTIFACT_MISMATCH")
    return store._row_to_submission(dict(zip(fields, data)))


def inspect_evidence(store, reviewer_token, *, project_id, work_order_id, include_actions=False):
    with store._transaction() as conn:
        reviewer = store._authenticate_in_txn(conn, reviewer_token)
        store._require_permission(reviewer, "work:review")
        _require(store._project_in_txn(conn)["project_id"] == project_id, "WRONG_PROJECT")
        wo = store._load_work_order(conn, work_order_id)
        sub = _submission(store, conn, wo)
        result = check_review(store, conn, wo, reviewer, sub)
        row = _launch(conn, work_order_id, sub.revision)
        if include_actions and "owner_receipt" in row:
            result["actions"] = row["owner_receipt"]["actions"]
            result.update(owner.observed(row))
        return result


def stop_affected(store, conn, reason, *, actor_id=None, window=None, grant_id=None):
    """In the same transaction as pause, device withdrawal or credential revocation."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='supervised_route'"
    ).fetchone() or not ledger._exists(conn):
        return
    for (raw,) in conn.execute("SELECT record FROM launches WHERE unresolved=1").fetchall():
        row = json.loads(raw)
        if "supervised" not in row:
            continue
        settled = row["state"] in {"submitted", "cancel_requested", "held"}
        # A replaced route is not a withdrawal. A real one afterwards must still end recovery.
        # The creator's own grant is checked at recovery, where a recorded rotation counts.
        replaced = row.get("stop_reason") == ledger.ROUTE_REPLACED != reason and grant_id != row["grant_id"]
        if settled and not replaced:
            continue
        r = effective_route(row)
        if actor_id is not None:
            roles = ("builder",) if reason == "PAUSED" else ("creator", "dispatcher", "builder", "reviewer")
            if actor_id not in {r[k] for k in roles}:
                continue
        elif window is not None:
            if window != (r["builder_member"], r["workspace"], r["reset_at_ms"]):
                continue
        elif not grant_id or grant_id not in (row["grant_id"], row["execution_id"], r.get("peer_id")):
            continue
        if (
            row["state"] == "requested"
            and row.get("evaluation", {}).get("decision") == "exception"
            and reason in {"PAUSED", "WITHDRAWN"}
        ):
            continue
        if (
            row.get("choice")
            and row["state"] == "approved"
            and not row["attempt_id"]
            and (window is not None or actor_id == r["builder"])
        ):
            # This device may not revive its approval by republishing a session.
            row.setdefault("withdrawn", []).append(r["builder"])
            ledger._save(store, conn, row, "approved", candidate_lost=True)
            continue
        row["stop_reason"] = reason
        if settled:
            ledger._put(conn, row)
        elif row["attempt_id"] and not row["turn_id"] and not (_stock(row) and row.get("dispatched")):
            ledger._finish(store, conn, row, 0)
        else:
            ledger._cancel(store, conn, row)


def _current(store, conn, token, project_id, oid):
    actor, _, gid = _creator(store, conn, token, project_id)
    wo = grants._owned(store, conn, actor, oid)
    row = _launch(conn, oid)
    from .creator_access import check

    bound = check(store, conn, wo, gid, row)
    if (not bound and row["grant_id"] != gid) or row["project_id"] != project_id:
        raise NotFoundError("NOT_FOUND", "Unknown assignment")
    _read_intent(wo, row)
    return wo, ledger._view(store, row)


def _read_intent(wo, row):
    # A pending policy mismatch must be visible without returning the changed input.
    if not (row.get("standing_revision") and row["state"] in {"requested", "approved"}):
        _intent(wo, row)


def revisable(row):
    spec = row["supervised"]
    return spec["result"] == owner.TASK and "selection" in spec and "text" not in spec["route"]["agent"]


def _blocker(store, conn, row, wo):
    state = row["state"]
    if state in {"requested", "approved"} and (reason := peer_kind_blocker(row["supervised"])):
        return reason
    if state == "requested" and policy_only(row["supervised"]):
        return row["evaluation"]["reason"]
    if state == "approved" and ledger.builder_id(row) in row.get("withdrawn", []):
        return "WITHDRAWN"
    if row.get("stop_reason"):
        return row["stop_reason"]
    if state == "closed":
        if wo.status == "CHANGES_REQUESTED":
            return "REVISION_REQUIRED" if revisable(row) else "NEW_INTAKE_REQUIRED"
        return "REVIEW_REQUIRED" if wo.status == "SUBMITTED" else None
    if row["attempt_id"] and state not in {"submitted", "held", "cancelled", "cancel_requested"}:
        try:
            ledger._recorded_runtime(store, conn, row)
        except SwarmariumError:
            return "RECONCILE"
    if state in {"requested", "approved"}:
        try:
            _intent(wo, row)
            prospective = dict(row, policy=_policy(row))
            ledger._available(wo, row["request"]["expected_version"])
            _, _, key, offer, _ = ledger._recorded_route(store, conn, prospective)
            from .peer import queued
            if queued(conn, row):
                budgets.check_coverage(conn, key, offer, row["amount"])
                return "QUEUED"
            budgets.check_capacity(conn, key, offer, row["amount"])
        except SwarmariumError as exc:
            return exc.code
        return "DISPATCH_REQUIRED" if state == "requested" else "PICKUP_PENDING"
    if state in {"expired", "held", "declined", "cancel_requested", "cancelled"}:
        return state.upper()
    return "RECONCILE" if state == "submitted" else "IN_PROGRESS"


def _status(store, conn, wo, row):
    result = orchestration._status(conn, wo)
    if "agent" in row["supervised"]["route"]:
        from .peer import listener

        result["listener"] = listener(store, conn, row)
    evidence = None
    if result["review_state"] == "APPROVED":
        sub = _submission(store, conn, wo)
        review = conn.execute(
            "SELECT reviewer_actor_id,artifact_sha256 FROM reviews WHERE work_order_id=? AND submission_revision=?",
            (wo.work_order_id, sub.revision),
        ).fetchone()
        submitted = _launch(conn, wo.work_order_id, sub.revision)
        _require(
            review == (submitted["supervised"]["route"]["reviewer"], sub.artifact_sha256),
            "REVIEW_CHANGED",
        )
        evidence = _verified(wo, submitted, sub)
    return dict(
        result,
        project_id=row["project_id"],
        launch_state=row["state"],
        blocker_code=_blocker(store, conn, row, wo),
        settled_units=row.get("actual"),
        **_execution(row),
        evidence=evidence,
    )


def _events(conn, wo, row):
    """Per-order projection of the existing launch, settlement and reviewer records."""
    events = []

    def add(kind, stamp, **fields):
        events.append(dict(seq=len(events) + 1, kind=kind, at_ms=stamp, **fields))

    rows = [row if r["launch_id"] == row["launch_id"] else r for r in _launches(conn, wo.work_order_id)]
    reviews = {
        revision: dict(stamp=stamp, revision=revision, sha256=pin, verdict=verdict)
        for revision, pin, verdict, stamp in conn.execute(
            "SELECT submission_revision,artifact_sha256,verdict,created_at_ms FROM reviews WHERE work_order_id=? ORDER BY submission_revision",
            (wo.work_order_id,),
        )
    }
    supervised = {(r.get("submission") or {}).get("revision") for r in rows}
    first = rows[0]["supervised"]
    pin = first["selection"]["input_sha256"] if "review" in first.get("selection", {}) else first["input_sha256"]
    add("created", wo.created_at_ms, revision=1, input_sha256=pin)
    for revision in sorted(reviews.keys() - supervised):
        add("reviewed", **reviews[revision])
    # Launch order keeps an earlier cutoff valid when a revision adds another launch.
    for r in rows:
        _launch_events(conn, wo, r, add)
        if review := reviews.get((r.get("submission") or {}).get("revision")):
            add("reviewed", **review)
    return events


def _launch_events(conn, wo, row, add):
    for entry in row["history"]:
        name = entry.get("receipt", entry["state"])
        detail = {}
        if "proof_revision" in entry:
            detail = {"proof_revision": entry["proof_revision"], "expires_at_ms": entry["valid_until"]}
        if name == "approved":
            detail.update(digest=row["digest"], revision=row["request"]["expected_version"])
            if "standing_revision" in row:
                detail.update(
                    projected_evaluation(row),
                    input_sha256=row["supervised"]["input_sha256"],
                    limit=row["amount"],
                    expires_at_ms=entry.get("valid_until", row["authorization_until"]),
                )
        elif name == "policy_exception":
            detail = projected_evaluation(row)
        elif name == "admitted":
            detail = {
                "attempt_id": row["attempt_id"],
                "fence_token": row["fence_token"],
                "reserved_units": row["amount"],
            }
        elif name in {"observed", "acknowledged"}:
            detail = {"delivery_id": row["delivery_id"]}
        elif name == "submitted":
            detail = {
                "revision": row["submission"]["revision"],
                "sha256": row["submission"]["artifact_sha256"],
            }
        add(name, entry["at_ms"], **detail)
    if row.get("actual") is not None:
        charge = conn.execute(
            "SELECT actual,settled_ms FROM budget_operations WHERE operation_id=? AND work_order_id=?",
            (row["attempt_id"], wo.work_order_id),
        ).fetchone()
        _require(charge and charge[0] == row["actual"] and charge[1] is not None, "SETTLEMENT_CHANGED")
        add("settled", charge[1], units=charge[0])


def activity(store, creator_token, *, project_id, work_order_id):
    with store._transaction() as conn:
        wo, row = _current(store, conn, creator_token, project_id, work_order_id)
        return _events(conn, wo, row)


def outcome(store, creator_token, *, project_id, work_order_id):
    with store._transaction() as conn:
        wo, row = _current(store, conn, creator_token, project_id, work_order_id)
        return _status(store, conn, wo, row)


def read(store, creator_token, operation, *, project_id, work_order_id, **options):
    """Read an order-scoped projection after current authentication, including on every page."""
    from .attention import project

    with store._transaction() as conn:
        wo, row = _current(store, conn, creator_token, project_id, work_order_id)
        return project(store, conn, wo, row, "creator", operation, **options)


def read_dispatcher(store, dispatcher_key, operation, *, project_id, work_order_id, **options):
    """Local-only. A creator or shared client cannot select the dispatcher role."""
    from .attention import project

    with store._transaction() as conn:
        project_info = store._project_in_txn(conn)
        if project_info["project_id"] != project_id:
            raise AuthorizationError("WRONG_PROJECT", "Use the designated local project")
        # Authenticate before revealing whether the requested work exists.
        device = store._device_in_txn(conn, dispatcher_key, project_info["installation_id"], project_info)
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone():
            raise AuthorizationError("WRONG_DEVICE", "No designated dispatcher")
        route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
        if route["dispatcher_device"] != device["device_id"]:
            raise AuthorizationError("WRONG_DEVICE", "Use the designated dispatcher")
        grants._actor(store, conn, route["dispatcher"])
        row = _launch(conn, work_order_id)
        wo = store._load_work_order(conn, work_order_id)
        _read_intent(wo, row)
        return project(store, conn, wo, ledger._view(store, row), "dispatcher", operation, **options)
