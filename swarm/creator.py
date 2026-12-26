"""The creator's commands: see who could work, place an order, follow it, change it, and read
the approved bytes.

`add_commands` adds them to an `argparse` program. Each command needs only the creator's own
token and the hub's endpoint file. The hub decides everything. Every request names the project
in the local file, and a hub of another project refuses it, so no command can act on another
project than the one it shows.

No command sends a change twice. If the answer to one is lost, the command asks the hub what
is recorded, and otherwise says that the outcome is unknown.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from ._loopback_codec import _reject, _unique
from .loopback import AnswerLost, LoopbackError, NotDelivered
from .project_port import NotThisProject, ProjectClient
from .protocol import (
    Agent, Conflict, NotFound, Order, OrderAgents, OrderSpec, Receipt, Result, SwarmError, _names,
    check_id, new_id, sha256_hex,
)

DONE, REFUSED, INCOMPLETE = 0, 2, 3  # exit statuses, as in `swarm.service`
DEFAULT_KIND = "task"
POLL = 2.0  # seconds between looks while waiting
PENDING = ("open", "claimed", "working", "in_review")  # these move on without the creator

_BINDING = {"project", "endpoint", "token_file", "actor"}


class Problem(Exception):
    """Why a command did not do what was asked, and what to do about it. Safe to print."""

    def __init__(self, code: str, reason: str, next_step: str, exit_status: int = REFUSED,
                 **facts: Any):
        super().__init__(code)
        self.exit_status = exit_status
        self.facts = {"error": code, **facts, "reason": reason, "next": next_step}


# --- who and where ---


@dataclass(frozen=True)
class Binding:
    project: str
    endpoint: Path
    token_file: Path
    actor: str | None  # the actor the token must belong to, if the operator named one


def read_binding(root: Path, project: str | None = None) -> Binding:
    """`root` is a project folder, or a file with exactly the four fields of `_BINDING`, or
    with a list of such objects in "projects". The `project` is needed to choose of several."""
    found = _entries(root)
    if project is None and len(found) == 1:
        project = next(iter(found))
    if project not in found:
        # They were checked, so they are safe to show.
        raise Problem(
            "choose_project" if project is None else "unknown_project",
            f"{root} has {'these projects: ' + ', '.join(found) if found else 'no projects'}.",
            "Name one of them with --project." if found else
            "The project's owner can add one with swarm allow-creator.")
    return _binding(root, found[project])


def _entries(root: Path) -> dict[str, dict[str, Any] | None]:
    """What the file has for each project, or None for the project of a folder."""
    if root.is_dir():
        return {_id_field(_json_object(root / "project.json"), "project"): None}
    body = _json_object(root)
    entries = body["projects"] if body.keys() == {"projects"} else [body]
    if type(entries) is not list or not all(type(entry) is dict for entry in entries):
        raise _bad_binding("projects must be a list of objects")
    found = {_id_field(entry, "project"): entry for entry in entries}
    if len(found) != len(entries):
        raise _bad_binding("Two entries have the same project")
    return found


def _binding(root: Path, found: dict[str, Any] | None) -> Binding:
    if found is None:
        return Binding(_id_field(_json_object(root / "project.json"), "project"),
                       root / "hub" / "port", root / "creator" / "token", None)
    if found.keys() != _BINDING:  # the names found could be anything, so do not repeat them
        raise _bad_binding("It must have exactly these fields: " + ", ".join(sorted(_BINDING)))
    files = []
    for name in ("endpoint", "token_file"):
        if type(found[name]) is not str or not found[name] or "\0" in found[name]:
            raise _bad_binding(f"{name} must be a path")
        files.append(root.parent / found[name])
    return Binding(_id_field(found, "project"), *files, _id_field(found, "actor"))


def _json_object(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_bytes().decode("utf-8-sig"), object_pairs_hook=_unique,
                           parse_constant=_reject)
    except OSError:
        raise Problem(
            "project_unreadable", f"{path} cannot be read.",
            "Give the project folder, or the creator file you got from the project's operator."
        ) from None
    except (ValueError, RecursionError):
        found = None
    if type(found) is not dict:
        raise _bad_binding(f"{path.name} is not one JSON object")
    return found


def _id_field(found: Mapping[str, Any], name: str) -> str:
    try:
        return check_id(found.get(name))
    except SwarmError:
        raise _bad_binding(f"{name} is missing or not a valid name") from None


def _bad_binding(what: str) -> Problem:
    return Problem("bad_project_file", f"The project file is not usable. {what}.",
                   "Ask the project's operator for a correct file.")


def _connect(binding: Binding) -> ProjectClient:
    """The project, once its hub has confirmed that the token is this creator's. The client
    names the project in every later call too, as the endpoint can change in between."""
    try:
        client = ProjectClient(binding.endpoint, binding.token_file.read_text("ascii").strip(),
                               project=binding.project)
    except (OSError, ValueError):  # `Invalid` is a ValueError
        raise Problem("bad_token_file", "The creator's token file is missing or not usable.",
                      "Ask the project's operator for this creator's token file.") from None
    me = client.me()
    if binding.actor not in (None, me.actor_id):
        raise Problem("wrong_actor", "The token belongs to another actor than the file names.",
                      "Ask the project's operator which of the two is right.")
    if "creator" not in me.roles:
        raise Problem("wrong_role", f"{me.actor_id} is not a creator in this project.",
                      "Use a creator's token. The project's owner can enroll a creator.")
    return client


# --- commands ---


def order(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    order_id = f"order-{new_id()[:12]}" if args.id is None else check_id(args.id)
    spec = OrderSpec(
        DEFAULT_KIND if args.kind is None else args.kind, _instructions(args.instructions),
        args.acceptance or "", _inputs(args.input or ()), tuple(args.need or ()), args.units)
    chosen = _names(args.agent or (), "agent")
    client = _connect(binding)
    if args.follow_up is not None:
        spec = _following(client, binding, order_id, check_id(args.follow_up), spec)
    receipt = _change(
        args, client, order_id,
        lambda: client.create_order_for(order_id, spec, chosen) if chosen
        else client.create_order(order_id, spec),
        lambda found: (found.revision, found.input_digest) == (1, spec.digest)
        and (not chosen or client.order_agents(order_id).agents == chosen))
    follows = {} if args.follow_up is None else {"follows": args.follow_up}
    return {**_recorded(order_id, 1, spec), **_replayed(receipt), **follows,
            **_who(_order_agents(client, order_id)),
            "next": f"See how it goes with: {_command(args, 'status', order_id)}"}


def revise(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    instructions, inputs = _instructions(args.instructions), _inputs(args.input or ())
    client = _connect(binding)
    old = client.brief(args.id, args.revision)
    spec = OrderSpec(
        old.kind if args.kind is None else args.kind, instructions,
        old.acceptance if args.acceptance is None else args.acceptance,
        inputs if args.input or args.no_inputs else old.inputs,
        tuple(args.need or ()) if args.need or args.no_needs else old.needs,
        old.units if args.units is None else args.units)
    receipt = _change(
        args, client, args.id, lambda: client.revise(args.id, args.revision, spec),
        lambda found: (found.revision, found.input_digest) == (args.revision + 1, spec.digest))
    return {
        **_recorded(args.id, args.revision + 1, spec), **_replayed(receipt),
        "reason": f"Revision {args.revision} is replaced and can no longer be delivered or"
                  " approved. This does not stop a run of it that had already started.",
        "next": f"See how it goes with: {_command(args, 'status', args.id)}"}


def route(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    chosen = _names(args.agent or (), "agent")
    client = _connect(binding)

    def happened(found: Order) -> bool:
        now = client.order_agents(args.id)
        return (now.revision, now.agents) == (args.revision, chosen)
    # A key of its own each time: going back to an earlier choice is not a repeat of it.
    _change(args, client, args.id, lambda: client.route_order(
        args.id, args.revision, chosen, new_id()), happened)
    return {"order": args.id, "revision": args.revision,
            **_who(_order_agents(client, args.id)),
            "reason": "Only these agents may take it, now and after a revision. Each still needs a"
                      " share that covers it." if chosen else "Any eligible agent may take it.",
            "next": f"See how it goes with: {_command(args, 'status', args.id)}"}


def cancel(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    client = _connect(binding)
    receipt = _change(args, client, args.id, lambda: client.cancel(args.id),
                      lambda found: found.status == "cancelled")
    return {"order": args.id, "status": "cancelled", **_replayed(receipt),
            "reason": "No result will be accepted for this order. This does not stop or undo a"
                      " run that had already started."}


def orders(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    found = _connect(binding).orders()
    return {
        "orders": [{"order": item.order_id, "revision": item.revision, "kind": item.kind,
                    "status": item.status} for item in found],
        "next": f"For details and the next step: {_command(args, 'status', 'ID')}" if found
                else f"There are none yet. Place one with: {_command(args, 'order')}"
                     ' "instructions"'}


def agents(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    needs = tuple(args.need or ())
    if args.kind is None and (needs or args.units is not None):
        args.kind = DEFAULT_KIND  # as `order` does
    found = _connect(binding).agents(args.kind, needs, args.units)
    return {
        "agents": [asdict(agent) for agent in found],
        "reason": "These can take your orders here, as far as you may know. A state is the agent's"
                  " own last word, and naming an agent starts nothing." if found
                  else "No agent that you may know of covers this. One that tells you nothing of"
                       " itself is not listed.",
        "next": "Any eligible agent takes an order by itself. To let only some take it:"
                f" {_command(args, 'order')} \"instructions\" --agent NAME" if found
                else "Ask the project's operator which worker shares what you need."}


def projects(args: argparse.Namespace, bindings: Mapping[str, Callable[[], Binding]]
             ) -> dict[str, Any]:
    """Each is asked by itself, so one that cannot be used says nothing about the others."""
    found = []
    for project, read in bindings.items():
        try:
            with _problems(args):
                client = _connect(read())
                me, workers = client.me(), _if_known(client.agents)
            found.append({"project": project, "usable": True, "actor": me.actor_id,
                          "agents": None if workers is None else [a.agent_id for a in workers]})
        except Problem as problem:
            found.append({"project": project, "usable": False, **{
                name: problem.facts[name] for name in ("error", "reason", "next")}})
    return {"projects": found}


def status(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    client = _connect(binding)
    found = _look(client, args.id, args.wait)
    reason, next_step = _explain(args, found)
    facts = {**_facts(found),
             **(_who(_order_agents(client, args.id)) if found.status == "open" else {})}
    if args.wait and found.status in PENDING:
        raise Problem("still_waiting", reason, next_step, INCOMPLETE, **facts)
    return {**facts, "reason": reason, "next": next_step}


def result(args: argparse.Namespace, binding: Binding) -> dict[str, Any]:
    client = _connect(binding)
    found = _look(client, args.id, args.wait)
    revision = found.revision if args.revision is None else args.revision
    try:
        approved = client.result(args.id, revision)
    except Conflict as error:
        if error.code != "not_approved":
            raise
        found = client.order(args.id)
        raise Problem("not_approved", *_explain(args, found), INCOMPLETE,
                      **_facts(found)) from None
    _verify(approved, args.id, revision)
    path = Path(args.output).absolute()
    written = _save(path, approved, args.overwrite)
    return {
        "order": args.id, "revision": revision, "status": "approved",
        "approved_digest": approved.digest, "bytes": len(approved.content), "output": str(path),
        "input_digest": approved.input_digest, "attempt": approved.attempt_id,
        "reviewer": approved.review.reviewer, "note": approved.review.note or None,
        "reason": "The file holds exactly the approved bytes." if written
                  else "The file was already there with exactly the approved bytes."}


# --- what is sent ---


def _instructions(given: str) -> str:
    if given == "-":
        try:
            given = sys.stdin.buffer.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Problem("bad_instructions", "Standard input is not UTF-8 text.",
                          "Send UTF-8, or attach the file with --input. Nothing was sent."
                          ) from None
    if not given.strip():
        raise Problem("no_instructions", "The instructions are empty.",
                      "Say what should be done. Nothing was sent.")
    return given


def _inputs(given: Iterable[str]) -> dict[str, bytes]:
    """Each is FILE, under its own name, or NAME=FILE. An existing file is never split."""
    found: dict[str, bytes] = {}
    for item in given:
        name, _, renamed = item.partition("=")
        path = Path(item)
        if name and renamed and not path.exists():
            path = Path(renamed)
        else:
            name = path.name
        if name in found:
            raise Problem("same_input_name", f"Two inputs would be called {name}.",
                          "Name one of them with --input NAME=FILE. Nothing was sent.")
        try:
            found[name] = path.read_bytes()
        except OSError as error:
            raise Problem(
                "input_unreadable", f"{path} cannot be read: {_cause(error)}.",
                "Give a file that exists and that you may read. Nothing was sent.") from None
    return found


def _following(client: ProjectClient, binding: Binding, order_id: str, earlier_id: str,
               spec: OrderSpec) -> OrderSpec:
    """`spec` with the exact earlier version, and its approved result, in the same inputs as
    a connector's follow-up has. A repeat of `order_id` gets the inputs that it was sent with."""
    from . import creator_queues as queues  # after this module, and only for this

    session = argparse.Namespace(client=client, config=argparse.Namespace(
        project=binding.project, actor=client.me().actor_id))
    try:
        earlier = queues._earlier(session, order_id, earlier_id, client.order(earlier_id).revision)
    except NotFound:
        raise Problem("order", f"This creator has no order {earlier_id} to follow up.",
                      "Name one of your own orders. Nothing was sent.") from None
    except queues.Refused as error:
        if error.code == "unfinished":
            raise Problem("unfinished", f"The order {earlier_id} has no final outcome yet.",
                          "Wait for it, or cancel it. Nothing was sent.") from None
        raise Problem(error.code, f"The order {earlier_id} cannot be followed up:"
                      f" {error.code.replace('_', ' ')}.",
                      "Look at its status. Nothing was sent.") from None
    # What was recorded for a repeat has to be about the order that is named now.
    recorded = json.loads(earlier.get(queues.EARLIER, b"{}"))
    if recorded.get("work_order_id") != earlier_id:
        raise Problem("different_request", f"{order_id} was already recorded and does not follow up"
                      f" {earlier_id}. Nothing was changed.",
                      "Choose another --id for this one, or leave it out to get a new one.")
    for name in earlier:
        if name in spec.inputs:
            raise Problem("same_input_name", f"A follow-up has its own input {name}.",
                          "Give yours another name with --input NAME=FILE. Nothing was sent.")
    note = (f"This follows up on an earlier order. The input {queues.EARLIER} identifies its"
            " exact version.") + (
        f" The input {queues.EARLIER_RESULT} is its approved result, byte for byte."
        if queues.EARLIER_RESULT in earlier else "")
    return OrderSpec(spec.kind, f"{note}\n\n{spec.instructions}", spec.acceptance,
                     {**spec.inputs, **earlier}, spec.needs, spec.units)


