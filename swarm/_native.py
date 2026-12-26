"""One job through the Codex or Claude Code program that its owner installed and signed in to.

The program runs once, in the owner's folder, with the owner's settings, instructions, tools,
permissions and account. For shared work only, Claude runs in restricted mode and Codex uses
an isolated app-server thread. There is no time limit, no retry and no second provider.

Everything about the run is in `job_dir`, one new folder for each attempt:

    request.json      what was about to be sent. Made first, and only once
    prompt.txt        the prompt, sent on standard input (in turn/start for a shared Codex)
    events.jsonl      its standard output. The program itself writes this file
    errors.txt        its standard error
    last-message.txt  codex exec only: the last message, as the program reports it
    evidence.json     how it ended, once this process has seen that

Because the program writes `events.jsonl` itself, a run outlives a crash of this process, and
`recover` can still show that it completed. A run that nobody saw end counts only after every
program that could still write to that file has gone.

Written against codex 0.130 and 0.179, and Claude Code 2.1.295 and 2.1.322.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any, Mapping

from .harness import NotSent
from .protocol import sha256_hex

if os.name == "nt":
    from . import _isolated_windows as windows
else:
    import fcntl

REQUEST, PROMPT, EVENTS = "request.json", "prompt.txt", "events.jsonl"
ERRORS, LAST, EVIDENCE = "errors.txt", "last-message.txt", "evidence.json"
STOP_SECONDS = 10  # to confirm that a stopped program has gone

_POLL_SECONDS = 0.1
_CHOICES = ("model", "effort", "thread")
_ASKED = ("provider", "cwd", *_CHOICES, "share")  # what makes it the same request
# The command file that npm writes: one line that runs a script or program beside it.
_NPM = re.compile(r'"%(?:~dp0|dp0%)\\?([^"%]+\.(?:[cm]?js|exe))"\s+%\*', re.IGNORECASE)
# Codex checks this before it opens a session, and ends.
_CODEX_REFUSAL = "Not inside a trusted directory and --skip-git-repo-check was not specified."
_REROUTED = re.compile(r"model rerouted: (\S+) -> (\S+)")
# A Claude model without its date, version, context size or platform.
_FAMILY = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+)*?"
                     r"(?=-\d{8}|-v\d|-0(?!\d)|-latest|[^a-z0-9-]|$)")
_CUT_SHORT = ("max_tokens", "refusal", "model_context_window_exceeded")
_INTERRUPTED = ("interrupted_by_shutdown", "stopped_by_permission_check", "deferred_tool_use")


class NativeError(RuntimeError):
    """It may have been sent, and no completed answer was shown. `code` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class NativeRunning(NativeError):
    """The program can still write to this attempt's events file."""


def invoke(options: dict, prompt: str, job_dir: Path, stop: threading.Event) -> bytes:
    """Send once and return the final message exactly, as UTF-8. It is empty if the program
    completed without one.

    Raises `NotSent` only with proof that no model was asked. After any other error it may
    have been. When `stop` is set, the program and what it started are ended."""
    job_dir = Path(job_dir).resolve()
    if os.path.lexists(job_dir / REQUEST):
        raise NativeError("already_started")
    asked, command, message = _prepare(options, prompt, job_dir)
    env, cwd = None, asked["cwd"]
    if _isolated_codex(asked):
        # Start away from project-controlled settings. Only the file tools need the project.
        from ._shared_codex import environment
        env, cwd = environment(), job_dir
    elif asked["share"] is not None:
        # Apply the contributor's boundary before the CLI reads prompts or project settings.
        from .sharing import ENVIRONMENT
        env = {**os.environ, **ENVIRONMENT}
    if stop.is_set():
        raise NotSent("stopped")
    try:
        _write_new(job_dir / REQUEST, _json({
            **asked, "command": command, "prompt_sha256": sha256_hex(message),
            "started_at": time.time()}))
    except FileExistsError:
        raise NativeError("already_started") from None
    except OSError as exc:
        raise NotSent("no_record") from exc
    with ExitStack() as files:
        try:
            _write_new(job_dir / PROMPT, message)
            given, errors, events = (files.enter_context(open(job_dir / name, mode)) for name, mode
                                     in ((PROMPT, "rb"), (ERRORS, "wb"), (EVENTS, "wb")))
            if os.name != "nt":
                fcntl.flock(events, fcntl.LOCK_EX)  # shared with the program; see `_abandoned`
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE if _isolated_codex(asked) else given,
                stdout=events, stderr=errors, cwd=cwd, env=env,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                   else {"start_new_session": True}))
        except OSError as exc:  # nothing was started
            files.close()
            for name in (EVENTS, ERRORS, PROMPT, REQUEST):
                try:
                    (job_dir / name).unlink(missing_ok=True)
                except OSError:
                    pass
            raise NotSent("not_started") from exc
        if process.stdin:
            files.enter_context(process.stdin)
        return _follow(process, asked, job_dir, events, stop)


