"""Run one role of one project as a foreground process: authority, worker or reviewer.

    python -B -m swarm.service CONFIG.json --init    the owner's one-time local setup
    python -B -m swarm.service CONFIG.json           serve until interrupted
    python -B -m swarm.service CONFIG.json --once    finish what is there now, then end

This is only the loop around `Hub`, `Runner` and `Reviewer`. They decide everything about
the work. The loop decides when to ask them, under which identity, and when to stop.

What does the work is a `Model` made by the owner's own installed Python code, which the
config must name. There is no default, and no order can choose or change it.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import platform
import signal
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from . import local_consent
from ._loopback_codec import _reject, _unique
from .harness import EXCHANGE_CAPABILITIES, Check, Job, NotSent, Readiness
from .hub import Hub
from .journal import Journal, JournalBusy, JournalMismatch
from .model_harness import (
    PROVIDER_RUNNING, LedgerError, Model, ModelHarness, _capacity, create_ledger)
from .project_port import NotThisProject, ProjectClient, serve_project
from .protocol import MAX_VALID_FOR, AgentReport, AgentWork, SwarmError, check_id
from .reviewer import Reviewer
from .runner import NO_DECISION, OperatorRequired, Reason, Runner, Tick, explain

HARNESS = "model"  # the name a local share must give
MAX_WAIT = 10.0  # seconds between ticks, at most, while nothing changes and something is wrong
SLICE = 0.25  # Windows delivers an interrupt only between waits
VALID_SECONDS = 60.0  # how long, at least, what a worker says of itself counts
REPORT_SECONDS = 20.0  # between two such reports while nothing changes
REPORT_GAP = 1.0  # and at least, while things do
REPORT_TIMEOUT = 10.0  # for one of them. It must not hold up the work for long
REPORT_RETRY = 300.0  # the longest wait after the hub, or a gateway to it, did not take one
LEASE_WAIT = 1.0  # for looks at whether a service runs, which are brief, not for another service
LOOK_WAIT = 0.03  # for other looks and for a start. Windows makes about 0.2 of it

DONE, FAILED, REFUSED, INCOMPLETE = 0, 1, 2, 3  # exit statuses
# Held by a reviewer until a person looks, and what to do then.
UNREVIEWED = {
    "bad_verdict": "The model answered, but not with a verdict that counts. Review it yourself.",
    "packet_too_large": "The order and result together are too large to fetch. Review it yourself.",
    "verdict_too_large": "The verdict is too large to send. Review it yourself.",
    "same_session": "The reviewer's session made this result, so it cannot review it. Give the"
                    " reviewer another thread, or none, in its config and start it again.",
    "session_unverified": "The reviewer could not verify that its session is independent."
                          " Choose a verified independent reviewer or a fresh session and restart.",
}

_LOCAL = {"role", "endpoint", "token_file", "project", "owner", "actor", "consent", "ledger",
          "interval", "model"}
_FIELDS = {"authority": {"role", "db", "endpoint"}, "worker": _LOCAL | {"journal"},
           "reviewer": _LOCAL}
_MODEL = {"factory", "options"}
_FILES = ("db", "endpoint", "token_file", "consent", "ledger", "journal")


class ServiceError(Exception):
    """This service must not run as things are. `code` is stable. `detail` names a config
    field and a type of error at most, never a value, so both are safe to print."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


# --- configuration ---


@dataclass(frozen=True)
class Config:
    role: str
    files: dict[str, Path]
    project: str = ""
    owner: str = ""
    actor: str = ""
    interval: float = 1.0
    model: dict[str, Any] | None = None
    begin: Callable[[], None] | None = None  # never from a file; see `serve`

    @property
    def state(self) -> tuple[str, ...]:
        """The files that must exist before serving, and that serving never makes."""
        return tuple(name for name in ("db", "ledger", "journal") if name in self.files)

    def require_state(self) -> None:
        for name in self.state:
            if not self.files[name].is_file():
                raise ServiceError("state_missing", name)


def read_config(path: Path) -> Config:
    path = Path(path).resolve()
    return _config(path, _config_body(path))


def _config_body(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes().decode("utf-8-sig"), object_pairs_hook=_unique,
                          parse_constant=_reject)
    except OSError:
        raise ServiceError("config_unreadable") from None
    except (ValueError, RecursionError):
        raise ServiceError("bad_config", "not one JSON object") from None