def _change(args: argparse.Namespace, client: ProjectClient, order_id: str,
            send: Callable[[], Receipt], happened: Callable[[Order], bool]) -> Receipt | None:
    """Send once. None means that the answer was lost, but the hub does have the change."""
    try:
        return send()
    except AnswerLost:
        try:
            if happened(client.order(order_id)):
                return None
        except (LoopbackError, SwarmError, KeyboardInterrupt):
            pass  # and "not found" may only mean "not yet"
    except KeyboardInterrupt:
        pass
    raise Problem(
        "outcome_unknown", "The hub's answer was lost. It may or may not have recorded this.",
        "Do not send it again, also not under another ID. In a moment, look at what the hub"
        f" has: {_command(args, 'status', order_id)}", INCOMPLETE, order=order_id) from None


def _recorded(order_id: str, revision: int, spec: OrderSpec) -> dict[str, Any]:
    return {"order": order_id, "revision": revision, "kind": spec.kind,
            "inputs": sorted(spec.inputs), "needs": list(spec.needs), "units": spec.units,
            "input_digest": spec.digest}


def _replayed(receipt: Receipt | None) -> dict[str, Any]:
    return {"already_recorded": True} if receipt is not None and receipt.replayed else {}


# --- what comes back ---


def _if_known(ask: Callable[[], Any]) -> Any:
    """The answer, or None. Only for what is told in addition, which must not hide the rest."""
    try:
        return ask()
    except (LoopbackError, SwarmError):  # an older hub knows no agents
        return None


