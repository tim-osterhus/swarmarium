"""The `swarmarium` command. `swarm`, its first name, and `python -m swarm` are the same.

`init` registers a project of your own and `serve` runs it: hub, worker and reviewer, as
threads of one process. Each is the ordinary `swarm.service`, which owns all of the work.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any

from . import connect, creator, device_invite, inbox, service, sharing
from .protocol import SwarmError
from .registration import PROVIDERS, RegistrationError, register

VERSION = "0.5.0"  # as in pyproject.toml
ROLES = ("hub", "worker", "reviewer")

# Option of `swarm.agents`: what the flag is called and how it is explained.
_SETTINGS: dict[str, tuple[str, dict[str, Any]]] = {
    "model": ("model", {"metavar": "NAME", "help": "the agent's own default if left out"}),
    "effort": ("effort", {"metavar": "LEVEL", "help": "the agent's own default if left out"}),
    "thread": ("thread", {"metavar": "ID", "help": "use this existing thread"}),
    "executable": ("executable", {"metavar": "PATH"}),
    "provider_instance": ("provider-instance", {"metavar": "ID", "help": "t3 only"}),
    "project": ("t3-project", {"metavar": "ID", "help": "t3 only"}),
    "share": ("share", {"metavar": "FOLDER", "help": "also take on work that others had a part in."
                        " The shared agent is confined to this folder. Your own work stays"
                        " with the agent above"}),
    "share_provider": ("share-provider", {
        "choices": sharing.PROVIDERS, "help": sharing.PROVIDER_HELP}),
    "share_executable": ("share-executable", {
        "metavar": "PATH", "help": "the program for shared work, if not the usual one"}),
    "capacity": ("capacity", {"metavar": "N", "type": int, "help": "jobs at the same time"}),
}


def _name() -> str:
    """What this was started as, so that the commands it suggests exist here."""
    return {"swarm": "swarm", "__main__": "python -m swarm"}.get(
        Path(sys.argv[0]).stem.lower(), "swarmarium")


def _included(module: str) -> Any:
    """A module of this package that a copy can lack, or None. Its own errors are not hidden."""
    if importlib.util.find_spec(f"{__package__}.{module}") is None:
        return None
    return importlib.import_module(f".{module}", __package__)


# --- init ---


def _init(args: argparse.Namespace) -> int:
    cwd = args.cwd.resolve()
    project = args.project or re.sub(r"[^A-Za-z0-9._-]+", "-", cwd.name).strip("-._")[:128]
    if not project:
        raise RegistrationError("choose a name with --project")
    root = args.root.resolve()
    register(root, project, cwd, {role: _agent(args, role) for role in ("worker", "reviewer")},
             args.capability)
    others = [role for role in ("worker", "reviewer") if getattr(args, f"{role}_share")]
    print(f"Registered {project} in {root}\n"
          f"Your own {args.worker} does the work and your own {args.reviewer} reviews it.\n"
          f"Work that others had a part in: {' and '.join(others) or 'not covered'}\n"
          f'Start it with: {_name()} serve "{root}"\n'
          f'Then, in another window: {_name()} order "{root}" "What you want done"')
    return service.DONE


def _agent(args: argparse.Namespace, role: str) -> dict[str, Any]:
    found = {"provider": getattr(args, role)}
    if role == "worker" and args.worker_share_read_only:
        found["share_read_only"] = True
    for option, (flag, _) in _SETTINGS.items():
        value = getattr(args, f"{role}_{flag.replace('-', '_')}")
        if value is None:
            continue
        if value == "" or option == "capacity" and value < 1:
            raise RegistrationError(f"--{role}-{flag} needs a value"
                                    + (" of at least 1" if option == "capacity" else ""))
        if option == "share" or option in ("executable", "share_executable") and (
                Path(value).name != value):
            value = str(Path(value).resolve())  # a bare program name is looked up on PATH
        found[option] = value
    return found


# --- serve ---


def serve(root: Path, stop: threading.Event) -> int:
    """Run all three roles until `stop` is set or one of them ends, and return an exit
    status. Starting again continues: everything a role knows is in its own files."""
    root = Path(root).resolve()
    if not (root / "project.json").is_file():
        raise RegistrationError(f"no project is registered in {root};"
                                f" see {_name()} init --help")
    _note_earlier_shares(root)
    # The hub goes last, so that the others can still report what they were doing.
    stop_agents, stop_hub, statuses = threading.Event(), threading.Event(), {}

    def run(role: str) -> None:
        status = service.FAILED
        try:
            status = service.serve(root / role / "service.json",
                                   stop_hub if role == "hub" else stop_agents)
        except service.ServiceError as error:
            status = service.REFUSED
            service._say(None, "refused", role=role, error=error.code, detail=error.detail)
        except Exception as error:  # its text could name files or repeat contents
            service._say(None, "failed", role=role, error=type(error).__name__)
        finally:
            statuses[role] = status
            ended.set()

    ended = threading.Event()
    threads = {role: threading.Thread(target=run, args=(role,), name=role, daemon=True)
               for role in ROLES}
    try:
        for thread in threads.values():
            thread.start()
        while not stop.is_set() and not ended.wait(service.SLICE):
            pass
    finally:
        stop_agents.set()
        for role in ("worker", "reviewer"):
            _join(threads[role])
        stop_hub.set()
        _join(threads["hub"])
    return next((status for status in (service.FAILED, service.REFUSED)
                 if status in statuses.values()), service.DONE)


def _note_earlier_shares(root: Path) -> None:
    """An earlier `init` put the shared folder in the place of the role's own, and did not
    keep that one. Its config stays valid, but only its owner can say where own work belongs."""
    for role in ("worker", "reviewer"):
        try:
            options = service.read_config(root / role / "service.json").model["options"]
        except service.ServiceError:
            continue  # the role itself says so
        if options.get("share") is not None and options.get("share_executable") is None:
            service._say(None, "notice", role=role, notice="own_work_in_shared_folder", next=(
                "An earlier version registered this role, so your own work is also confined to"
                " the shared folder. To change that, set cwd in its service.json to your own"
                " folder, add share_executable, and start this again."))


def _join(thread: threading.Thread) -> None:
    while thread.is_alive():  # in slices, so that Windows can deliver a second interrupt
        thread.join(service.SLICE)


def _serve(args: argparse.Namespace) -> int:
    stop = threading.Event()
    service._stop_on_signals(stop)
    return serve(args.root, stop)


# --- command line ---


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=_name(), description="Orders for your own agents: one"
                                     " does the work, and an independent one reviews it.")
    parser.add_argument("--version", action="version", version=f"swarmarium {VERSION}")
    commands = parser.add_subparsers(metavar="COMMAND", required=True)

    init = commands.add_parser(
        "init", help="register a project of your own",
        description="Register a project of your own. This is also your consent that these two"
                    " agents of yours do and review your own orders, of any kind and without a"
                    " limit or an end. They run with their own usual settings and your rights."
                    " Work that others had a part in is covered only for a role with a"
                    " folder to share, and never reaches your own agent."
                    f" Nothing starts before {_name()} serve.")
    init.add_argument("root", type=Path, metavar="ROOT",
                      help="a new or empty folder for its records and tokens. Keep it private")
    init.add_argument("--project", metavar="NAME", help="the name of the --cwd folder if left out")
    init.add_argument("--cwd", type=Path, default=Path("."), metavar="FOLDER",
                      help="where the agents work, the current folder if left out")
    init.add_argument("--capability", action="append", default=[], metavar="NAME",
                      help="something else that orders may need of the worker. Can be repeated")
    for role in ("worker", "reviewer"):
        group = init.add_argument_group(role)
        group.add_argument(f"--{role}", required=True, choices=PROVIDERS)
        for flag, how in _SETTINGS.values():
            group.add_argument(f"--{role}-{flag}", **how)
        if role == "worker":
            group.add_argument("--worker-share-read-only", action="store_true",
                               help="withhold project.write from shared work only"
                                    " (requires --worker-share)")
    init.set_defaults(func=_init)

    run = commands.add_parser(
        "serve", help="run the hub, worker and reviewer of a project",
        description="Run the hub, worker and reviewer of a project until Ctrl+C. Run it again to"
                    " continue. Prints a line of JSON for each change.")
    run.add_argument("root", type=Path, metavar="ROOT")
    run.set_defaults(func=_serve)

    # Listed for --help only. `main` hands them over whole.
    commands.add_parser("service", help="run a single role from its config file", add_help=False)
    if importlib.util.find_spec(f"{__package__}.creator_mcp"):
        commands.add_parser("creator-mcp", add_help=False,
                            help="serve order tools to an agent, over MCP")
    creator.add_commands(commands)
    inbox.add_commands(commands)
    sharing.add_commands(commands)
    device_invite.add_commands(commands)
    connect.add_commands(commands)
    if admin := _included("creator_admin"):
        admin.add_commands(commands)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["service"]:
        return service.main(argv[1:])
    # Before anything touches stdout, which carries the protocol. Only this needs the MCP package.
    if argv[:1] == ["creator-mcp"] and (server := _included("creator_mcp")):
        return server.main(argv[1:])
    for stream in (sys.stdout, sys.stderr):  # a folder's name may not fit a redirected one
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = _parser().parse_args(argv)
    try:
        return args.func(args)
    except (RegistrationError, SwarmError) as error:
        print(f"swarm: {error}", file=sys.stderr)
        return service.REFUSED
    except OSError as error:
        print(f"swarm: {error.strerror or type(error).__name__}", file=sys.stderr)
        return service.FAILED


if __name__ == "__main__":
    sys.exit(main())
