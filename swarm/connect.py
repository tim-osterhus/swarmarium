"""`swarm connect`: work for a project on another computer, with your own Codex in one folder.

The steps are those of `swarm.sharing`, for an invitation that is fetched instead of handed over.
Each connection has a private folder, made on this computer and never sent:

    connect.json        what was offered and chosen, and how far this has come (`STAGES`)
    remote.json         the way to the project, from `swarm.remote`
    service.log         what the service said since it last started, as `swarm.service` prints it
    errors.txt          why the last start in the background ended, if it was refused
    everything else     as in `swarm.sharing`

Reviewing saves the choices. Agreeing takes only choices that were reviewed. Its steps are saved
as they are made, so repeating it goes on with the same tokens. Neither starts a service.

What cannot be found again is never made again here: not a token, a record, a consent or the
Codex profile. That needs a new invitation, not a guess.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any, Iterator, Mapping, TextIO

from . import local_consent, remote, service, sharing
from .local_consent import LocalShare
from .loopback import AnswerLost, LoopbackError
from .protocol import SwarmError, sha256_hex
from .sharing import SharingError

FORMAT = "swarm-connect/1"
RECORD, STOP, LOG, ERRORS = "connect.json", "stop", "service.log", "errors.txt"
REVIEWED, AGREED, PAIRED, ACCEPTED, ENDING, ENDED = STAGES = (
    "reviewed", "agreed", "paired", "accepted", "ending", "ended")
TOKENS = ("token", "participant-token")
KEPT = (*TOKENS, "offer.json", remote.ENDPOINT_NAME, "service.json", "consent.json", "runs.db",
        "journal.db")
STOP_SECONDS = 90.0  # a call to the project can take most of this
START_SECONDS = 60.0  # to see a start in the background reach the project
# What a service in the background gets besides `_shared_codex.environment`: where cloudflared can
# be, and which other profiles must stay apart from the shared folder.
_ENVIRONMENT = {"PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "CLAUDE_CONFIG_DIR",
                "T3CODE_HOME"}
_CHILD = ("import sys; sys.path.insert(0, sys.argv.pop(1)); from swarm import connect;"
          " sys.exit(connect._detached(*sys.argv[1:]))")

_CHANGED = ("what you agreed to changed while this started, so it did not start; look at it with"
            " --status")
_PROBLEMS = {
    "cloudflared_missing": "cloudflared was not found; install it and repeat this",
    "sign_in_failed": "the sign-in did not finish; repeat this",
    "sign_in_required": "you are not signed in to the project",
    "sign_in_refused": "the project did not accept your sign-in; repeat this",
    "device_disabled": "the project's owner has stopped this computer's connection",
    "hub_unreachable": "the project is not running at the moment"}


# --- the model of the service ---


def make_model(options: dict[str, Any]) -> Any:
    """`swarm.agents:make_model`, only under the Codex profile that was agreed to."""
    from . import agents

    options = dict(options)
    home = options.pop("codex_home", None)
    if type(home) is not str or os.environ.get("CODEX_HOME") != home:
        raise ValueError("start this with swarm connect ORIGIN --start")
    return agents.make_model(options)


@contextlib.contextmanager
def _profile(home: str) -> Iterator[None]:
    """For this process and the programs it starts, and only until the block ends."""
    before = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = home
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = before


# --- what is kept ---


@dataclass(frozen=True)
class Connection:
    folder: Path
    origin: str
    offer: dict[str, Any]  # exactly as the project sent it
    choices: dict[str, Any]  # the options of the worker, and its "codex_home"
    stage: str

    def at(self, stage: str) -> Connection:
        """The same at another stage, once that is on disk."""
        found = replace(self, stage=stage)
        sharing._write_json(self.folder / RECORD, {
            "format": FORMAT, "origin": found.origin, "stage": stage, "offer": found.offer,
            "choices": found.choices}, replace_it=True)
        return found

    def invitation(self) -> dict[str, Any]:
        """`offer.json`, as `swarm.sharing` reads it."""
        return {**self.offer, "endpoint": str(self.folder / remote.ENDPOINT_NAME)}

    def consent(self, offer: Mapping[str, Any] | None = None) -> LocalShare | None:
        offer = offer or self.offer
        return local_consent.load(self.folder / "consent.json", offer["principal"]).find(
            offer["project"], offer["share_id"])

    def over(self, offer: Mapping[str, Any]) -> bool:
        """Whether the share of `offer` was ended here, or can have been. It never comes back."""
        if self.stage in (REVIEWED, ENDED):
            # Written after a pairing, so it names one from before this review or this end.
            earlier = sharing._read_json(self.folder / "offer.json") or {}
            if earlier.get("share_id") == offer["share_id"]:
                return True
        share = self.consent(offer)
        return share is not None and share.revoked

    def missing(self) -> list[str]:
        return [name for name in KEPT if not (self.folder / name).is_file()]


def default_state() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base, "swarm", "connect")


def _place(state: Path, origin: str, offer: Mapping[str, Any]) -> Path:
    """One folder for each worker. A person's other computer is another worker."""
    who = "\n".join(offer[name] for name in ("project", "principal", "actor"))
    return state / f"{_prefix(origin)}{sha256_hex(who.encode())[:16]}"


