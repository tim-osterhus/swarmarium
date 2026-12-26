"""What a creator connector asks of registered projects, without any MCP package.

The JSON file at SWARM_CREATOR_CONFIG names the projects and, for each, the one creator to act
as. The file is read again on every call. Errors carry a short code only, never a path, a token
or a hub message. `swarm.creator_mcp` offers this to MCP clients. See compat/creator/README.md.

Whoever reaches the connector acts as that creator, so it must be nobody's personal one. On every
call the hub has to confirm that, and any other answer is a refusal.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from .loopback import NotDelivered
from .protocol import Denied, NotFound, OrderSpec, canonical, check_id, sha256_hex

CONFIG_ENV = "SWARM_CREATOR_CONFIG"
PAYLOAD = "payload.json"
EARLIER, EARLIER_RESULT = "follow_up.json", "follow_up_result"  # inputs of a follow-up
DEFAULT_KIND = "task"  # as in swarm.creator
PAGE_SIZE = 100  # events in one connector answer

# Lines at the very start of a description that say more about the order. They work in clients
# that send nothing but text. They ask, and the hub decides whether this creator may.
_FOLLOW_UP = re.compile(r"Follow-up to: *(\S+) +version +([1-9][0-9]{0,17})\s*", re.IGNORECASE)
_ROUTE = re.compile(r"Route to agents?:(.*)", re.IGNORECASE)

# Statuses that will not move on without a person.
BLOCKERS = {
    "uncertain": "outcome_unknown",
    "withheld": "result_not_delivered",
    "failed": "attempt_failed",
    "changes": "changes_requested",
    "cancelled": "cancelled",
}


class Refused(Exception):
    """The message is a code that is safe to show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Config:
    project: str
    actor: str
    endpoint: Path
    token_file: Path
    kind: str = DEFAULT_KIND
    expires_at_ms: int | None = None  # None: no end

    def check_live(self) -> None:
        if self.expires_at_ms is not None and time.time() * 1000 >= self.expires_at_ms:
            raise Refused("expired")


@dataclass(frozen=True)
class _Session:
    config: _Config
    client: Any
    principal: str


# What the connector calls


def names() -> list[str]:
    """Every registered project. The connector then asks `me` which of them are usable."""
    return list(_guard(_load))


def call(project: str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    action = _METHODS.get(method)
    if action is None:
        raise Refused("unsupported")

    def run():
        session = _connect(project)
        answer = action(session, **params)
        session.config.check_live()
        return answer

    return _guard(run)


def _guard(action: Any) -> Any:
    try:
        return action()
    except Refused as error:
        code = error.code
    except Exception as error:
        # `code` is the stable part of a SwarmError or LoopbackError. Its text may say more.
        code = getattr(error, "code", None)
        if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,40}", code):
            code = "unavailable"
    raise Refused(code)  # out here, so the original error is not attached


# Configuration and identity


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise Refused("bad_config")
    return dict(pairs)


def _load() -> dict[str, _Config]:
    """By name. The file is one project's object, or {"projects": [...]} with any number."""
    location = os.environ.get(CONFIG_ENV)
    if not location:
        raise Refused("bad_config")
    path = Path(location)
    try:
        body = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique)
    except (OSError, ValueError):
        raise Refused("bad_config") from None
    entries = [body]
    if type(body) is dict and body.keys() == {"projects"}:
        entries = body["projects"]
        if type(entries) is not list:
            raise Refused("bad_config")
    configs = [_config(entry, path.parent) for entry in entries]
    return _unique([(config.project, config) for config in configs])


