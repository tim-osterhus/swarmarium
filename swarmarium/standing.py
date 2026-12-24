"""Local dispatcher mandates. Only a new intake or one explicitly selected order can be evaluated."""

import json

from . import capability_proof as proof, owner_agent as owner
from . import launch_authority as ledger
from . import agent_review, lot_plan, research, supervised, t3
from . import scoped_grants as grants
from .models import (
    ConflictError,
    SwarmariumError,
    canonical_json,
    hash_request,
    validate_strict_int,
)

_require = ledger._require


def _latest(conn):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='standing_rules'").fetchone():
        return None
    row = conn.execute(
        "SELECT rule,revoked_ms FROM standing_rules ORDER BY revision DESC LIMIT 1"
    ).fetchone()
    return dict(json.loads(row[0]), revoked_ms=row[1]) if row else None


def _state(store, rule, revision):
    if revision is None:
        return None
    if not rule or rule["revision"] != revision:
        return "superseded"
    if rule["revoked_ms"] is not None:
        return "revoked"
    return "active" if store._now_ms() < rule["expires_at_ms"] else "expired"


def _active(store, conn, revision):
    rule = _latest(conn)
    state = _state(store, rule, revision)
    _require(state == "active", "POLICY_" + (state or "missing").upper())
    return rule


def _dispatcher(store, conn, key, project_id):
    project = store._project_in_txn(conn)
    _require(project["project_id"] == project_id, "WRONG_PROJECT")
    device = store._device_in_txn(conn, key, project["installation_id"], project)
    _require(
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone(), "NO_ROUTE"
    )
    route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
    _require(
        device["device_id"] == route["dispatcher_device"]
        and device["agent_id"] == route["dispatcher"]
        and device["member_id"] == route["dispatcher_member"],
        "WRONG_DISPATCHER",
    )
    grants._actor(store, conn, route["dispatcher"])
    return route


def _stop(store, conn, revision, reason):
    if ledger._exists(conn):
        for (raw,) in conn.execute("SELECT record FROM launches WHERE unresolved=1").fetchall():
            row = json.loads(raw)
            if row.get("standing_revision") == revision and row["state"] not in {
                "submitted",
                "held",
                "cancel_requested",
            }:
                row["stop_reason"] = reason
                ledger._cancel(store, conn, row)


