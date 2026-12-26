"""Let an agent work for other people inside one folder that its owner chose.

This applies only where the options of `swarm.agents` have a "share". The owner's own agent
is not touched: `for_others` makes the options of a second one, beside it.

`configure` gives the program's arguments that hold it to that folder, and `scope` says what
that covers. Both look again each time, and both give nothing if anything is in doubt. The
boundary is Claude Code's restricted mode or Codex's isolated dynamic tools and our file
handlers. Neither is operating system isolation. docs/sharing.md has the limits.

`swarm share`, `accept` and `withdraw` manage the permission. Each contributor has a folder:

    offer.json          who is invited to what, written by `share`
    participant-token   agrees and withdraws. No service uses it
    token               the worker's own
    service.json, consent.json, runs.db, journal.db, state/    made by `accept`
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from . import local_consent, service
from .harness import EXCHANGE_CAPABILITIES, NotSent, UnsafeInput, check_input_names
from .hub import Hub
from .local_consent import ConsentUnreadable, LocalConsent, LocalShare
from .loopback import LoopbackError
from .project_port import ProjectClient
from .protocol import Denied, SwarmError, Terms, check_id, new_id, new_token, sha256_hex

READ, WRITE = "project.read", "project.write"
CAPABILITIES = (READ, WRITE)
PROVIDERS = ("claude", "codex")
PROVIDER_HELP = ("Claude Code with --restricted (default), or Codex with isolated dynamic"
                 " tools in its app-server. Codex gets only text file tools in a fresh thread."
                 " T3 is personal only because its CLI cannot confine indirect tools and"
                 " delegation.")
FACTORY = "swarm.agents:make_model"
JOBS = ".swarm-jobs"  # where `swarm.agents` puts the files of each order

# Everything a shared agent may be given. Anything else, such as an existing thread, could
# bring in work, tools or folders that nobody meant to share.
_OPTIONS = {"provider", "cwd", "share", "state", "executable", "model", "effort", "capacity",
            "capabilities"}
_FLAGS = ("--restricted", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands",
          "--no-chrome", "--tools", "--permission-mode", "--permission-prompts", "--settings")
# What --help has to promise. Without these words the program is not used for others.
_PROMISES = ("removes the built-in tools that run commands or code",
             "confines the file tools to the working directories",
             "Only use MCP servers from --mcp-config, ignoring all other MCP configurations")
_HELP_SECONDS = 60.0

# Text in an order must not steer the program: "@path" would attach a file.
ENVIRONMENT = {
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
_SETTINGS = json.dumps({
    "disableAllHooks": True, "env": ENVIRONMENT,
    # These come with the program and are on even in safe mode.
    "enabledPlugins": {f"cc-plugin-{name}@builtin": False for name in (
        "agents-md", "telemetry", "privacy", "plugin-authoring")}})

_TOKENS = {"token", "owner-token", "participant-token"}
_DATABASES = {"hub.db", "runs.db", "journal.db"}
_SECRET = re.compile(rb"[\x21-\x7e]{32,512}\s*")
_NAME_SURROGATE = 0x20000000  # Windows reparse tags that lead elsewhere


class SharingError(ValueError):
    """This may not be shared as it is. The message is for the person at this computer."""


# --- the boundary ---


def for_others(options: Mapping[str, Any]) -> dict[str, Any]:
    """The options of the agent that is confined to the "share", from those of its owner's
    own agent. It gets no thread, folder or tool of that one. A model and an effort are names
    of one provider, so they count here only if both agents use that provider."""
    provider = options.get("share_provider")
    if provider is None:
        provider = "claude"
    if provider not in PROVIDERS:
        raise SharingError(PROVIDER_HELP)
    kept = ["share", "state", "capacity"]
    if options["provider"] == provider:
        kept += ["model", "effort"]
    allowed = (READ,) if options.get("share_read_only") else CAPABILITIES
    return {**{name: options[name] for name in kept if options.get(name) is not None},
            "provider": provider, "cwd": options["share"],
            "executable": options["share_executable"],
            "capabilities": [name for name in options.get("capabilities") or ()
                             if name in allowed]}


def configure(options: dict) -> list[str]:
    """The arguments for Claude's restricted mode or Codex's app-server, [] if unshared. Raises
    `SharingError` if the folder must not be shared or cannot be held to."""
    if options.get("share") is None:
        return []
    _check_folder(options)
    _check_program(options)
    if options["provider"] == "codex":
        from ._shared_codex import SERVER
        return list(SERVER)
    writes = WRITE in (options.get("capabilities") or ())
    return [
        "--restricted", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands",
        "--no-chrome",
        "--tools", "Read,Glob,Grep" + (",Edit,Write" if writes else ""),
        # Changes in the folder were agreed to. Whatever else would ask a person is refused.
        "--permission-mode", "acceptEdits" if writes else "dontAsk",
        "--permission-prompts", "none", "--settings", _SETTINGS]


def scope(options: dict) -> frozenset[str]:
    """What the agent is held to the shared folder for, checked now. Empty if it is not."""
    if options.get("share") is None:
        return frozenset()
    try:
        configure(options)
    except (SharingError, OSError):
        return frozenset()
    return EXCHANGE_CAPABILITIES | frozenset(options.get("capabilities") or ())


def _check_folder(options: Mapping[str, Any]) -> None:
    if options.get("provider") not in PROVIDERS:
        raise SharingError(PROVIDER_HELP)
    if any(value is not None and name not in _OPTIONS for name, value in options.items()):
        raise SharingError("a shared agent takes no thread and no other provider's options")
    if not set(options.get("capabilities") or ()) <= set(CAPABILITIES):
        raise SharingError(f"a shared agent can offer only {READ} and {WRITE}")
    paths = {}
    for name in ("share", "cwd", "state", "executable"):
        value = options.get(name)
        if type(value) is not str or not os.path.isabs(value):
            raise SharingError(f"{name} must be a full path")
        paths[name] = Path(value)
    share = paths["share"]
    if share != paths["cwd"]:
        raise SharingError("share must be the same folder as cwd")
    if not share.is_dir() or share.resolve() != share:
        raise SharingError("share must be an existing folder, by its real path")
    if share == Path(share.anchor):
        raise SharingError("a whole drive cannot be shared; choose a folder for this project")
    if _overlap(share, paths["state"]):
        raise SharingError("the private run records and the shared folder must be apart")

    home = Path.home()
    profiles = [home / name for name in (".claude", ".codex", ".t3", ".ssh", ".aws", ".gnupg")]
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "T3CODE_HOME"):
        value = os.environ.get(key, "")
        if value.strip():
            profiles.extend((Path(value), Path(value.strip()).expanduser()))
    if _within(home, share) or any(_overlap(share, profile) for profile in profiles):
        raise SharingError("your home folder, private credentials and agent records cannot"
                           " be shared")
    # Whoever can change these would decide what runs here next.
    for path in (Path(__file__).parent, Path(sys.prefix), Path(sys.executable),
                 *map(Path, _program(options))):
        if _within(path, share):
            raise SharingError("the shared folder holds a program that these services run;"
                               " install it somewhere else")
    _check_contents(share)


def _check_contents(share: Path, eligible: Callable[[Path, os.stat_result], bool] | None = None
                    ) -> None:
    """Refuse links that lead out, and the tokens and records of any role."""
    folders = [share]
    # A regular file may also have names outside the share. Account for every name
    # before allowing the file to be edited. Links wholly within the project are fine.
    links: dict[tuple[int, int], int] = {}
    while folders:
        try:
            with os.scandir(folders.pop()) as found:
                entries = list(found)
        except OSError:
            raise SharingError("part of the shared folder cannot be checked") from None
        for entry in entries:
            path = Path(entry.path)
            shown = path.relative_to(share)
            try:
                # Windows DirEntry.stat does not report the link count or file index.
                info = path.lstat()
            except FileNotFoundError:
                continue  # an agent at work here just removed it
            except OSError:
                raise SharingError(f"this cannot be checked: {shown}") from None
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & _NAME_SURROGATE:
                if not _within(path, share):
                    raise SharingError(f"this link leads out of the shared folder: {shown}")
            elif stat.S_ISDIR(info.st_mode):
                folders.append(path)
            elif not stat.S_ISREG(info.st_mode):
                raise SharingError(f"only ordinary files can be shared: {shown}")
            elif _private(path, shown):
                raise SharingError(f"these private records must not be shared: {shown}")
            elif info.st_nlink > 1 and (eligible is None or eligible(shown, info)):
                key = (info.st_dev, info.st_ino)
                links[key] = links.get(key, info.st_nlink) - 1
    if any(links.values()):
        raise SharingError("a file has a hard link outside the shared folder")


def _private(path: Path, shown: Path) -> bool:
    name = path.name.lower()
    if name not in _TOKENS | _DATABASES | {"service.json", "consent.json",
                                            "auth.json", ".credentials.json"}:
        return False
    if len(shown.parts) >= 4 and shown.parts[0] == JOBS and shown.parts[2] == "inputs":
        # Orders name their own supplied files. A role elsewhere under .swarm-jobs is private.
        return False
    try:
        with open(path, "rb") as handle:
            content = handle.read(65536)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # it cannot be ruled out
    if name in _TOKENS:
        return _SECRET.fullmatch(content) is not None
    if name in _DATABASES:
        return content.startswith(b"SQLite format 3\0")
    if name in ("auth.json", ".credentials.json"):
        return any(key in content for key in (b'"OPENAI_API_KEY"', b'"access_token"',
                                               b'"refresh_token"', b'"claudeAiOauth"'))
    try:
        body = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return False
    return type(body) is dict and (body.get("format") == local_consent.CONSENT_FORMAT
                                   or body.get("role") in ("authority", "worker", "reviewer"))


def _within(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder)


def _overlap(one: Path, other: Path) -> bool:
    return _within(one, other.resolve()) or _within(other, one.resolve())


def _program(options: Mapping[str, Any]) -> list[str]:
    """The same command that `swarm._native` runs."""
    from ._native import _program as command

    try:
        return command(options["executable"])
    except NotSent as error:
        raise SharingError(f"the {options['provider']} program cannot be used: {error}") from None


def _check_program(options: Mapping[str, Any]) -> None:
    if options.get("provider") == "codex":
        from ._shared_codex import supports_isolation
        command = _program(options)
        try:
            files = tuple((info.st_mtime_ns, info.st_size) for info in map(os.stat, command))
            if supports_isolation(tuple(command), files):
                return
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass
        raise SharingError("this Codex app-server did not show support for isolated dynamic"
                           " tools and confirmation of their use")
    if _managed():
        raise SharingError("an administrator's Claude Code settings apply on this computer, and"
                           " they can add tools and folders")
    command = _program(options)
    try:
        # A program that was replaced, as by an update, is asked again.
        files = tuple((info.st_mtime_ns, info.st_size) for info in map(os.stat, command))
        said = _help(tuple(command), files)
    except (OSError, subprocess.SubprocessError):
        raise SharingError("the claude program did not show its --help") from None
    if not all(f"{flag} " in said for flag in _FLAGS) or not all(
            promise in said for promise in _PROMISES):
        raise SharingError("this version of Claude Code does not promise to stay in a folder;"
                           " update it")


@functools.lru_cache(maxsize=8)
def _help(command: tuple[str, ...], files: tuple) -> str:
    done = subprocess.run(
        [*command, "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd=Path(command[0]).parent, timeout=_HELP_SECONDS, check=True,
        env={**os.environ, "DISABLE_AUTOUPDATER": "1"},
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return " ".join(done.stdout.decode("utf-8", "replace").split())


def _managed() -> bool:
    """Whether settings that --restricted does not turn off are installed here."""
    if sys.platform == "win32":
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                winreg.OpenKey(root, r"SOFTWARE\Policies\ClaudeCode").Close()
                return True
            except FileNotFoundError:
                pass
            except OSError:
                return True
        folder = Path(os.environ.get("ProgramFiles", r"C:\Program Files"), "ClaudeCode")
    elif sys.platform == "darwin":
        folder = Path("/Library/Application Support/ClaudeCode")
    else:
        folder = Path("/etc/claude-code")
    return os.path.lexists(folder)


# --- the operator of the project ---


def invite(root: Path, principal: str, folder: Path | None = None) -> dict[str, Any]:
    """Let `principal` in and offer them a share. Nothing is shared until they accept.
    Repeating it finishes what was cut short, or offers a new share after a withdrawal."""
    root = Path(root).resolve()
    project = _project(root)
    check_id(principal, "principal")
    if folder is None:
        try:
            check_input_names([principal])
        except UnsafeInput:
            raise SharingError("that name cannot be a folder here; choose one with --folder"
                               ) from None
        folder = root / "shared" / principal
    folder = Path(folder).resolve()
    if _within(folder, root / "hub"):
        raise SharingError("keep the contributor's folder out of the hub's")
    offer = {"project": project, "principal": principal, "actor": f"{principal}.worker",
             "share_id": f"shared-{new_id()}", "endpoint": str(root / "hub/port"),
             "capabilities": list(CAPABILITIES)}
    with _authority(root) as (hub, owner):
        if principal == owner.me().principal:
            raise SharingError("that is the owner of this project; name another person")
        made = _make_folder(folder)
        try:
            known = _read_json(folder / "offer.json")
            if known is None:
                _write_json(folder / "offer.json", offer)
            elif all(known.get(name) == offer[name]
                     for name in ("project", "principal", "endpoint", "actor")):
                _validate_offer(folder, known)
                offer = known
            else:
                raise SharingError(f"another invitation is in {folder}")
            participant = _token(folder / "participant-token")
            worker = _token(folder / "token")
            # The codes come from the tokens, so that a repeat makes the same requests.
            person = f"{principal}.participant"
            owner.enroll(person, principal, ["participant"], _code(participant))
        except SwarmError as error:  # refused, so these tokens are of no use
            if made:
                shutil.rmtree(folder, ignore_errors=True)
            if isinstance(error, Denied) and error.code == "principal_taken":
                raise SharingError(f"{principal} already takes part in this project, with tokens"
                                   " that are kept somewhere else") from None
            raise
        hub.join(_code(participant), participant)
        hub.access(participant).enroll(offer["actor"], principal, ["worker"], _code(worker))
        hub.join(_code(worker), worker)
        if any(share.share_id == offer["share_id"] and share.withdrawn_by
               for share in owner.shares()):  # that one has ended for good
            offer = {**offer, "share_id": f"shared-{new_id()}"}
            _write_json(folder / "offer.json", offer, replace_it=True)
        owner.offer_share(offer["share_id"], offer["actor"],
                          Terms(capabilities=tuple(offer["capabilities"])))
    return {**offer, "folder": folder}


def end(root: Path, principal: str) -> list[str]:
    """The operator's own end of every share of `principal`. Needs no running service."""
    root = Path(root).resolve()
    _project(root)
    with _authority(root) as (_, owner):
        live = [share.share_id for share in owner.contributor_shares(principal)
                if share.withdrawn_by is None]
        for share_id in live:
            owner.withdraw(share_id)
    return live