def _config(entry: Any, folder: Path) -> _Config:
    if type(entry) is not dict:
        raise Refused("bad_config")
    # A name that is not known is refused, because it may be a misspelled limit.
    required = {"project", "actor", "endpoint", "token_file"}
    if not required <= entry.keys() <= _Config.__dataclass_fields__.keys():
        raise Refused("bad_config")
    body = {"kind": DEFAULT_KIND, "expires_at_ms": None, **entry}
    for name in ("project", "actor", "kind"):
        check_id(body[name], name)
    for name in ("endpoint", "token_file"):
        if type(body[name]) is not str or not body[name]:
            raise Refused("bad_config")
        body[name] = folder / body[name]
    expires = body["expires_at_ms"]
    if expires is not None and (type(expires) is not int or expires <= 0):
        raise Refused("bad_config")
    return _Config(**body)


def _connect(project: str) -> _Session:
    from .project_port import ProjectClient

    config = _load().get(project)
    if config is None:
        raise Refused("unknown_project")
    config.check_live()
    token = config.token_file.read_text("utf-8-sig").strip()
    client = ProjectClient(config.endpoint, token, project=config.project)
    try:
        # Never `me`, also not if the hub is too old for this question. `me` would accept a
        # person's own creator, and orders from here would then count as that person's own work.
        actor = client.connector_identity()
    except Denied as error:
        if error.code != "role_required":
            raise
        raise Refused("not_only_creator")
    if actor.actor_id != config.actor:
        raise Refused("wrong_actor")
    if set(actor.roles) != {"creator"}:
        raise Refused("not_only_creator")
    config.check_live()  # the hub may have taken a while to answer
    return _Session(config, client, actor.principal)


# Actions


def _me(session: _Session) -> dict[str, Any]:
    config = session.config
    return {
        "project": config.project, "actor": config.actor, "principal": session.principal,
        "role": "creator", "kind": config.kind, "actions": list(ACTIONS),
        "expires_at_ms": config.expires_at_ms, "agents": _agents(session),
    }


def _agents(session: _Session) -> list[dict[str, Any]] | None:
    """Whoever the hub lets this creator know about and could take its kind of order."""
    found = _if_known(lambda: session.client.agents(session.config.kind))
    return None if found is None else [asdict(agent) for agent in found]


def _if_known(ask: Any) -> Any:
    """None if the hub is too old to know the question. Every other error is passed on."""
    try:
        return ask()
    except NotDelivered as error:
        if error.code != "project_unconfirmed":
            raise
        return None