def recover(options: dict, job_dir: Path, *, report_running: bool = False) -> bytes | None:
    """The answer of the run recorded in `job_dir`, if its record proves that this request
    completed. Reads only. None says nothing about whether it was sent. With report_running,
    raise NativeRunning if the program still holds the events file open for writing."""
    job_dir = Path(job_dir).resolve()
    try:
        asked = json.loads((job_dir / REQUEST).read_bytes())
        if any(asked[name] != options.get(name) for name in _ASKED):
            return None
        if sha256_hex((job_dir / PROMPT).read_bytes()) != asked["prompt_sha256"]:
            return None
        try:
            evidence = json.loads((job_dir / EVIDENCE).read_bytes())
        except FileNotFoundError:
            evidence = None
        if evidence is None:
            if not _abandoned(job_dir / EVENTS):
                if report_running:
                    raise NativeRunning("events_open")
                return None
        elif evidence["state"] != "completed":
            return None
        answer = _replay(asked, job_dir).answer()
        if evidence is not None and sha256_hex(answer) != evidence["result_sha256"]:
            return None
        return answer
    except NativeRunning:
        raise
    except (NativeError, NotSent, OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def session(job_dir: Path) -> str:
    """The session that the program itself reported for the run in `job_dir`. Reads only, and
    raises if that is not on record."""
    job_dir = Path(job_dir).resolve()
    found = _replay(json.loads((job_dir / REQUEST).read_bytes()), job_dir).session
    if not found:
        raise NativeError("no_session")
    return found


def _replay(asked: Mapping[str, Any], job_dir: Path) -> _Stream:
    stream = _stream(asked, job_dir)
    with open(job_dir / EVENTS, "rb") as events:
        for line in events:
            stream.hear(line)
    return stream


# --- what is run ---


def _prepare(options: Mapping[str, Any], prompt: str,
             job_dir: Path) -> tuple[dict[str, Any], list[str], bytes]:
    """The request, the command and the prompt's bytes. Starts nothing and writes nothing."""
    provider = options.get("provider")
    if provider not in _STREAMS:
        raise NotSent("unknown_provider")
    asked = {name: options.get(name) for name in _ASKED}
    for name in _CHOICES:
        value = asked[name]
        if value is not None and (type(value) is not str or not value.strip()
                                  or value[0] == "-" or not value.isprintable()):
            raise NotSent(f"invalid_{name}")
    for name, exists in (("cwd", os.path.isdir), ("executable", os.path.isfile)):
        value = options.get(name)
        if type(value) is not str or not os.path.isabs(value) or not exists(value):
            raise NotSent(f"invalid_{name}")
    try:
        message = prompt.encode("utf-8")
    except (UnicodeEncodeError, AttributeError):
        raise NotSent("invalid_prompt") from None
    if not prompt.strip():
        raise NotSent("empty_prompt")  # both programs refuse it
    command = _program(options["executable"])
    if _isolated_codex(asked):
        limits = _sharing(options)
        if limits[:2] != ["app-server", "--stdio"]:
            raise NotSent("sharing_unavailable")
        from .sharing import WRITE
        asked["writes"] = WRITE in (options.get("capabilities") or ())
        command += limits
    else:
        command += _arguments(asked, job_dir)
        if asked["share"] is not None:
            command += _sharing(options)
    return asked, command, message


def _arguments(asked: Mapping[str, Any], job_dir: Path) -> list[str]:
    model, effort, thread = (asked[name] for name in _CHOICES)
    if asked["provider"] == "codex":
        return ["exec", *(["resume"] if thread else []),
                "--json", "--output-last-message", str(job_dir / LAST),
                *(["--model", model] if model else []),
                *(["--config", f"model_reasoning_effort={json.dumps(effort)}"] if effort else []),
                *([thread] if thread else []), "-"]
    return ["--print", "--output-format", "stream-json", "--verbose",
            *(["--model", model] if model else []), *(["--effort", effort] if effort else []),
            *(["--resume", thread] if thread else [])]


def _isolated_codex(asked: Mapping[str, Any]) -> bool:
    return asked["provider"] == "codex" and asked.get("share") is not None


def _sharing(options: Mapping[str, Any]) -> list[str]:
    """Check again at launch, even after a successful readiness probe."""
    try:
        from .sharing import configure
        limits = list(configure(options))
    except Exception as exc:
        raise NotSent("sharing_unavailable") from exc
    if not limits or any(type(item) is not str for item in limits):
        raise NotSent("sharing_unavailable")
    return limits


def _program(executable: str) -> list[str]:
    """How to start it without a shell. A command file from npm is replaced by the program
    that it names, because Windows would give the arguments to a shell."""
    path = Path(executable)
    if path.suffix.lower() not in (".cmd", ".bat"):
        return [executable]
    try:
        targets = set(_NPM.findall(path.read_text("utf-8", "replace")))
    except OSError as exc:
        raise NotSent("invalid_executable") from exc
    target = path.parent / targets.pop() if len(targets) == 1 else None
    if target is None or not target.is_file():
        raise NotSent("unsupported_command_file")
    if target.suffix.lower() == ".exe":
        return [str(target)]
    for folder in (str(path.parent), *os.environ.get("PATH", "").split(os.pathsep)):
        node = os.path.join(folder.strip('"'), "node.exe")
        if os.path.isabs(node) and os.path.isfile(node):
            return [node, str(target)]
    raise NotSent("node_missing")


# --- the run ---


def _follow(process: subprocess.Popen, asked: Mapping[str, Any], job_dir: Path,
            events: IO[bytes], stop: threading.Event) -> bytes:
    """Listen until the program ends, and record how it did."""
    stream = _stream(asked, job_dir)
    owned, answer, state = _own(process), None, "unknown"
    try:
        if process.stdin:
            stream.start(process.stdin, stop)
        _listen(process, owned, stream, job_dir / EVENTS, stop)
        if process.stdin and not stream.sent:
            raise NotSent("stopped" if stop.is_set() else "sharing_unavailable")
        if process.returncode != 0:
            if stop.is_set():
                raise NativeError("stopped")
            if _refused(asked, job_dir, process.returncode):
                raise NotSent("codex_needs_git_repository")
            raise NativeError(stream.failure or "program_failed")
        answer, state = stream.answer(), "completed"
        return answer
    except (NotSent, NativeError) as exc:
        state = str(exc)
        raise
    finally:
        try:
            if process.poll() is None:  # it went wrong here, not there
                _end(process, owned)
        finally:
            if owned:
                windows._close(owned)
        _conclude(job_dir, events, state, process.returncode, stream, answer)


def _listen(process: subprocess.Popen, owned: int | None, stream: _Stream, path: Path,
            stop: threading.Event) -> None:
    with open(path, "rb", buffering=0) as events:
        rest = b""
        while True:
            ended = process.poll() is not None  # asked before reading, so nothing is missed
            *lines, rest = (rest + events.readall()).split(b"\n")
            for line in lines:
                stream.hear(line)
            if ended:
                stream.hear(rest)
                return
            if stop.wait(_POLL_SECONDS):
                _end(process, owned)


def _conclude(job_dir: Path, events: IO[bytes], state: str, code: int, stream: _Stream,
              answer: bytes | None) -> None:
    """The events must be on disk before the record that vouches for them."""
    os.fsync(events.fileno())
    draft = job_dir / f"{EVIDENCE}.new"
    _write_new(draft, _json({
        "state": state, "exit_code": code, "ended_at": time.time(), **stream.account(),
        "result_sha256": None if answer is None else sha256_hex(answer)}))
    os.replace(draft, job_dir / EVIDENCE)


def _refused(asked: Mapping[str, Any], job_dir: Path, code: int) -> bool:
    """Whether Codex ended at its own check of the folder, before it opened a session."""
    if asked["provider"] != "codex" or code != 1 or (job_dir / EVENTS).stat().st_size:
        return False
    said = (job_dir / ERRORS).read_text("utf-8", "replace").split("\n")
    return [line.strip() for line in said if line.strip()][-1:] == [_CODEX_REFUSAL]


def _own(process: subprocess.Popen) -> int | None:
    """A Windows job that holds the program and what it starts, so that both can be ended.
    It sets no limits, and what the program leaves running stays when it ends by itself."""
    if os.name != "nt":
        return None
    job = windows._create_job(None, None)
    if job and _assign(job, int(process._handle)):
        return job
    if job:
        windows._close(job)
    return None


def _end(process: subprocess.Popen, owned: int | None) -> None:
    """End this program and, as far as they are still in its job or group, its own."""
    if owned:
        windows._end_job(owned, 1)
    elif os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)  # not reaped yet, so the number is its own
        except (ProcessLookupError, PermissionError):
            pass
    process.kill()
    deadline = time.monotonic() + STOP_SECONDS
    try:
        process.wait(STOP_SECONDS)
    except subprocess.TimeoutExpired:
        raise NativeError("stop_unconfirmed") from None
    while owned and _remaining(owned):  # what it started can take a moment longer
        if time.monotonic() > deadline:
            raise NativeError("stop_unconfirmed")
        time.sleep(0.01)


