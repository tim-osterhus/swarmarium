"""Scoped contributor on the existing scoped gateway. SQLite only."""

import json
import uuid

from . import agent_review, budgets, lot_plan, standing, supervised, owner_agent as owner
from . import launch_authority as ledger
from . import scoped_grants as grants
from .capabilities import validate_capabilities
from .models import (
    SwarmariumError,
    canonical_json,
    hash_request,
    parse_strict_json_object,
    validate_sha256,
    validate_strict_int,
)

require = ledger._require
PROFILE = "peer-text-fixture-v1"
CHECKIN_MS = 5000


def _verifier(task, digest, pin=None):
    if task == owner.TASK:
        return hash_request([task, validate_sha256(pin), digest])
    # Keep the v1 planner binding valid, without letting it opt in to a different task.
    if task in agent_review.PROFILES:
        return hash_request([task, agent_review.profile(task), digest])
    return digest


def restrict_device(conn, grant, binding):
    """The owner compares the fingerprint and participant packet before approval."""
    require(
        isinstance(binding, dict)
        and set(binding)
        == {"workspace", "peer_token_sha256", "peer_task"}
        | ({"profile_sha256"} if binding.get("peer_task") == owner.TASK else set())
        and binding["peer_task"] in (lot_plan.TASK, owner.TASK, *agent_review.PROFILES)
        and set(json.loads(grant["permissions_json"])) == {"work:read", "work:claim", "work:submit"},
        "PEER_SCOPE",
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS participant_bindings (
      agent_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, verifier TEXT UNIQUE NOT NULL)""")
    conn.execute(
        "INSERT INTO participant_bindings VALUES (?,?,?)",
        (
            grant["agent_id"],
            validate_sha256(binding["workspace"]),
            _verifier(
                binding["peer_task"],
                validate_sha256(binding["peer_token_sha256"]),
                binding.get("profile_sha256"),
            ),
        ),
    )


def register(store, conn, route, verifier):
    """Local setup only. The device keeps the original secret and the workspace path."""
    grants._enabled(store, conn)
    project = store._project_in_txn(conn)
    actor, device = grants._actor(store, conn, route["builder"])
    require(
        set(actor.permissions) == {"work:read", "work:claim", "work:submit"},
        "DEDICATED_BUILDER_REQUIRED",
    )
    binding = store._participant_binding(conn, actor.actor_id)
    p = route.get("agent")
    pin = owner.profile(p) if p else None
    require(
        binding
        == (
            (route["workspace"], _verifier(route["peer_task"], verifier, pin))
            if "peer_task" in route
            else None
        ),
        "PEER_SCOPE",
    )
    now = store._now_ms()
    until = min(
        route["reset_at_ms"], device["agent_expires_at_ms"], p["proof_until_ms"] if p else route["reset_at_ms"]
    )
    grant_id = uuid.uuid4().hex
    if p:
        latest = standing._latest(conn)
        route["peer_revision"] = latest["revision"] + 1 if latest else 1
    me = {
        "profile": "participant",
        "active": True,
        "tools": ["me", "peer"],
        "installation_id": project["installation_id"],
        "project_id": project["project_id"],
        "actor_id": actor.actor_id,
        "device_id": device["device_id"],
        "member_id": device["member_id"],
        "window": grant_id,
        "issued_at_ms": now,
        "workspace": route["workspace"],
        "expires_at_ms": until,
        "model": supervised.local_model(route),
        "task": route.get("peer_task", supervised.RESULT),
        "revision": route.get("peer_revision", 1),
        "limit": 1,
        "slots": 1,
    }
    if p:
        me.update(profile_sha256=pin, limit=owner.limit(p, "max_requests"))
    store._reserve_enrollment_hashes(conn, validate_sha256(verifier))
    conn.execute(
        "INSERT INTO scoped_grants VALUES (?,?,?,?,NULL)",
        (grant_id, verifier, actor.token_hash, canonical_json(me)),
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS peer_consent (
        grant_id TEXT PRIMARY KEY REFERENCES scoped_grants, observation TEXT NOT NULL)""")
    return grant_id