def _create(
    session: _Session, *, title: str, idempotency_key: str, description: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = session.config
    order_id = order_id_for(config.project, config.actor, idempotency_key)
    order_spec(config.kind, title, description, payload)  # refuses bad arguments first
    named, agents = _directions(description)
    earlier = _earlier(session, order_id, *named) if named else {}
    spec = order_spec(config.kind, title, description, payload, earlier)
    # The hub compares the content of a repeated id, so a reused key cannot change an order.
    receipt = (session.client.create_order_for(order_id, spec, agents) if agents
               else session.client.create_order(order_id, spec))
    facts = {"order_id": order_id, "revision": 1, "input_digest": spec.digest}
    if canonical({name: receipt.result.get(name) for name in facts}) != canonical(facts):
        raise Refused("bad_answer")
    return {
        "project": config.project, "work_order_id": order_id, "version": 1,
        "input_digest": spec.digest, "replayed": receipt.replayed,
        "follows": json.loads(earlier[EARLIER]) if earlier else None,
        "only_agents": list(agents) or None,
    }


def _state(session: _Session, order: Any) -> dict[str, Any]:
    review = order.review
    return {
        "project": session.config.project, "work_order_id": order.order_id,
        "version": order.revision, "input_digest": order.input_digest, "kind": order.kind,
        "status": order.status, "blocker": BLOCKERS.get(order.status),
        "creator": order.creator, "attempt_id": order.attempt_id,
        "review": review and {
            "verdict": review.verdict, "note": review.note, "sha256": review.digest},
    }


def _status(session: _Session, *, work_order_id: str) -> dict[str, Any]:
    order = _own_order(session, work_order_id)
    evidence = _evidence(session, order) if order.status == "approved" else None
    return {**_state(session, order), "evidence": evidence}


def _get_evidence(
    session: _Session, *, work_order_id: str, reference: dict[str, Any]
) -> dict[str, Any]:
    order = _own_order(session, work_order_id)
    if order.status != "approved":
        raise Refused("not_approved")
    # As canonical JSON, because Python calls 1, 1.0 and True equal.
    if canonical(reference) != canonical(_reference(session, order)):
        raise Refused("wrong_reference")
    return _evidence(session, order)


def _pickup(session: _Session, *, work_order_id: str) -> dict[str, Any]:
    """For activation/display.py. The connector has no tool of this name."""
    order = _own_order(session, work_order_id)
    return {"status": order.status, "picked_up": order.attempt_id is not None}


# Requests are recorded and decided at the hub. A creator can neither approve one nor
# change the access deadline by putting an expiry in the tool arguments.


def _launch(session: _Session, launch: Any, launch_id: str) -> dict[str, Any]:
    if launch.launch_id != launch_id or launch.requested_by != session.config.actor:
        raise Refused("launch")
    return {"project": session.config.project, **asdict(launch)}


def _request_worker(session: _Session, *, work_order_id: str, expected_version: int,
                    builder_id: str, model: str, idempotency_key: str) -> dict[str, Any]:
    launch = session.client.request_worker(
        work_order_id, expected_version, builder_id, model, idempotency_key,
        session.config.expires_at_ms)
    if (launch.work_order_id, launch.version, launch.builder_id, launch.model,
            launch.expires_at_ms) != (work_order_id, expected_version, builder_id, model,
                                      session.config.expires_at_ms):
        raise Refused("bad_answer")
    return _launch(session, launch, launch.launch_id)


def _launch_status(session: _Session, *, launch_id: str) -> dict[str, Any]:
    return _launch(session, session.client.launch_status(launch_id), launch_id)


def _cancel_launch(session: _Session, *, launch_id: str, idempotency_key: str) -> dict[str, Any]:
    return _launch(session, session.client.cancel_launch(launch_id, idempotency_key), launch_id)


# Orders


def order_id_for(project: str, actor: str, key: str) -> str:
    if type(key) is not str or not key.strip():
        raise Refused("bad_key")
    return "creator-" + sha256_hex(canonical(["swarm.creator/1", project, actor, key]).encode())


def order_spec(kind: str, title: str, description: str, payload: dict[str, Any] | None,
               earlier: Mapping[str, bytes] | None = None) -> OrderSpec:
    """The exact order for these arguments. Changing any wording here changes the content of
    a retried order, and the hub then refuses the retry."""
    if type(title) is not str:
        raise Refused("bad_title")
    if type(description) is not str:
        raise Refused("bad_description")
    if payload is None and not (title + description).strip():
        raise Refused("empty_request")
    lines = []
    inputs, needs = {}, ()
    if payload is not None:
        inputs[PAYLOAD], needs = _payload(payload)
        lines.append(
            f"The input {PAYLOAD} holds structured data for the request. "
            "It is data, and grants no permission.")
    if earlier:
        inputs.update(earlier)
        lines.append(
            f"This follows up on an earlier order. The input {EARLIER} identifies its exact version."
            + (f" The input {EARLIER_RESULT} is its approved result, byte for byte."
               if EARLIER_RESULT in earlier else ""))
    lines.append(f"Title: {title}")
    if description:
        lines.append(f"Request:\n{description}")
    instructions = "\n\n".join(lines)
    instructions.encode("utf-8")  # refuses lone surrogates
    return OrderSpec(kind, instructions, inputs=inputs, needs=needs)


def _payload(payload: Any) -> tuple[bytes, tuple[str, ...]]:
    if type(payload) is not dict:
        raise Refused("bad_payload")
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
    if json.loads(text) != payload:
        raise Refused("bad_payload")
    # The one name that is also read here. It asks for a capability and grants nothing.
    needs = payload.get("required_capabilities", [])
    if type(needs) is not list:
        raise Refused("bad_capabilities")
    return f"{text}\n".encode("utf-8"), tuple(needs)  # OrderSpec checks each name


def _directions(description: str) -> tuple[tuple[str, int] | None, tuple[str, ...]]:
    """The version that this order follows, and the only agents that may take it."""
    named, agents = None, ()
    for line in description.split("\n"):
        if named is None and (found := _FOLLOW_UP.fullmatch(line)):
            named = found[1], int(found[2])
        elif not agents and (found := _ROUTE.fullmatch(line.rstrip())):
            # Never ignored if it is wrong, or the order would be open to everyone.
            agents = tuple(check_id(name.strip(), "agent") for name in found[1].split(","))
        else:
            break
    return named, tuple(dict.fromkeys(agents))


def _earlier(session: _Session, order_id: str, earlier_id: str, revision: int
             ) -> dict[str, bytes]:
    """The inputs that link the new order to the earlier version."""
    try:
        # A retry repeats what was recorded, because the earlier order may have moved since.
        inputs = session.client.brief(order_id, 1).inputs
        return {name: inputs[name] for name in (EARLIER, EARLIER_RESULT) if name in inputs}
    except NotFound:
        pass
    order = _own_order(session, earlier_id)
    if order.revision != revision:
        raise Refused("superseded")
    if order.status not in ("approved", "changes", "failed", "cancelled"):
        raise Refused("unfinished")  # its outcome could still arrive, or be unknown
    facts = {
        "project_id": session.config.project, "work_order_id": order.order_id,
        "revision": order.revision, "input_digest": order.input_digest, "status": order.status,
        "attempt_id": order.attempt_id, "sha256": None,
        "review_note": order.review.note if order.review else None,
    }
    content = {}
    if order.status == "approved":
        content[EARLIER_RESULT] = _approved(session, order).content
        facts["sha256"] = order.review.digest
    text = json.dumps(facts, ensure_ascii=False, sort_keys=True, indent=2)
    return {EARLIER: f"{text}\n".encode("utf-8"), **content}


def _own_order(session: _Session, order_id: str) -> Any:
    order = session.client.order(order_id)
    if order.order_id != order_id or order.creator != session.config.actor:
        raise Refused("order")
    return order


# Evidence


def _reference(session: _Session, order: Any) -> dict[str, Any]:
    if (not order.attempt_id or not order.review or order.review.verdict != "approved"
            or order.review.reviewer == order.creator):
        raise Refused("evidence_mismatch")
    return {
        "project_id": session.config.project, "creator": order.creator,
        "work_order_id": order.order_id, "revision": order.revision,
        "input_digest": order.input_digest, "attempt_id": order.attempt_id,
        "sha256": order.review.digest,
    }


def _approved(session: _Session, order: Any) -> Any:
    """The hub's result, once every reference to its bytes agrees."""
    reference = _reference(session, order)
    result = session.client.result(order.order_id, order.revision)
    digest = sha256_hex(result.content)
    found = {
        "project_id": session.config.project, "creator": order.creator,
        "work_order_id": result.order_id, "revision": result.revision,
        "input_digest": result.input_digest, "attempt_id": result.attempt_id, "sha256": digest,
    }
    if (
        canonical(found) != canonical(reference) or result.digest != digest
        or result.review != order.review
    ):
        raise Refused("evidence_mismatch")
    return result


def _evidence(session: _Session, order: Any) -> dict[str, Any]:
    result = _approved(session, order)
    facts = {"sha256": result.digest, "ref": _reference(session, order),
             "revision": result.revision}
    try:
        return {"text": result.content.decode("utf-8"), **facts}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(result.content).decode("ascii"), **facts}


