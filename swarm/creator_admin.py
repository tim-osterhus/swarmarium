"""The owner lets a connector place orders in their projects, and ends that again.

A connector is an MCP server, or anything else that `swarm.creator_queues` or `swarm.creator`
can read a file for. `swarm allow-creator` gives it an actor of its own in one project, which
is a creator and nothing else, and adds the project to its file:

    FILE                                {"projects": [{project, actor, endpoint, token_file}, ...]}
    creator-tokens/<random>/token       beside FILE, one for each project, for this user alone

No token is copied, shown or used in two projects. All callers of one connector are one actor
here, and what they say about themselves is only text. So it never has the owner's principal, but
one of its own: its orders are the work of others, which the owner's own agents do not take.
The hub's `connector_identity` tells it apart from a person's own creator.

These commands open the hub's own files with the owner's token, as `swarm share` does. So they
work whether or not the project is served, and a connector cannot reach any of this.

FILE is written before the hub is asked, and changed back only after the hub has ended the
access. So whatever is cut short is still named in FILE, and repeating the command finishes it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from . import creator_queues, service, sharing
from ._storage import ActorRecord
from .connect import _make_private
from .creator import DONE, INCOMPLETE, PENDING, Problem, _command, _json_object, _show
from .hub import Access, Hub
from .project_port import _when_free
from .protocol import Conflict, Denied, SwarmError, check_id, new_id, new_token, sha256_hex
from .sharing import SharingError

TOKENS = "creator-tokens"
PRINCIPAL = "connector:"  # and a number, for the principal of each connector in each project
ONLY = frozenset({"creator"})
LOCK_WAIT = 10.0  # seconds for another of these commands to finish with the same file


@dataclass(frozen=True)
class _Entry:
    actor: str
    endpoint: Path
    token_file: Path

    def token(self) -> str | None:
        try:
            return self.token_file.read_text("utf-8-sig").strip() or None
        except (OSError, UnicodeDecodeError):
            return None


# --- what the owner does ---


def allow(root: Path, config: Path, actor: str | None = None) -> dict[str, Any]:
    """Let the connector of `config` place orders in the project at `root`, as a new actor."""
    root, config = Path(root).resolve(), _place(config)
    project = sharing._project(root)
    if actor is not None:
        check_id(actor)
    _apart(root, config)
    with _alone(config), _authority(root, project) as (hub, owner):
        body, entries = _read(config)
        _no_own_creators(config, entries)
        found, made = entries.get(project), None
        before = config.read_bytes() if os.path.lexists(config) else None
        if found is None:
            actor = actor or f"connector-{new_id()[:8]}"
            made = config.parent / TOKENS / new_id()[:16]
            _private(made)
            sharing._write_new(made / "token", new_token())
            found = _Entry(actor, root / "hub" / "port", made / "token")
        else:
            _same_project(config, project, found, root)
            if actor not in (None, found.actor):
                raise Problem(
                    "other_actor", f"{config.name} already acts as {found.actor} in {project}.",
                    "Leave out --actor to keep that, or end it first with: "
                    + _retire(root, "--config", config))
        token = found.token()
        if token is None:
            raise Problem(
                "token_missing", f"The token of {found.actor} is missing, and nothing can restore"
                " it.", "End that access, then allow a new one: "
                + _retire(root, "--config", config, "--actor", found.actor))
        known = _record(hub, found.actor)
        if made is None and known is not None:
            _connector_only(root, known)
            if known.token_hash not in (None, _hash(token)):
                raise Problem(
                    "wrong_token", f"The token in {config.name} is not that of {found.actor}.",
                    "Put the right token file back. To end that actor instead: "
                    + _retire(root, "--config", config, "--actor", found.actor))
            if known.retired_at is not None:
                raise Problem(
                    "retired", f"{found.actor} was retired and cannot come back.",
                    "Clear it from the file, then allow a new one: "
                    + _retire(root, "--config", config))
            if known.token_hash is not None and not _is_connector(hub, token):
                raise Problem(
                    "not_a_connector", f"{found.actor} is a creator of {known.actor.principal}, not"
                    " a connector of its own, so its orders would count as that person's work.",
                    "End it, then allow a new one: " + _retire(root, "--config", config))
        elif made is None and not found.token_file.is_relative_to(config.parent / TOKENS):
            # Not from here, so nobody knows where else that token is in use.
            raise Problem(
                "unknown_actor", f"{config.name} names {found.actor}, whom {project} does not"
                " know.", f"Take the entry of {project} out of the file, then repeat this.")
        principal = PRINCIPAL + sha256_hex(f"swarm-connector:{token}".encode())[:16]
        already = made is None and known is not None and known.token_hash is not None
        if not already:
            if made is not None:
                _write(config, [*body, {
                    "project": project, "actor": found.actor, "endpoint": str(found.endpoint),
                    "token_file": found.token_file.relative_to(config.parent).as_posix()}])
            try:
                # The code comes from the token, so that a repeat makes the same request.
                owner.enroll(found.actor, principal, ONLY, sharing._code(token))
            except SwarmError as error:  # refused, so that token is of no use
                if made is not None:
                    if before is None:
                        config.unlink()
                    else:
                        _replace(config, before.decode("utf-8"))
                    shutil.rmtree(made, ignore_errors=True)
                if error.code in ("id_taken", "different_request"):
                    raise Problem(
                        "actor_taken", f"{found.actor} already exists here. A retired name cannot"
                        " be used again.",
                        "Choose another --actor, or leave it out to get a new one.") from None
                raise
            hub.join(sharing._code(token), token)
        me = hub.access(token).connector_identity()
        if me.actor_id != found.actor:
            raise Problem("not_confirmed", "The hub does not confirm this access.",
                          "End it with: " + _retire(root, "--config", config), INCOMPLETE)
    waits = [text for role, text in (
        ("worker", " Your own worker does not, so they wait for one that you invite with"
                   " swarm share."),
        ("reviewer", " Your own reviewer does not, so results wait for a reviewer that does."))
        if not _covers_others(root, role)]
    return {
        "project": project, "actor": me.actor_id, "principal": me.principal, "config": str(config),
        **({"already_allowed": True} if already else {}),
        "reason": "Whoever can use this connector acts here as this one actor. It can place and"
                  " manage its own orders and read their results, and nothing else. Its orders"
                  " count as the work of others, so only agents that are shared for that take"
                  " them." + "".join(waits),
        "next": "The connector finds this on its next call, without a restart. End it with: "
                + _retire(root, "--config", config)}


def creators(root: Path) -> dict[str, Any]:
    """Everyone who may place orders, or could before, as the hub has them."""
    root = Path(root).resolve()
    project = sharing._project(root)
    with _authority(root, project) as (hub, owner):
        found = [record for record in _records(hub, _enrolled(owner))
                 if "creator" in record.actor.roles]
        waiting = [order.creator for order in owner.orders() if order.status in PENDING]
    return {"project": project, "creators": [{
        "actor": record.actor.actor_id, "principal": record.actor.principal,
        "state": _state(record), "own_commands": _is_own(root, record),
        "unfinished_orders": waiting.count(record.actor.actor_id)} for record in found]}


def retire(root: Path, config: Path | None = None, actor: str | None = None,
           cancel_orders: bool = False) -> dict[str, Any]:
    """End a creator's access at the hub, for good, and then take it out of `config`."""
    root = Path(root).resolve()
    project = sharing._project(root)
    if config is None and actor is None:
        raise Problem("no_actor", "Nobody was named.", "Give --config, --actor, or both.")
    if config is not None:
        config = _place(config)
        if not config.is_file():
            raise Problem("no_file", f"{config} does not exist.",
                          "Name the actor with --actor instead. To see them: " + _list(root))
    with (_alone(config) if config else contextlib.nullcontext()), \
            _authority(root, project) as (hub, owner):
        body, entries = _read(config) if config else ([], {})
        entry = entries.get(project)
        if config is not None:
            if entry is None:
                raise Problem("not_in_file", f"{config.name} has no access to {project}.",
                              "To see who does: " + _list(root))
            _same_project(config, project, entry, root)
            if actor not in (None, entry.actor):
                raise Problem("other_actor", f"{config.name} acts as {entry.actor} in {project}.",
                              "Name that one, or leave out --config.")
        name = check_id(actor or entry.actor, "actor")
        known = _record(hub, name)
        if known is None and entry is None:
            raise Problem("unknown_actor", f"{project} has no creator {name}.",
                          "To see them: " + _list(root))
        before = known is not None and known.retired_at is not None
        cancelled, left = [], []
        if known is not None:
            _connector_only(root, known)
            # Anyone who can change the file could put another creator's name there.
            token = entry.token() if entry else None
            if entry is not None and actor is None and known.token_hash is not None and (
                    token is None or known.token_hash != _hash(token)):
                raise Problem(
                    "wrong_token", f"{config.name} names {name}, but does not have the token of"
                    f" {name}.", "If that is the one to end, say so with: "
                    + _retire(root, "--config", config, "--actor", name))
            owner.retire(name)
            after = _record(hub, name)
            if after is None or after.retired_at is None:
                raise Problem("not_confirmed", f"The hub does not confirm that {name} is retired.",
                              "Repeat this command.", INCOMPLETE)
            for order in owner.orders():  # it can place no more of them from here on
                if order.creator != name or order.status not in PENDING:
                    continue
                if cancel_orders and _cancel(owner, order.order_id):
                    cancelled.append(order.order_id)
                elif not cancel_orders:
                    left.append(order.order_id)
        kept = False
        if entry is not None:
            _write(config, [item for item in body if item["project"] != project])
            kept = not _discard(config, entry)
    reason = (f"{name} never got access." if known is None else
              f"{name} had been retired already." if before else
              f"{name} is retired. The hub refuses it from now on, also wherever its token was"
              " copied.")
    if cancelled:
        reason += " A run that had already started is not stopped."
    if left:
        reason += " Its unfinished orders still count, and agents can still take open ones."
    if kept:
        reason += f" Its token file is still there, and of no use: {entry.token_file}"
    return {
        "project": project, "actor": name, "state": "not enrolled" if known is None else "retired",
        **({"config": str(config)} if config else {}),
        **({"already_retired": True} if before else {}),
        "cancelled_orders": cancelled, "unfinished_orders": left, "reason": reason,
        **({"next": "To cancel those orders: "
                    + _retire(root, "--actor", name, "--cancel-orders")} if left else {})}


