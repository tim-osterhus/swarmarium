"""Owner-selected environments. This module never starts a provider or rewrites host settings."""

from copy import deepcopy
from datetime import UTC, datetime, date
from hashlib import sha256
from urllib.parse import urlsplit

from . import budgets, launch_authority as ledger, research
from .models import canonical_json, hash_request, validate_sha256, validate_strict_int

TASK = "owner-agent-v1"
# These are distinct evidence origins. Never translate Playwright into native control.
INTERACTIVE = frozenset({"browser_control", "playwright", "playwright_interactive"})
RESEARCH_TOOLS = INTERACTIVE | {"live_search"}
LIMITS = frozenset({"max_input_bytes", "max_output_bytes", "max_requests", "max_seconds"})
require = ledger._require


def limit(p, name):
    """The only reader of a profile limit. None means the owner set no such limit."""
    require(name in LIMITS, "PROFILE_MISMATCH")
    return p.get(name)


def profile(p):
    """Compared at owner setup, device pairing and every protected operation."""
    require(
        isinstance(p, dict)
        and set(p) - {"research", "text"} - LIMITS
        == {
            "installation_id",
            "project_id",
            "creator_member",
            "builder_member",
            "request_owner",
            "worker_owner",
            "context_sha256",
            "configuration_sha256",
            "proof_sha256",
            "proof_until_ms",
            "model",
            "harness",
            "mode",
            "required",
        },
        "PROFILE_MISMATCH",
    )
    for k in (
        "installation_id",
        "project_id",
        "creator_member",
        "builder_member",
        "request_owner",
        "worker_owner",
        "harness",
    ):
        require(isinstance(p[k], str) and p[k].strip(), "PROFILE_MISMATCH")
    for k in ("context_sha256", "configuration_sha256", "proof_sha256"):
        validate_sha256(p[k])
    for k in ("proof_until_ms", *sorted(LIMITS.intersection(p))):
        validate_strict_int(p[k], k, min_value=1)
    budgets._label(p["model"])
    require(
        p["mode"] in ("simulation", "configured")
        and isinstance(p["required"], list)
        and all(isinstance(s, str) and s.strip() for s in p["required"])
        and len(set(p["required"])) == len(p["required"]),
        "PROFILE_MISMATCH",
    )
    if "text" in p or p["harness"] == "isolated-text-v1":
        from .text_policy import validate

        require(limit(p, "max_requests") == 1, "PROFILE_MISMATCH")
        validate(p)
    if "research" in p:
        spec, required = p["research"], set(p["required"])
        require(
            isinstance(spec, dict)
            and set(spec) <= {"min_hosts", "min_records_same_host", "query_kinds"}
            and required & RESEARCH_TOOLS,
            "PROFILE_MISMATCH",
        )
        validate_strict_int(spec.get("min_hosts", 1), "min_hosts", min_value=1)
        records = validate_strict_int(
            spec.get("min_records_same_host", 0), "min_records_same_host", min_value=0
        )
        kinds = spec.get("query_kinds", [])
        require(
            isinstance(kinds, list)
            and all(isinstance(k, str) and k.strip() for k in kinds)
            and len(set(kinds)) == len(kinds)
            and (not kinds or "live_search" in required)
            and (not records or required & INTERACTIVE),
            "PROFILE_MISMATCH",
        )
    return hash_request(p)


def scope(p):
    return "owner" if p["request_owner"] == p["worker_owner"] else "project"


def project_binding(p):
    """Scope attested independently by the local project runner and authority."""
    require(scope(p) == "project", "PROJECT_BOUNDARY")
    return dict(
        installation_id=p["installation_id"],
        project_id=p["project_id"],
        request_owner=p["request_owner"],
        worker_owner=p["worker_owner"],
        profile=profile(p),
    )