def _order_agents(client: ProjectClient, order_id: str) -> OrderAgents | None:
    return _if_known(lambda: client.order_agents(order_id))


def _who(found: OrderAgents | None) -> dict[str, Any]:
    if found is None:
        return {}
    return {**({"only_agents": list(found.agents)} if found.agents else {}),
            "can_take_it": [f"{agent.agent_id} ({_state(agent)})" for agent in found.candidates]}


def _state(agent: Agent) -> str:
    """The best that any one share of it says. A scope has to cover an order by itself."""
    order = ("available", "busy", "not_ready", "unreported", "offline", "at_limit")
    states = {scope.state for scope in agent.scopes}
    return next((state for state in order if state in states), agent.presence).replace("_", " ")


def _look(client: ProjectClient, order_id: str, seconds: float) -> Order:
    """The order, after waiting up to `seconds` for something that needs the creator."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            found = client.order(order_id)
            if found.status not in PENDING or time.monotonic() >= deadline:
                return found
        except LoopbackError:  # looking changes nothing, and the hub may be restarting
            if time.monotonic() >= deadline:
                raise
        time.sleep(max(0.0, min(POLL, deadline - time.monotonic())))


def _facts(found: Order) -> dict[str, Any]:
    review = found.review
    return {
        "order": found.order_id, "revision": found.revision, "kind": found.kind,
        "status": found.status, "input_digest": found.input_digest, "attempt": found.attempt_id,
        "reviewer": review.reviewer if review else None,
        "note": review.note or None if review else None,
        "approved_digest": review.digest if review and found.status == "approved" else None}


def _explain(args: argparse.Namespace, found: Order) -> tuple[str, str]:
    """The reason for this status, and the creator's next step."""
    again = (f'{_command(args, "revise", found.order_id)} "new instructions"'
             f" --revision {found.revision}")
    attempt = f"attempt {found.attempt_id}"
    match found.status:
        case "open":
            return ("No worker has taken this revision.",
                    "Wait. If it stays open, ask the project's operator whether a running worker"
                    f" shares the kind {found.kind} and everything the order needs, and has not"
                    " reached a limit.")
        case "claimed":
            return ("A worker has reserved it and has not started.",
                    f"Wait. If it stays claimed, ask the owner of the worker about {attempt}.")
        case "working":
            return ("A worker has started it.",
                    f"Wait. If it takes too long, ask the owner of the worker about {attempt}.")
        case "in_review":
            return ("The result is delivered and waits for a reviewer.",
                    "Wait. If it stays in review, ask the project's operator whether a reviewer"
                    f" for the kind {found.kind} is running.")
        case "approved":
            return ("A reviewer approved the result.",
                    f"Get it with: {_command(args, 'result', found.order_id)} --output FILE")
        case "changes":
            return ("The reviewer asked for changes.",
                    f"Read the note, then ask for new work with: {again}")
        case "failed":
            return ("The work ran and gave no usable result.",
                    f"Ask the owner of the worker why {attempt} failed, and whether it changed"
                    f" anything outside the project. Then ask for new work with: {again}")
        case "withheld":
            return ("The worker has a finished result that was not delivered, for example"
                    " because its permission ended.",
                    "Do not order the same work again. Ask the project's owner to agree a new"
                    f" share with the worker and recover {attempt}, which delivers the result"
                    " without another run.")
        case "uncertain":
            return ("The worker cannot tell whether the work was done. It may have been.",
                    "Do not order the same work again. Ask the owner of the worker to find out"
                    f" what happened to {attempt}, then look at the status again.")
        case "cancelled":
            return ("The order was cancelled, and no result will be accepted.",
                    "Nothing more happens here." if found.attempt_id is None else
                    "Before you order the same work again, ask the owner of the worker whether"
                    f" {attempt} had already run.")
    return (f"This version does not know the status {found.status}.",
            "Ask the project's operator what it means.")