def install(
    store,
    dispatcher_key,
    *,
    project_id,
    expected_revision,
    creator_grant_id,
    workspace,
    task,
    expires_at_ms,
    max_input_bytes=None,
    max_requests=None,
    parallel=1,
    selection=None,
    capability_plan=None,
    followup_grant_id=None,
    ordinary_intake=False,
    legacy_creation_key=None,
    legacy_grant_verified=False,
):
    """Trusted local owner + designated dispatcher only. Does not opt any contributor in."""
    validate_strict_int(expected_revision, "expected_revision", min_value=0)
    validate_strict_int(parallel, "parallel", min_value=1)
    for name, value in (("max_requests", max_requests), ("max_input_bytes", max_input_bytes)):
        if value is not None or task != owner.TASK:
            validate_strict_int(value, name, min_value=1)
    with store._transaction(write=True) as conn:
        route = _dispatcher(store, conn, dispatcher_key, project_id)
        supervised._roles(store, conn, route)
        normal = task == owner.TASK
        _require(type(ordinary_intake) is bool and (not ordinary_intake or normal), "WRONG_ROUTE")
        _require(normal or followup_grant_id is None, "WRONG_ROUTE")
        if "peer_id" in route:
            _require(
                workspace == route["workspace"]
                and task == route.get("peer_task", supervised.RESULT)
                and (normal or max_requests == 1)
                and expected_revision + 1 == route.get("peer_revision", 1)
                and (selection is None or task in (lot_plan.TASK, owner.TASK))
                and capability_plan is None,
                "PEER_SCOPE",
            )
            _, peer = grants._grant(store, conn, route["peer_id"])
            validate_strict_int(
                expires_at_ms, "expires_at_ms", min_value=1, max_value=peer["expires_at_ms"]
            )
        else:
            _require(supervised.workspace_id(workspace) == route["workspace"], "WRONG_WORKSPACE")
        previous = _latest(conn)
        _require(expected_revision == (previous["revision"] if previous else 0), "STALE_POLICY")
        grants._enabled(store, conn)
        actor, me = grants._grant(store, conn, creator_grant_id)
        _require(me["profile"] == "orchestrator" and actor.actor_id == route["creator"], "CREATOR_REQUIRED")
        validate_strict_int(
            expires_at_ms,
            "expires_at_ms",
            min_value=store._now_ms() + 1,
            max_value=min(route["reset_at_ms"], me["expires_at_ms"]),
        )
        via_t3 = "t3" in route
        selected = None
        if task == proof.TASK:
            _require(not via_t3, "WRONG_RESEARCH_ROUTE")
            proof.verify_plan(store, conn, route, capability_plan, actor)
            if selection is not None:
                _require(
                    "work_status" in me["tools"] and "create_work_order" in me["tools"], "CREATOR_REQUIRED"
                )
                selected = research.freeze(
                    store,
                    conn,
                    actor,
                    creator_grant_id,
                    selection,
                    legacy_creation_key,
                    legacy_grant_verified,
                    fresh=True,
                )
                _require(selected["input_sha256"] == capability_plan["input_sha256"], "STALE_INPUT")
            else:
                _require("supervised_intake" in me["tools"], "CREATOR_REQUIRED")
        elif capability_plan is not None:
            raise ConflictError("PROFILE_MISMATCH", "Use an explicit capability task")
        elif task in agent_review.PROFILES:
            _require(
                route.get("peer_task") == task
                and route.get("review_profile") == agent_review.profile(task)
                and "supervised_intake" in me["tools"]
                and selection is None,
                "WRONG_TASK",
            )
        elif normal:
            from .creator_access import check

            _require(route.get("peer_task") == task, "WRONG_ROUTE")
            p = route["agent"]
            requests, size = owner.limit(p, "max_requests"), owner.limit(p, "max_input_bytes")
            max_requests = max_requests or requests
            max_input_bytes = max_input_bytes or size
            if "text" in p:
                _require(
                    ((ordinary_intake and selection is None) or
                     (not ordinary_intake and isinstance(selection, dict) and
                      "revision" not in selection and
                      selection.get("input_sha256")==p["text"]["input_sha256"]))
                    and followup_grant_id is None
                    and parallel == 1 and max_requests == 1
                    and hash_request(creator_grant_id) == p["text"]["creator_sha256"],
                    "EXACT_SELECTION_REQUIRED",
                )
            _require(
                (requests is None or max_requests <= requests)
                and (size is None or max_input_bytes <= size)
                and expires_at_ms <= p["proof_until_ms"],
                "POLICY_LIMIT",
            )
            if selection is not None:
                _require(
                    "work_status" in me["tools"]
                    and isinstance(selection, dict)
                    and selection.keys() - {"revision"}
                    == {"work_order_id", "version", "input_sha256", "expected_result"}
                    and selection["expected_result"] == task,
                    "EXACT_SELECTION_REQUIRED",
                )
                validate_strict_int(selection["version"], "version", min_value=1)
                wo = research.selected_order(store, conn, actor, selection, ordinary=True)
                binding = check(store, conn, wo, creator_grant_id)
                _require(binding, "WRONG_CREATOR_GRANT")
                selected = dict(selection, origin=binding["origin"])
                if "revision" in selection:
                    selected["review"] = research.requested_changes(conn, wo)
            elif not ordinary_intake:
                _require(
                    followup_grant_id is None and "supervised_intake" in me["tools"], "CREATOR_REQUIRED"
                )
            if ordinary_intake:
                _require(
                    "create_work_order" in me["tools"]
                    and "work_status" in me["tools"]
                    and followup_grant_id is None,
                    "CREATOR_REQUIRED",
                )
            if followup_grant_id is not None:
                second, extra = grants._grant(store, conn, followup_grant_id)
                _require(
                    second.actor_id == actor.actor_id
                    and tuple(extra["tools"]) == grants.SUPERVISED
                    and extra["expires_at_ms"] >= expires_at_ms,
                    "WRONG_CREATOR_GRANT",
                )
        elif task == lot_plan.TASK:
            _require(route.get("peer_task") == task, "WRONG_TASK")
            if selection is None:
                _require("supervised_intake" in me["tools"], "CREATOR_REQUIRED")
            else:
                from .creator_access import check

                _require(
                    "work_status" in me["tools"]
                    and isinstance(selection, dict)
                    and selection.keys() == {"work_order_id", "version", "input_sha256", "expected_result"}
                    and selection["expected_result"] == task,
                    "EXACT_SELECTION_REQUIRED",
                )
                validate_strict_int(selection["version"], "version", min_value=1)
                wo = research.selected_order(store, conn, actor, selection)
                binding = check(store, conn, wo, creator_grant_id)
                _require(binding and wo.title == task, "WRONG_TASK")
                lot_plan.validate(wo.description)
                selected = dict(selection, origin=binding["origin"])
        elif task == research.TASK:
            _require(
                via_t3 and "work_status" in me["tools"] and "create_work_order" in me["tools"],
                "WRONG_RESEARCH_ROUTE",
            )
            selected = research.freeze(
                store, conn, actor, creator_grant_id, selection, legacy_creation_key, legacy_grant_verified
            )
        else:
            _require(
                task == (supervised.STOCK if via_t3 else supervised.RESULT)
                and selection is None
                and "supervised_intake" in me["tools"],
                "WRONG_TASK",
            )
        _require(not via_t3 or max_requests >= 2, "INSUFFICIENT_BUDGET")
        rule = {
            "project_id": project_id,
            "installation_id": me["installation_id"],
            "revision": expected_revision + 1,
            "route": route,
            "creator_grant_id": creator_grant_id,
            "task": task,
            "workspace": str(workspace),
            "input_type": "public-snapshots"
            if selected
            else ("stock-rows" if via_t3 else "utf8"),
            "model": supervised.local_model(route),
            "max_input_bytes": max_input_bytes,
            "max_requests": max_requests,
            "parallel": parallel,
            "expires_at_ms": expires_at_ms,
            "installed_ms": store._now_ms(),
            "selection": selected,
        }
        if task == lot_plan.TASK:
            rule["input_type"] = "lot-plan-json"
        if normal:
            rule.update(
                followup_grant_id=followup_grant_id, ordinary_intake=ordinary_intake, input_type="utf8"
            )
        if capability_plan:
            rule.update(capability_plan=capability_plan, model=capability_plan["profile"]["model"], input_type="public-query")
        conn.execute("""CREATE TABLE IF NOT EXISTS standing_rules (
            revision INTEGER PRIMARY KEY, rule TEXT NOT NULL, revoked_ms INTEGER)""")
        if previous:
            _stop(store, conn, expected_revision, "POLICY_SUPERSEDED")
        conn.execute(
            "INSERT INTO standing_rules VALUES (?,?,NULL)", (rule["revision"], canonical_json(rule))
        )
        receipt = {
            "revision": rule["revision"],
            "sha256": hash_request(rule),
            "expires_at_ms": expires_at_ms,
        }
        if selected:
            # A named order never falls back to another task or a general launch.
            receipt["launch_id"] = _attach(store, conn, rule, actor, me)
        return receipt