def _identity(store, conn, route):
    actor, me = grants._grant(store, conn, route["peer_id"])
    require(
        me["profile"] == "participant"
        and me["actor_id"] == route["builder"]
        and me["device_id"] == route["builder_device"]
        and me["member_id"] == route["builder_member"]
        and me["workspace"] == route["workspace"]
        and me["window"] == route["peer_id"]
        and me["task"] == route.get("peer_task", supervised.RESULT)
        and me["model"] == supervised.local_model(route)
        and ("agent" not in route or me["profile_sha256"] == owner.profile(route["agent"])),
        "PEER_SCOPE",
    )
    return actor, me


def _qualification(store, conn, me):
    row = conn.execute(
        "SELECT observation FROM peer_consent WHERE grant_id=?", (me["window"],)
    ).fetchone()
    require(row, "PEER_CONSENT_REQUIRED")
    proof = json.loads(row[0])
    require(proof["at_ms"] <= store._now_ms() < proof["until_ms"], "STALE_QUALIFICATION")
    return proof


def _profile(me, proof):
    if me["task"] == owner.TASK:
        return validate_capabilities(
            dict(
                harness="configured-agent",
                version="1",
                delivery="pull",
                os="owner",
                tools=[],
                data=[],
                simulators=["offline"] if proof["probe"]["mode"] == "simulation" else [],
                checks=[f"standing-{me['revision']}", hash_request([me, proof])],
            )
        )
    planner = me["task"] == lot_plan.TASK
    review = me["task"] in agent_review.PROFILES
    return validate_capabilities(
        {
            "harness": "codex" if review else ("lot-planner" if planner else PROFILE),
            "version": "1",
            "delivery": "pull",
            "os": "local" if planner else "synthetic",
            "ram_mib": 1,
            "tools": [] if review else [me["task"]],
            "data": [],
            "simulators": [] if planner else ["offline"],
            "checks": ["standing-1", hash_request([me, proof])],
        }
    )


def _window(route):
    return {"pool": route["workspace"], "reset_at_ms": route["reset_at_ms"]}


def _offer(route, proof):
    return dict(
        _window(route),
        agents=[route["builder"]],
        unit="requests",
        parallel=1,
        models=[supervised.local_model(route)],
        capacity=(owner.limit(route["agent"], "max_requests") or budgets.UNLIMITED)
        if "agent" in route else 1,
        expires_at_ms=proof["until_ms"],
    )


def check(store, conn, rule, caps, offer):
    """Same transaction at standing selection, atomic claim and protected use.

    Presence is not checked. Only a live participant can poll, and a poll repeats this check.
    """
    route = rule["route"]
    _, me = _identity(store, conn, route)
    proof = _qualification(store, conn, me)
    require(
        "t3" not in route
        and rule["revision"] == me["revision"] == route.get("peer_revision", 1)
        and rule["task"] == me["task"]
        and rule["model"] == me["model"]
        and (me["limit"] is None or rule["max_requests"] <= me["limit"])
        and rule["parallel"] >= me["slots"]
        and (rule["selection"] is None or me["task"] in (lot_plan.TASK, owner.TASK))
        and "capability_plan" not in rule,
        "PEER_SCOPE",
    )
    if me["task"] in agent_review.PROFILES:
        require(route["review_profile"] == agent_review.profile(me["task"]), "PROFILE_MISMATCH")
        agent_review.check_probe(proof["probe"], me["task"])
    if me["task"] == owner.TASK:
        # The ledger separately requires the independent host witness for every protected use.
        require(store._now_ms() < route["agent"]["proof_until_ms"], "STALE_PROOF")
    require(caps == _profile(me, proof) and offer == _offer(route, proof), "PEER_SCOPE_CHANGED")