def _verify(found: Result, order_id: str, revision: int) -> None:
    if (
        (found.order_id, found.revision, found.review.verdict) != (order_id, revision, "approved")
        or not sha256_hex(found.content) == found.digest == found.review.digest
    ):
        raise Problem("corrupt", "The bytes received are not the approved ones. Nothing was"
                      " written.", "Tell the project's operator. Do not use this result.")


def _holds(path: Path, approved: Result) -> bool:
    """Whether `path` is a file with exactly the approved bytes."""
    return path.is_file() and path.stat().st_size == len(approved.content) \
        and sha256_hex(path.read_bytes()) == approved.digest


def _save(path: Path, approved: Result, overwrite: bool) -> bool:
    """Put all of the bytes at `path` or change nothing there. False if they were there."""
    part = path.with_name(f".swarm-{new_id()}.part")
    try:
        if os.path.lexists(path):
            if _holds(path, approved):
                return False
            if not overwrite:
                raise FileExistsError
        try:
            handle = open(part, "xb")
        except FileExistsError:  # not ours, so it is neither used nor removed
            raise Problem("output_not_written", f"{path} cannot be written: the temporary file"
                          f" {part.name} already exists.",
                          "Run the command again. The result stays at the hub.") from None
        moved = False
        try:
            with handle:
                handle.write(approved.content)
                handle.flush()
                os.fsync(handle.fileno())
            if overwrite:
                os.replace(part, path)
                moved = True
            elif os.name == "nt":
                os.rename(part, path)  # on Windows this never replaces a file
                moved = True
            else:
                os.link(part, path)  # nor does this elsewhere
        except FileExistsError:
            if _holds(path, approved):  # another read put the same bytes there first
                return False
            raise
        finally:
            if not moved:  # after a move the name may already belong to someone else
                part.unlink(missing_ok=True)
        return True
    except FileExistsError:
        raise Problem("output_exists", f"{path} already exists with other content.",
                      "Choose another --output, or add --overwrite to replace it.") from None
    except OSError as error:
        raise Problem("output_not_written", f"{path} cannot be written: {_cause(error)}.",
                      "Choose an --output file in an existing folder where you may write. The"
                      " result stays at the hub.") from None


