"""A harness that gives each job to one trusted local model object, at most once.

`start` first commits the attempt to a private SQLite ledger. Only the call that added
it may run the model, on a thread of its own, so a restart or a second harness on the
same ledger cannot run it again. As many jobs run at once as the model has room for.

An attempt that is in the ledger without a result, and is not running in this object,
may have been sent. It stays UNKNOWN until a result is recorded, and is never sent again.
If the model can `recover`, it is asked for the answer from time to time.

The one exception is a model that proved, by raising `NotSent`, that it had no effect.
Only that record makes `lookup` say ABSENT. An attempt that is not in the ledger is
UNKNOWN, because a ledger that was lost and set up again would look the same.

Use one ledger per role, and keep it as long as the work it covers. Setting up a new one
in its place forgets which attempts already ran.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterator, Mapping, Protocol

from .harness import (Capabilities, Check, Job, Lookup, NotSent, Observation, Presence, Progress,
                      Readiness)
from .protocol import new_id, sha256_hex

BUSY_SECONDS = 30.0  # how long to wait for another user of the ledger
CLOSE_SECONDS = 10.0  # how long `close` waits for all stopped runs to end
RETRY_SECONDS = 300.0  # the longest wait before a refused job or a lost answer is tried again
PROVIDER_RUNNING = {"T3Running", "NativeRunning"}  # positive evidence from recovery

_now = time.monotonic
_UNSENT = "not_sent:"  # how `detail` begins if the model proved it had no effect
_APPLICATION_ID = 0x5357524C
_VERSION = 1
_SCHEMA = """
CREATE TABLE runs (
    attempt_id    TEXT PRIMARY KEY,
    input_digest  TEXT NOT NULL,
    run           TEXT NOT NULL UNIQUE,
    state         TEXT NOT NULL CHECK (state IN ('sent', 'result', 'ended')),
    result        BLOB,
    result_digest TEXT,
    detail        TEXT NOT NULL DEFAULT '',
    started_at    REAL NOT NULL,
    ended_at      REAL
)"""


class LedgerError(Exception):
    """The ledger is missing, damaged, not a run ledger or cannot be used now."""


class Model(Protocol):
    """Trusted code chosen by the owner of this machine, never by an order.

    A model may also have any of these. None is the same as leaving it out.

    own: Model | None
        Another model, for the jobs in which nobody but the owner of this machine had a part.
        This one then gets only the others, and those whose origin is not known. Each has its
        own readiness, capacity and refusals. Without it this model gets every job.
    capacity: int | None
        How many calls of `run` and `recover` it can take at the same time. It is read again
        each time. None is no limit, so a model that is not safe to call from several
        threads must say 1.
    prepare(job) -> None
        Check, just before `run`, that this job can be sent now. It must have no effect at
        the provider. Raise `NotSent` if it cannot be sent, and the job is offered again
        later. After any other error the attempt counts as one that may have been sent.
        Nothing else starts or stops while this runs, so keep it short.
    recover(job) -> bytes | None
        Find the answer to a job that was given to `run` earlier, perhaps by a process that
        has ended. Return the exact bytes only if the provider's own record ties them to this
        `job.attempt_id`, and None if there is no such answer yet. It must only read: never
        send, continue or repeat anything. It gets no `stop`, so it must end by itself.
    session_of(attempt_id) -> str | None
        The provider and session that did this attempt or, before it is sent, that would do
        it. One spelling for each session, so that none reviews its own work. It stays on this
        machine. None if a new session will do it, or if the model has no sessions. Raise if
        the attempt was made and its session cannot be told now: its result then waits.

    The text of a `NotSent` is shown to the operator if it is a short code such as
    `signed_out`: lower case letters, digits and underscores.
    """

    def probe(self) -> Readiness:
        """Check the actual model route now, without model work. What it lists as
        `confined` must be enforced by this object. The harness adds nothing to it."""

    def run(self, job: Job, stop: threading.Event) -> bytes:
        """Send once and return the exact output. Raise if the outcome is unclear or
        unsuccessful. End soon after `stop` is set.

        Raise `NotSent` only with proof that nothing reached the provider. The job is then
        offered again later, as after a refusal in `prepare`."""


def create_ledger(path: Path) -> None:
    """Set up an empty ledger, once. Raises `FileExistsError` if anything is there."""
    path = Path(path).resolve()
    for suffix in ("-wal", "-shm", "-journal"):  # SQLite would read these into a new file
        if path.with_name(path.name + suffix).exists():
            raise FileExistsError(f"left over from an earlier ledger: {path.name}{suffix}")
    open(path, "xb").close()
    try:
        db = sqlite3.connect(path, isolation_level=None)
        try:
            # WAL, because FULL then makes every commit survive a power loss.
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={_VERSION}")
            db.execute("COMMIT")
        finally:
            db.close()
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@contextmanager
def _open(path: Path) -> Iterator[sqlite3.Connection]:
    """One transaction that excludes other writers. Never creates a file."""
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=BUSY_SECONDS,
                             isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            found = tuple(db.execute(f"PRAGMA {name}").fetchone()[0]
                          for name in ("application_id", "user_version"))
            if found != (_APPLICATION_ID, _VERSION):
                raise LedgerError("not a run ledger of this version")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # discards a transaction that did not commit
    except sqlite3.Error as exc:
        raise LedgerError(str(exc)) from exc


@dataclass
class _Live:
    """A run whose thread belongs to this object."""

    attempt_id: str
    input_digest: str
    model: Model
    run: str = field(default_factory=new_id)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def is_for(self, job: Job) -> bool:
        return self.attempt_id == job.attempt_id and _same(self.input_digest, self.run, job)


@dataclass
class _Pace:
    """Tries that came to nothing. The next one waits as long as they have gone on so far,
    so the first repeat is immediate and the waits double."""

    first: float
    last: float
    code: str = ""

    def waiting(self) -> bool:
        return _now() < self.last + min(self.last - self.first, RETRY_SECONDS)


@dataclass
class _Search:
    """Looking for the answer of one attempt that may have been sent."""

    model: Model
    active: bool = False
    pace: _Pace | None = None  # None until the model was asked once


class ModelHarness:
    # start() confirms a local thread. Only the model knows whether a provider took the job.
    may_refuse_late = True
    by_owner = True  # see `Harness`, and `own` of `Model`
    capabilities = Capabilities(start=True, observe=True, interrupt=True, recover=True,
                                autonomous=True)

    def __init__(self, model: Model, ledger: Path, *, search_once: bool = False):
        """`ledger` must come from `create_ledger`. Raises `LedgerError` otherwise, and
        `ValueError` for a capacity that is not one. `search_once`: ask the model at most
        once for each lost answer, for a caller that wants to be done."""
        self._model, self._path = model, Path(ledger).resolve()
        self._search_once = search_once
        self._lock = threading.Lock()  # one thread at a time gives work to the model
        self._recording = threading.Lock()  # many runs may end together
        self._live: dict[str, _Live] = {}  # by attempt, until its end was recorded
        self._searches: dict[str, _Search] = {}  # by attempt, until its answer was found
        # By whether it was the owner's own model, and input digest, until one is answered.
        self._refused: dict[tuple[bool, str], _Pace] = {}
        self._closed = False
        self.begun = 0  # threads started for the model, ever
        self.refusals = 0  # jobs that `prepare` proved unsent, ever
        self.unfinished: set[str] = set()  # attempts that ran here and have no result
        for own_work in (True, False):
            _capacity(self._for(own_work))  # raises if it is not one
        with _open(self._path) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise LedgerError("damaged")

    # --- which model ---

    @property
    def shares(self) -> bool:
        """Is there another model for the work of others than for the owner's own?"""
        return getattr(self._model, "own", None) is not None

    def _for(self, own_work: bool) -> Model:
        return self._model.own if own_work is True and self.shares else self._model

    def _asked(self, input_digest: str, own_work: bool) -> tuple[bool, str]:
        """The same input can go to both models, and one's refusal says nothing about the other."""
        return self._for(own_work) is not self._model, input_digest

    # --- room ---

    @property
    def capacity(self) -> int | None:
        """That of the model for the owner's own work."""
        return _capacity(self._for(True))

    @property
    def recovers(self) -> bool:
        return self.can_recover(True)

    def can_recover(self, own_work: bool) -> bool:
        return getattr(self._for(own_work), "recover", None) is not None

    @property
    def running(self) -> int:
        """Runs that this process can still observe or interrupt."""
        return len(self._live)

    @property
    def active(self) -> int:
        """Those, and the searches for lost answers."""
        return len(self._live) + sum(s.active for s in list(self._searches.values()))

    @property
    def open_runs(self) -> int:
        """Slots to keep for local runs and their possible continuation at the provider.
        Reserve one while checking, and between checks only on positive evidence. A
        search is never another send, even when checking a run known to be active."""
        return self._slots()

    def _slots(self, model: Model | None = None, *, recovering: bool = False) -> int:
        """A lookup needs room for a local call, but can check a full provider."""
        opened = {attempt for attempt, live in list(self._live.items())
                  if model is None or live.model is model}
        for attempt, search in list(self._searches.items()):
            if model is not None and search.model is not model:
                continue
            if search.active:
                opened.add(attempt)
            elif recovering:
                continue
            elif search.pace and search.pace.code in PROVIDER_RUNNING:
                opened.add(attempt)
            elif search.pace is None and getattr(search.model, "recover", None) is not None:
                opened.add(attempt)  # its first check is still waiting for model capacity
        return len(opened)

    def _full(self, model: Model, *, recovering: bool = False) -> str | None:
        """Why this model can take nothing more now, or None if it can."""
        try:
            most = _capacity(model)
        except Exception:
            return "bad_capacity"
        if most is not None and self._slots(model, recovering=recovering) >= most:
            return "at_capacity"
        return None

    def probe(self, own_work: bool = False) -> Readiness:
        """The answer of the model for such work, if the ledger works and it has room."""
        asked = self._for(own_work)
        try:
            self.usage()
        except LedgerError as exc:
            return Readiness((Check("ledger", False, str(exc)),))
        full = "closed" if self._closed else self._full(asked)
        checks = (Check("ledger", True), Check("capacity", full is None, full or ""))
        if full:
            return Readiness(checks)
        try:
            model = asked.probe()
        except Exception as exc:
            return Readiness((*checks, Check("model", False, type(exc).__name__)))
        # Its own check, so that a model that checked nothing does not count as ready.
        return replace(model, checks=(*checks, Check("model", model.ready), *model.checks),
                       limits=(*model.limits, "A run whose process ends before its result is"
                                              " recorded stays unknown, unless the model"
                                              " recovers the answer."))

    # --- what happened ---

    def usage(self) -> tuple[int, int]:
        """(runs not known to have ended, all runs). The first includes runs lost with
        their process, since nothing shows that they ended. What was proven unsent was
        no run."""
        with _open(self._path) as db:
            return tuple(db.execute(
                "SELECT COALESCE(SUM(state = 'sent'), 0), COUNT(*) FROM runs"
                f" WHERE NOT ({_IS_UNSENT})").fetchone())

    def pending(self) -> set[str]:
        """Attempts worth checking for a lost answer before giving out new work."""
        with _open(self._path) as db:
            return {row["attempt_id"] for row in db.execute(
                f"SELECT attempt_id FROM runs WHERE state != 'result' AND NOT ({_IS_UNSENT})")}

    def account(self) -> tuple[int, int, int]:
        """(runs in progress here, runs lost, all runs). A run is lost if neither its end
        nor its answer is on record and nothing here is running it."""
        with self._lock:  # so that none starts meanwhile
            live = {live.run for live in list(self._live.values())}  # each records its end first
            with _open(self._path) as db:
                sent = {row["run"] for row in db.execute(
                    "SELECT run FROM runs WHERE state = 'sent'")}
            return len(live), len(sent - live), self.usage()[1]

    def refusal(self, input_digest: str, own_work: bool = False) -> str | None:
        """Why the model for such work did not take this input, if it did not when last asked."""
        found = self._refused.get(self._asked(input_digest, own_work))
        return found and found.code

    def waiting(self, input_digest: str, own_work: bool = False) -> bool:
        """Was this input refused so recently that `start` would refuse it as well?"""
        found = self._refused.get(self._asked(input_digest, own_work))
        return found is not None and found.waiting()

    def unresolved(self, attempt_id: str) -> tuple[str, bool | None] | None:
        """For a possibly sent attempt, return the reason and whether a lookup has already
        come up empty. The second item is None when this model cannot look up an answer."""
        with _open(self._path) as db:
            row = _find(db, attempt_id)
        if row is None or attempt_id in self._live or row["state"] == "result" or _unsent(row):
            return None
        search = self._searches.get(attempt_id)
        pace = search and search.pace
        model = search.model if search else self._model
        asked = bool(pace) if getattr(model, "recover", None) is not None else None
        return (pace and pace.code) or row["detail"] or "end_not_recorded", asked

    # --- starting ---

    def start(self, job: Job) -> Mapping[str, str]:
        """Return once the run is recorded and its thread has started. Repeating it for a
        running or answered attempt returns the same identifiers. An attempt that was
        proven unsent runs again, but not for a caller that holds its earlier run."""
        with self._lock:
            live = self._live.get(job.attempt_id)
            if live is not None and live.is_for(job):
                return {"run": live.run}
            new, unseen = _Live(job.attempt_id, job.spec.digest, self._for(job.own_work)), False
            try:
                with _open(self._path) as db:
                    row = _find(db, job.attempt_id)
                    if row is not None and "run" not in job.refs and _unsent(row) and _same(
                            row["input_digest"], row["run"], job):
                        db.execute("DELETE FROM runs WHERE run=?", (row["run"],))
                        row = None
                    if row is None:
                        if "run" in job.refs:
                            raise RuntimeError("this attempt ran, but not in this ledger")
                        unseen = True
                        if refused := self._refusal(new, job):
                            raise NotSent(refused)
                        db.execute(
                            "INSERT INTO runs (attempt_id, input_digest, run, state, started_at)"
                            " VALUES (?,?,?,'sent',?)",
                            (new.attempt_id, new.input_digest, new.run, time.time()))
            except LedgerError as exc:
                if unseen:  # it was not there, and the model is only called further down
                    raise NotSent("ledger_write_failed") from exc
                raise
            if row is not None:
                seen = _account(row, job)
                if seen.progress is not Progress.RESULT:
                    raise RuntimeError(f"this attempt may already have run: {seen.detail}")
                return seen.refs

            self._prepare(new, job)
            new.thread = threading.Thread(target=self._work, args=(new, job), daemon=True,
                                          name="model-run")
            self._live[new.attempt_id] = new
            try:
                new.thread.start()
            except RuntimeError as exc:
                del self._live[new.attempt_id]
                self._forget(new)
                raise NotSent("no_thread") from exc
            self.begun += 1
            return {"run": new.run}

    def _refusal(self, new: _Live, job: Job) -> str | None:
        if self._closed:
            return "closed"
        return self._full(new.model) or (
            "retry_later" if self.waiting(new.input_digest, job.own_work) else None)

    def _prepare(self, new: _Live, job: Job) -> None:
        """The intent is already on record, so whatever interrupts this leaves the attempt
        unknown. Only the model's own proof removes it again."""
        prepare = getattr(new.model, "prepare", None)
        if prepare is None:
            return
        try:
            prepare(job)
        except NotSent as exc:
            self._forget(new)
            self.refusals += 1
            raise NotSent(self._refuse(job, exc)) from None
        except Exception as exc:
            self.unfinished.add(new.attempt_id)
            # A reviewer can ask for advice before its first lookup, even in --once.
            self._searches[new.attempt_id] = _Search(new.model)
            self._record(new, None, type(exc).__name__)
            raise RuntimeError(f"preparing failed: {type(exc).__name__}") from None

    def _refuse(self, job: Job, exc: NotSent) -> str:
        """Note the refusal, so that the same input is not tried again at once each time."""
        code, now = _code(exc), _now()
        for asked, old in list(self._refused.items()):
            if now - old.last > 2 * RETRY_SECONDS:  # nobody asked again, or it is another matter
                self._refused.pop(asked, None)
        asked = self._asked(job.spec.digest, job.own_work)
        known = self._refused.get(asked)
        self._refused[asked] = _Pace(known.first if known else now, now, code)
        return code

    def _forget(self, live: _Live) -> None:
        try:
            with _open(self._path) as db:
                db.execute("DELETE FROM runs WHERE run=?", (live.run,))
        except LedgerError:
            pass  # it stays there as unknown, which is safe

    def _work(self, live: _Live, job: Job) -> None:
        """Keep only the type of an error. Its text may hold what the provider said."""
        result, detail = None, ""
        try:
            if live.stop.is_set():
                detail = _UNSENT + "stopped"
            else:
                result = live.model.run(job, live.stop)
                self._refused.pop(self._asked(live.input_digest, job.own_work), None)
                if type(result) is not bytes:
                    result, detail = None, "result_not_bytes"
        except NotSent as exc:
            detail = _UNSENT + self._refuse(job, exc)
        except BaseException as exc:
            detail = type(exc).__name__
        try:
            if not self._record(live, result, detail) or result is None:
                self.unfinished.add(live.attempt_id)
                # The waiting command can end before the next send in this very tick.
                # Keep its slot until the reviewer gets a first look at the provider.
                if detail == "T3Error":
                    self._searches[live.attempt_id] = _Search(live.model)
        finally:
            del self._live[live.attempt_id]

    def _record(self, live: _Live, result: bytes | None, detail: str) -> bool:
        """Is there an end on record now? If not, the row still says that it was sent, and
        the attempt stays unknown."""
        try:
            with self._recording, _open(self._path) as db:
                _settle(db, live.run, result, detail, "state = 'sent'")
            return True
        except LedgerError:
            return False

    # --- lost answers ---

    def _search(self, run: str, job: Job) -> None:
        """Have the model look for the answer of an attempt that may have been sent, on a
        thread of its own, if it can, has room and was not asked too recently."""
        model = self._for(job.own_work)
        with self._lock:
            # Advice needs the selected model even if no lookup can start.
            search = self._searches.setdefault(job.attempt_id, _Search(model))
            if (getattr(model, "recover", None) is None or self._closed
                    or self._full(model, recovering=True)):
                return
            if search.active or search.pace and (self._search_once or search.pace.waiting()):
                return
            search.active = True
            try:
                threading.Thread(target=self._recover, args=(search, run, job), daemon=True,
                                 name="model-recover").start()
            except RuntimeError:
                search.active = False
                return
            self.begun += 1

    def _recover(self, search: _Search, run: str, job: Job) -> None:
        code = ""
        try:
            found = search.model.recover(job)
            if type(found) is bytes:
                with self._recording, _open(self._path) as db:
                    # Whichever answer was recorded first stands. A late one changes nothing.
                    _settle(db, run, found, "recovered",
                            f"state IN ('sent', 'ended') AND NOT ({_IS_UNSENT})")
                self.unfinished.discard(job.attempt_id)
                self._searches.pop(job.attempt_id, None)
            elif found is not None:
                code = "recovered_not_bytes"
        except BaseException as exc:
            code = type(exc).__name__
        finally:
            now = _now()
            search.pace = _Pace(search.pace.first if search.pace else now, now, code)
            search.active = False

    # --- answering ---

    def session_of(self, attempt_id: str, own_work: bool = False) -> str | None:
        """The answer of the model for such work, or None if it does not say."""
        ask = getattr(self._for(own_work), "session_of", None)
        found = None if ask is None else ask(attempt_id)
        if found is not None and (type(found) is not str or not found):
            raise TypeError("a model's session is text, or None")
        return found

    def lookup(self, job: Job) -> Lookup:
        """ABSENT only if the model proved that this attempt had no effect."""
        seen, unsent = self._look(job)
        if unsent:
            return Lookup(Presence.ABSENT, detail=seen.detail)
        if seen.progress is Progress.UNKNOWN:
            return Lookup(Presence.UNKNOWN, detail=seen.detail)
        return Lookup(Presence.FOUND, seen.refs)

    def observe(self, job: Job) -> Observation:
        """RUNNING only for a run of this object. A model that raised is UNKNOWN and not
        FAILED, because it also raises when it cannot tell what happened. UNKNOWN has
        identifiers if there is a run on record that may have been sent.

        A run that was proven unsent is FAILED for a caller that holds its identifier, who
        should ask `lookup` for the proof. For any other caller it is as if it had never
        been, and `start` runs it.

        A result comes with its session, if the model tells it. If it cannot do so now, the
        result stays in the ledger and is UNKNOWN until it can."""
        seen = self._look(job)[0]
        if seen.progress is not Progress.RESULT:
            return seen
        try:
            session = self.session_of(job.attempt_id, job.own_work)
        except Exception as exc:
            return Observation(Progress.UNKNOWN, refs=seen.refs,
                               detail=f"session unknown: {type(exc).__name__}")
        return replace(seen, refs={**seen.refs, "session": session}) if session else seen

    def _look(self, job: Job) -> tuple[Observation, bool]:
        """(what is known, was it proven unsent)"""
        live = self._live.get(job.attempt_id)  # before the ledger, which has the end by the
        if live is not None and live.is_for(job):  # time this is gone
            return Observation(Progress.RUNNING, refs={"run": live.run}), False
        try:
            with _open(self._path) as db:
                row = _find(db, job.attempt_id)
        except LedgerError as exc:
            return Observation(Progress.UNKNOWN, detail=f"ledger: {exc}"), False
        if row is None:
            return Observation(Progress.UNKNOWN, detail="not in this ledger"), False
        seen = _account(row, job)
        if not _same(row["input_digest"], row["run"], job):
            return seen, False
        if _unsent(row):
            if "run" in job.refs:
                return replace(seen, progress=Progress.FAILED), True
            return replace(seen, refs={}), True
        if row["state"] != "result":
            self._search(row["run"], job)
        return seen, False

    def withdraw(self, job: Job) -> str:
        """Ask this job's run to stop, and no other. A result it still returns is kept."""
        live = self._live.get(job.attempt_id)
        if live is not None and live.is_for(job):
            live.stop.set()
            return "stop_requested"
        with _open(self._path) as db:
            row = _find(db, job.attempt_id)
        if row is None or not _same(row["input_digest"], row["run"], job) or (
                row["state"] == "sent"):
            return "unknown_if_stopped"
        return "already_ended"

    def close(self) -> None:
        """Start nothing more, ask every run to stop and wait briefly for all to end. An
        attempt cut short here stays unknown. The ledger can still be read. A search is not
        waited for, since it can be made again."""
        with self._lock:
            self._closed = True
            runs = list(self._live.values())
        for live in runs:
            live.stop.set()
        end = time.monotonic() + CLOSE_SECONDS
        for live in runs:
            live.thread.join(max(0.0, end - time.monotonic()))