def _opt_in(store, conn, route, actor, me, proof, until):
    now = store._now_ms()
    require(
        isinstance(proof, dict) and set(proof) == {"model", "workspace", "at_ms", "until_ms", "probe"},
        "INVALID_QUALIFICATION",
    )
    start = validate_strict_int(proof["at_ms"], "at_ms", min_value=1)
    end = validate_strict_int(proof["until_ms"], "until_ms", min_value=1)
    # An offline host never qualifies real provider access.
    if me["task"] in agent_review.PROFILES:
        agent_review.check_probe(proof["probe"], me["task"])
    elif me["task"] == owner.TASK:
        require(
            proof["probe"] == {"profile": me["profile_sha256"], "mode": route["agent"]["mode"]},
            "PROFILE_MISMATCH",
        )
        owner.authorize(store, route["agent"])
    else:
        expected = (
            lot_plan.report(lot_plan.PROBE) if me["task"] == lot_plan.TASK else me["window"].upper()
        )
        require(proof["probe"] == expected, "PEER_SCOPE")
    require(
        proof["model"] == me["model"] and proof["workspace"] == route["workspace"],
        "PEER_SCOPE",
    )
    require(
        me.get("issued_at_ms", 1) <= start <= now < end <= until,
        "STALE_QUALIFICATION",
    )
    if conn.execute("SELECT 1 FROM peer_consent WHERE grant_id=?", (me["window"],)).fetchone():
        require(_qualification(store, conn, me) == proof, "CONSENT_CONFLICT")
        return {"state": "offered"}
    require(
        not store._has_session_directory(conn)
        or not conn.execute(
            "SELECT 1 FROM worker_sessions WHERE agent_id=?", (actor.actor_id,)
        ).fetchone(),
        "SESSION_CONFLICT",
    )
    budgets._device_action(store, conn, me, "offer", _offer(route, proof))
    store._publish_session(
        conn, store._project_in_txn(conn), actor, route["workspace"], _profile(me, proof), now
    )
    conn.execute("INSERT INTO peer_consent VALUES (?,?)", (me["window"], canonical_json(proof)))
    return {"state": "offered"}


def stop(store, conn, route, me, reason):
    """Terminal for this one-use consent. A new policy never revives it."""
    require(me["window"] == route["peer_id"], "PEER_SCOPE")
    if conn.execute("SELECT 1 FROM peer_consent WHERE grant_id=?", (me["window"],)).fetchone():
        conn.execute(
            "DELETE FROM worker_sessions WHERE agent_id=? AND session_id=?",
            (me["actor_id"], route["workspace"]),
        )
        supervised.stop_affected(store, conn, reason, grant_id=me["window"])
        budgets._device_action(store, conn, me, "withdraw", _window(route), reason=reason)
    conn.execute(
        "UPDATE scoped_grants SET revoked_ms=coalesce(revoked_ms,?) WHERE grant_id=?",
        (store._now_ms(), me["window"]),
    )


def _ticket(row):
    return {
        "attempt": row["attempt_id"],
        "order": row["request"]["work_order_id"],
        "version": row["request"]["expected_version"],
        "input_sha256": row["supervised"]["input_sha256"],
        "approval": row["digest"],
        "expected_result": row["supervised"]["expected_result"],
        # A renewed lease keeps the original ticket. The authority enforces the current end.
        "until_ms": row.get("ticket_until_ms", row["expires_at_ms"]),
    }


def _find(conn, route, attempt=None):
    if not ledger._exists(conn):
        return None
    query = "SELECT record FROM launches WHERE json_extract(record,'$.standing_revision')=?"
    params = (route.get("peer_revision", 1),)
    if "agent" in route:
        if attempt is not None:
            result = conn.execute(query + " AND attempt_id=?", (*params, attempt)).fetchone()
        else:
            result = conn.execute(query + " AND unresolved=1 ORDER BY rowid LIMIT 1", params).fetchone()
    else:
        result = conn.execute(query, params).fetchone()
    if not result:
        return None
    row = json.loads(result[0])
    require(
        row["supervised"]["route"] == route
        and row["evaluation"]["decision"] == "authorized"
        and not supervised.peer_kind_blocker(row["supervised"])
        and row["amount"] == 1,
        "PEER_SCOPE",
    )
    return row


