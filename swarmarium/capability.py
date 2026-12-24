"""One pre-authorized public task, ordered candidates, and no rerouting of an admitted attempt."""

from . import capability_proof as proof
from . import launch_authority as ledger
from . import standing, supervised
from .models import ConflictError, SwarmariumError, hash_request

require = ledger._require


def route(row):
    base = row["supervised"]["route"]
    if not row.get("choice"):
        return base
    return base | {
        k: row["choice"]["worker"][k] for k in ("builder", "builder_member", "builder_device", "workspace")
    }


def check_intent(wo, row):
    from . import research

    spec = row["supervised"]
    profile = spec["capability"]
    proof.validate_profile(profile)
    if "selection" in spec:
        selected = spec["selection"]
        require(
            selected["work_order_id"] == wo.work_order_id
            and selected["version"] == row["request"]["expected_version"]
            and selected["input_sha256"] == spec["input_sha256"]
            and research.order_input(wo) == spec["input"],
            "STALE_INPUT",
        )
    else:
        require(wo.payload.get("supervised_v1") == hash_request(spec), "STALE_INPUT")
    require(
        spec["result"] == proof.TASK
        and "t3" not in spec["route"]
        and row["amount"] == 1
        and row["request"]["model"] == profile["model"]
        and wo.work_order_id == row["request"]["work_order_id"]
        and wo.created_by == row["requester"]
        and supervised._sha(spec["input"]) == spec["input_sha256"],
        "STALE_INPUT",
    )


def _verified(store, conn, row, rule, worker):
    plan = rule["capability_plan"]
    spec = plan["profile"]
    require(
        worker in plan["candidates"]
        and spec == row["supervised"]["capability"]
        and plan["input_sha256"] == row["supervised"]["input_sha256"],
        "PROFILE_MISMATCH",
    )
    require(worker["builder"] not in row.get("withdrawn", []), "WITHDRAWN")
    require(spec["simulation"] is True, "LIVE_PROOF_REQUIRED")
    revision, obs, consent = proof.latest(conn, worker["builder"])
    proof.verify_observation(obs, worker, spec, revision, store._now_ms())
    digest = hash_request(obs)
    require(
        consent == hash_request([digest, rule["revision"], plan["input_sha256"]]),
        "CONTRIBUTOR_OPT_IN_REQUIRED",
    )
    try:
        require(supervised.workspace_id(worker["path"]) == worker["workspace"], "WRONG_WORKSPACE")
    except OSError:
        raise ConflictError("WORKSPACE_UNAVAILABLE", "Private workspace unavailable") from None
    choice = {
        "worker": worker,
        "proof_revision": revision,
        "proof_sha256": digest,
        "expires_at_ms": obs["expires_ms"],
        "policy_revision": rule["revision"],
    }
    choice["pin"] = hash_request([row["digest"], rule["revision"], choice, plan])
    return choice


def check(store, conn, row, rule, caps, offer):
    choice = row["choice"]
    worker = choice["worker"]
    require(choice == _verified(store, conn, row, rule, worker), "STALE_PROOF")
    if not row["attempt_id"]:
        ledger.check_idle(conn, worker["builder"], store._now_ms())
        if "route_until" in row:
            require(row["route_until"] - store._now_ms() >= 1000, "STALE_PROOF")
    spec = row["supervised"]["capability"]
    require(
        caps["version"] == worker["version"]
        and caps["harness"] == worker["harness"]
        and caps["delivery"] == "pull",
        "ROUTE_MISMATCH",
    )
    require(
        caps["tools"] == spec["required"] and caps["simulators"] == ["offline"] and not caps["data"],
        "TOOL_DENIED",
    )
    require(caps["checks"] == [f"standing-{rule['revision']}", hash_request(spec)], "PROFILE_MISMATCH")
    require(
        offer["agents"] == [worker["builder"]]
        and offer["models"] == [spec["model"]]
        and offer["parallel"] == 1
        and offer["capacity"] == 1,
        "OFFER_OUT_OF_SCOPE",
    )


def choose(store, conn, row, rule):
    """Re-evaluate the immutable list only before admission. No provider side effect here."""
    require(row["attempt_id"] is None and row["state"] in ("requested", "approved"), "RECONCILE")
    now = store._now_ms()
    require(now < row["expires_at_ms"], "LAUNCH_EXPIRED")
    attempts = []
    for worker in rule["capability_plan"]["candidates"]:
        trial = row.copy()
        trial.pop("binding", None)
        trial.pop("route_until", None)
        try:
            choice = _verified(store, conn, trial, rule, worker)
            trial["choice"] = choice
            until = supervised.prepare_approval(store, conn, trial)
            session_end = conn.execute(
                "SELECT expires_at_ms FROM worker_sessions WHERE agent_id=?", (worker["builder"],)
            ).fetchone()[0]
            expiry = min(
                row["expires_at_ms"], rule["expires_at_ms"], choice["expires_at_ms"], until, session_end
            )
            require(expiry - store._now_ms() >= 1000, "STALE_PROOF")
        except SwarmariumError as exc:
            attempts.append(exc.code)
            continue
        row.update(choice=choice, binding=trial["binding"], policy=trial["policy"], route_until=expiry)
        return
    require(False, attempts[0] if attempts else "NO_PROOF")