def authorize(store, p, *, receipt=None):
    """Independent local verifier supplied by the project operator, never from a gateway request."""
    require(store._now_ms() < p["proof_until_ms"], "STALE_PROOF")
    witness = getattr(store, "owner_witness", None)
    require(callable(witness), "NO_PROOF")
    require(attested(store, p, receipt), "HOST_CONTROL_UNPROVEN")
    require(store._now_ms() < p["proof_until_ms"], "STALE_PROOF")


def attested(store, p, receipt=None):
    """Whether the independent local witness confirms this exact host and receipt."""
    # The witness independently resolves authenticated owner membership and a demonstrated
    # host configuration. Shared execution additionally requires both enforced directions.
    expected = dict(
        profile=profile(p),
        scope=scope(p),
        mode=p["mode"],
        boundary="reciprocal" if scope(p) == "project" else "owner",
        receipt=hash_request(receipt) if receipt is not None else None,
    )
    if scope(p) == "project":
        expected["project_binding"] = project_binding(p)
    if "research" in p:
        # The independent witness confirms these origins against host proof at
        # readiness and the actual run trace at return, never from tool labels alone.
        expected["research_tools"] = sorted(RESEARCH_TOOLS.intersection(p["required"]))
    try:
        accepted = store.owner_witness(deepcopy(p), deepcopy(receipt))
    except Exception:  # Unavailable host, including a retired profile. Never expose adapter errors.
        accepted = None
    return accepted == expected


def context(row):
    spec = row["supervised"]
    p = spec["route"]["agent"]
    return dict(
        profile=profile(p),
        project_id=row["project_id"],
        installation_id=row["installation_id"],
        order=row["request"]["work_order_id"],
        version=row["request"]["expected_version"],
        digest=row["digest"],
        input_sha256=spec["input_sha256"],
        policy=row["standing_revision"],
        attempt=row["attempt_id"],
        request=row["turn_id"],
        context_sha256=p["context_sha256"],
    )


def revised_input(original, review):
    """The unchanged original bytes followed by what the reviewer asked for."""
    return (original + f"\n\nChanges requested for submission revision {review['revision']} "
            f"(artifact {review['artifact_sha256']}):\n" + (review["notes"] or "No notes were recorded."))


def intent(wo, row):
    s = row["supervised"]
    p = s["route"]["agent"]
    sel = s["selection"]
    original = research.order_input(wo)
    text = revised_input(original, sel["review"]) if "review" in sel else original
    require(
        sel["work_order_id"] == wo.work_order_id == row["request"]["work_order_id"]
        and row["request"]["expected_version"] == sel["version"] >= 1
        and row["request"]["model"] == p["model"]
        and row["amount"] == 1
        and wo.created_by == row["requester"]
        and text == s["input"]
        and s["input_sha256"] == sha256(text.encode()).hexdigest()
        and sel["input_sha256"] == sha256(original.encode()).hexdigest()
        and sel["expected_result"] == s["result"] == s["expected_result"] == TASK,
        "STALE_INPUT",
    )


def project_guard(bound, request):
    """Adapters must enforce the same assignment on every direct and nested project operation."""
    require(
        isinstance(request, dict)
        and set(request) == {"context", "action", "children"}
        and canonical_json(request["context"]) == canonical_json(bound)
        and request["action"] in ("read_assignment", "return_result", "tool", "delegate")
        and isinstance(request["children"], list),
        "PROJECT_BOUNDARY",
    )
    for child in request["children"]:
        project_guard(bound, child)


def check_settings(p, settings):
    """Observed effort is recorded, never judged. A different model is not the approved route."""
    require(
        isinstance(settings, dict)
        and set(settings) - {"rerouted"} == {"model", "reasoning_effort"}
        and all(settings[k] is None or (isinstance(settings[k], str) and settings[k].strip())
                for k in ("model", "reasoning_effort")),
        "RECEIPT_MISMATCH",
    )
    moves = settings.get("rerouted", [])
    require(
        isinstance(moves, list)
        and all(
            isinstance(m, dict)
            and set(m) == {"from", "to", "reason"}
            and all(v is None or isinstance(v, str) for v in m.values())
            for m in moves
        ),
        "RECEIPT_MISMATCH",
    )
    require(not moves and settings["model"] in (None, p["model"]), "MODEL_REROUTED",
            "The turn ran on a different model than the approved route")