def _cancel(owner: Access, order_id: str) -> bool:
    try:
        owner.cancel(order_id)
        return True
    except Conflict as error:
        if error.code != "already_approved":  # just now, so there is nothing left to cancel
            raise
        return False


def _is_connector(hub: Hub, token: str) -> bool:
    try:
        hub.access(token).connector_identity()
        return True
    except Denied as error:
        if error.code != "personal_identity":
            raise
        return False


def _covers_others(root: Path, role: str) -> bool:
    """Whether the project's own agent of this role is set up for the work of others."""
    try:
        options = service.read_config(root / role / "service.json").model["options"]
    except (service.ServiceError, KeyError, TypeError):
        return False
    return options.get("share") is not None


# --- the hub's records ---


@contextlib.contextmanager
def _authority(root: Path, project: str) -> Iterator[tuple[Hub, Access]]:
    with sharing._authority(root) as (hub, owner):
        if hub.project_id() != project:
            raise Problem("wrong_project", "The hub does not match project.json.",
                          "Put the right project.json back. Nothing was changed.")
        yield hub, owner


def _records(hub: Hub, names: list[str]) -> list[ActorRecord]:
    """The owner reads these from the project's own file. No port offers them."""
    with hub._store.transaction(write=False) as records:
        return [found for name in names if (found := records.actor(name)) is not None]