def _prefix(origin: str) -> str:
    return sha256_hex(origin.encode())[:16] + "-"


def _load(folder: Path) -> Connection | None:
    found = sharing._read_json(folder / RECORD)
    if found is None:
        return None
    try:
        if found["format"] != FORMAT or found["stage"] not in STAGES:
            raise ValueError
        connection = Connection(folder, *(found[name] for name in (
            "origin", "offer", "choices", "stage")))
        if (_place(folder.parent, connection.origin, connection.offer) != folder
                or connection.choices["state"] != str(folder / "state")):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SharingError(f"this record is damaged, or its folder was moved: {folder / RECORD}"
                           ) from None
    return connection


def _connections(state: Path, origin: str | None) -> list[Connection]:
    # The installer can be shared by multiple sites. Removal checks them all.
    pattern = f"{_prefix(origin)}*" if origin else "????????????????-????????????????"
    found = map(_load, sorted(state.glob(pattern)))
    return [connection for connection in found if connection is not None]


def _active(state: Path, origin: str) -> Connection | None:
    """The one that was agreed to and has not ended, as far as this side knows for certain."""
    return next((connection for connection in _connections(state, origin)
                 if connection.stage not in (REVIEWED, ENDED)), None)


def _required(state: Path, origin: str) -> Connection:
    found = _active(state, origin)
    if found is None:
        raise SharingError("this computer has no connection to that project")
    return found


def _make_private(folder: Path) -> None:
    """Only this user, and whoever administers this computer, may open it."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.resolve() != folder:
        raise SharingError(f"this must be an ordinary folder: {folder}")
    if os.name == "posix":
        info = folder.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SharingError(f"others can open this folder; choose another --state: {folder}")
    if (folder / RECORD).exists():
        return
    if any(not path.name.startswith(".") for path in folder.iterdir()):
        raise SharingError(f"{RECORD} is missing from {folder}; put it back, or ask the owner"
                           " for a new invitation")
    if os.name == "nt":
        # As newer versions of Python do for 0o700: the owner, the system and administrators.
        done = subprocess.run(
            [Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe"), folder,
             "/inheritance:r", "/grant:r",
             *(f"*{sid}:(OI)(CI)F" for sid in ("S-1-3-4", "S-1-5-18", "S-1-5-32-544"))],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if done.returncode:
            raise SharingError(f"this folder cannot be made private; choose another --state:"
                               f" {folder}")


# --- review and agree ---


def _choices(folder: Path, offer: Mapping[str, Any], *, directory: Path, read_only: bool = False,
             model: str | None = None, effort: str | None = None, executable: str | None = None,
             codex_home: Path | None = None) -> dict[str, Any]:
    """What the worker would be, after every check that this computer can make by itself."""
    home = Path(codex_home or os.environ.get("CODEX_HOME", "").strip() or "~/.codex")
    home = home.expanduser().resolve()
    if not home.is_dir():
        raise SharingError(f"this Codex profile does not exist: {home}")
    options = sharing.worker_options(
        folder, folder.parent, directory, provider="codex", read_only=read_only, model=model,
        effort=effort, executable=executable)
    if sharing._overlap(Path(options["share"]), home):
        raise SharingError("the Codex profile and the shared folder must be apart")
    options["capabilities"] = [name for name in options["capabilities"]
                               if name in offer["capabilities"]]
    return {**options, "codex_home": str(home)}


def _check_signed_in(choices: Mapping[str, Any]) -> None:
    """Ask Codex itself. What it says can name the account, so it is not read."""
    from ._shared_codex import environment

    home = choices["codex_home"]
    try:
        done = subprocess.run(
            [*sharing._program(choices), "login", "status"], cwd=home,
            env={**environment(), "CODEX_HOME": home}, timeout=60, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        raise SharingError("codex login status gave no answer") from None
    if done.returncode:
        raise SharingError(f"Codex is not signed in to the profile {home}. Sign in there with"
                           " codex login, or choose another one with --codex-home")


def _wanted(choices: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of `_choices` that made these."""
    return {"directory": Path(choices["share"]), "codex_home": Path(choices["codex_home"]),
            "read_only": sharing.WRITE not in choices["capabilities"],
            **{name: choices.get(name) for name in ("model", "effort", "executable")}}