@contextlib.contextmanager
def _authority(root: Path) -> Iterator[tuple[Hub, Any]]:
    if not (root / "hub/hub.db").is_file():
        raise SharingError(f"no hub is in {root}")
    token = (root / "hub/owner-token").read_text("ascii").strip()
    with Hub(root / "hub/hub.db") as hub:
        yield hub, hub.access(token)


def _project(root: Path) -> str:
    found = _read_json(root / "project.json")
    if found is None:
        raise SharingError(f"no project is registered in {root}")
    return check_id(found.get("project"), "project")


def _reviews_others(root: Path) -> bool:
    """Whether the project's own reviewer is set up for work that others had a part in."""
    model = (_read_json(root / "reviewer/service.json") or {}).get("model") or {}
    return bool((model.get("options") or {}).get("share"))


# --- the contributor ---


def worker_options(folder: Path, root: Path, directory: Path, *, provider: str = "claude",
                   read_only: bool = False, model: str | None = None,
                   effort: str | None = None, executable: str | None = None) -> dict[str, Any]:
    """The options that these choices give a worker with its records in `folder`, below the
    private `root`. Raises if it could not be held to them. Asks no hub and writes nothing."""
    share = Path(directory).resolve()
    if not share.is_dir():
        raise SharingError(f"this folder does not exist: {share}")
    if _overlap(share, folder) or _overlap(share, root):
        raise SharingError("share a folder apart from the project's records and tokens")
    if provider not in PROVIDERS:
        raise SharingError(PROVIDER_HELP)
    from .agents import _find, make_model
    program = _find(executable or provider)
    if program is None:
        raise SharingError(f"the {provider} program was not found; name it with --executable")
    allowed = [READ] if read_only else list(CAPABILITIES)
    options = {"provider": provider, "cwd": str(share), "share": str(share),
               "state": str(folder / "state"), "capabilities": allowed,
               "executable": program}
    options |= {name: value for name, value in (("model", model), ("effort", effort))
                if value is not None}
    try:
        make_model(options)  # checks the options and starts nothing
    except ValueError as error:
        raise SharingError(str(error)) from None
    configure(options)
    return options