def validate_receipt(row, text):
    p = row["supervised"]["route"]["agent"]
    require(isinstance(text, str) and text.strip(), "ARTIFACT_MISMATCH")
    r = row.get("owner_receipt")
    from .supervised import _sha

    require(
        isinstance(r, dict)
        and set(r) - ({"settings", "unreturned"} if "text" not in p else set())
        == ({"context", "mode", "complete", "output_sha256", "actions", "run"}
            | ({"text_meter"} if "text" in p else set()))
        and canonical_json(r["context"]) == canonical_json(context(row))
        and r["mode"] == p["mode"]
        and r["complete"] is True
        and isinstance(r["run"], str)
        and r["run"].strip()
        and r["output_sha256"] == _sha(text)
        and isinstance(r["actions"], list),
        "RECEIPT_MISMATCH",
    )
    if "settings" in r:
        check_settings(p, r["settings"])
    if "unreturned" in r:
        kinds = r["unreturned"]
        require(
            isinstance(kinds, list) and kinds and all(k in ("attachments", "questions") for k in kinds)
            and len(set(kinds)) == len(kinds),
            "RECEIPT_MISMATCH",
        )
    if "text" in p:
        from .text_policy import verify

        verify(p, r, text)
    ids, used = set(), set()
    research_scope = p.get("research")
    origins = RESEARCH_TOOLS.intersection(p["required"]) if research_scope is not None else set()
    hosts, queries, records = set(), {}, {}
    for a in r["actions"]:
        require(
            isinstance(a, dict)
            and (
                set(a) == {"id", "tool", "at_ms", "source"}
                or (
                    research_scope is not None
                    and set(a) == {"id", "tool", "at_ms", "source", "observation"}
                )
            )
            and isinstance(a["id"], str)
            and a["id"]
            and a["id"] not in ids
            and isinstance(a["tool"], str)
            and a["tool"]
            and type(a["at_ms"]) is int
            and row["execution_ms"] <= a["at_ms"] <= row["return_ms"],
            "TOOL_EVIDENCE_REQUIRED",
        )
        ids.add(a["id"])
        tool = a["tool"]
        if tool not in origins:
            used.add(tool)
        if a["source"] is not None or tool in origins or tool in ("live_search", "browser_control"):
            source = a["source"]
            require(
                isinstance(source, dict)
                and set(source) == {"url", "dated", "sha256", "kind"}
                and source["kind"] == ("live" if p["mode"] == "configured" else "simulation")
                and isinstance(source["url"], str)
                and isinstance(source["dated"], str),
                "INVALID_CITATION",
            )
            try:
                url = urlsplit(source["url"])
                day = date.fromisoformat(source["dated"])
                require(
                    url.scheme in ("http", "https")
                    and url.hostname
                    and url.username is None
                    and day <= datetime.fromtimestamp(a["at_ms"] / 1000, UTC).date(),
                    "INVALID_CITATION",
                )
            except ValueError:
                require(False, "INVALID_CITATION")
            validate_sha256(source["sha256"])
            if tool in origins and "observation" in a:
                observation = a["observation"]
                require(isinstance(observation, dict), "INVALID_OBSERVATION")
                host = url.hostname.rstrip(".").lower()
                require(host, "INVALID_CITATION")
                if tool in INTERACTIVE:
                    require(
                        set(observation) == {"record_sha256", "interaction_sha256"},
                        "INVALID_OBSERVATION",
                    )
                    validate_sha256(observation["interaction_sha256"])
                    # A result URL can represent several independent registry records.
                    records.setdefault((tool, host), set()).add(
                        validate_sha256(observation["record_sha256"])
                    )
                else:
                    require(
                        set(observation) in ({"query_sha256"}, {"query_sha256", "query_kind"}),
                        "INVALID_OBSERVATION",
                    )
                    query = validate_sha256(observation["query_sha256"])
                    if "query_kind" in observation:
                        kind = observation["query_kind"]
                        require(
                            isinstance(kind, str)
                            and kind.strip()
                            and queries.setdefault(query, kind) == kind,
                            "INVALID_OBSERVATION",
                        )
                used.add(tool)
                hosts.add(host)
        require("observation" not in a or tool in origins, "INVALID_OBSERVATION")
    require(set(p["required"]) <= used, "TOOL_EVIDENCE_REQUIRED")
    if research_scope is not None:
        require(
            len(hosts) >= research_scope.get("min_hosts", 1)
            and max(map(len, records.values()), default=0)
            >= research_scope.get("min_records_same_host", 0)
            and set(research_scope.get("query_kinds", [])) <= set(queries.values()),
            "RESEARCH_COVERAGE",
        )
    return text