def _record(hub: Hub, actor: str) -> ActorRecord | None:
    return next(iter(_records(hub, [actor])), None)


def _enrolled(owner: Access) -> list[str]:
    after, names = 0, []
    while True:
        page = owner.events(after, 5000)
        names += [event.data["actor_id"] for event in page.events
                  if event.kind == "actor.enrolled"]
        if len(page.events) < 5000:
            return names
        after = page.cursor


def _hash(token: str) -> str:
    return sha256_hex(token.encode())


def _state(record: ActorRecord) -> str:
    return "retired" if record.retired_at is not None else \
        "not finished" if record.token_hash is None else "active"


def _own_token(root: Path) -> str | None:
    """That of the owner's own `swarm order ROOT`."""
    return _Entry("", root, root / "creator/token").token()


def _is_own(root: Path, record: ActorRecord) -> bool:
    token = _own_token(root)
    return token is not None and record.token_hash == _hash(token)


def _own_creator(project: str) -> Problem:
    return Problem(
        "own_creator", f"That is the creator that your own commands on {project} act as. A"
        " connector must not share it.", f"If a creator file uses it, take the entry of {project}"
        " out of the file and use swarm allow-creator. Nothing was changed.")


def _no_own_creators(config: Path, entries: dict[str, _Entry]) -> None:
    """Also for the other projects of the file, as one connector serves them all."""
    for project, entry in entries.items():
        token = entry.token()
        if token is not None and token == _own_token(entry.endpoint.resolve().parent.parent):
            raise _own_creator(project)