def _config(offer: Mapping[str, Any], options: Mapping[str, Any],
            codex_home: Path | None = None) -> dict[str, Any]:
    """`service.json`. With `codex_home` the worker runs under that Codex profile or not at all."""
    model = {"factory": FACTORY, "options": dict(options)}
    if codex_home is not None:
        model = {"factory": "swarm.connect:make_model",
                 "options": {**options, "codex_home": str(codex_home)}}
    return {
        "role": "worker", "endpoint": offer["endpoint"], "token_file": "token",
        "project": offer["project"], "owner": offer["principal"], "actor": offer["actor"],
        "consent": "consent.json", "ledger": "runs.db", "journal": "journal.db", "model": model}


def accept(folder: Path, directory: Path, *, codex_home: Path | None = None, **choices: Any
           ) -> dict[str, Any]:
    """Agree to one offer, for one directory, with the `choices` of `worker_options`.
    `consent.json`, without which nothing runs, is written last, so repeating this finishes
    what was cut short."""
    folder, offer = _offer(folder)
    options = worker_options(folder, Path(offer["endpoint"]).parent.parent, directory, **choices)
    share, allowed = Path(options["share"]), options["capabilities"]
    owner, consent = offer["principal"], folder / "consent.json"
    before = local_consent.load(consent, owner)
    now = before.find(offer["project"], offer["share_id"])
    if now is not None:
        raise SharingError("this share was withdrawn; ask the operator for a new one"
                           if now.revoked else "this share was already accepted; withdraw it"
                           " before you choose another folder")
    client = _participant(folder, offer)
    current = next((s for s in client.shares() if s.share_id == offer["share_id"]
                    and s.worker == offer["actor"]), None)
    if current is None or current.withdrawn_by:
        raise SharingError("this share is unavailable; ask the operator for a new one")
    # Both the worker's tool list and its terms at the hub obey the contributor's choice.
    # An invitation on disk cannot widen the actual offer.
    allowed = [name for name in allowed if name in offer["capabilities"]
               and name in current.offered.capabilities]
    config = _config(offer, {**options, "capabilities": allowed}, codex_home)
    if not all((folder / name).exists() for name in ("runs.db", "journal.db")):
        _write_json(folder / "service.json", config, replace_it=True)
        with contextlib.redirect_stdout(io.StringIO()):  # its line is for a service's log
            service.initialize(folder / "service.json")
    (folder / "state").mkdir(mode=0o700, exist_ok=True)
    # A running service keeps the folder it started with, so it must not see a new consent.
    with service._only_one(folder / "runs.db"):
        client.consent(offer["share_id"], Terms(capabilities=tuple(allowed)))
        _write_json(folder / "service.json", config, replace_it=True)
        local_consent.save(consent, LocalConsent(owner, (
            *(replace(old, revoked=True) for old in before.shares),
            LocalShare(offer["share_id"], offer["project"], service.HARNESS))))
    return {**offer, "capabilities": allowed, "directory": share, "config": folder / "service.json"}