def _config(path: Path, body: Any) -> Config:
    role = body.get("role") if type(body) is dict else None
    if type(role) is not str or role not in _FIELDS:
        raise ServiceError("bad_config", "role")
    body.setdefault("interval", 1.0) if role != "authority" else None
    _exactly(body, _FIELDS[role], "")

    files = {}
    for name in _FILES:
        if name in body:
            if type(body[name]) is not str or not body[name] or "\0" in body[name]:
                raise ServiceError("bad_config", name)
            files[name] = (path.parent / body[name]).resolve()
    if len({path, *files.values()}) != len(files) + 1:
        raise ServiceError("bad_config", "every file needs a path of its own")
    if role == "authority":
        return Config(role, files)

    for name in ("project", "owner", "actor"):
        try:
            check_id(body[name])
        except SwarmError:
            raise ServiceError("bad_config", name) from None
    _seconds(body["interval"], "interval", 3600)
    return Config(role, files, body["project"], body["owner"], body["actor"],
                  float(body["interval"]), _model(body["model"]))


def _model(found: Any) -> dict[str, Any]:
    """Only the form. The factory is looked up when its role is served, not before."""
    if type(found) is not dict:
        raise ServiceError("bad_config", "model")
    _exactly(found, _MODEL, "model.")
    factory = found["factory"]
    module, _, name = factory.partition(":") if type(factory) is str else ("", "", "")
    if not all(part.isidentifier() for part in (*module.split("."), name)):
        raise ServiceError("bad_config", "model.factory must be module:name")
    if type(found["options"]) is not dict:
        raise ServiceError("bad_config", "model.options")
    return found


def _exactly(body: dict[str, Any], fields: set[str], prefix: str) -> None:
    # An unknown name is not repeated: it could be anything, even a misplaced secret.
    if missing := sorted(fields - body.keys()):
        raise ServiceError("bad_config", f"{prefix}{missing[0]} is missing")
    if body.keys() - fields:
        raise ServiceError("bad_config", f"{prefix or 'the file '}has an unknown field")


def _seconds(value: Any, name: str, most: float) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= most:
        raise ServiceError("bad_config", name)


# --- local files ---


def initialize(config_path: Path) -> None:
    """Set up an empty ledger, and the journal of a worker. Needs no hub and no token.
    Refuses if any part of either is there: replacing one forgets what already ran."""
    config = read_config(config_path)
    if config.role == "authority":
        raise ServiceError("nothing_to_initialize", "a project is made with Hub.create")
    ledger, journal = config.files["ledger"], config.files.get("journal")
    for name in config.state:
        file = config.files[name]
        if any(file.with_name(file.name + end).exists() for end in ("", "-wal", "-shm", "-journal")):
            raise ServiceError("already_initialized", name)
    if not all(config.files[name].parent.is_dir() for name in config.state):
        raise ServiceError("folder_missing")
    with _only_one(ledger):
        try:
            create_ledger(ledger)
        except FileExistsError:
            raise ServiceError("already_initialized", "ledger") from None
        if journal is not None:
            Journal(journal, runner_id=config.actor, owner=config.owner).close()
    _say(config, "initialized")


def _lease(state: Path, wait: float) -> sqlite3.Connection:
    return sqlite3.connect(state.with_name(state.name + ".service"), timeout=wait,
                           isolation_level=None)


@contextmanager
def _while_idle(state: Path) -> Iterator[None]:
    """A shared look. Other readers can look too, but no service can start in the block."""
    lease = _lease(state, LOOK_WAIT)
    try:
        try:
            lease.execute("BEGIN")
            lease.execute("SELECT 1 FROM sqlite_master").fetchall()
        except sqlite3.OperationalError:
            raise ServiceError("already_running") from None
        yield
    finally:
        lease.close()


def _is_running(state: Path) -> bool:
    try:
        with _while_idle(state):
            return False
    except ServiceError:
        return True


@contextmanager
def _only_one(state: Path) -> Iterator[None]:
    """One service for each state file. As with the journal's lease, the operating system
    ends this if the process dies. The file itself holds nothing and may be left behind."""
    lease = _lease(state, LEASE_WAIT)
    try:
        try:
            lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise ServiceError("already_running") from None
        yield
    finally:
        lease.close()