def _connector_only(root: Path, record: ActorRecord) -> None:
    name = record.actor.actor_id
    if record.actor.roles != ONLY:
        raise Problem("not_only_creator", f"{name} is not a creator only, but also or instead: "
                      + ", ".join(sorted(record.actor.roles - ONLY)) + ".",
                      "Name a creator. Nothing was changed. To see them: " + _list(root))
    if _is_own(root, record):
        raise _own_creator(sharing._project(root))


# --- the connector's files ---


def _place(config: Path) -> Path:
    path = Path(os.path.abspath(config))
    if path.is_symlink():  # its paths start where the link is, and a new file would replace it
        raise Problem("bad_place", f"{path} is a link.", "Name the file itself.")
    return path.parent.resolve() / path.name


def _apart(root: Path, config: Path) -> None:
    if sharing._within(config, root / "hub"):
        raise Problem("bad_place", "The hub's folder is for the hub alone.",
                      "Choose a --config in another folder.")
    for file in (*root.glob("*/service.json"), *root.glob("shared/*/service.json")):
        with contextlib.suppress(SharingError, OSError):
            model = (sharing._read_json(file) or {}).get("model")
            options = model.get("options") if type(model) is dict else None
            share = options.get("share") if type(options) is dict else None
            if type(share) is str and sharing._within(config, Path(share).resolve()):
                raise Problem("bad_place", f"Agents work for others in {share}, and the"
                              " connector's token must not be there.",
                              "Choose a --config in another folder.")


@contextlib.contextmanager
def _alone(config: Path) -> Iterator[None]:
    """One of these commands at a time for each file. A connector only ever reads it."""
    folder = config.parent / TOKENS
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.resolve() != folder:
        raise Problem("bad_place", f"{folder} must be an ordinary folder.",
                      "Choose a --config in another folder.")
    with contextlib.suppress(FileExistsError):  # the folder may be in a repository
        sharing._write_new(folder / ".gitignore", "*\n")
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        lease = service._only_one(folder / config.name)
        try:
            lease.__enter__()
            break
        except service.ServiceError:
            if time.monotonic() >= deadline:
                raise Problem("busy", f"Another command is changing {config.name}.",
                              "Repeat this when it is done. Nothing was changed.",
                              INCOMPLETE) from None
            time.sleep(0.05)
    try:
        yield
    finally:
        lease.__exit__(None, None, None)


def _read(config: Path) -> tuple[list[dict[str, Any]], dict[str, _Entry]]:
    """The entries as they are, to keep every one of them, and what the connector makes of
    them. A file that the connector would refuse is left alone."""
    if not os.path.lexists(config):
        return [], {}
    body = _json_object(config)
    entries = body["projects"] if body.keys() == {"projects"} else [body]
    try:
        if type(entries) is not list:
            raise creator_queues.Refused("bad_config")
        read = [creator_queues._config(entry, config.parent) for entry in entries]
        found = {item.project: _Entry(item.actor, item.endpoint, item.token_file)
                 for item in read}
        if len(found) != len(read):
            raise creator_queues.Refused("bad_config")
    except (creator_queues.Refused, SwarmError):
        raise Problem("bad_creator_file", f"{config} is not a usable creator file.",
                      "Correct it, or choose another --config. Nothing was changed.") from None
    return entries, found


def _same_project(config: Path, project: str, entry: _Entry, root: Path) -> None:
    if entry.endpoint.resolve() != (root / "hub" / "port").resolve():
        raise Problem(
            "other_project", f"{config.name} already has a project called {project}, in another"
            f" folder than {root}.", "Use another --config for this one. Nothing was changed.")


def _write(config: Path, entries: list[dict[str, Any]]) -> None:
    _replace(config, json.dumps({"projects": entries}, indent=2) + "\n")