def _cause(error: OSError) -> str:
    return error.strerror or type(error).__name__


# --- refusals ---


def _refusal(args: argparse.Namespace, error: SwarmError) -> Problem:
    """What a decision against the creator means. Every one of them changed nothing."""
    order_id = getattr(args, "id", None) or "ID"
    look = f"See its current state with: {_command(args, 'status', order_id)}"
    known = {
        "unauthenticated": ("The hub does not accept this creator's token.",
                            "Ask the project's operator whether this creator was retired."),
        "owner_not_served": ("This is an owner's token.", "Use a creator's token here."),
        "order": (f"This creator has no order {order_id}.",
                  f"See the orders with: {_command(args, 'orders')}. If an earlier command got no"
                  " answer, its order may still appear, so do not place it again yet."),
        "revision": ("The order has no such revision.", look),
        "superseded": ("That is not the current revision. The order was revised, perhaps by an"
                       " earlier command of yours that got no answer.", look),
        "different_request": ("This was already recorded with other content.", look),
        "agent": ("You know no agent of that name, or it covers no such order.",
                  f"See the agents with: {_command(args, 'agents')}"),
        "already_claimed": ("An agent has already taken this revision, and choosing others would"
                            " not stop it.", look),
        "id_taken": (f"The ID {order_id} is taken.",
                     "If you may have placed it yourself, perhaps for other agents, look at it"
                     f" first with: {_command(args, 'status', order_id)}. Otherwise choose"
                     " another --id, or leave it out to get a new one."),
        "cancelled": ("The order was cancelled.", look),
        "already_approved": (
            "The result is already approved, so the order cannot be cancelled.",
            f"Get it with: {_command(args, 'result', order_id)} --output FILE"),
        "corrupt": ("The hub's stored content does not match its digest.",
                    "Tell the project's operator. Do not use this result."),
    }
    reason, next_step = known.get(error.code, (
        f"The request was refused: {error}.",
        "Correct it and run the command again." if isinstance(error, ValueError)
        else "Ask the project's operator."))
    return Problem(error.code, f"{reason} Nothing was changed.", next_step)