def _open_journal(config: Config) -> Journal:
    """`Journal` would set up an empty file, so first see that this one was set up."""
    path = config.files["journal"]
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)
        try:
            found = db.execute("SELECT 1 FROM meta WHERE key='runner_id'").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        found = None
    if found is None:
        raise ServiceError("bad_state", "journal")
    try:
        return Journal(path, runner_id=config.actor, owner=config.owner)
    except JournalMismatch:
        raise ServiceError("wrong_owner_or_actor", "journal") from None
    except JournalBusy:
        raise ServiceError("already_running") from None


# --- identity and stopping ---


class _WrongIdentity(Exception):
    """Not a `SwarmError`, so nobody takes it for the hub's decision about some work."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Bound:
    """The project port, once the hub has confirmed that its token is the configured actor.
    It is asked again on each tick and after any call without an answer, so also after the
    hub was away. Until it has confirmed, no other call is made."""

    def __init__(self, port: ProjectClient, config: Config):
        self._port, self._config = port, config
        self._confirmed = False
        self.fault: str | None = None  # this token must not be used here at all

    @property
    def confirmed(self) -> bool:
        return self._confirmed

    def ask_again(self) -> None:
        self._confirmed = False

    def __getattr__(self, name: str) -> Callable[..., Any]:
        operation = getattr(self._port, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            if not self._confirmed:
                self._confirm()
            try:
                return operation(*args, **kwargs)
            except Exception as exc:
                if not isinstance(exc, SwarmError) or exc.code in NO_DECISION:
                    self._confirmed = False
                raise
        return call

    def _confirm(self) -> None:
        if self.fault is None:
            try:
                self.fault = self._mismatch()
            except NotThisProject as exc:
                self.fault = exc.code
            except SwarmError as exc:
                if exc.code in NO_DECISION:
                    raise
                self.fault = exc.code  # such as an owner's token
        if self.fault is not None:
            raise _WrongIdentity(self.fault)
        self._confirmed = True

    def _mismatch(self) -> str | None:
        me = self._port.me()
        if me.actor_id != self._config.actor:
            return "wrong_actor"
        if me.principal != self._config.owner:
            return "wrong_owner"
        if self._config.role not in me.roles:
            return "wrong_role"
        if me.roles & {"owner", "participant"}:  # it could grant itself permission
            return "token_can_authorize"
        return None


class _Gate:
    """The harness, until this service is told to finish. Then it takes nothing new, and
    still answers for what it has."""

    def __init__(self, harness: ModelHarness, stop: threading.Event):
        self._harness, self._stop, self.closing = harness, stop, False
        # The checks that failed when last asked, for own work and for that of others.
        self.unready: dict[bool, tuple[str, ...]] = {True: (), False: ()}
        # By `_which` model. What said no in this step, once there are steps, and what was found
        # when it was last asked: when, how long that took, the answer, and the last good one.
        self._refused: dict[bool, Readiness] | None = None
        self._found: dict[bool, tuple[float, float, Readiness, Readiness | None]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._harness, name)

    def _which(self, own_work: bool) -> bool:
        return own_work or not self._harness.shares

    def model(self, own_work: bool) -> Model:
        return self._harness._for(own_work)

    def usage(self) -> tuple[int, int]:
        """A lost run counts in the total even when there is no evidence it is still open."""
        return self._harness.open_runs, self._harness.usage()[1]

    def _shut(self) -> bool:
        return self.closing or self._stop.is_set()

    def probe(self, own_work: bool = False) -> Readiness:
        found = Readiness((Check("accepting", False),)) if self._shut() else (
            self._ask(own_work))
        self.unready[own_work] = tuple(check.name for check in found.checks if not check.ok)
        return found

    def next_step(self) -> None:
        self._refused = {}

    def _ask(self, own_work: bool) -> Readiness:
        """Asking can be slow, such as whether a thread is free. So in one step a model that is
        not ready is asked once, however many orders wait for it."""
        which, began = self._which(own_work), time.monotonic()
        if self._refused and which in self._refused:
            return self._refused[which]
        found = self._harness.probe(own_work)
        if any(check.name == "model" for check in found.checks):  # it had room, so it was asked
            good = found if found.ready else self._found.get(which, (None,) * 4)[3]
            now = time.monotonic()
            self._found[which] = now, now - began, found, good
            if self._refused is not None and not found.ready:
                self._refused[which] = found
        return found

    def last(self, own_work: bool) -> tuple[Readiness | None, Readiness | None]:
        """What the model for such work last said, and what it said when it was last ready. With
        room it is asked anew after a while, but that never takes more than a small part of the
        time."""
        which = self._which(own_work)
        found = self._found.get(which)
        if (found is None or time.monotonic() - found[0] >= max(REPORT_SECONDS, 20 * found[1])
                ) and self.room(own_work) != 0:
            self.probe(own_work)
            found = self._found.get(which)
        return (None, None) if found is None else found[2:]

    def room(self, own_work: bool) -> int | None:
        """How many more jobs the model for such work can take now. None is no limit."""
        model = self.model(own_work)
        try:
            most = _capacity(model)
        except Exception:
            return 0
        return None if most is None else max(0, most - self._harness._slots(model))

    def start(self, job: Job) -> Any:
        if self._shut():
            raise NotSent("closing")
        return self._harness.start(job)


class _Paced:
    """The port, without offers of work that the model refused a moment ago. Each would cost
    another claim. All other offers pass, so one refused order delays no other."""

    def __init__(self, port: _Bound, harness: ModelHarness, owner: str):
        self._port, self._harness, self._owner = port, harness, owner
        # Of every order offered in this tick: its input, and whether it is the owner's own.
        self.orders: dict[str, tuple[str, bool]] = {}
        self.waiting: set[str] = set()  # those of them that were left out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._port, name)

    def offers(self) -> tuple[Any, ...]:
        found = self._port.offers()
        self.orders |= {
            offer.order_id: (offer.input_digest, offer.requester_principal == self._owner)
            for offer in found}
        self.waiting |= {offer.order_id for offer in found
                         if self._harness.waiting(*self.orders[offer.order_id])}
        return tuple(offer for offer in found if offer.order_id not in self.waiting)


def _offered(config: Config, gate: _Gate, journal: Journal) -> tuple[AgentWork, ...]:
    """What this worker could take now, for each share that its owner allows here and by whose
    work it would be. Only names, numbers and labels, never a path, an id of a session or an
    account. This describes, and decides nothing: `Runner` judges every offer by itself."""
    work = []
    for share in local_consent.load(config.files["consent"], config.owner).shares:
        if (share.project, share.harness) != (config.project, HARNESS) or share.kinds == ():
            continue
        open_now, used = journal.usage(config.project, share.share_id)
        for own_work in (True, False):
            if local_consent.scope_denial(
                    share, time.time(), kind=share.kinds[0] if share.kinds else "",
                    own_work=own_work):
                continue
            now, good = gate.last(own_work)
            known, model = good or now or Readiness(()), gate.model(own_work)
            able = known.capabilities if own_work else known.capabilities & known.confined
            exchanges = EXCHANGE_CAPABILITIES <= able  # without that it can take no order at all
            if not own_work and not exchanges and (
                    good or getattr(model, "shared", None) is not True):
                continue  # it is not confined, so it never takes the work of others
            kinds = share.kinds
            if known.kinds is not None:
                kinds = known.kinds if kinds is None else known.kinds.intersection(kinds)
            if kinds is not None and not (kinds := _names(kinds)):
                continue
            free = min((left for left in (
                gate.room(own_work),
                None if share.max_open is None else share.max_open - open_now,
                None if share.max_total is None else share.max_total - used)
                if left is not None), default=None)
            work.append(AgentWork(
                share.share_id, own_work,
                ready=now is not None and now.ready and exchanges and (
                    share.max_total is None or used < share.max_total),
                free=None if free is None else max(0, free), kinds=kinds,
                capabilities=_names(able - EXCHANGE_CAPABILITIES),
                **(_labels(config, model) if own_work else {})))
    return tuple(work)


def _names(values: Iterable[str]) -> tuple[str, ...]:
    """Those that an order could name at all."""
    def usable(value: str) -> bool:
        try:
            return bool(check_id(value))
        except SwarmError:
            return False
    return tuple(filter(usable, values))


def _labels(config: Config, model: Model) -> dict[str, str]:
    """For the owner's own work, and only if the hub is on this computer. Elsewhere the worker is
    known by its name in the project."""
    if config.files["endpoint"].name == "remote.json":
        return {}
    thread = getattr(model, "thread_label", "")
    return {"machine": platform.node().partition(".")[0],
            "thread": thread if type(thread) is str else ""}


class _Reports:
    """Tells the hub what this worker could take now, for whoever wants to place an order. It
    runs between two steps. A hub or gateway that is too old for it, or any other trouble here,
    never concerns the work: the hub then says less about this worker, or that it is away."""

    def __init__(self, port: Any, interval: float, offered: Callable[[], tuple[AgentWork, ...]]):
        self._port, self._offered = port, offered
        # One that looks for work seldom also says so seldom.
        self._valid = min(max(VALID_SECONDS, 3 * interval), MAX_VALID_FOR)
        self._sequence = 0
        self._said: tuple[AgentWork, ...] | None = None  # None while the hub may not know
        self._due = self._not_before = self._wait = 0.0

    def tell(self, reached: bool) -> None:
        """After a step. `reached`: the hub answered in it, as the right one."""
        now = time.monotonic()
        if not reached:  # tell it at once when it is back, as it may be another version then
            self._said, self._not_before, self._wait = None, 0.0, 0.0
            return
        if now < self._not_before:
            return
        try:
            work = self._offered()
        except Exception:  # such as consent that cannot be read, and then it takes nothing
            work = tuple(replace(item, ready=False) for item in self._said or ())
        if work == self._said and now < self._due:
            return
        if self._send(AgentReport(work, self._valid)):
            self._said, self._wait = work, 0.0
            self._due, self._not_before = now + REPORT_SECONDS, now + REPORT_GAP
        else:
            self._said = None
            self._wait = min(max(self._wait * 2, REPORT_SECONDS), REPORT_RETRY)
            self._not_before = time.monotonic() + self._wait

    def close(self) -> None:
        """This worker is stopping. If that does not arrive, its last word runs out by itself."""
        if self._said is not None:
            self._send(AgentReport(self._said, 0))
            self._said = None

    def _send(self, report: AgentReport) -> bool:
        try:
            for _ in range(2):  # again if the clock here was set back since the last start
                self._sequence = max(time.time_ns(), self._sequence + 1)
                answer = self._port.announce(self._sequence, report)
                self._sequence = max(self._sequence, answer.sequence)
                if answer.recorded:
                    return True
        except Exception:
            pass
        return False


def _advice(found: Tick, gate: _Gate, orders: dict[str, tuple[str, bool]],
            runs: str) -> dict[str, Any]:
    """For each order or attempt that cannot move: what happens next, whether that needs a
    person, and `why` in the model's own codes if it gave one. `orders` has the input digest
    of each order, and whether it is the owner's own work. `runs` begins the name under which
    the harness knows an attempt."""
    advice = {}
    for key, code in {**found.skipped, **found.held}.items():
        why, reason = None, explain(code)
        digest, own_work = orders.get(key, ("", False))
        if code in UNREVIEWED:
            reason = Reason(UNREVIEWED[code], True)
        elif code == "harness_not_ready":
            why = ",".join(gate.unready[own_work])
            if gate.unready[own_work] == ("capacity",):
                reason = Reason("The model has no room now. This starts when a run ends.", False)
        elif code == "harness_not_sent":
            why = gate.refusal(digest, own_work)
        elif code in ("uncertain", "result_unknown") and (lost := gate.unresolved(runs + key)):
            why, asked = lost
            if why in PROVIDER_RUNNING:
                reason = Reason("The provider is still working on this attempt. The service"
                                " checks for its answer without sending it again.", False)
            elif asked is None:
                reason = Reason("This may have been sent and is never sent again. This model"
                                " cannot look for a lost answer, so a person must find out.", True)
            elif asked:
                reason = Reason("The model found no answer so far, and is asked again. Nothing is"
                                " sent again. If there was none, a person must decide.", True)
            else:
                reason = Reason("The model is asked for the lost answer. Nothing is sent again.",
                                False)
        advice[key] = {"next": reason.text, "needs_person": reason.needs_person,
                       **({"why": why} if why else {})}
    return advice


# --- serving ---

Step = Callable[[], tuple[Tick, dict[str, Any]]]  # one tick, and `_advice` about it


def serve(config_path: Path | Config, stop: threading.Event, *, model: Model | None = None,
          once: bool = False) -> int:
    """Run the configured role until `stop` is set and return an exit status. Raises
    `ServiceError` if it must not run. `model` replaces the configured one, in tests only, and
    the configured factory is then not even imported. A `Config` that was read already can have
    a `begin`, called once no other service can run and before anything else. It raises if this
    one must not."""
    config = config_path if isinstance(config_path, Config) else read_config(config_path)
    config.require_state()
    try:
        with _only_one(config.files[config.state[0]]):
            if config.begin is not None:
                config.begin()
            if config.role == "authority":
                return _serve_hub(config, stop, once)
            return _serve_role(config, stop, model, once)
    except LedgerError:
        raise ServiceError("bad_state", "ledger") from None
    except OperatorRequired as exc:
        raise ServiceError("operator_required", str(exc)) from None


def _serve_hub(config: Config, stop: threading.Event, once: bool) -> int:
    endpoint = config.files["endpoint"]
    try:
        hub = Hub(config.files["db"])
    except (SwarmError, sqlite3.Error):
        raise ServiceError("bad_state", "db") from None
    with hub, serve_project(hub, endpoint) as port:
        _say(config, "serving")
        while not once and not stop.is_set():
            _pause(stop, 1.0)
            config.require_state()
            try:
                published = endpoint.read_bytes() == str(port).encode("ascii")
            except FileNotFoundError:
                published = False
            except OSError:
                continue  # being read or replaced just now
            if not published:  # nobody can find this process any more
                raise ServiceError("endpoint_lost")
    _say(config, "stopped")
    return DONE


def _serve_role(config: Config, stop: threading.Event, model: Model | None, once: bool) -> int:
    def client(**options: Any) -> ProjectClient:
        return ProjectClient(config.files["endpoint"], token, project=config.project, **options)

    try:
        token = config.files["token_file"].read_text("ascii").strip()
        port = _Bound(client(), config)
    except (OSError, ValueError):  # `Invalid` is a ValueError
        raise ServiceError("bad_token_file") from None
    model = _make_model(config) if model is None else model
    try:
        harness = ModelHarness(model, config.files["ledger"], search_once=once)
    except ValueError:
        raise ServiceError("bad_model", "model.capacity") from None
    gate = _Gate(harness, stop)
    try:
        if config.role == "reviewer":
            return _loop(config, stop, once, port, gate, _reviewing(config, port, gate))
        with _open_journal(config) as journal:
            step = _working(config, port, gate, journal)
            if once:  # nobody could still place an order for it
                return _loop(config, stop, once, port, gate, step)
            reports = _Reports(client(timeout=REPORT_TIMEOUT), config.interval,
                               lambda: _offered(config, gate, journal))
            try:
                return _loop(config, stop, once, port, gate, step, reports)
            finally:
                reports.close()
    finally:
        harness.close()


def _working(config: Config, port: _Bound, gate: _Gate, journal: Journal) -> Step:
    paced = _Paced(port, gate, config.owner)
    runner = Runner(paced, journal, config.files["consent"], {HARNESS: gate},
                    project=config.project)

    def step() -> tuple[Tick, dict[str, Any]]:
        paced.orders, paced.waiting = {}, set()
        found = runner.tick()
        found.skipped |= dict.fromkeys(paced.waiting, "harness_not_sent")
        return found, _advice(found, gate, paced.orders, "")
    return step


class _ReviewQueue:
    """On restart the reviewer has forgotten which submissions it already sent. Check
    them first so a new send cannot take their slots before recovery even starts."""

    def __init__(self, port: _Bound, gate: _Gate):
        self._port = port
        self._pending = {name.partition("#")[0] for name in gate.pending()}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._port, name)

    def review_queue(self) -> tuple[Any, ...]:
        waiting = self._port.review_queue()
        if not self._pending:
            return waiting
        return tuple(sorted(waiting, key=lambda s: f"review-{s.attempt_id}" not in self._pending))


def _reviewing(config: Config, port: _Bound, gate: _Gate) -> Step:
    reviewer = Reviewer(_ReviewQueue(port, gate), config.files["consent"], gate, owner=config.owner,
                        project=config.project, harness_name=HARNESS)

    def step() -> tuple[Tick, dict[str, Any]]:
        found = reviewer.tick()
        orders = {order_id: ("", own_work) for order_id, own_work in reviewer.own_work.items()}
        return found, _advice(found, gate, orders, "review-")
    return step


def _make_model(config: Config) -> Model:
    """Call the owner's factory with its options. Python's own path decides what the name
    means. The config's folder is not added to it."""
    module, _, name = config.model["factory"].partition(":")
    try:
        factory = getattr(importlib.import_module(module), name)
    except (Exception, SystemExit) as exc:  # its text could repeat a value or a path
        raise ServiceError("bad_model", f"model.factory: {type(exc).__name__}") from None
    if not callable(factory):
        raise ServiceError("bad_model", "model.factory is not callable")
    try:
        model = factory(config.model["options"])
    except (Exception, SystemExit) as exc:
        raise ServiceError("bad_model", f"model.options: {type(exc).__name__}") from None
    own = getattr(model, "own", None)
    for one in (model,) if own is None else (model, own):
        if not all(callable(getattr(one, method, None)) for method in ("probe", "run")):
            raise ServiceError("bad_model", "model.factory made no model")
        for method in ("prepare", "recover", "session_of"):
            found = getattr(one, method, None)
            if found is not None and not callable(found):
                raise ServiceError("bad_model", f"model.{method} is not callable")
    return model