def extend(store, dispatcher_key, *, project_id, revision, expires_at_ms):
    """Owner-local renewal of a live lease. Nothing expired, revoked or withdrawn comes back."""
    validate_strict_int(revision, "revision", min_value=1)
    validate_strict_int(expires_at_ms, "expires_at_ms", min_value=1)
    with store._transaction(write=True) as conn:
        route = _dispatcher(store, conn, dispatcher_key, project_id)
        rule = _active(store, conn, revision)
        _require(rule["route"] == route, "ROUTE_CHANGED")
        _require("agent" in route, "WRONG_ROUTE", "Only a configured agent has a renewable lease")
        supervised._roles(store, conn, route)
        from .peer import _identity, _qualification

        creator, me = grants._grant(store, conn, rule["creator_grant_id"])
        _require(creator.actor_id == route["creator"], "CREATOR_REQUIRED")
        _, peer = _identity(store, conn, route)
        ceilings = {
            "the creator grant": me["expires_at_ms"],
            "the route window": route["reset_at_ms"],
            "the host proof": route["agent"]["proof_until_ms"],
            "the participant grant": peer["expires_at_ms"],
            "the contributor's own consent": _qualification(store, conn, peer)["until_ms"],
        }
        if rule.get("followup_grant_id"):
            _, extra = grants._grant(store, conn, rule["followup_grant_id"])
            ceilings["the follow-up grant"] = extra["expires_at_ms"]
        name = min(ceilings, key=ceilings.get)
        _require(expires_at_ms <= ceilings[name], "LEASE_CEILING",
                 f"The lease cannot outlast {name}, which ends at {ceilings[name]}")
        _require(expires_at_ms >= rule["expires_at_ms"], "LEASE_SHORTENED", "The lease already runs longer")
        rule = {k: v for k, v in rule.items() if k != "revoked_ms"} | {"expires_at_ms": expires_at_ms}
        conn.execute("UPDATE standing_rules SET rule=? WHERE revision=?", (canonical_json(rule), revision))
        for raw, in conn.execute("SELECT record FROM launches WHERE unresolved=1").fetchall() \
                if ledger._exists(conn) else ():
            row = json.loads(raw)
            if row.get("standing_revision") == revision:
                _extend_launch(store, conn, row, expires_at_ms)
        return {"revision": revision, "expires_at_ms": expires_at_ms}