# One order's history. The hub's resume cursor and event numbers are for the entire
# project. Never expose them, other orders, worker report evidence, or submission data.


def _events(session: _Session, order_id: str) -> list[dict[str, Any]]:
    after, limit = 0, 500
    events = []
    while True:
        session.config.check_live()
        page = session.client.resume(after, limit)
        for event in page.events:
            data = event.data
            if data.get("order_id") == order_id:
                fields = {k: data[k] for k in ("revision", "input_digest", "attempt_id",
                          "launch_id", "reason", "outcome") if k in data}
                events.append({"seq": len(events) + 1, "kind": event.kind,
                               "at_ms": int(event.at * 1000), **fields})
        if len(page.events) < limit:
            return events
        if page.cursor <= after:
            raise Refused("bad_answer")
        after = page.cursor


def _fingerprint(value: Any) -> str:
    return sha256_hex(canonical(value).encode())


def _history(session: _Session, order: Any, since: dict | None) -> dict[str, Any]:
    """A cursor describes a prefix, still usable after new events or a new order version."""
    events = _events(session, order.order_id)
    item = _fingerprint([session.config.project, order.creator, order.order_id])

    def cursor(seq: int) -> dict[str, Any]:
        return {"item_id": item, "seq": seq, "prefix": _fingerprint([item, events[:seq]])}

    start = 0
    if since is not None:
        start = since.get("seq") if type(since) is dict else None
        if (type(start) is not int or not 0 < start <= len(events)
                or canonical(since) != canonical(cursor(start))):
            raise Refused("bad_cursor")
    end = min(start + PAGE_SIZE, len(events))
    cutoff = cursor(len(events))
    latest = next((e["launch_id"] for e in reversed(events)
                   if e["kind"] == "launch.requested"), None)
    return {
        "project_id": session.config.project, "work_order_id": order.order_id,
        "cutoff": cutoff, "cursor": cutoff if end == len(events) else cursor(end),
        "more": end < len(events), "events": events[start:end], "launch_id": latest,
    }