def withdraw(folder: Path) -> list[str]:
    """End it here first, which needs no hub, and then at the hub. Both are tried. Raises
    unless both are certain, and is safe to repeat. Returns the attempts that had begun."""
    folder, offer = _offer(folder)
    local = _revoke(folder / "consent.json", offer["principal"])
    try:
        receipt = _participant(folder, offer).withdraw(offer["share_id"])
        problem = ""
    except (SwarmError, OSError) as error:  # `LoopbackError` is an OSError
        problem = str(getattr(error, "code", type(error).__name__))
    if local or problem:
        raise SharingError(
            "On this side: " + (f"not withdrawn ({local}). Stop this worker's service, make"
                                " consent.json usable and repeat this. " if local
                                else "withdrawn. ")
            + "At the hub: " + (f"not confirmed ({problem}). Repeat this while the project is"
                                " served" if problem else "withdrawn"))
    return list(receipt.result["unresolved"])


def _revoke(path: Path, owner: str) -> str:
    """Revoke everything, and return why that is not certain. An unreadable file permits
    nothing now, but could be readable again in a moment and still hold the consent."""
    for delay in (0.05, 0.1, 0.2, 0.5, None):  # a service that reads it can be in the way
        try:
            found = local_consent.load(path, owner)
            if not all(share.revoked for share in found.shares):
                local_consent.save(path, replace(found, shares=tuple(
                    replace(share, revoked=True) for share in found.shares)))
            return ""
        except ConsentUnreadable as error:
            problem, passing = "unreadable", isinstance(error.__cause__, OSError)
        except OSError:
            problem, passing = "in use", True
        if delay is None or not passing:
            break
        time.sleep(delay)
    return problem