def _extend_launch(store, conn, row, until):
    if store._now_ms() >= row["expires_at_ms"]:
        return
    if row["state"] == "approved":
        row["expires_at_ms"] = until
        ledger._put(conn, row)
        return
    if row["state"] not in ledger._RUNTIME | {"admitted"}:
        return
    if seconds := owner.limit(row["supervised"]["route"]["agent"], "max_seconds"):
        admitted = next(h["at_ms"] for h in row["history"] if h["state"] == "admitted")
        until = min(until, admitted + seconds * 1000)
    if until <= row["expires_at_ms"]:
        return
    ledger._recorded_runtime(store, conn, row)  # Exact claim, grant, route and reservation.
    row.setdefault("ticket_until_ms", row["expires_at_ms"])
    row["expires_at_ms"] = until
    row["expected_me"] = dict(row["expected_me"], expires_at_ms=until)
    conn.execute("UPDATE scoped_grants SET identity_json=? WHERE grant_id=?",
                 (canonical_json(row["expected_me"]), row["execution_id"]))
    conn.execute("UPDATE work_orders SET lease_expires_at_ms=? WHERE work_order_id=?",
                 (until, row["request"]["work_order_id"]))
    ledger._put(conn, row)


def revoke(store, dispatcher_key, *, project_id, revision, reason="POLICY_REVOKED"):
    """ROUTE_REPLACED records that only the route ended, so a later exact readback can be recovered."""
    _require(reason in ("POLICY_REVOKED", ledger.ROUTE_REPLACED), "INVALID_REASON")
    validate_strict_int(revision, "revision", min_value=1)
    with store._transaction(write=True) as conn:
        _dispatcher(store, conn, dispatcher_key, project_id)
        rule = _latest(conn)
        _require(rule and rule["revision"] == revision, "STALE_POLICY")
        conn.execute(
            "UPDATE standing_rules SET revoked_ms=coalesce(revoked_ms,?) WHERE revision=?",
            (store._now_ms(), revision),
        )
        if "peer_id" in rule["route"]:
            from .peer import stop

            peer_id = rule["route"]["peer_id"]
            me = json.loads(
                conn.execute(
                    "SELECT identity_json FROM scoped_grants WHERE grant_id=?", (peer_id,)
                ).fetchone()[0]
            )
            stop(store, conn, rule["route"], me, reason)
        _stop(store, conn, revision, reason)
        return {"revision": revision, "revoked": True}