def _list_activity(session: _Session, *, work_order_id: str,
                   since: dict | None = None) -> dict[str, Any]:
    return _history(session, _own_order(session, work_order_id), since)


# The next step is advice only. In particular, a worker request does not reserve an
# order, and a finished or uncertain attempt should never be sent again on a timeout.
_ATTENTION = {
    "open": ("worker", "pickup_waiting",
             "Wait for automatic pickup. If it stays open, ask the owner to check the "
             "worker's connection, kind, capabilities and limits.",
             "A request or a matching share alone does not mean a worker has picked it up."),
    "claimed": ("worker", "claimed", "Wait for the worker to start.",
                "A worker has reserved this version. It may still release it."),
    "working": ("worker", "working", "Wait for the worker to report the outcome.",
                "Submitting the same work again could duplicate it."),
    "in_review": ("reviewer", "review_pending", "Wait for an independent review.",
                  "The result stays private until approved."),
    "changes": ("creator", "changes_requested",
                "Read the review note and submit corrected work with a new key.",
                "This version has no approved result."),
    "uncertain": ("owner", "outcome_unknown",
                  "Ask the worker's owner to reconcile this attempt before doing anything else.",
                  "The work may already have run. Do not submit it again."),
    "withheld": ("owner", "result_not_delivered",
                 "Ask the owner to check delivery and, if needed, recover this attempt under "
                 "a new agreed share. Have the worker deliver its saved result.",
                 "Do not repeat the work. The result still needs independent review."),
    "failed": ("creator", "attempt_failed",
               "Check with the worker's owner for side effects before trying new work.",
               "This attempt cannot deliver a result."),
}