def _invitation(state: Path, origin: str) -> dict[str, Any]:
    """What the project offers this computer. One that was connected before may get a new share
    for the same worker, which only its own token can tell. That holds for the review and for
    the agreement to it. Otherwise it is a new computer."""
    known = [old for old in _connections(state, origin) if (old.folder / "token").exists()]
    for old in sorted(known, key=lambda old: old.stage != REVIEWED):
        try:
            offer = remote.fetch_offer(origin, _read_token(old.folder / "token"))
        except (SwarmError, SharingError):
            continue
        except AnswerLost as error:
            if error.code != "device_disabled":
                raise  # without a clear answer, another computer's invitation could look like ours
            continue
        if _place(state, origin, offer) == old.folder and not old.over(offer):
            return offer
    return remote.fetch_offer(origin)


def connect(state: Path, origin: str, wanted: Mapping[str, Any] | None, *, agree: bool) -> int:
    """Review `wanted`, the arguments of `_choices`, and agree to what was reviewed. Without
    `wanted`, go on with what is there."""
    active = _active(state, origin)
    if active is not None:
        if wanted is not None and (_choices(active.folder, active.offer, **wanted)
                                   != active.choices):
            raise SharingError("you already agreed to other choices for this project, and nothing"
                               " was changed. End that with --withdraw first, and ask the owner"
                               " for a new invitation")
        if agree and active.stage == ENDING:
            raise SharingError("you withdrew this share; repeat --withdraw to confirm that")
        if active.stage == ACCEPTED or not agree:
            return status(state, origin)
        _check_signed_in(active.choices)
        return _finish(active)

    offer = _invitation(state, origin)
    folder = _place(state, origin, offer)
    before = _load(folder)
    if before is not None and before.over(offer):
        raise SharingError("this share was withdrawn; ask the owner for a new invitation")
    if wanted is None:
        if not agree:
            raise SharingError(f"you are invited to {offer['project']} as {offer['principal']};"
                               " choose a folder for it with --directory")
        if before is None or before.stage != REVIEWED:
            raise SharingError(f"you have not reviewed the invitation to {offer['project']};"
                               " leave out --agree and choose a folder with --directory")
        wanted = _wanted(before.choices)
    now = Connection(folder, origin, offer, _choices(folder, offer, **wanted), REVIEWED)
    _check_signed_in(now.choices)
    if not agree or before != now:
        _show_review(now)
    if before != now:
        _make_private(folder)
        now.at(REVIEWED)
        if agree:
            raise SharingError("not agreed, because this is not what you last reviewed. Read it,"
                               " then repeat this")
    if not agree and not _asked(offer["project"]):
        print(f"\nNothing was agreed. To agree to exactly this:\n  {_again(now, '--agree')}")
        return service.DONE
    return _finish(now)