def _check(store, conn, row, rule):
    spec = row["supervised"]
    _require(rule["task"] == spec["result"], "TASK_OUT_OF_SCOPE")
    _require(
        json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0]) == rule["route"],
        "ROUTE_CHANGED",
    )
    followup = rule["task"] == owner.TASK and rule["selection"] and "selection" not in spec
    grant = rule.get("followup_grant_id") if followup else rule["creator_grant_id"]
    _require(
        row["grant_id"] == grant and row["requester"] == rule["route"]["creator"],
        "CREATOR_OUT_OF_SCOPE",
    )
    _require(
        row["project_id"] == rule["project_id"]
        and row["installation_id"] == rule["installation_id"]
        and spec["route"] == rule["route"]
        and row["request"]["model"] == rule["model"],
        "ROUTE_CHANGED",
    )
    size = rule["max_input_bytes"]
    _require(size is None or len(spec["input"].encode()) <= size, "INPUT_OUT_OF_SCOPE")
    ordinary = spec.get("ordinary") is True and rule.get("ordinary_intake") is True
    one = rule["route"].get("agent", {}).get("text")
    if one:
        _require((ordinary or (rule["selection"] is not None and rule["selection"]==spec.get("selection"))) and one["input_sha256"] == spec["input_sha256"], "INPUT_OUT_OF_SCOPE")
    _require(ordinary or followup or rule["selection"] == spec.get("selection"), "STALE_INPUT")
    if "capability_plan" in rule:
        _require(rule["capability_plan"]["profile"] == spec.get("capability"), "PROFILE_MISMATCH")
        _require(rule["capability_plan"]["input_sha256"] == spec["input_sha256"], "STALE_INPUT")
        return
    if "peer_id" in rule["route"]:
        if ordinary:
            wo = store._load_work_order(conn, spec["selection"]["work_order_id"])
            _require(
                research._origin(store, conn, wo, grant, None, False) == "recorded", "WRONG_CREATOR_GRANT"
            )
        elif spec.get("selection"):
            from .creator_access import check

            wo = store._load_work_order(conn, rule["selection"]["work_order_id"])
            _require(check(store, conn, wo, rule["creator_grant_id"], row), "WRONG_CREATOR_GRANT")
        _require(rule["workspace"] == rule["route"]["workspace"], "WRONG_WORKSPACE")
        return
    if rule["selection"]:
        research.check_sources(rule["selection"]["sources"], store._now_ms())
    try:
        _require(
            supervised.workspace_id(rule["workspace"]) == rule["route"]["workspace"], "WRONG_WORKSPACE"
        )
    except OSError:
        raise ConflictError("WORKSPACE_UNAVAILABLE", "Cannot verify the workspace") from None


def check_live(store, conn, row, caps, offer):
    """Called from route validation at approval, admission and protected runtime operations."""
    revision = row.get("standing_revision")
    if revision is None:
        _require(not any(x.startswith("standing-") for x in caps["checks"]), "SEPARATE_OPT_IN")
        return
    rule = _active(store, conn, revision)
    _check(store, conn, row, rule)
    if "peer_id" in rule["route"]:
        from .peer import check

        return check(store, conn, rule, caps, offer)
    if "capability_plan" in rule:
        from .capability import check

        return check(store, conn, row, rule, caps, offer)
    _require(caps["checks"] == [f"standing-{revision}"], "CONTRIBUTOR_OPT_IN_REQUIRED")
    _require(
        1 <= offer["parallel"] <= rule["parallel"]
        and offer["agents"] == [rule["route"]["builder"]]
        and offer["models"] == [rule["model"]]
        and offer["capacity"] <= rule["max_requests"],
        "OFFER_OUT_OF_SCOPE",
    )