def _loop(config: Config, stop: threading.Event, once: bool, port: _Bound, gate: _Gate,
          step: Step, reports: _Reports | None = None) -> int:
    _say(config, "started", model={
        **_readiness(gate.probe(True)), "capacity": gate.capacity, "recovers": gate.recovers},
        **({"shared": {**_readiness(gate.probe(False)), "recovers": gate.can_recover(False)}}
           if gate.shares else {}))
    wait, before = config.interval, None
    while not stop.is_set():
        config.require_state()
        port.ask_again()
        gate.next_step()
        was_active, was_begun = gate.active, gate.begun
        found, advice = step()
        if port.fault is not None:
            raise ServiceError(port.fault)
        running, lost, total = gate.account()
        status = {"hub": found.hub, "held": found.held, "skipped": found.skipped,
                  "unknown": found.unknown, "advice": advice,
                  "runs": {"running": running, "lost": lost, "total": total}}
        changed, before = status != before, status
        if changed:
            _say(config, "offline" if found.hub else "working" if running else "waiting", **status)
        if once:
            # Nothing was running or being looked for before this step and it started nothing,
            # so it dealt with every answer there is.
            if not was_active and was_begun == gate.begun:
                _say(config, "stopped")
                unfinished = found.hub or any(
                    reason in UNREVIEWED or reason.startswith("hub_unreachable:")
                    for reason in found.held.values())
                # A run without a result counts only here, not each time it is still held.
                missed = gate.unfinished or gate.refusals
                return INCOMPLETE if unfinished or missed else DONE
            gate.closing = True
            if gate.active:
                _pause(stop, config.interval)
            continue
        if reports is not None and not stop.is_set():
            reports.tell(found.hub is None and port.confirmed)
        # What the model refused has a pace of its own, and does not slow down the rest.
        wrong = found.hub or any(c != "harness_not_sent" for c in found.skipped.values())
        if running or changed or not wrong:
            wait = config.interval
        else:
            wait = max(config.interval, min(wait * 2, MAX_WAIT))
        _pause(stop, wait)
    _say(config, "stopped", cut_short=gate.running)
    return INCOMPLETE if once else DONE