# The same question as `_unsent`, for SQLite.
_IS_UNSENT = f"state = 'ended' AND substr(detail, 1, {len(_UNSENT)}) = '{_UNSENT}'"


def _capacity(model: Model) -> int | None:
    found = getattr(model, "capacity", None)
    if found is not None and (type(found) is not int or found < 0):
        raise ValueError("a model's capacity is a whole number, or None for no limit")
    return found


def _unsent(row: sqlite3.Row) -> bool:
    return row["state"] == "ended" and row["detail"].startswith(_UNSENT)


def _code(exc: NotSent) -> str:
    text = str(exc)
    return text if re.fullmatch(r"[a-z][a-z0-9_]{0,39}", text) else "refused"


def _settle(db: sqlite3.Connection, run: str, result: bytes | None, detail: str,
            only_if: str) -> None:
    db.execute(
        "UPDATE runs SET state=?, result=?, result_digest=?, detail=?, ended_at=?"
        f" WHERE run=? AND {only_if}",
        ("ended" if result is None else "result", result,
         None if result is None else sha256_hex(result), detail, time.time(), run))


def _find(db: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM runs WHERE attempt_id=?", (attempt_id,)).fetchone()


def _same(input_digest: str, run: str, job: Job) -> bool:
    return input_digest == job.spec.digest and job.refs.get("run", run) == run


def _account(row: sqlite3.Row, job: Job) -> Observation:
    """What the ledger alone proves about this job."""
    if not _same(row["input_digest"], row["run"], job):
        return Observation(Progress.UNKNOWN, detail="recorded for a different order or run")
    refs = {"run": row["run"]}
    if row["state"] != "result":
        return Observation(Progress.UNKNOWN, refs=refs,
                           detail=row["detail"] or "sent, and its end was not recorded here")
    if type(row["result"]) is not bytes or sha256_hex(row["result"]) != row["result_digest"]:
        return Observation(Progress.UNKNOWN, refs=refs, detail="the stored result is damaged")
    return Observation(Progress.RESULT, row["result"], refs=refs)