def _command(args: argparse.Namespace, name: str, *rest: str) -> str:
    root, project = str(args.root), getattr(args, "project", None)
    return " ".join(["swarm", name, root if re.fullmatch(r"[\w.:/\\-]+", root) else f'"{root}"',
                     *rest, *(["--project", project] if project else [])])


# --- output ---


@contextlib.contextmanager
def _problems(args: argparse.Namespace, project: str = "it names") -> Iterator[None]:
    """Turn everything that can go wrong with one project into a `Problem`."""
    try:
        yield
    except SwarmError as error:
        raise _refusal(args, error) from None
    except NotThisProject as error:
        if error.code == "wrong_project":
            raise Problem(
                "wrong_project", f"The endpoint leads to another project than"
                f" {project}. Nothing was changed there.", "Ask the project's"
                " operator for the right project file or endpoint.") from None
        raise Problem(
            "project_unconfirmed", "The hub is older than this program and cannot confirm"
            " which project it serves. Nothing was changed.", "Ask the project's operator"
            " to update the hub and start it again.") from None
    except NotDelivered:
        raise Problem(
            "hub_unreachable", "The hub cannot be reached, so it never saw this command.",
            "Start the project, or ask its operator to. Then run the command again.",
            INCOMPLETE) from None
    except AnswerLost:  # to a question. `_change` deals with all others
        raise Problem(
            "no_answer", "The hub did not answer a question. This command had not"
            " changed anything.", "Check that the project is running, then run the"
            " command again.", INCOMPLETE) from None