def queued(conn, row):
    """A serial peer owns exactly the oldest unresolved policy assignment."""
    route = row["supervised"]["route"]
    if "agent" not in route or not row.get("standing_revision") or row["state"] != "approved":
        return False
    head = _find(conn, route)
    return bool(head and head["launch_id"] != row["launch_id"])


def _listener_key(store, conn, row):
    rule = standing._active(store, conn, row["standing_revision"])
    ledger._consent(store, conn, row)
    ledger._recorded_route(store, conn, row)
    _, me = _identity(store, conn, rule["route"])
    proof = _qualification(store, conn, me)
    key = hash_request([rule, me, proof, row["digest"], row["launch_id"]])
    return key, min(rule["expires_at_ms"], me["expires_at_ms"], proof["until_ms"], row["expires_at_ms"])


def _observe_listener(store, conn, row):
    _observe(store, conn, *_listener_key(store, conn, row))


def _observe(store, conn, key, cutoff):
    now = store._now_ms()
    conn.execute("""CREATE TABLE IF NOT EXISTS peer_listener (
        binding TEXT PRIMARY KEY, observed_ms INTEGER NOT NULL, until_ms INTEGER NOT NULL)""")
    conn.execute(
        "INSERT OR REPLACE INTO peer_listener VALUES (?,?,?)", (key, now, min(now + CHECKIN_MS, cutoff))
    )


def listener(store, conn, row):
    """A short-lived poll observation, never a claim or a receipt."""
    unknown = {"state": "unknown"}
    if (
        not row.get("standing_revision")
        or "agent" not in row["supervised"]["route"]
        or row["state"] not in {"approved", "connected", "hinting", "running"}
    ):
        return unknown
    try:
        key, cutoff = _listener_key(store, conn, row)
    except SwarmariumError:
        return unknown
    return _observed(store, conn, key, cutoff)


def _observed(store, conn, key, cutoff):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='peer_listener'").fetchone():
        return {"state": "unknown"}
    found = conn.execute(
        "SELECT observed_ms,until_ms FROM peer_listener WHERE binding=?", (key,)
    ).fetchone()
    if not found or not found[0] <= store._now_ms() < found[1] <= cutoff:
        return {"state": "unknown"}
    return dict(state="observed", observed_at_ms=found[0], expires_at_ms=found[1])


def _idle_key(me, proof):
    # A pre-selection observation cannot be presented as a check-in on a job.
    return hash_request(["idle", me, proof])


def waiting(store, *, peer_id):
    """Local operator only. Check the exact peer before selecting any order."""
    unknown = {"state": "unknown"}
    with store._transaction() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='supervised_route'").fetchone():
            return unknown
        route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
        if "agent" not in route or route["peer_id"] != peer_id:
            return unknown
        try:
            actor, me = _identity(store, conn, route)
            proof = _qualification(store, conn, me)
            supervised._roles(store, conn, route)
            cutoff = min(me["expires_at_ms"], proof["until_ms"])
            if not standing.awaiting(conn, me["revision"]):
                rule = standing._active(store, conn, me["revision"])
                require(rule["route"] == route and not _find(conn, route), "PEER_BUSY")
                cutoff = min(cutoff, rule["expires_at_ms"])
            owner.authorize(store, route["agent"])
            _, key, offer = budgets.active_offer(
                conn, actor, _window(route) | {"model": me["model"], "unit": "requests"}, store._now_ms()
            )
            require(offer == _offer(route, proof), "PEER_SCOPE_CHANGED")
            budgets.check_capacity(conn, key, offer, 1)
        except SwarmariumError:
            return unknown
        result = _observed(store, conn, _idle_key(me, proof), cutoff)
        if result["state"] == "observed":
            result["policy_revision"] = me["revision"]
        return result