def candidate_device(conn, row, device_id):
    rule = standing._latest(conn)
    return (
        rule is not None
        and rule["revision"] == row.get("standing_revision")
        and any(c["builder_device"] == device_id for c in rule["capability_plan"]["candidates"])
    )


def refresh(store, lid, device):
    """A controller may check an exact authorized order. The authority alone chooses a replacement."""
    with store._transaction(write=True) as conn:
        row = ledger._get(conn, lid)
        require(
            "capability" in row.get("supervised", {})
            and row["state"] == "approved"
            and not row["attempt_id"],
            "RECONCILE",
        )
        rule = standing._active(store, conn, row["standing_revision"])
        project = store._project_in_txn(conn)
        actor = store._device_in_txn(conn, device, row["installation_id"], project)
        require(candidate_device(conn, row, actor["device_id"]), "WRONG_DEVICE")
        try:
            supervised.prepare_approval(store, conn, row)
        except SwarmariumError:
            try:
                choose(store, conn, row, rule)
            except SwarmariumError as e:
                ledger._save(store, conn, row, "cancelled", stop_reason=e.code)
                return False
            ledger._save(store, conn, row, "approved", reselected=True)
        return route(row)["builder_device"] == actor["device_id"]


def _running(store, conn, device_key, lid, attempt):
    row = ledger._attempt(conn, lid, attempt)
    require(
        row["state"] == "running"
        and row.get("choice")
        and row.get("execution_ms")
        and row["turn_id"]
        and not row.get("tool_trace"),
        "NO_PROOF",
    )
    supervised.check_device(store, conn, row, device_key, "builder")
    ledger._runtime(store, conn, row)
    return row


def begin_read(store, device_key, lid, attempt, *, tool, operation, url):
    """Consume one step before a simulated read. Registry steps return a one-use receipt ID."""
    with store._transaction(write=True) as conn:
        row = _running(store, conn, device_key, lid, attempt)
        intents = row.get("read_intents", [])
        spec = row["supervised"]["capability"]
        request = {"tool": tool, "operation": operation, "url": url}
        require(spec["simulation"] is True and request == proof.step(spec, len(intents)), "TOOL_DENIED")
        intent = dict(request, at_ms=store._now_ms())
        if spec["format"] == proof.REGISTRY:
            import uuid

            require(len(intents) == len(row.get("read_receipts", [])), "UNCONFIRMED_READ")
            intent["call_id"] = uuid.uuid4().hex
        ledger._save(store, conn, row, "running", read_intents=[*intents, intent])
        return intent.get("call_id")


def finish_read(store, device_key, lid, attempt, record):
    """Commit one exact simulated response before permitting another registry operation."""
    with store._transaction(write=True) as conn:
        row = _running(store, conn, device_key, lid, attempt)
        spec = row["supervised"]["capability"]
        intents = row.get("read_intents", [])
        records = [*row.get("read_receipts", []), record]
        require(spec["format"] == proof.REGISTRY and len(intents) == len(records), "NO_PROOF")
        now = store._now_ms()
        proof.events(
            records,
            spec,
            binding=proof.operation_binding(row),
            earliest=row["execution_ms"],
            now=now,
            partial=True,
        )
        intents[-1]["completed_ms"] = now
        proof.check_intents(row, records)
        _, observed, _ = proof.latest(conn, ledger.builder_id(row))
        require(
            not any(
                record["id"] == p["id"] or record["call_id"] == p["call_id"] for p in observed["events"]
            ),
            "STALE_PROOF",
        )
        if len(records) == spec["operations"]:
            row.pop("read_receipts", None)
            trace = {"events": records, "turn": row["turn_id"], "at_ms": now}
            ledger._save(store, conn, row, "running", tool_trace=trace)
        else:
            ledger._save(store, conn, row, "running", read_receipts=records)