def _remaining(owned: int) -> int:
    """How many processes a Windows job still has. An unreadable job counts as one."""
    use = _JobUse()
    if not _query_job(owned, 1, ctypes.byref(use), ctypes.sizeof(use), None):
        return 1
    return use.active


def _abandoned(path: Path) -> bool:
    """Whether no program has the events file open to write, so nothing can be added."""
    if os.name == "nt":  # share reads and deletes, but no writes
        handle = _create_file(str(path), 0x80000000, 0x1 | 0x4, None, 3, 0, None)
        if handle in (None, windows.w.HANDLE(-1).value):
            if ctypes.get_last_error() != 32:  # only ERROR_SHARING_VIOLATION indicates a writer
                raise ctypes.WinError()
            return False
        windows._close(handle)
        return True
    with open(path, "rb") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


if os.name == "nt":
    class _JobUse(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 4), ("faults", windows.w.DWORD),
                    ("total", windows.w.DWORD), ("active", windows.w.DWORD),
                    ("terminated", windows.w.DWORD)]

    _query_job = windows._bind(
        windows._kernel, "QueryInformationJobObject", windows.w.BOOL, windows.w.HANDLE,
        ctypes.c_int, ctypes.c_void_p, windows.w.DWORD, ctypes.c_void_p)
    _assign = windows._bind(windows._kernel, "AssignProcessToJobObject", windows.w.BOOL,
                            windows.w.HANDLE, windows.w.HANDLE)
    _create_file = windows._bind(
        windows._kernel, "CreateFileW", windows.w.HANDLE, windows.w.LPCWSTR, windows.w.DWORD,
        windows.w.DWORD, ctypes.c_void_p, windows.w.DWORD, windows.w.DWORD, windows.w.HANDLE)