def _run(command: Callable[[argparse.Namespace, Any], dict[str, Any]], every: bool = False
         ) -> Callable[[argparse.Namespace], int]:
    def func(args: argparse.Namespace) -> int:
        project: dict[str, Any] = {}
        root = Path(args.root)
        try:
            try:
                if every:
                    found = command(args, {
                        name: lambda entry=entry: _binding(root, entry)
                        for name, entry in _entries(root).items()})
                else:
                    binding = read_binding(root, args.project)
                    project = {"project": binding.project}
                    with _problems(args, binding.project):
                        found = command(args, binding)
                code = DONE
            except KeyboardInterrupt:
                raise Problem(
                    "interrupted", "The command was interrupted.",
                    f"See what the hub has with: {_command(args, 'orders')}",
                    INCOMPLETE) from None
        except Problem as problem:
            found, code = problem.facts, problem.exit_status
        _show({**project, **found}, args.json)
        return code
    return func


def _show(facts: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(facts), flush=True)
        return
    stream = sys.stderr if "error" in facts else sys.stdout
    lines = []
    for name, value in facts.items():
        if name in _LINES:
            lines += [_printable(_LINES[name](item)) for item in value]
        elif value is not None and value != []:
            text = ", ".join(value) if type(value) is list else \
                "yes" if value is True else str(value)
            lines.append(f"{name.replace('_', ' ')}: {_printable(text)}")
    encoding = stream.encoding or "utf-8"
    text = "\n".join(lines).encode(encoding, "backslashreplace").decode(encoding)
    print(text, file=stream, flush=True)


def _agent_line(agent: Mapping[str, Any]) -> str:
    """The agent, and below it each share of it, which is what an order has to fit into."""
    lines = [f"{agent['agent_id']}  {'yours' if agent['own'] else 'shared'}  {agent['presence']}"]
    for scope in agent["scopes"]:
        lines.append("  ".join([
            scope["state"].replace("_", " "),
            "kinds: " + ("any" if scope["kinds"] is None else ", ".join(scope["kinds"])),
            *(f"{label}: {value}" for label, value in (
                ("can use", ", ".join(scope["capabilities"])), ("free", scope["free"]),
                ("units left", scope["units_left"])) if value not in (None, "")),
            # Any text, as another person wrote it. Quoted, it cannot pass for a line or a field.
            *(f"{name}: {json.dumps(scope[name], ensure_ascii=False)}"
              for name in ("machine", "thread") if scope[name])]))
    return "\n".join(lines)


def _project_line(item: Mapping[str, Any]) -> str:
    if not item["usable"]:
        return f"{item['project']}  not usable: {item['error']}\n{item['reason']} {item['next']}"
    known = item["agents"]
    return f"{item['project']}  as {item['actor']}  agents: " + (
        "not known" if known is None else ", ".join(known) or "none")


# How to show the items of a list that are more than a name.
_LINES: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "orders": lambda item: f"{item['order']}  revision {item['revision']}  {item['kind']}  "
                           f"{item['status']}",
    "agents": _agent_line,
    "projects": _project_line,
    "creators": lambda item: "  ".join([  # of `swarm creators`
        item["actor"], f"of {item['principal']}", item["state"],
        f"unfinished orders: {item['unfinished_orders']}",
        *(["used by your own commands"] if item["own_commands"] else [])]),
}


def _printable(text: str) -> str:
    """Notes and names come from other people, so they must not control the terminal."""
    lines = text.replace("\r\n", "\n").split("\n")
    return "\n  ".join("".join(
        char if char.isprintable() or char == "\t"
        else char.encode("unicode_escape").decode("ascii") for char in line) for line in lines)


# --- command line ---