def _readiness(found: Readiness) -> dict[str, Any]:
    return {"ready": found.ready, "confined": EXCHANGE_CAPABILITIES <= found.confined,
            "checks": {check.name: check.ok for check in found.checks}}


def _pause(stop: threading.Event, seconds: float) -> None:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0 and not stop.wait(min(left, SLICE)):
        pass


def _say(config: Config | None, state: str, **facts: Any) -> None:
    """One line of JSON for the operator: ids, codes and counts. No contents, notes, paths,
    tokens or messages of errors."""
    who = {} if config is None else {
        name: value for name in ("role", "project", "actor") if (value := getattr(config, name))}
    line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **who,
            "state": state, **facts}
    try:
        print(json.dumps(line), flush=True)
    except (OSError, ValueError):
        pass  # nobody is reading any more, which is no reason to stop working


# --- command line ---

_HELP = """\
Run one role of one project in the foreground. Give each role a process, a config file and
state files of its own. They may start in any order: a worker or reviewer waits for the hub,
and finds it again after a restart.
"""

_NOTES = """\
CONFIG.json holds exactly these fields. Paths are relative to its folder.

  {"role": "authority", "db": "hub.db", "endpoint": "port"}

  {"role": "worker", "endpoint": "../hub/port", "token_file": "token", "project": "demo",
   "owner": "ana", "actor": "ana-desk", "consent": "consent.json", "ledger": "runs.db",
   "journal": "journal.db", "interval": 1.0,
   "model": {"factory": "your_module:make_model", "options": {}}}

  A reviewer has "role": "reviewer" and no "journal". "interval" may be left out.

Model
  "factory" names a callable in a Python module that you installed and trust. It runs with all
  your rights. It gets "options" as its one argument and returns an object with probe() and
  run(job, stop), as swarm.model_harness.Model describes. Making it must do no work yet.
  The object may also have:
    capacity      how many jobs it can take at the same time. Left out or None is no limit. A
                  model that is not safe to call from several threads must say 1.
    prepare(job)  a last check before run(). If it raises NotSent, the order is tried again
                  later, at growing intervals of up to five minutes.
    recover(job)  look for the answer to a job that was sent earlier, without sending anything.
    session_of(attempt_id)
                  which session does the attempt, so that none reviews its own work.
    own           another such object, for work in which only the owner of this service had a
                  part. The first one then gets everything else.
  To run fewer jobs than the model could, set "max_open" of the share in the consent file.
  "options" may hold anything the factory asks for, and is passed on as it is, so paths in it
  are not relative to this file. There is no default model.
  The module is found on Python's own path (installed packages, PYTHONPATH and, with -m, the
  folder you start from), never beside CONFIG.json. Start from a folder only you can change.

First run
  1. Make the project with Hub.create, and enroll the actor. Its token goes in token_file,
     alone. An owner's or participant's token is refused.
  2. Write the consent file. The share must name the harness "model". A worker uses the
     shares it is offered. A reviewer uses a share called "review", whose "kinds" are the
     kinds of the orders whose results it may review. No consent file means no consent.
  3. Run --init once for the worker and once for the reviewer. No hub is needed.
  4. Start the services.

Stopping
  Ctrl+C once ends the service after the current step. All model runs in progress are cut
  short and never made again. Only a model with recover() can still find their answers, and
  otherwise their orders need a person. Stop while the state is "waiting" to avoid that.
  Ctrl+C twice ends the process at once. With --once the service starts what it can now,
  waits for it, delivers it and ends by itself.
  To stop work but not the service, set "revoked" in the consent file, and withdraw the
  share at the hub.

State files
  A missing or damaged ledger, journal or project file stops the service. They are never
  made again by serving. They are the only record of what already ran, so restore them
  together, or have a person reconcile the open work before using --init again.

Output is a line of JSON for each change of state: started, working, waiting, offline,
serving, stopped or refused. "held" and "skipped" give the reason for each attempt or order
that cannot move. "advice" says for each of them what happens next, whether that needs a
person, and in "why" what the model itself gave as the reason. "lost" counts runs that ended,
or whose process did, with no record of it and no answer found since.

Exit status: 0 done or interrupted, 1 unexpected failure, 2 refused, 3 --once could not finish:
the hub gave no answer, a run it made has no result, the model refused a job, or a result could
not be reviewed.
"""


def _stop_on_signals(stop: threading.Event) -> None:
    def handle(number: int, _: object) -> None:
        signal.signal(number, signal.SIG_DFL)  # so that a second one ends the process
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -B -m swarm.service", description=_HELP, epilog=_NOTES,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", type=Path, metavar="CONFIG.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true",
                      help="make the empty ledger, and a worker's journal, then end")
    mode.add_argument("--once", action="store_true",
                      help="finish what can be done now, then end. An authority only shows"
                           " that it can serve")
    args = parser.parse_args(argv)
    try:
        if args.init:
            initialize(args.config)
            return DONE
        stop = threading.Event()
        _stop_on_signals(stop)
        return serve(args.config, stop, once=args.once)
    except ServiceError as exc:
        _say(None, "refused", error=exc.code, detail=exc.detail)
        return REFUSED
    except Exception as exc:  # its text could name files or repeat contents
        _say(None, "failed", error=type(exc).__name__)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