# --- what the program says ---


class _Stream:
    """The events of one run. Unknown events and lines that are not events are passed over:
    only the provider's own report of a completed turn makes an answer."""

    def __init__(self, asked: Mapping[str, Any], job_dir: Path):
        self.asked, self.job_dir = asked, job_dir
        self.failure = ""  # the code of a failed last turn
        self.session: str | None = None
        self.model: str | None = None  # the one that answered, if the program says so
        self.effort: str | None = None
        self.notes: dict[str, Any] = {}
        self._completed = False
        self._texts: list[str] = []  # what the main agent said in this turn

    def hear(self, raw: bytes) -> None:
        """Raises `NativeError` if this is not the session, model or effort asked for."""
        try:
            event = json.loads(raw)
            self._judge(event, event["type"])
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass

    def _judge(self, event: dict[str, Any], kind: str) -> None:
        raise NotImplementedError

    def _final(self) -> str:
        raise NotImplementedError

    def _in_session(self, session: str) -> None:
        expected = self.session or self.asked["thread"] or session
        if session.casefold() != expected.casefold():
            raise NativeError("other_session")
        self.session = session

    def _begin(self) -> None:
        self._completed, self.failure, self._texts = False, "", []

    def _exact(self, reported: str) -> str:
        """The reported text as it was said. A report may be trimmed; the message is not."""
        return next((text for text in reversed(self._texts)
                     if text.strip() == reported.strip()), reported)

    def answer(self) -> bytes:
        if not self._completed:
            raise NativeError(self.failure or "incomplete")
        if not self.session:
            raise NativeError("no_session")
        try:
            return self._final().encode("utf-8")
        except UnicodeError:
            raise NativeError("not_text") from None

    def account(self) -> dict[str, Any]:
        """What the program itself reported. None is not reported, not a default."""
        return {"session": self.session, "model": self.model, "effort": self.effort,
                **self.notes}