def _offer(folder: Path) -> tuple[Path, dict[str, Any]]:
    folder = Path(folder).resolve()
    found = _read_json(folder / "offer.json")
    if found is None:
        raise SharingError(f"no invitation is in {folder}")
    _validate_offer(folder, found)
    return folder, found


def _validate_offer(folder: Path, found: Mapping[str, Any]) -> None:
    caps = found.get("capabilities")
    if (not all(type(found.get(name)) is str and found[name] for name in (
            "project", "principal", "actor", "share_id", "endpoint"))
            or not isinstance(caps, list) or any(name not in CAPABILITIES for name in caps)
            or len(set(caps)) != len(caps)):
        raise SharingError(f"the invitation in {folder} is damaged")


def _participant(folder: Path, offer: Mapping[str, Any]) -> ProjectClient:
    token = (folder / "participant-token").read_text("ascii").strip()
    return ProjectClient(Path(offer["endpoint"]), token, project=offer["project"])


# --- files ---


def _make_folder(folder: Path) -> bool:
    """True if it was not there. One with something else in it is left alone."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        folder.mkdir(mode=0o700)
        return True
    except FileExistsError:
        if not folder.is_dir() or (not (folder / "offer.json").exists() and any(folder.iterdir())):
            raise SharingError(f"choose a new or empty folder; something is in {folder}") from None
        return False


def _token(path: Path) -> str:
    """The token kept there, or a new one. Never replaced and never printed."""
    try:
        _write_new(path, new_token())
    except FileExistsError:
        pass
    return path.read_text("ascii").strip()


def _code(token: str) -> str:
    return sha256_hex(f"swarm-enroll:{token}".encode())


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        found = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        found = None
    if type(found) is not dict:
        raise SharingError(f"not a JSON object: {path}")
    return found


def _write_json(path: Path, body: Mapping[str, Any], *, replace_it: bool = False) -> None:
    text = json.dumps(body, indent=2) + "\n"
    if not replace_it:
        return _write_new(path, text)
    temporary = path.with_name(f".{path.name}.{new_id()}")
    _write_new(temporary, text)
    os.replace(temporary, path)


def _write_new(path: Path, text: str) -> None:
    with open(path, "x", encoding="ascii", newline="\n",
              opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


# --- command line ---


def _share(args: argparse.Namespace) -> None:
    made = invite(args.root, args.principal, args.folder)
    print(f"{args.principal} may now work for {made['project']}, once they accept.\n"
          f"Their folder, with their tokens: {made['folder']}\n"
          "Only they should be able to open it. They accept, while the project is served, with:\n"
          f'  swarm accept "{made["folder"]}" --directory FOLDER')
    if not _reviews_others(args.root):
        print("This project's own reviewer covers only your own work, so results from others will"
              " wait for a review.")


def _accept(args: argparse.Namespace) -> None:
    made = accept(args.folder, args.directory, provider=args.provider, read_only=args.read_only,
                  model=args.model, effort=args.effort, executable=args.executable)
    changes = ", changed" if WRITE in made["capabilities"] else ""
    print(f"Your {args.provider.title()} may now work for {made['project']} in {made['directory']}\n"
          f"People who post orders there can have every file in it read{changes} and sent to your"
          " provider.\nKeep other projects, secrets and the folders of any role out of it.\n"
          f'Start your worker with: swarm service "{made["config"]}"\n'
          f'End this at any time with: swarm withdraw "{made["config"].parent}"')


def _withdraw(args: argparse.Namespace) -> None:
    if args.principal is not None:
        ended = end(args.folder, args.principal)
        print(f"The hub now refuses work by {args.principal}." if ended
              else f"{args.principal} had no share here that was still open.")
        return
    begun = withdraw(args.folder)
    print("Withdrawn, on this side and at the hub. A running service takes nothing new and stops"
          " what it is doing.")
    if begun:
        print("Begun and not delivered: " + ", ".join(begun))


def _command(run: Callable[[argparse.Namespace], int | None]
             ) -> Callable[[argparse.Namespace], int]:
    def func(args: argparse.Namespace) -> int:
        try:
            return run(args) or service.DONE
        except LoopbackError as error:
            problem = f"the project's hub did not answer ({error.code}); it has to be served"
        except service.ServiceError as error:
            problem = ("stop this worker's service first" if error.code == "already_running"
                       else str(error))
        except ConsentUnreadable:
            problem = "consent.json cannot be used as it is"
        except (SharingError, SwarmError) as error:
            problem = str(error)
        except OSError as error:
            problem = error.strerror or type(error).__name__
        print(f"swarm: {problem}", file=sys.stderr)
        return service.REFUSED
    return func


def add_commands(subparsers: Any) -> None:
    """Add `share`, `accept` and `withdraw`. Each sets `func`, which returns an exit status."""

    def add(name: str, run: Callable[[argparse.Namespace], None], text: str,
            more: str) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(name, help=text, description=f"{text[0].upper()}{text[1:]}."
                                       f" {more}")
        parser.set_defaults(func=_command(run))
        return parser

    parser = add("share", _share, "invite another person's agent to work for your project",
                 "Makes a folder with tokens for them. Nothing is shared before they accept. After"
                 " a withdrawal, repeat it to offer a new share.")
    parser.add_argument("root", type=Path, metavar="ROOT", help="your project's folder")
    parser.add_argument("--principal", required=True, metavar="NAME", help="the other person")
    parser.add_argument("--folder", type=Path, metavar="FOLDER",
                        help="where to make their folder, ROOT/shared/NAME if left out")

    parser = add("accept", _accept, "let your agent work for a project, in one folder of yours",
                 "The people of that project can have files read and sent to your provider."
                 " They can also request edits unless you choose --read-only or the offer"
                 " excludes edits. Use a folder for this project alone, without secrets"
                 " and apart from other projects and from the folder of any role. Your other"
                 " agents are not affected.")
    parser.add_argument("folder", type=Path, metavar="FOLDER", help="the one made by swarm share")
    parser.add_argument("--directory", type=Path, required=True, metavar="FOLDER",
                        help="the folder to share")
    parser.add_argument("--provider", choices=PROVIDERS, default="claude", help=PROVIDER_HELP)
    parser.add_argument("--read-only", action="store_true",
                        help="give the agent only listing, reading and search tools, even when"
                             " the invitation permits edits. It returns text only")
    parser.add_argument("--model", help="the provider's default if left out")
    parser.add_argument("--effort", help="the provider's default if left out")
    parser.add_argument("--executable", metavar="PATH", help="the provider's program on PATH")

    parser = add("withdraw", _withdraw, "end a share for good",
                 "A contributor names their own folder, and it ends there first and then at the"
                 " hub. The project's owner names ROOT and --principal instead.")
    parser.add_argument("folder", type=Path, metavar="FOLDER")
    parser.add_argument("--principal", metavar="NAME", help="only for the project's owner")