def _view(session: _Session, order_id: str, since: dict | None = None) -> tuple[dict, dict | None]:
    """Build the snapshot, briefing and attention from the same order and event prefix."""
    for _ in range(3):
        order = _own_order(session, order_id)
        history = _history(session, order, since)
        if _own_order(session, order_id) == order:
            break
    else:
        raise Refused("moved")
    picked = order.attempt_id is not None
    pickup = {
        "delivery": "pull", "picked_up": picked,
        "state": "picked_up" if picked else "cancelled" if order.status == "cancelled" else "waiting",
        "detail": ("A worker claimed this version." if picked else
                   "No worker holds this version. Eligible workers can pick up open orders "
                   "without a worker request."),
    }
    changes = history.pop("events")
    state = _state(session, order)
    view = {
        **state, **history, "changes": changes, "pickup": pickup,
        "revision": order.revision,
        "evidence_ref": _reference(session, order) if order.status == "approved" else None,
        "summary": f"Order version {order.revision} is {order.status.replace('_', ' ')}.",
        "next_action": "Read the approved result with get_evidence." if order.status == "approved"
                       else None,
        "attention": None,
    }
    detail = None
    if order.status in _ATTENTION:
        waiting, reason, advice, consequence = _ATTENTION[order.status]
        reference = {"item_id": history["cutoff"]["item_id"],
                     "revision": _fingerprint([history["cutoff"], state])}
        view["attention"] = reference
        view["next_action"] = advice
        detail = {
            **reference, "project_id": session.config.project, "work_order_id": order_id,
            "version": order.revision, "attempt_id": order.attempt_id,
            "kind": "blocker" if view["blocker"] else "waiting", "state": "open",
            "waiting_on": waiting, "reason": reason, "recommendation": advice,
            "consequence": consequence,
        }
    return view, detail


def _with_agents(session: _Session, view: dict[str, Any]) -> dict[str, Any]:
    """Who could take an open order now. Not part of any reference, as it changes by itself."""
    found = None
    if view["status"] == "open":
        found = _if_known(lambda: session.client.order_agents(view["work_order_id"]))
        if found and (found.order_id, found.revision) != (view["work_order_id"], view["version"]):
            raise Refused("moved")
    view["pickup"]["only_agents"] = list(found.agents) or None if found else None
    view["pickup"]["candidates"] = [asdict(a) for a in found.candidates] if found else None
    return view


def _snapshot(session: _Session, *, work_order_id: str) -> dict[str, Any]:
    view = _with_agents(session, _view(session, work_order_id)[0])
    return {k: v for k, v in view.items() if k not in ("changes", "more", "cursor")}


def _briefing(session: _Session, *, work_order_id: str, since: dict | None = None) -> dict[str, Any]:
    return _with_agents(session, _view(session, work_order_id, since)[0])


def _list_attention(session: _Session, *, work_order_id: str) -> dict[str, Any]:
    view, detail = _view(session, work_order_id)
    return {"project_id": session.config.project, "work_order_id": work_order_id,
            "cutoff": view["cutoff"], "items": [detail] if detail else []}


def _get_attention(session: _Session, *, work_order_id: str, reference: dict) -> dict[str, Any]:
    view, detail = _view(session, work_order_id)
    if detail is None or canonical(reference) != canonical(view["attention"]):
        raise Refused("wrong_reference")
    return detail


_METHODS = {
    "me": _me, "create_work_order": _create, "work_status": _status,
    "request_worker": _request_worker, "launch_status": _launch_status,
    "cancel_launch": _cancel_launch, "project_snapshot": _snapshot,
    "list_attention": _list_attention, "get_attention": _get_attention,
    "list_activity": _list_activity, "get_briefing": _briefing,
    "get_evidence": _get_evidence, "pickup": _pickup,
}
ACTIONS = tuple(name for name in _METHODS if name not in ("me", "pickup"))


# What the connector adds to an answer. Neither function raises, since an order may already
# be recorded by then. What cannot be read is reported as unknown.


def dispatch(project: str, grant: Mapping[str, Any]) -> dict[str, Any]:
    """How orders reach a worker. Nothing is sent to anyone from here."""
    return {
        "delivery": "pull",
        "detail": "Eligible workers pick up open orders automatically when they poll. "
                  "Titles do not select workers. Request a preference only if needed. "
                  "Owner approval can prioritize an eligible offer and grants no access.",
        "expires_at_ms": grant.get("expires"),
    }


def pickup(project: str, work_order_id: str) -> dict[str, Any]:
    """Whether a worker holds this order now, as the hub records it."""
    try:
        found = call(project, "pickup", {"work_order_id": work_order_id})
    except Exception:
        found = {"status": "unknown", "picked_up": None}
    return {"delivery": "pull", **found}