class _Codex(_Stream):
    """`codex exec --json`. It does not say which model or effort it uses, only when its
    provider sent the request to a different model."""

    def _judge(self, event: dict[str, Any], kind: str) -> None:
        if kind == "thread.started":
            self._in_session(event["thread_id"])
        elif kind == "turn.started":
            self._begin()
        elif kind == "turn.completed":
            self._completed = True
            self.notes["usage"] = event.get("usage")
        elif kind == "turn.failed":
            self._completed, self.failure = False, "provider_error"
        elif kind in ("error", "warning"):  # often passing, such as a new connection
            self._notice(event["message"])
        elif kind == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                self._texts.append(item["text"])
            elif item["type"] in ("error", "warning"):
                self._notice(item["message"])

    def _notice(self, message: str) -> None:
        if change := _REROUTED.match(message):
            self.model = change[2]
            if self.asked["model"]:
                raise NativeError("other_model")

    def _final(self) -> str:
        try:
            reported = (self.job_dir / LAST).read_bytes().decode("utf-8")
        except FileNotFoundError:
            reported = ""
        except OSError:
            raise NativeError("unreadable_answer") from None
        return self._exact(reported or "".join(self._texts[-1:]))


class _Claude(_Stream):
    """`claude --print --output-format stream-json`. Work in the background can lead to more
    turns, each with a result of its own. The last one is the answer."""

    def __init__(self, asked: Mapping[str, Any], job_dir: Path):
        super().__init__(asked, job_dir)
        self._opened_with: str | None = None
        self._result = ""

    def _judge(self, event: dict[str, Any], kind: str) -> None:
        if kind == "system" and event["subtype"] == "init":
            self._begin()
            self._in_session(event["session_id"])
            self._opened_with = self.model = event.get("model")
            self.effort = event.get("effort")
            self.notes["version"] = event.get("claude_code_version")
            self.notes["permission_mode"] = event.get("permissionMode")
            if _differ(self.asked["model"], self.model):
                raise NativeError("other_model")
            if self.asked["effort"] and self.effort not in (None, self.asked["effort"]):
                raise NativeError("other_effort")
        elif kind == "system" and event.get("fallback_model"):
            self.notes.setdefault("fallbacks", []).append(
                {name: event.get(name) for name in ("original_model", "fallback_model",
                                                    "trigger")})
        elif kind == "assistant" and event.get("parent_tool_use_id") is None:
            self._completed = False
            message = event["message"]
            if message.get("model") != "<synthetic>":  # written by the program, not a model
                self.model = message.get("model") or self.model
            self._texts += [block["text"] for block in message["content"]
                            if block["type"] == "text"]
        elif kind == "result":
            self._ended(event)

    def _ended(self, event: dict[str, Any]) -> None:
        self._completed, self.failure = False, "provider_error"
        self._in_session(event["session_id"])
        self.notes |= {
            "usage": event.get("usage"), "stop_reason": event.get("stop_reason"),
            "models": sorted(event.get("modelUsage") or {}),  # includes helpers
            "denied_tools": [denial.get("tool_name")
                             for denial in event.get("permission_denials") or []]}
        if event["subtype"] != "success" or event.get("is_error"):
            return
        if event.get("stop_reason") in _CUT_SHORT or any(map(event.get, _INTERRUPTED)):
            self.failure = "incomplete"
        elif type(event["result"]) is str:
            self._result, self._completed, self.failure = event["result"], True, ""

    def _final(self) -> str:
        # A named model must be the one that answered. Without one, its owner's settings decide.
        if self.asked["model"] and (_differ(self.asked["model"], self.model)
                                    or _differ(self._opened_with, self.model)):
            raise NativeError("other_model")
        return self._exact(self._result)


_STREAMS = {"codex": _Codex, "claude": _Claude}


def _stream(asked: Mapping[str, Any], job_dir: Path) -> _Stream:
    if _isolated_codex(asked):
        from ._shared_codex import SharedCodex
        return SharedCodex(asked, job_dir)
    return _STREAMS[asked["provider"]](asked, job_dir)


def _differ(one: str | None, other: str | None) -> bool:
    """Whether these are surely two models. A short name such as `opus` proves nothing."""
    names = [_FAMILY.search(name or "") for name in (one, other)]
    return all(names) and names[0][0] != names[1][0]


# --- files ---


def _json(body: dict[str, Any]) -> bytes:
    return json.dumps(body, indent=1).encode("ascii")


def _write_new(path: Path, content: bytes) -> None:
    """Make a complete file that did not exist, or none."""
    with open(path, "xb") as file:
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            path.unlink(missing_ok=True)
            raise