def _finish(now: Connection) -> int:
    """Every step from the agreement to the consent. Each is safe to repeat."""
    folder, offer, choices = now.folder, now.offer, now.choices
    if now.over(offer):
        raise SharingError("you withdrew this share; repeat --withdraw to confirm that")
    if now.stage == REVIEWED:
        for name in TOKENS:
            sharing._token(folder / name)
        now = now.at(AGREED)
    if now.stage == AGREED:
        if remote.pair(now.origin, offer, *(_read_token(folder / name) for name in TOKENS)
                       ) != offer:
            raise SharingError("the project answered with another invitation, so nothing was"
                               " shared. Set this one aside with --withdraw")
        remote.write_endpoint(folder / remote.ENDPOINT_NAME, now.origin, offer)
        sharing._write_json(folder / "offer.json", now.invitation(), replace_it=True)
        now = now.at(PAIRED)
    else:
        remote.sign_in(now.origin)
    if now.consent() is None:
        earlier = local_consent.load(folder / "consent.json", offer["principal"]).shares
        if earlier and not all((folder / name).is_file() for name in ("runs.db", "journal.db")):
            raise SharingError(f"the record of earlier work is missing from {folder}")
        wanted = _wanted(choices)
        sharing.accept(folder, wanted.pop("directory"), provider="codex", **wanted)
    now = now.at(ACCEPTED)
    print(f"You agreed to work for {offer['project']}. Nothing runs yet.\n"
          f"Start it, and later resume it, in this window or in the background:\n"
          f"  {_again(now, '--start')}\n  {_again(now, '--background')}\n"
          f"End it for good with:\n  {_again(now, '--withdraw')}")
    return service.DONE


def _read_token(path: Path) -> str:
    try:
        found = path.read_bytes()
    except FileNotFoundError:
        found = b""
    if sharing._SECRET.fullmatch(found) is None:
        raise SharingError(f"this token is missing or damaged, and is not replaced: {path}")
    return found.decode("ascii").strip()


def _asked(project: str) -> bool:
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        return input(f"\nType {project} to agree, or press Enter to leave it: ").strip() == project
    except EOFError:
        return False


# --- start, status, stop, withdraw ---


def _check_current(now: Connection) -> None:
    share = now.consent()
    if now.stage != ACCEPTED or _load(now.folder) != now or share is None or share.revoked:
        raise SharingError(_CHANGED)


