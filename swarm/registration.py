"""Register one person's own project: a hub, a creator, a worker and a reviewer in one folder.

    ROOT/project.json    {"project", "principal"}, which is public
    ROOT/hub/            service.json, hub.db, owner-token, and port while the hub is served
    ROOT/creator/        token
    ROOT/worker/         service.json, token, consent.json, runs.db, journal.db, state/
    ROOT/reviewer/       service.json, token, consent.json, runs.db, state/

Each role is an actor with a token of its own, and all of them belong to the owner. By
registering, the owner agrees that their own agents do and review their own orders, of any
kind and without a limit or an end. Work that others had a part in is covered only for a role
that is given a folder to "share". A separate agent does that work inside the folder and the
role's own agent stays as it is and never gets any of it.

Each agent is made once, to check its options, and is not used. `state` and `cwd` are
absolute, so ROOT cannot be moved.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import _t3, agents, service, sharing
from .hub import Hub
from .local_consent import LocalConsent, LocalShare, save
from .protocol import Terms, check_id, new_id, new_token

PROVIDERS = ("codex", "claude", "t3")
FACTORY = "swarm.agents:make_model"
PRINCIPAL = "owner"
SHARES = {"worker": "worker", "reviewer": "review"}  # the reviewer service expects this name


class RegistrationError(Exception):
    """The project was not registered. The message is safe to show."""


def register(root: Path, project: str, cwd: Path, agents: Mapping[str, Mapping[str, Any]],
             capabilities: Iterable[str] = ()) -> dict[str, str]:
    """`agents` has the options of `swarm.agents` for "worker" and for "reviewer", and at
    least each one's `provider`. What is left out stays with that agent's own settings.
    With a `share`, a full path, that role also takes work that others had a part in, and
    `share_provider` chooses Claude Code (default) or Codex. The default `share_executable`
    is the role's own program if it uses that provider, otherwise the provider name.
    `capabilities` are what orders may need of the worker beyond their packet and result."""
    root, cwd = Path(root).resolve(), Path(cwd).resolve()
    check_id(project, "project")
    capabilities = Terms(capabilities=tuple(capabilities)).capabilities
    sharing_settings = {"share_executable", "share_provider", "share_read_only"}
    if any("share" not in agent and sharing_settings.intersection(agent)
           for agent in agents.values()):
        raise RegistrationError("settings for shared work need a folder to share")
    shares = [Path(agent["share"]) for agent in agents.values() if "share" in agent]
    for folder in (cwd, *shares):
        if not folder.is_dir():
            raise RegistrationError(f"this folder does not exist: {folder}")
    if any(root.is_relative_to(share) for share in shares):
        raise RegistrationError(f"the records and tokens in {root} must not be shared")
    threads = []
    for agent in agents.values():
        provider, thread = agent["provider"], agent.get("thread")
        # Native sessions compare IDs case-insensitively in _native._in_session.
        if provider in ("codex", "claude") and isinstance(thread, str):
            thread = thread.casefold()
        threads.append((provider, thread))
    if threads[0] == threads[1] and threads[0][1] is not None:
        raise RegistrationError("the reviewer must be independent; give it a thread of its own")
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise RegistrationError(f"choose a new or empty folder; something is in {root}")

    root.parent.mkdir(parents=True, exist_ok=True)
    staged = root.with_name(f".{root.name}.{new_id()}")
    staged.mkdir(mode=0o700)
    try:
        metadata = _write(staged, root, project, cwd, agents, capabilities)
        _publish(staged, root)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return metadata


def _publish(staged: Path, root: Path) -> None:
    """All at once. Neither step can remove or replace a folder that has something in it."""
    for delay in (0.05, 0.1, 0.2, 0.5, None):  # scanners briefly hold files on Windows
        try:
            with contextlib.suppress(FileNotFoundError):
                root.rmdir()
            os.rename(staged, root)
            return
        except OSError:
            if delay is None:
                raise RegistrationError(
                    f"{root} is in use, or something was just put there") from None
            time.sleep(delay)


def _write(root: Path, final: Path, project: str, cwd: Path,
           agents: Mapping[str, Mapping[str, Any]], capabilities: tuple[str, ...],
           ) -> dict[str, str]:
    """Everything, in `root`, which becomes `final`."""
    # The folder holds tokens, so Git must not pick it up if it is inside a repository.
    (root / ".gitignore").write_text("*\n", encoding="ascii")
    tokens = {"owner": new_token()}
    (root / "hub").mkdir()
    _new(root / "hub/owner-token", tokens["owner"])
    with Hub.create(root / "hub/hub.db", project, "owner", PRINCIPAL, tokens["owner"]) as hub:
        owner = hub.access(tokens["owner"])
        for role in ("creator", "worker", "reviewer"):
            (root / role).mkdir()
            code, tokens[role] = new_token(), new_token()
            _new(root / role / "token", tokens[role])
            owner.enroll(role, PRINCIPAL, [role], code)
            hub.join(code, tokens[role])
        terms = Terms(capabilities=capabilities)
        owner.offer_share(SHARES["worker"], "worker", terms)
        owner.consent(SHARES["worker"], terms)
    _json(root / "hub/service.json", {"role": "authority", "db": "hub.db", "endpoint": "port"})

    for role in ("worker", "reviewer"):
        folder = root / role
        (folder / "state").mkdir()
        options = {**agents[role], "cwd": str(cwd), "state": str(final / role / "state")}
        if "share" in options:
            provider = options.get("share_provider", "claude")
            own = options.get("executable") if options["provider"] == provider else None
            options.setdefault("share_executable", own or provider)
        if role == "worker" and capabilities:
            options["capabilities"] = list(capabilities)
        _check(role, options)
        _json(folder / "service.json", {
            "role": role, "endpoint": "../hub/port", "token_file": "token", "project": project,
            "owner": PRINCIPAL, "actor": role, "consent": "consent.json", "ledger": "runs.db",
            **({"journal": "journal.db"} if role == "worker" else {}),
            "model": {"factory": FACTORY, "options": options}})
        with contextlib.redirect_stdout(io.StringIO()):  # its line is for a service's log
            service.initialize(folder / "service.json")
        save(folder / "consent.json", LocalConsent(PRINCIPAL, (
            LocalShare(SHARES[role], project, service.HARNESS, own_work_only="share" not in options),)))
    metadata = {"project": project, "principal": PRINCIPAL}
    _json(root / "project.json", metadata)
    return metadata


def _check(role: str, options: dict[str, Any]) -> None:
    """The service would refuse these too, or never take the work of others, but it cannot
    say why in its log."""
    module, _, name = FACTORY.partition(":")
    make_model = getattr(importlib.import_module(module), name)
    try:
        make_model(options)
        if options["provider"] == "t3":
            _t3.validate_options(options)
        if "share" in options:
            shared = sharing.for_others(options)
            program = agents._find(shared["executable"])
            if program is None:
                raise RegistrationError(f"the {shared['provider']} program for shared work"
                                        " was not found")
            sharing.configure({**shared, "executable": program})
    except Exception as error:
        raise RegistrationError(f"the {role} cannot be used: {error or type(error).__name__}"
                                ) from error


def _json(path: Path, body: Mapping[str, Any]) -> None:
    _new(path, json.dumps(body, indent=2) + "\n")


def _new(path: Path, text: str) -> None:
    with open(path, "x", encoding="ascii", newline="\n",
              opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        handle.write(text)