def observed(row):
    """What the host reported about the turn, for the reviewer and the creator. Never an artifact change."""
    receipt = row.get("owner_receipt") or {"settings": row.get("observed_settings")}
    seen = {k: receipt[k] for k in ("settings", "unreturned") if receipt.get(k)}
    most = limit(row["supervised"]["route"]["agent"], "max_output_bytes")
    size = len((row.get("artifact") or "").encode())
    if most is not None and size > most:
        seen["output_over_limit"] = {"limit": most, "bytes": size}
    return seen


def execution(row):
    s = row["supervised"]
    p = s["route"]["agent"]
    return dict(
        **observed(row),
        **({"revision_blocked": row["revision_blocked"]} if "revision_blocked" in row else {}),
        task=TASK,
        intake="create_work_order"
        if s.get("ordinary")
        else ("exact_selection" if "selection" in s else "supervised_intake"),
        mode=p["mode"],
        scope=scope(p),
        progress_count=row.get("progress_count", 0),
        provider_verified=p["mode"] == "configured"
        and row["state"] == "closed"
        and row.get("owner_verified") is True,
    )


def capability(store, row, status):
    p = row["supervised"]["route"]["agent"]
    valid = store._now_ms() < p["proof_until_ms"] and status["blocker_code"] in {
        "PICKUP_PENDING",
        "QUEUED",
        "IN_PROGRESS",
        "REVIEW_REQUIRED",
        None,
    }
    # Readers can inspect evidence without holding the execution callback.
    # Only the authority writes an observation after live host authorization.
    observed = status.get("listener", {}).get("state") == "observed"
    historical = row["state"] == "closed" and row.get("owner_verified") is True
    if row["state"] == "closed" and not historical:
        valid = False
    confirmed = bool(p["required"]) and valid and p["mode"] == "configured" and (observed or historical)
    if valid and not p["required"]:
        # Nothing was asked for, so nothing was demonstrated. Never report that as verified tools.
        qualification, reason, step = "not_required", "NO_REQUIREMENT", "wait"
    elif confirmed:
        qualification, reason, step = "verified", "QUALIFIED", "wait"
    else:
        qualification, reason = ("missing", "NO_PROOF") if valid else ("unavailable", "WORKER_UNAVAILABLE")
        step = "qualify"
    return dict(
        required=p["required"],
        demonstrated=p["required"]
        if confirmed
        else (["simulation"] if p["mode"] == "simulation" and qualification != "not_required" else []),
        unmet=[] if confirmed else p["required"],
        scope=scope(p),
        qualification=qualification,
        reason=reason,
        next=step,
        order_version=row["request"]["expected_version"],
        policy_revision=row.get("standing_revision"),
        proof_revision=1 if valid else None,
        expires_at_ms=p["proof_until_ms"] if valid else None,
    )