def _poll(store, conn, row, grant_id, proof):
    if not row:
        return {"state": "idle"}
    if row["state"] == "approved":
        ledger._admit(store, conn, row["launch_id"], row["policy"], 1, True, peer_id=grant_id)
        row = ledger._get(conn, row["launch_id"])
        ledger._save(store, conn, row, "dispatching", dispatched=True)
        result = row["supervised"]["result"]
        thread = ("local-" if result == lot_plan.TASK else "fixture-") + row["attempt_id"]
        if result == owner.TASK:
            thread = row["supervised"]["route"]["agent"]["context_sha256"]
        if result in agent_review.PROFILES:
            thread = agent_review.check_probe(proof["probe"], result)
        ledger._save(store, conn, row, "connected", thread_id=thread)
    if row["state"] == "closed":
        return {"state": "closed", "receipt": row["submission"]}
    if row["state"] not in {"connected", "hinting"}:
        return {"state": "held"}
    ledger._runtime(store, conn, row)
    return {"state": "assigned", "ticket": _ticket(row)}


def _deliver(store, conn, row, actor, op, **data):
    return ledger.execution_operation(store, conn, actor, row["expected_me"], op, data)


def _pickup(store, conn, row, actor):
    if row["state"] == "connected":
        require(_deliver(store, conn, row, actor, "me") == row["expected_me"], "PROOF_MISMATCH")
        require(_deliver(store, conn, row, actor, "pickup") == {"messages": []}, "PROOF_MISMATCH")
        row = ledger._get(conn, row["launch_id"])
        require(row["identified"] and row["probed"], "PROOF_MISMATCH")
        ledger._save(store, conn, row, "ready", delivery_id=uuid.uuid4().hex)
        ledger._save(store, conn, row, "hinting", hint_intent=True)
    require(row["state"] == "hinting", "ALREADY_STARTED")
    return _deliver(store, conn, row, actor, "pickup")


_FIELDS = {
    "offer": {"proof"},
    "listen": set(),
    "progress": {"ticket"},
    "check": {"ticket"},
    "poll": set(),
    "pause": set(),
    "withdraw": set(),
    "pickup": {"ticket"},
    "observe": {"ticket", "delivery"},
    "ack": {"ticket", "delivery"},
    "start": {"ticket", "delivery"},
    "part": {"ticket", "index", "text"},
    "return": {"ticket", "text", "sha256"},
}


def _store_part(conn, attempt, data):
    """One piece of a result too large for a single request. Nothing is accepted before the return."""
    index = validate_strict_int(data["index"], "index", min_value=0)
    require(isinstance(data["text"], str) and data["text"], "ARTIFACT_MISMATCH")
    conn.execute("""CREATE TABLE IF NOT EXISTS peer_parts (
        attempt_id TEXT, part INTEGER, text TEXT NOT NULL, PRIMARY KEY(attempt_id,part))""")
    conn.execute("INSERT OR REPLACE INTO peer_parts VALUES (?,?,?)", (attempt, index, data["text"]))
    return {"state": "stored", "index": index}


def _join_parts(conn, attempt, count):
    """The exact text and receipt that a small return would have carried in its body."""
    validate_strict_int(count, "parts", min_value=1)
    exists = conn.execute("SELECT 1 FROM sqlite_schema WHERE name='peer_parts'").fetchone()
    rows = exists and conn.execute(
        "SELECT part,text FROM peer_parts WHERE attempt_id=? AND part<? ORDER BY part", (attempt, count)
    ).fetchall()
    require(rows and [r[0] for r in rows] == list(range(count)), "PARTS_MISSING")
    try:
        body = parse_strict_json_object("".join(r[1] for r in rows))
    except ValueError:
        body = {}
    require(set(body) == {"text", "receipt"}, "ARTIFACT_MISMATCH")
    return body