def _replace(config: Path, text: str) -> None:
    """All of it or nothing. The connector may be reading it at this moment."""
    temporary = config.with_name(f".{config.name}.{new_id()}")
    try:
        with open(temporary, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            file.write(text.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        _when_free(lambda: os.replace(temporary, config))
    finally:
        temporary.unlink(missing_ok=True)


def _private(folder: Path) -> None:
    try:
        _make_private(folder)
    except SharingError:
        shutil.rmtree(folder, ignore_errors=True)
        raise Problem("not_private", f"{folder.parent} cannot keep a token private.",
                      "Choose a --config in a folder that only you can open.") from None


def _discard(config: Path, entry: _Entry) -> bool:
    """Delete the token if it was made here. False if it is still there. Any other file is
    the owner's own."""
    folder = entry.token_file.parent
    if entry.token_file.name == "token" and folder.parent == config.parent / TOKENS:
        shutil.rmtree(folder, ignore_errors=True)
    return not entry.token_file.exists()


# --- command line ---


def _retire(root: Path, *rest: str | Path) -> str:
    return _command(argparse.Namespace(root=root), "retire-creator", *(
        f'"{item}"' if isinstance(item, Path) else item for item in rest))


def _list(root: Path) -> str:
    return _command(argparse.Namespace(root=root), "creators")


def _run(command: Callable[[argparse.Namespace], dict[str, Any]]
         ) -> Callable[[argparse.Namespace], int]:
    def func(args: argparse.Namespace) -> int:
        try:
            try:
                found, code = command(args), DONE
            except SharingError as error:
                raise Problem("bad_project", f"{str(error)[:1].upper()}{str(error)[1:]}.",
                              "Give the folder that swarm init made.") from None
            except Denied as error:
                raise Problem(error.code, "The hub does not accept this project's owner token.",
                              "Use the project's own folder, with its hub folder complete."
                              ) from None
            except SwarmError as error:
                raise Problem(error.code, f"The request was refused: {error}.",
                              "Correct it and run the command again.") from None
            except sqlite3.Error:
                raise Problem("hub_unusable", "The hub's database cannot be used at this moment.",
                              "Repeat this command, which finishes what was begun.",
                              INCOMPLETE) from None
            except OSError as error:
                raise Problem("file_unusable", "A file cannot be used:"
                              f" {error.strerror or type(error).__name__}.", "Repeat this command"
                              " when that is solved. It finishes what was begun.",
                              INCOMPLETE) from None
            except KeyboardInterrupt:
                raise Problem("interrupted", "The command was interrupted.",
                              "Repeat it, which finishes what was begun.", INCOMPLETE) from None
        except Problem as problem:
            found, code = problem.facts, problem.exit_status
        _show(found, args.json)
        return code
    return func


def add_commands(subparsers: Any) -> None:
    """Add `allow-creator`, `creators` and `retire-creator`. Each sets `func`, which returns
    an exit status: 0 done, 2 refused, 3 not finished or not confirmed."""

    def add(name: str, run: Callable[[argparse.Namespace], dict[str, Any]], text: str, more: str
            ) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(name, help=text,
                                       description=f"{text[0].upper()}{text[1:]}. {more}")
        parser.add_argument("root", type=Path, metavar="ROOT", help="your project's folder")
        parser.add_argument("--json", action="store_true", help="print one JSON object")
        parser.set_defaults(func=_run(run))
        return parser

    parser = add(
        "allow-creator", lambda args: allow(args.root, args.config, args.actor),
        "let a connector place orders in your project",
        "The connector gets an identity of its own that can place orders and read their results,"
        " and nothing else. It is not you: only agents that are shared for the work of others take"
        " its orders. Repeat it with the same file and another ROOT to add a project, each"
        " with its own identity and token. Works whether or not the project is served.")
    parser.add_argument("--config", type=Path, required=True, metavar="FILE",
                        help="the connector's creator file, made if it is not there. Its other"
                             " projects stay as they are")
    parser.add_argument("--actor", metavar="NAME", help="what to call the connector in this"
                        " project (a new name)")

    add("creators", lambda args: creators(args.root), "list who can place orders in your project",
        "Also shows those that were retired.")

    parser = add(
        "retire-creator",
        lambda args: retire(args.root, args.config, args.actor, args.cancel_orders),
        "end a connector's access to your project for good",
        "The hub refuses it from then on, and the project is taken out of its file. Its other"
        " projects are not affected. Safe to repeat. Works whether or not the project is served.")
    parser.add_argument("--config", type=Path, metavar="FILE", help="the connector's creator file")
    parser.add_argument("--actor", metavar="NAME", help="the creator, if its file or token is lost."
                        " See swarm creators")
    parser.add_argument("--cancel-orders", action="store_true",
                        help="also cancel its unfinished orders, which agents could still take")