def _limit(conn, revision):
    # Count every automatic authorization against this small window even before pickup.
    return conn.execute(
        """SELECT COALESCE(sum(json_extract(record,'$.amount')),0) FROM launches
        WHERE json_extract(record,'$.standing_revision')=?""",
        (revision,),
    ).fetchone()[0]


# The policy matches but its host is not connected right now. The order waits for the next check-in.
WAITING = {"SESSION_UNAVAILABLE", "PEER_CONSENT_REQUIRED", "NO_PROOF", "HOST_CONTROL_UNPROVEN"}


def authorize_waiting(store, conn, rule):
    """At a valid check-in, repeat the whole evaluation for orders that arrived while offline."""
    if not ledger._exists(conn):
        return
    for (raw,) in conn.execute("SELECT record FROM launches WHERE unresolved=1 ORDER BY rowid").fetchall():
        row = json.loads(raw)
        if (
            row["state"] == "requested"
            and row.get("evaluation", {}).get("decision") == "waiting"
            and row["evaluation"]["policy_revision"] == rule["revision"]
            and ledger._view(store, row)["state"] == "requested"
        ):
            evaluate(store, conn, row)


def evaluate(store, conn, row):
    """Inside the intake transaction. Never called on idempotency replay or a status read."""
    rule = _latest(conn)
    blocker = supervised.peer_kind_blocker(row["supervised"])
    if not rule and not blocker:
        return
    revision = rule["revision"] if rule else None
    try:
        if blocker:
            raise ConflictError(blocker, "Participant task and expected result must match")
        _active(store, conn, revision)
        _check(store, conn, row, rule)
        _require(rule["max_requests"] is None or _limit(conn, revision) + row["amount"] <= rule["max_requests"],
                 "POLICY_EXHAUSTED")
        if peer_id := rule["route"].get("peer_id"):
            # An ended participant grant never checks in again, so nothing may wait for it.
            _require(conn.execute("SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL",
                                  (peer_id,)).fetchone(), "WITHDRAWN")
        row["standing_revision"] = revision
        pending = conn.execute(
            """SELECT COALESCE(sum(json_extract(record,'$.amount')),0) FROM launches
               WHERE unresolved=1 AND attempt_id IS NULL AND json_extract(record,'$.state')='approved'
               AND json_extract(record,'$.standing_revision')=? AND json_extract(record,'$.expires_at_ms')>?""",
            (revision, store._now_ms()),
        ).fetchone()[0]
        if "capability_plan" in rule:
            from .capability import choose

            choose(store, conn, row, rule)
            offered_until = rule["expires_at_ms"]
        else:
            offered_until = supervised.prepare_approval(store, conn, row, pending=pending)
        active = conn.execute(
            """SELECT count(*) FROM launches WHERE unresolved=1 AND
            json_extract(record,'$.standing_revision')=? AND
            (attempt_id IS NOT NULL OR (json_extract(record,'$.state')='approved'
            AND json_extract(record,'$.expires_at_ms')>?))""",
            (revision, store._now_ms()),
        ).fetchone()[0]
        # A normal peer runs one at a time. Keep approved followers in the existing
        # ledger without reserving, claiming or releasing them until their turn.
        _require(active < rule["parallel"] or rule["task"] == owner.TASK, "CONCURRENCY_LIMIT")
        cutoff = min(row["expires_at_ms"], rule["expires_at_ms"], offered_until)
        _require(cutoff - store._now_ms() >= 1000, "LAUNCH_EXPIRED")
    except SwarmariumError as exc:
        for k in ("standing_revision", "binding", "choice", "route_until"):
            row.pop(k, None)
        row["policy"] = None
        waiting = exc.code in WAITING and "agent" in row["supervised"]["route"]
        decision = {
            "mode": "policy" if supervised.policy_only(row["supervised"]) else "manual",
            "decision": "waiting" if waiting else "exception",
            "reason": exc.code,
            "policy_revision": revision,
        }
        if decision == row["evaluation"]:
            return
        row["evaluation"] = decision
        ledger._save(store, conn, row, "requested", evaluation=row["evaluation"])
        return
    row["evaluation"] = {
        "mode": "policy",
        "decision": "authorized",
        "reason": "POLICY_MATCH",
        "policy_revision": revision,
    }
    ledger._save(
        store,
        conn,
        row,
        "approved",
        decision="approved",
        requested_until=row["expires_at_ms"],
        expires_at_ms=cutoff,
        authorization_until=cutoff,
    )