def action(store, conn, grant_id, actor, me, data):
    """The scoped gateway holds one write transaction for each call."""
    require(isinstance(data, dict) and isinstance(data.get("action"), str), "INVALID_FIELDS")
    op = data["action"]
    review = me["task"] in agent_review.PROFILES
    normal = me["task"] == owner.TASK
    if op in {"listen", "check", "progress", "part"}:
        require(normal, "WRONG_TASK")
    fields = _FIELDS.get(op, set())
    if op == "return" and normal and "parts" in data:
        fields = {"ticket", "parts", "sha256"}
    elif op == "return" and (review or normal):
        fields = fields | {"receipt"}
    require(op in _FIELDS and set(data) == fields | {"action", "scope"}, "INVALID_FIELDS")
    require(data["scope"] == hash_request(me), "PEER_SCOPE")
    route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
    require(route.get("peer_id") == grant_id and _identity(store, conn, route)[1] == me, "PEER_SCOPE")
    if op in {"pause", "withdraw"}:
        stop(store, conn, route, me, "PAUSED" if op == "pause" else "WITHDRAWN")
        return {"state": "stopped"}
    # A named selection needs an existing offer. No work may be released before policy installation.
    if normal and op in {"listen", "check", "progress"}:
        proof = _qualification(store, conn, me)
        owner.authorize(store, route["agent"])
        store._publish_session(
            conn,
            store._project_in_txn(conn),
            actor,
            route["workspace"],
            _profile(me, proof),
            store._now_ms(),
        )
    if me["task"] in (lot_plan.TASK, owner.TASK) and standing.awaiting(conn, me["revision"]):
        supervised._roles(store, conn, route)
        if op == "offer":
            return _opt_in(store, conn, route, actor, me, data["proof"], me["expires_at_ms"])
        proof = _qualification(store, conn, me)
        require(op in {"listen", "poll"}, "POLICY_MISSING")
        if op == "listen":
            _observe(store, conn, _idle_key(me, proof), min(me["expires_at_ms"], proof["until_ms"]))
        return {"state": "idle"}
    rule = standing._active(store, conn, me["revision"])
    require(rule["route"] == route, "ROUTE_CHANGED")
    supervised._roles(store, conn, route)
    if op == "offer":
        # The rule is the owner's own, renewable lease. Same-owner consent may outlast it.
        same = normal and owner.scope(route["agent"]) == "owner"
        until = me["expires_at_ms"] if same else rule["expires_at_ms"]
        return _opt_in(store, conn, route, actor, me, data["proof"], until)
    proof = _qualification(store, conn, me)
    if op == "listen":
        standing.authorize_waiting(store, conn, rule)
    ticket = data.get("ticket")
    row = _find(conn, route, ticket.get("attempt") if isinstance(ticket, dict) else None)
    if op == "listen":
        if not row:
            _observe(store, conn, _idle_key(me, proof), min(rule["expires_at_ms"], proof["until_ms"]))
        if row and row["state"] in {"approved", "connected", "hinting"}:
            _observe_listener(store, conn, row)
        return {"state": "available" if row else "idle"}
    if op == "poll":
        if (
            normal
            and row
            and conn.execute("SELECT 1 FROM sqlite_schema WHERE name='peer_listener'").fetchone()
        ):
            conn.execute("DELETE FROM peer_listener WHERE binding=?", (_idle_key(me, proof),))
        return _poll(store, conn, row, grant_id, proof)
    require(
        row and row["attempt_id"] and canonical_json(data["ticket"]) == canonical_json(_ticket(row)),
        "WRONG_ATTEMPT",
    )
    limits = {"limit": rule["max_requests"]} if normal else {}
    if op == "return" and row["state"] == "held" and row.get("stop_reason") == "MODEL_REROUTED":
        return {"state": "held", "reason": "MODEL_REROUTED"}
    if op == "part" and row["state"] in {"closed", "held"}:
        return {"state": "stored", "index": data["index"]}  # Replay before a repeated return.
    if "parts" in data and row["state"] == "closed":
        require(data["sha256"] == row["submission"]["artifact_sha256"], "ARTIFACT_MISMATCH")
        return {"state": "closed", "receipt": row["submission"], **limits}
    if op == "return" and row["state"] == "closed":
        if normal:
            require(
                canonical_json(data["receipt"]) == canonical_json(row["owner_receipt"]),
                "ARTIFACT_MISMATCH",
            )
        if review:
            require(
                canonical_json(data["receipt"]) == canonical_json(row["review_receipt"]),
                "ARTIFACT_MISMATCH",
            )
        require(
            data["text"] == row["artifact"] and data["sha256"] == row["submission"]["artifact_sha256"],
            "ARTIFACT_MISMATCH",
        )
        return {"state": "closed", "receipt": row["submission"], **limits}
    ledger._runtime(store, conn, row)
    if op in {"check", "progress"}:
        _observe_listener(store, conn, row)
        require(row["state"] == "running", "NOT_READY")
        if not row.get("start_confirmed"):
            row["start_confirmed"] = True  # The participant has its start reply. Never replay it again.
            ledger._put(conn, row)
        if op == "progress":
            ledger._save(store, conn, row, "running", progress_count=row.get("progress_count", 0) + 1)
        return {"state": "running"}
    if op == "pickup":
        return _pickup(store, conn, row, actor)
    if op == "part":
        require(row["state"] == "running", "NOT_READY")
        return _store_part(conn, row["attempt_id"], data)
    if op == "return":
        if "parts" in data:
            data = dict(data, **_join_parts(conn, row["attempt_id"], data["parts"]))
        require(
            row["state"] == "running"
            and isinstance(data["text"], str)
            and data["text"].strip(),
            "ARTIFACT_MISMATCH",
        )
        if normal:
            row.update(return_ms=store._now_ms(), owner_receipt=data["receipt"])
            try:
                owner.validate_receipt(row, data["text"])
            except SwarmariumError as exc:
                if exc.code != "MODEL_REROUTED":
                    raise
                # Commit the hold. The answer stays with the participant and the unit stays reserved.
                ledger._revoke(store, conn, row)
                row.pop("owner_receipt")
                ledger._save(store, conn, row, "held", uncertain=True, stop_reason=exc.code,
                             observed_settings=data["receipt"]["settings"])
                return {"state": "held", "reason": exc.code}
            owner.authorize(store, route["agent"], receipt=row["owner_receipt"])
            ledger._save(store, conn, row, "running", owner_verified=True)
        evidence = {"text": data["text"], "digest": row["digest"]}
        if review:
            evidence["receipt"] = data["receipt"]
        receipt = _deliver(
            store,
            conn,
            row,
            actor,
            "submit_work_order",
            work_order_id=row["request"]["work_order_id"],
            expected_version=row["version"],
            fence_token=row["fence_token"],
            artifact_ref=supervised._ref(row),
            artifact_sha256=data["sha256"],
            test_evidence=evidence,
            idempotency_key=row["attempt_id"],
        )
        ledger._finish(store, conn, ledger._get(conn, row["launch_id"]), 1)
        if "parts" in data:
            conn.execute("DELETE FROM peer_parts WHERE attempt_id=?", (row["attempt_id"],))
        return {"state": "closed", "receipt": receipt, **limits}
    if op == "start" and normal and row["state"] == "running" and not row.get("start_confirmed"):
        # The start reply was lost. Nothing runs before the first check, so repeat the same reply.
        require(row["delivery_id"] == data["delivery"], "NOT_READY")
        return {"state": "start", "ticket": _ticket(row), "context": owner.context(row)}
    require(row["state"] == "hinting" and row["delivery_id"] == data["delivery"], "NOT_READY")
    if op == "start":
        require(row["acknowledged_at_ms"] is not None and row["turn_id"] is None, "ALREADY_STARTED")
        request_id = str(uuid.uuid4()) if review else uuid.uuid4().hex
        if normal:
            row["execution_ms"] = store._now_ms()
        ledger._save(store, conn, row, "running", turn_id=request_id)
        reply = {"state": "start", "ticket": _ticket(row)}
        if normal:
            reply["context"] = owner.context(row)
        if review:
            reply["request_id"] = request_id
        return reply
    receipt = _deliver(
        store,
        conn,
        row,
        actor,
        "record_receipt",
        message_id=data["delivery"],
        stage="OBSERVED" if op == "observe" else "ACKNOWLEDGED",
    )
    if op == "observe":
        return receipt
    return _deliver(
        store, conn, row, actor, "get_work_order", work_order_id=row["request"]["work_order_id"]
    )