def add_commands(subparsers: Any) -> None:
    """Add the creator's commands. Each sets `func`, which takes the parsed arguments and
    returns an exit status: 0 done, 2 refused, 3 no approved result or no certain answer."""

    def add(name: str, run: Callable[..., dict[str, Any]], text: str, every: bool = False
            ) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(name, help=text, description=text)
        parser.add_argument("root", metavar="ROOT", help="the project's folder, or a creator file"
                            " with project, endpoint, token_file and actor, for one project or"
                            " for each in a list of projects")
        if not every:
            parser.add_argument("--project", metavar="NAME",
                                help="which one, if the creator file has several")
        parser.add_argument("--json", action="store_true", help="print one JSON object")
        parser.set_defaults(func=_run(run, every))
        return parser

    def content(parser: argparse.ArgumentParser, otherwise: str) -> None:
        parser.add_argument("instructions", help="what to do, or - to read it from standard input")
        parser.add_argument("--kind", help="the kind of work, which decides who may take it"
                            f" ({otherwise or DEFAULT_KIND})")
        parser.add_argument("--acceptance", metavar="TEXT", help="what a good result must meet"
                            + (f" ({otherwise})" if otherwise else ""))
        parser.add_argument("--units", type=int, metavar="N", help="how much use to reserve."
                            " Needed only if the worker's share limits it")

    order_id = {"metavar": "ID", "help": "the order"}
    wait = {"type": _seconds, "default": 0.0, "metavar": "SECONDS",
            "help": "wait up to this long while the order moves on by itself"}

    parser = add("order", order, "Place an order.")
    content(parser, "")
    parser.add_argument("--id", help="your own ID for the order (a new one)")
    parser.add_argument("--input", action="append", metavar="FILE",
                        help="attach a file, also as NAME=FILE. Can be repeated")
    parser.add_argument("--need", action="append", metavar="NAME", help="something the worker must"
                        " be permitted to use. This asks and does not grant. Can be repeated")
    parser.add_argument("--agent", action="append", metavar="NAME", help="only this agent may take"
                        " it, also after a revision (any that is eligible). See swarm agents. Can"
                        " be repeated")
    parser.add_argument("--follow-up", metavar="ORDER", help="continue from this finished order of"
                        " yours. The worker also gets its exact version and approved result")

    parser = add("agents", agents, "List the agents that can take your orders. With a kind, needs"
                 " or units, only those that cover all of that.")
    parser.add_argument("--kind", help="the kind of work (any, or task with --need or --units)")
    parser.add_argument("--need", action="append", metavar="NAME", help="something the agent must"
                        " be permitted to use. Can be repeated")
    parser.add_argument("--units", type=int, metavar="N", help="how much use the order reserves")

    add("projects", projects, "List the projects of a creator file, whether each can be used now,"
        " and its agents.", every=True)

    add("orders", orders, "List your orders.")

    parser = add("status", status, "Show where an order stands, why, and what to do next.")
    parser.add_argument("id", **order_id)
    parser.add_argument("--wait", **wait)

    parser = add("result", result, "Save the exact approved bytes of an order.")
    parser.add_argument("id", **order_id)
    parser.add_argument("--output", required=True, metavar="PATH", help="the file to write")
    parser.add_argument("--overwrite", action="store_true", help="replace an existing file")
    parser.add_argument("--revision", type=int, metavar="N",
                        help="the revision that must be the current one")
    parser.add_argument("--wait", **wait)

    parser = add("revise", revise, "Replace an order with new instructions, which asks for new"
                 " work. Everything you leave out stays as it was.")
    parser.add_argument("id", **order_id)
    content(parser, "as before")
    parser.add_argument("--revision", type=int, required=True, metavar="N",
                        help="the current revision, which this replaces")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--input", action="append", metavar="FILE",
                       help="attach these files instead of the earlier ones")
    group.add_argument("--no-inputs", action="store_true", help="attach no files")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--need", action="append", metavar="NAME",
                       help="ask for these instead of the earlier ones")
    group.add_argument("--no-needs", action="store_true", help="ask for none")

    parser = add("route", route, "Choose anew which agents may take an order that none is working"
                 " on. After a review that asks for changes, do this before you revise.")
    parser.add_argument("id", **order_id)
    parser.add_argument("--revision", type=int, required=True, metavar="N",
                        help="the current revision")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--agent", action="append", metavar="NAME",
                       help="only this agent. Can be repeated")
    group.add_argument("--any", action="store_true", help="any that is eligible")

    parser = add("cancel", cancel, "Cancel an order that is not approved yet.")
    parser.add_argument("id", **order_id)


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < 1e9:
        raise ValueError
    return value