def worker_rule(store, revision, max_orders):
    validate_strict_int(revision, "revision", min_value=1)
    if max_orders is not None:
        validate_strict_int(max_orders, "max_orders", min_value=1)
    with store._transaction() as conn:
        rule = _active(store, conn, revision)
        _require("peer_id" not in rule["route"], "WRONG_ROUTE")
        _require("capability_plan" not in rule, "WRONG_RESEARCH_ROUTE")
        units = 2 if "t3" in rule["route"] else 1
        if max_orders is not None:
            _require(max_orders * units <= rule["max_requests"], "POLICY_EXHAUSTED")
        return rule


def created(store, conn, grant, actor, me, wo):
    """Called only in the transaction creating an ordinary order. Never enumerate old work."""
    rule = _latest(conn)
    if not (
        rule
        and rule.get("ordinary_intake")
        and rule["creator_grant_id"] == grant
        and _state(store, rule, rule["revision"]) == "active"
    ):
        return
    selected = dict(
        work_order_id=wo.work_order_id,
        version=wo.version,
        origin="recorded",
        input_sha256=supervised._sha(research.order_input(wo)),
        expected_result=owner.TASK,
    )
    one = rule["route"].get("agent", {}).get("text")
    if one and (
        one["input_sha256"] != selected["input_sha256"]
        or (ledger._exists(conn) and _limit(conn, rule["revision"]) > 0)
    ):
        return
    _attach(store, conn, rule, actor, me, new_order=selected)


def changes_requested(store, conn, order_id):
    """In the review transaction: an order created under a standing rule is revised under that same rule.

    The review stands whatever happens here. A refusal is recorded for the creator to see.
    """
    row = ledger.latest(conn, order_id)
    if not row or not row.get("supervised", {}).get("ordinary") or not supervised.revisable(row):
        return
    conn.execute("SAVEPOINT standing_revision")
    try:
        rule = _active(store, conn, row.get("standing_revision"))
        _require(rule.get("ordinary_intake"), "TASK_OUT_OF_SCOPE")
        actor, me = grants._grant(store, conn, rule["creator_grant_id"])
        wo = store._load_work_order(conn, order_id)
        review = research.requested_changes(conn, wo)
        selected = {k: v for k, v in row["supervised"]["selection"].items() if k != "review"}
        selected.update(version=wo.version, revision=review["revision"], review=review)
        launch = ledger._get(conn, _attach(store, conn, rule, actor, me, new_order=selected))
        _require(launch["evaluation"]["decision"] != "exception", launch["evaluation"]["reason"])
    except SwarmariumError as exc:
        conn.execute("ROLLBACK TO standing_revision")
        row["revision_blocked"] = exc.code
        ledger._put(conn, row)
    conn.execute("RELEASE standing_revision")