@contextlib.contextmanager
def _starting(now: Connection, name: str) -> Iterator[None]:
    """Refuse a competing start immediately, even before the service lease is visible."""
    with contextlib.closing(service._lease(now.folder / name, 0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise SharingError("it is already starting") from None
        yield


def start(state: Path, origin: str, stop: threading.Event, *, attached: bool = True,
          share_id: str | None = None) -> int:
    """Run the one worker until `stop` is set or `pause` asks. Uses only what was agreed, and
    for `share_id` only, if given. One that is not `attached` to a person's window never opens
    a browser."""
    now = _required(state, origin)
    if share_id not in (None, now.offer["share_id"]):
        raise SharingError(_CHANGED)
    config = _check_ready(now)
    if attached:
        remote.sign_in(origin)
    ended, asked = threading.Event(), now.folder / STOP

    def watch() -> None:
        while not ended.wait(service.SLICE):
            if asked.exists():
                return stop.set()

    def begin() -> None:
        _check_current(now)
        if asked.exists():
            raise SharingError("a stop was requested while this started")
        if not attached:
            service._say(None, "background", independent=_independent(), pid=os.getpid())
        threading.Thread(target=watch, name="swarm-connect-stop", daemon=True).start()
        if asked.exists():  # also cover setup before the watcher's first wait ends
            stop.set()

    # The parent owns launch for a detached worker. Each worker must itself own the
    # handoff from idle to running, even if the parent times out or exits.
    with (_starting(now, "launch") if attached else contextlib.nullcontext()), \
            _starting(now, "start"):
        with service._while_idle(now.folder / "runs.db"):
            _check_current(now)
            try:
                asked.unlink(missing_ok=True)
            except PermissionError:
                raise SharingError("the stop file is in use; repeat this start") from None
            (now.folder / LOG).write_bytes(b"")  # Windows readers can prevent deletion
        log = _Log(now.folder / LOG, sys.stdout if attached else None)
        try:
            with _profile(now.choices["codex_home"]), contextlib.redirect_stdout(log):
                return service.serve(replace(config, begin=begin), stop)
        finally:
            ended.set()
            log.close()


class _Log(io.TextIOBase):
    """The lines of the service, kept so that `status` can read them."""

    def __init__(self, path: Path, through: TextIO | None):
        self._path, self._through, self._file = path, through, None

    def write(self, text: str) -> int:
        if self._file is None:
            self._file = open(self._path, "w", encoding="ascii", newline="\n")
        for stream in filter(None, (self._file, self._through)):
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in filter(None, (self._file, self._through)):
            stream.flush()

    def close(self) -> None:
        file, self._file, self._through = self._file, None, None  # closing flushes once more
        if file is not None:
            file.close()
        super().close()


def background(state: Path, origin: str) -> int:
    """`start` in a process of its own that needs neither this one nor its window, and what
    became of it. Repeating it renews the sign-in of one that runs, and never adds another."""
    now = _required(state, origin)
    running = _running(now)
    if not running:
        _check_ready(now)
    # Here, where a person can see the browser. The kept sign-in may be the one that failed.
    failed = running and _report(now).problem in ("sign_in_refused", "sign_in_required")
    remote.sign_in(origin, **({"renew": True} if failed else {}))
    if running or _running(now):
        return _await_start(now, None)
    with _starting(now, "launch"):
        _check_current(now)
        if _running(now):
            return _await_start(now, None)
        python = getattr(sys, "_base_executable", "") if os.name == "nt" else ""
        with open(now.folder / ERRORS, "wb") as errors:
            child = _detach([
                python or sys.executable, "-I", "-B", "-c", _CHILD,
                str(Path(__file__).resolve().parents[1]), str(state), origin,
                now.offer["share_id"]], errors, now.folder)
        return _await_start(now, child)


def _await_start(now: Connection, child: subprocess.Popen | None) -> int:
    def current() -> _Report:
        _check_current(now)
        if child is not None:
            if child.poll() is not None:
                reason = _last_error(now) or "no reason given"
                raise SharingError(f"it did not keep running: {reason}")
            if not _running(now):  # even its pid could be in an old log
                return _Report()
        elif not _running(now):
            raise SharingError("it did not keep running")
        report = _report(now)
        if child is not None and report.pid != child.pid:
            return _Report()
        return report

    deadline = time.monotonic() + START_SECONDS
    while not (report := current()).reached:
        if report.state == "stopped" or time.monotonic() > deadline:
            print("\n".join(_state(now)))
            return service.INCOMPLETE
        time.sleep(service.SLICE)
    lines = "\n".join(_state(now))
    report = current()  # asking the project for its side can take time
    print(lines)
    return service.DONE if report.reached and not report.unready else service.INCOMPLETE


def _detach(command: list[str], errors: IO[bytes], folder: Path) -> subprocess.Popen:
    from ._shared_codex import environment

    how = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": errors,
           "cwd": folder, "env": {**environment(), **{
               name: value for name, value in os.environ.items()
               if name.upper() in _ENVIRONMENT}}}
    if os.name != "nt":
        return subprocess.Popen(command, start_new_session=True, **how)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(
            command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **how)
    except PermissionError:  # the program that runs this keeps what it starts; see `_independent`
        return subprocess.Popen(command, creationflags=flags, **how)


def _detached(state: str, origin: str, share_id: str) -> int:
    """The process that `background` makes."""
    stop = threading.Event()
    service._stop_on_signals(stop)

    def run(_: Any) -> int:
        try:
            return start(Path(state), origin, stop, attached=False, share_id=share_id)
        except (SharingError, SwarmError, OSError, service.ServiceError,
                local_consent.ConsentUnreadable):
            raise
        except Exception as error:  # its text could name files or repeat contents
            raise SharingError(f"unexpected {type(error).__name__}") from None
    return sharing._command(run)(None)


def _independent() -> bool:
    """Whether nothing that started this process can end it by ending itself. On Windows an app
    can hold all that it starts in a job, which nobody else can look into."""
    if os.name != "nt":
        return True  # it leads a session of its own
    from . import _isolated_windows as windows

    held = windows.w.BOOL()
    return bool(windows._in_job(windows._current_process(), None, windows.c.byref(held))
                and not held)


@dataclass(frozen=True)
class _Report:
    """What the running service itself said last. It speaks only when something changes."""
    state: str = ""  # waiting, working, offline, stopped or nothing yet
    at: str = ""
    problem: str = ""  # why the project was not reached
    unready: tuple[str, ...] = ()  # the checks of the agent that failed at the start
    independent: bool = True
    pid: int | None = None  # a detached child's first line identifies its own run

    @property
    def reached(self) -> bool:
        return self.state in ("waiting", "working")


def _report(now: Connection) -> _Report:
    found = _Report()
    try:
        lines = (now.folder / LOG).read_bytes().split(b"\n")[:-1]  # whole ones
        for line in map(json.loads, lines):
            state = line["state"]
            if state == "background":
                found = replace(found, independent=line["independent"], pid=line.get("pid"))
            elif state == "started":
                found = replace(found, unready=tuple(
                    name for name, ok in line["model"]["checks"].items() if not ok))
            elif state in ("waiting", "working", "offline"):
                found = replace(found, state=state, at=line["at"], problem=line["hub"] or "")
            elif state == "stopped":
                found = replace(found, state=state, at=line.get("at", ""), problem="")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # what was understood so far still holds
    return found


def _last_error(now: Connection) -> str:
    try:
        said = (now.folder / ERRORS).read_text("utf-8", "replace").strip()
    except OSError:
        return ""
    return said.rpartition("\n")[2].removeprefix("swarm: ")


def _check_ready(now: Connection) -> service.Config:
    """Keep the exact configuration we checked, even if sign-in takes a while."""
    if now.stage == ENDING:
        raise SharingError("you withdrew this share")
    if now.stage != ACCEPTED:
        raise SharingError(f"your agreement is not finished; repeat it with"
                           f" {_again(now, '--agree')}")
    share = None if (missing := now.missing()) else now.consent()
    if share is None:
        raise SharingError(f"{', '.join(missing) or 'your consent'} is missing from {now.folder}."
                           " It is not made again. Put it back, or withdraw and ask the owner for"
                           " a new invitation")
    if share.revoked:
        raise SharingError("you withdrew this share")
    choices = dict(now.choices)
    home = Path(choices.pop("codex_home"))
    path = (now.folder / "service.json").resolve()
    config = service._config_body(path)
    try:
        # The hub's own offer can have been narrower than the invitation, never wider.
        held = config["model"]["options"]["capabilities"]
        narrowed = set(held) <= set(choices["capabilities"])
    except (KeyError, TypeError):
        held, narrowed = None, False
    way = {"origin": now.origin, "project": now.offer["project"], "share_id": now.offer["share_id"]}
    if (not narrowed or config != sharing._config(
            now.invitation(), {**choices, "capabilities": held}, home)
            or sharing._read_json(now.folder / "offer.json") != now.invitation()
            or remote.read_endpoint(now.folder / remote.ENDPOINT_NAME) != way):
        raise SharingError("the project, share or agent in these records is not what you agreed"
                           f" to: {now.folder}")
    checked = service._config(path, config)
    for what, path in (("Codex profile", home), ("shared folder", Path(choices["share"]))):
        if not path.is_dir():
            raise SharingError(f"the {what} is not there, and no other is used: {path}")
    if _running(now):
        raise SharingError("it is already running")
    _check_signed_in(now.choices)
    return checked


def _running(now: Connection) -> bool:
    return service._is_running(now.folder / "runs.db")


def pause(state: Path, origin: str) -> int:
    """Ask the running service to end. What was agreed stays."""
    now = _required(state, origin)
    if not _stop_service(now):
        print("It is not running.")
        return service.DONE
    print(f"Stopped. What you agreed to stays. Resume with:\n  {_again(now, '--start')}")
    return service.DONE


def _stop_service(now: Connection) -> bool:
    """False if none was running."""
    if not _running(now):
        return False
    (now.folder / STOP).touch()
    deadline = time.monotonic() + STOP_SECONDS
    while _running(now):
        if time.monotonic() > deadline:
            raise SharingError("the service was asked to stop and has not yet; look again with"
                               " --status, or press Ctrl+C in its window")
        time.sleep(service.SLICE)
    return True


def withdraw(state: Path, origin: str) -> int:
    """End it here before anything that needs the project or a sign-in."""
    now = _active(state, origin)
    if now is None:
        if not any(old.stage == ENDED for old in _connections(state, origin)):
            _required(state, origin)
        print("Already withdrawn.")
        return service.DONE
    if now.stage == AGREED:  # so no consent was sent, whether or not the pairing arrived
        now.at(ENDED)
        print("Set aside. Nothing had been shared.")
        return service.DONE
    certain = not sharing._revoke(now.folder / "consent.json", now.offer["principal"])
    # The project can have a consent that was never saved here. Agreeing must not go on with it.
    now = now.at(ENDING)
    if certain:
        print("Withdrawn on this side. Telling the project, which can need a sign-in.", flush=True)
    try:
        with contextlib.suppress(LoopbackError):  # the next step says what is not certain
            remote.sign_in(origin)
        begun = sharing.withdraw(now.folder)
        now.at(ENDED)
        print("Withdrawn, on this side and at the project.")
    finally:  # since the first line it takes nothing new, and it had time to report what it cut
        if _stop_service(now):
            print("The service has stopped.")
    if begun:
        print("Begun and not delivered: " + ", ".join(begun))
    return service.DONE


def status(state: Path, origin: str) -> int:
    """Opens no browser and changes nothing."""
    now = _active(state, origin) or next(reversed(_connections(state, origin)), None)
    if now is None:
        raise SharingError("this computer has no connection to that project")
    _describe(now)
    print("\n".join(_state(now)))
    return service.DONE


def _state(now: Connection) -> Iterator[str]:
    if now.stage == REVIEWED:
        yield f"State:    reviewed, not agreed. To agree: {_again(now, '--agree')}"
    elif now.stage == ENDED:
        yield "State:    withdrawn"
    elif now.stage == ENDING:
        yield ("State:    withdrawn here, not confirmed at the project. Repeat "
               + _again(now, "--withdraw"))
    elif now.stage != ACCEPTED:
        yield f"State:    agreed, not finished. Repeat {_again(now, '--agree')}"
    elif missing := now.missing():
        yield f"State:    incomplete, so nothing can start. Missing: {', '.join(missing)}"
    else:
        share = now.consent()
        if share is None or share.revoked:
            yield ("State:    withdrawn here, not confirmed at the project. Repeat "
                   + _again(now, "--withdraw"))
        elif _running(now):
            yield f"State:    running. Stop it with {_again(now, '--stop')}"
            yield from _doing(_report(now))
        else:
            yield f"State:    stopped. Resume it with {_again(now, '--background')} or --start"
            if problem := _last_error(now):
                yield f"          The last one in the background ended: {problem}"
        yield f"Project:  {_at_project(now)}"


def _doing(report: _Report) -> Iterator[str]:
    yield "Service:  " + {
        "": "starting; it has not reached the project yet",
        "stopped": "stopped",
        "waiting": "reached the project and waits for orders",
        "working": "reached the project and works on an order",
        "offline": "cannot reach the project now, and keeps trying"
                   f" ({_PROBLEMS.get(report.problem, report.problem)})",
    }[report.state] + (f", since {report.at}" if report.at else "")
    if report.unready:
        yield f"          Codex was not ready when it started: {', '.join(report.unready)}"
    if not report.independent:
        yield ("          Windows keeps it tied to the app that started it. It can end with that"
               " app. To avoid that, stop it and start it from a terminal window of your own")


def _at_project(now: Connection) -> str:
    try:
        shares = sharing._participant(now.folder, now.offer | now.invitation()).shares()
    except (LoopbackError, SwarmError) as error:
        return f"not confirmed: {_PROBLEMS.get(error.code, error.code)}"
    found = next((share for share in shares if share.share_id == now.offer["share_id"]), None)
    if found is None:
        return "does not know this share"
    if found.withdrawn_by:
        return "ended this share. Confirm that here with --withdraw"
    return "has your consent" if found.consented else "waits for your consent"


# --- what a person reads ---


def _describe(now: Connection) -> None:
    offer, choices = now.offer, now.choices
    print(f"Address:  {now.origin}\n"
          f"Project:  {offer['project']}\n"
          f"You are:  {offer['principal']}, with the worker {offer['actor']}\n"
          f"Folder:   {choices['share']}\n"
          f"Files:    {_access(choices)}\n"
          f"Codex:    {choices['executable']}\n"
          f"Profile:  {choices['codex_home']}\n"
          f"Model:    {choices.get('model') or 'the default of that Codex'}\n"
          f"Effort:   {choices.get('effort') or 'the default of that Codex'}\n"
          f"Records:  {now.folder}")


def _access(choices: Mapping[str, Any]) -> str:
    if sharing.WRITE in choices["capabilities"]:
        return "every text file in the folder can be read, changed and added to"
    return "every text file in the folder can be read, and none changed"


def _show_review(now: Connection) -> None:
    print("Review this invitation. Nothing is shared or started yet.\n")
    _describe(now)
    print(f"""
If you agree:
- People who post orders to {now.offer['project']} decide what your Codex does in this folder.
- What it reads there goes to your Codex provider, and its results go to the project.
- It uses the account that is signed in to the profile above, and that account's limits and
  costs. There is no limit on the number of orders, and no end date.
- Work begins only when you start the service, and stops when you stop it or withdraw.
Use a folder for this project alone, without secrets. Your other agents are not affected.""")


def _again(now: Connection, flag: str) -> str:
    state = now.folder.parent
    where = "" if state == default_state().resolve() else f' --state "{state}"'
    return f"swarm connect {now.origin}{where} {flag}"


# --- command line ---


def _run(args: argparse.Namespace) -> int:
    origin = remote.check_origin(args.origin.lower().removesuffix("/"))
    state = (args.state or default_state()).expanduser().resolve()
    given = {name: value for name in ("directory", "codex_home", "read_only", "model", "effort",
                                      "executable") if (value := getattr(args, name))}
    if given and args.action not in (None, "agree"):
        raise SharingError(f"--{args.action} uses what you agreed to; leave out"
                           f" --{next(iter(given)).replace('_', '-')}")
    if given and args.directory is None:
        raise SharingError("choose the folder too, with --directory")
    try:
        if args.action == "start":
            stop = threading.Event()
            service._stop_on_signals(stop)
            return start(state, origin, stop)
        actions = {"background": background, "status": status, "stop": pause,
                   "withdraw": withdraw}
        if args.action in actions:
            return actions[args.action](state, origin)
        return connect(state, origin, given or None, agree=args.action == "agree")
    except LoopbackError as error:
        raise SharingError(_PROBLEMS.get(
            error.code, f"the project did not answer ({error.code}); repeat this later")) from None


def add_commands(subparsers: Any) -> None:
    text = "work for a project on another computer, with your Codex in one folder of yours"
    parser = subparsers.add_parser(
        "connect", help=text, description=f"{text[0].upper()}{text[1:]}. With --directory it shows"
        " what you are invited to and what you chose. Agree to that, then start it. Nothing is"
        " shared before you agree, and nothing runs before you start it.")
    parser.add_argument("origin", metavar="ORIGIN", help="the project's address, https://HOST")
    parser.add_argument("--state", type=Path, metavar="FOLDER",
                        help="where to keep private records and tokens. Repeat it on every use")
    chosen = parser.add_argument_group("choices", "reviewed first, and fixed once you agree")
    chosen.add_argument("--directory", type=Path, metavar="FOLDER",
                        help="the folder to share, for this project alone")
    chosen.add_argument("--codex-home", type=Path, metavar="FOLDER",
                        help="the signed-in Codex profile to use. CODEX_HOME if left out, or else"
                             " .codex in your home folder")
    chosen.add_argument("--read-only", action="store_true", help="let it change no files")
    chosen.add_argument("--model", help="the default of that Codex if left out")
    chosen.add_argument("--effort", help="the default of that Codex if left out")
    chosen.add_argument("--executable", metavar="PATH", help="the Codex program, if not on PATH")
    actions = parser.add_mutually_exclusive_group()
    for name, what in (
            ("agree", "agree to what you last reviewed. Repeat it if it was cut short"),
            ("start", "start or resume your worker in this window. Ctrl+C stops it"),
            ("background", "start or resume it without a window, until you stop it or this"
                           " computer restarts, and show whether it reached the project"),
            ("status", "show what you agreed to and whether it runs"),
            ("stop", "stop your worker. What it is doing is cut short. What you agreed to stays"),
            ("withdraw", "end it for good, here first and then at the project")):
        actions.add_argument(f"--{name}", dest="action", action="store_const", const=name,
                             help=what)
    parser.set_defaults(func=sharing._command(_run))