def record_trace(store, device_key, lid, attempt, records):
    """Host-only receipt channel, separate from a worker's result text. Simulation only."""
    with store._transaction(write=True) as conn:
        row = _running(store, conn, device_key, lid, attempt)
        now = store._now_ms()
        spec = row["supervised"]["capability"]
        require(spec["format"] != proof.REGISTRY, "INDIVIDUAL_RECEIPTS_REQUIRED")
        proof.events(
            records, spec, binding=proof.operation_binding(row), earliest=row["execution_ms"], now=now
        )
        proof.check_intents(row, records)
        _, observed, _ = proof.latest(conn, ledger.builder_id(row))
        require(
            not {r["id"] for r in records}.intersection(e["id"] for e in observed["events"]), "STALE_PROOF"
        )
        trace = {"events": records, "turn": row["turn_id"], "at_ms": now}
        ledger._save(store, conn, row, "running", tool_trace=trace)


def bind(row, data, evidence):
    text = evidence.get("text")
    require(
        row["state"] == "running"
        and row["turn_id"]
        and row["acknowledged_at_ms"]
        and set(evidence) == {"text", "digest"}
        and evidence["digest"] == row["choice"]["pin"]
        and data["artifact_ref"] == "inline:capability-report",
        "ARTIFACT_MISMATCH",
    )
    proof.validate_report(row, text)
    require(supervised._sha(text) == data["artifact_sha256"], "ARTIFACT_MISMATCH")
    row["artifact"] = text


def project(store, conn, row, status):
    if "agent" in row["supervised"]["route"]:
        from .owner_agent import capability
        return capability(store, row, status)
    if "capability" not in row["supervised"]:
        return None
    profile = row["supervised"]["capability"]
    choice = row.get("choice")
    version = row["evaluation"]["policy_revision"]
    reason = row.get("stop_reason") or status.get("blocker_code")
    if not choice:
        reason = row["evaluation"]["reason"]
    state = standing._state(store, standing._latest(conn), version)
    deadline = row.get("route_until")
    historical = row["state"] in {"closed", "submitted"}
    if version is not None and state != "active":
        reason = "POLICY_CHANGED"
    elif deadline and deadline <= store._now_ms():
        reason = "STALE_PROOF"
    elif choice and not historical:
        try:
            require(
                proof.latest(conn, choice["worker"]["builder"])[0] == choice["proof_revision"],
                "STALE_PROOF",
            )
        except SwarmariumError as e:
            reason = e.code
    qual, code, step = "unavailable", "WORKER_UNAVAILABLE", "select"
    if reason in {"NO_PROOF", "LIVE_PROOF_REQUIRED", "NO_POLICY"}:
        qual, code, step = "missing", "NO_PROOF", "qualify"
    elif reason == "STALE_PROOF":
        qual, code, step = "stale", "STALE_PROOF", "renew"
    elif reason in {
        "OFFER_EXPIRED",
        "WITHDRAWN",
        "PAUSED",
        "REVOKED",
        "POLICY_CHANGED",
        "POLICY_REVOKED",
        "POLICY_SUPERSEDED",
    }:
        qual, code, step = (
            "withdrawn",
            ("POLICY_CHANGED" if reason.startswith("POLICY") else "WITHDRAWN"),
            "renew",
        )
    elif reason in {"TOOL_DENIED", "CONTRIBUTOR_OPT_IN_REQUIRED", "ROUTE_DENIED", "CAPABILITY_UNAVAILABLE"}:
        qual, code = "denied", "TOOL_DENIED"
    elif reason in {
        "PROFILE_MISMATCH",
        "ROUTE_CHANGED",
        "CONFIGURATION_MISMATCH",
        "MODEL_MISMATCH",
        "ROUTE_MISMATCH",
        "WRONG_WORKSPACE",
    }:
        qual, code = (
            "mismatch",
            reason if reason in {"MODEL_MISMATCH", "ROUTE_MISMATCH"} else "CONFIGURATION_MISMATCH",
        )
    elif reason in {"PICKUP_PENDING", "IN_PROGRESS", "REVIEW_REQUIRED", None}:
        qual, code, step = "missing", "NO_PROOF", "wait"
    if row["state"] == "closed":
        step = "review" if status["review_state"] == "PENDING" else "none"
    elif row["attempt_id"]:
        step = "reconcile" if reason != "IN_PROGRESS" else "wait"
    elif row["state"] == "cancelled":
        step = "renew"
    return {
        "required": profile["required"],
        "demonstrated": ["simulation"] if choice else [],
        "unmet": profile["required"],
        "scope": profile["scope"],
        "qualification": qual,
        "reason": code,
        "next": step,
        "order_version": row["request"]["expected_version"],
        "policy_revision": version,
        "proof_revision": choice["proof_revision"] if choice else None,
        "expires_at_ms": deadline
        if deadline
        and deadline > store._now_ms()
        and state == "active"
        and reason in {"PICKUP_PENDING", "IN_PROGRESS", "REVIEW_REQUIRED", None}
        else None,
    }