def _attach(store, conn, rule, actor, me, *, new_order=None):
    """Exactly one selection in the owner's transaction. Never lapse into manual launch."""
    selection = new_order or rule["selection"]
    wo = research.selected_order(store, conn, actor, selection, ordinary=rule["task"] == owner.TASK)
    spec = {
        "route": rule["route"],
        "result": rule["task"],
        "selection": selection,
        "input": research.order_input(wo),
        "input_sha256": selection["input_sha256"],
    }
    if "review" in selection:
        spec["input"] = owner.revised_input(spec["input"], selection["review"])
        spec["input_sha256"] = supervised._sha(spec["input"])
    if new_order:
        spec["ordinary"] = True
    if rule["task"] == owner.TASK:
        spec.update(expected_result=owner.TASK)
    if rule["task"] == lot_plan.TASK:
        spec.update(
            expected_result=rule["task"], input=wo.description, input_sha256=supervised._sha(wo.description)
        )
    if "capability_plan" in rule:
        spec["capability"] = rule["capability_plan"]["profile"]
    request = {
        "work_order_id": wo.work_order_id,
        "expected_version": selection["version"],
        "builder_id": rule["route"]["builder"],
        "model": rule["model"],
        "idempotency_key": f"existing-{rule['revision']}",
    }
    result = ledger.request_operation(
        store, conn, actor, rule["creator_grant_id"], me, "request_worker", request, supervised=spec
    )
    row = ledger._get(conn, result["launch_id"])
    evaluate(store, conn, row)
    if not new_order and "capability_plan" not in rule:
        _require(row["state"] == "approved", row["evaluation"]["reason"])
    return row["launch_id"]


def awaiting(conn, revision):
    latest = _latest(conn)
    return revision == (latest["revision"] if latest else 0) + 1


def view(store, conn, row, status):
    if "evaluation" not in row:
        return None
    result = supervised.projected_evaluation(row)
    revision = result["policy_revision"]
    state = _state(store, _latest(conn), revision)
    result.update(
        policy_state=state,
        order_version=row["request"]["expected_version"],
        input_sha256=row["supervised"]["input_sha256"],
    )
    launch = row["state"]
    reason = status["blocker_code"]
    if launch in {"requested", "approved"} and (blocker := supervised.peer_kind_blocker(row["supervised"])):
        result.update(decision="exception", reason=blocker, next="renew")
        return result
    policy_only = supervised.policy_only(row["supervised"])
    if launch in {"requested", "approved"} and (
        result["decision"] == "waiting" or (row.get("standing_revision") and reason in WAITING
                                            and "agent" in row["supervised"]["route"])
    ) and state == "active":
        result.update(reason=reason, next="wait")
        return result
    if row.get("decision") and not row.get("standing_revision") and not policy_only:
        denied = row["decision"] == "declined"
        result.update(
            mode="manual",
            decision="denied" if denied else "authorized",
            reason="DISPATCH_DECLINED" if denied else "DISPATCH_APPROVED",
        )
    if reason == "INTENT_CHANGED":
        reason = "STALE_INPUT"
    if launch == "expired" and state == "expired":
        reason = "POLICY_EXPIRED"
    if launch in {"held", "cancel_requested", "submitted"} or reason == "RECONCILE":
        if launch != "submitted":
            result.update(decision="invalidated", reason=reason or "RECONCILE")
        result.update(next="reconcile")
    elif launch == "closed":
        result.update(next="review" if status["review_state"] == "PENDING" else "none")
    elif (
        launch in {"expired", "cancelled"}
        or (launch == "approved" and reason not in ("PICKUP_PENDING", "QUEUED"))
        or (launch == "requested" and not policy_only and reason in {"VERSION_CONFLICT", "STALE_INPUT"})
    ):
        result.update(decision="invalidated", reason=reason or "REVOKED", next="renew")
    elif launch == "requested":
        result["next"] = "renew" if policy_only else "dispatch"
    else:
        result["next"] = "none" if launch == "declined" else "wait"
    return result
