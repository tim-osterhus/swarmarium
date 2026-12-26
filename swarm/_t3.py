"""Send one job to a T3 Code thread through the installed `t3 thread` command, at most once.

`invoke` starts a thread, or sends to the thread the owner chose, and returns the exact
final reply. T3 keeps deciding everything the options leave out: provider, model,
permissions, instructions and worktrees. Nothing here narrows what the agent may do.

Before the command starts, `job_dir` gets a record of what is about to be sent, and a
second `invoke` with that record refuses. The command writes its answer straight to a file
in `job_dir`, so the answer survives the end of this process. `recover` reads that file,
then the thread itself, and never sends.

Written against t3 0.1.17. See `T3NotSent` for what is proven when a call fails.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Sequence

MAX_PROMPT = 120_000  # UTF-16 units; T3's own limit for one message
QUERY_SECONDS = 60.0  # for a command that only reads
STOP_SECONDS = 10.0  # for a stopped command to go
RECENT_MESSAGES = 500  # how far back `recover` looks in a thread

INTENT, PROMPT = "t3-intent.json", "t3-prompt.txt"
OUTPUT, ERRORS = "t3-output.json", "t3-errors.txt"
FOUND = "t3-thread.json"  # the new thread, if only `recover` could tell which it is
IDENTITY = "t3-session.json"  # the provider of this run, even if the thread changes later

_POLL = 0.1
_PERCENT = "SWARM_PERCENT"  # holds one % for cmd.exe; see _command_line
_AT_REST = {"idle", "completed", "failed", "cancelled", "interrupted", "rolled_back"}
_ID = re.compile(r"(?:[a-z][a-z0-9-]*:)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


class T3Error(RuntimeError):
    """No usable reply. Unless it is `T3NotSent`, the message may have been sent."""


class T3NotSent(T3Error):
    """Proof that no message was sent: the sending command never ran."""


class T3Running(T3Error):
    """Recovery identified this exact job on the thread's active run."""


def invoke(options: dict, prompt: str, job_dir: Path, stop: threading.Event) -> bytes:
    """Send `prompt` once and return the final reply, unchanged. Setting `stop` ends the
    waiting command. It does not stop the agent, whose reply `recover` can still find."""
    target = _arguments(options)
    try:
        message = prompt.encode("utf-8")
    except UnicodeEncodeError:
        raise T3NotSent("the prompt is not valid Unicode") from None
    if not _trim(prompt):
        raise T3NotSent("the prompt is empty")
    if len(_trim(prompt).encode("utf-16-le")) // 2 > MAX_PROMPT:
        raise T3NotSent(f"the prompt is longer than T3 accepts ({MAX_PROMPT} characters)")
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    if (job_dir / INTENT).exists():
        raise T3Error("this job may already have been sent")

    thread, title, before = options.get("thread"), None, None
    prior = None
    if thread is None:
        title = f"Swarm job {secrets.token_hex(8)}"  # lets `recover` find this thread
        command = ["start", "--wait", "--json", "--title", title, *target, "-"]
    else:
        try:
            shown = _show(options, thread, 0, stop)
        except T3NotSent:
            raise
        except T3Error as exc:
            raise T3NotSent(str(exc)) from exc
        reason = _unavailable(options, shown)
        if reason:
            raise T3NotSent(reason)
        prior = _current_session(options, shown)
        if options.get("_review_session", prior) != prior:
            raise T3NotSent("the thread's session changed before review")
        before = shown.get("latestRunId")
        command = ["send", "--wait", "--json", *target, "-"]
    if stop.is_set():
        raise T3NotSent("stopped")

    intent = {"thread": thread, "project": options.get("project"), "title": title,
              "before": before, "prompt": _digest(prompt), "database": str(_database(options)),
              "prior": prior}
    try:
        _write_new(job_dir / INTENT, json.dumps(intent).encode())
    except FileExistsError:
        raise T3Error("this job may already have been sent") from None
    try:
        # A file, because a pipe cut short by our own end would send half a prompt.
        _write_new(job_dir / PROMPT, message)
        with (open(job_dir / PROMPT, "rb") as given, open(job_dir / OUTPUT, "xb") as output,
              open(job_dir / ERRORS, "xb") as errors):
            child = _Child(options, command, given, output, errors)
    except (OSError, T3NotSent) as exc:
        for name in (PROMPT, OUTPUT, ERRORS, INTENT):  # the record goes last
            (job_dir / name).unlink(missing_ok=True)
        raise T3NotSent(f"the t3 command did not start: {type(exc).__name__}") from exc
    try:
        code = child.wait(stop)
    finally:
        child.close()
    if code is None:
        raise T3Error("stopped while waiting; the thread may still be working")
    answer = _answer(job_dir)
    if answer is None:
        raise T3Error(f"t3 ended with code {code} and no answer; see {ERRORS}")
    if answer.get("status") != "completed":
        raise T3Error(f"the run is {_word(answer.get('status'))}")
    reply = _reply(answer, intent)
    if code != 0 or reply is None:
        raise T3Error("t3 did not return a reply to this message")
    _record_session(job_dir, intent, answer["threadId"], answer["runId"])
    return reply


def recover(options: dict, job_dir: Path, *, report_running: bool = False) -> bytes | None:
    """The reply to the message `invoke` recorded here, or None if that cannot be shown.
    Sends nothing, and can be repeated. With report_running, raise T3Running if this
    exact message is still being processed."""
    job_dir = Path(job_dir).resolve()
    try:
        intent = json.loads((job_dir / INTENT).read_bytes())
        if not isinstance(intent, dict) or any(
                intent[key] != options.get(key) for key in ("thread", "project")):
            return None
        title, before, digest = intent["title"], intent["before"], intent["prompt"]
        answer = _answer(job_dir)
        if answer is not None:
            reply = _reply(answer, intent)
            if reply is not None:
                _record_session(job_dir, intent, answer["threadId"], answer["runId"])
                return reply
            if answer.get("status") in _AT_REST:
                return None  # it ended without a reply
        _arguments(options)
        thread = intent["thread"]
        if thread is None:
            listed = _query(options, ["list", "--json", "--project", _project(options)])
            found = [item.get("threadId") for item in listed if isinstance(item, dict)
                     and item.get("title") == title] if isinstance(listed, list) else []
            if len(found) != 1 or not isinstance(found[0], str):
                return None
            thread = found[0]
        if answer and answer.get("threadId") not in (None, thread):
            return None
        shown = _show(options, thread, RECENT_MESSAGES)
        since = _since(shown, before, digest)
        if not since or (answer and answer.get("runId") not in (None, since[0]["runId"])):
            return None
        if (report_running and shown.get("activeRunId") == since[0]["runId"]
                and shown.get("status") in {"preparing", "starting", "running", "waiting"}):
            raise T3Running("the recorded message is still running")
        reply = _reply_in(shown, since)
        if reply is None:
            return None
        _record_session(job_dir, intent, thread, shown["latestRunId"])
        if intent["thread"] is None:
            draft = job_dir / f"{FOUND}.{secrets.token_hex(4)}"
            _write_new(draft, json.dumps({"threadId": thread}).encode())
            os.replace(draft, job_dir / FOUND)
        return reply
    except T3Running:
        raise
    except (T3Error, OSError, ValueError, KeyError, TypeError):
        return None


def session(job_dir: Path) -> str:
    """The thread that did the job in `job_dir`, once there was a reply. Reads only that
    folder, and raises if it does not say."""
    job_dir = Path(job_dir).resolve()
    for name, key in ((INTENT, "thread"), (FOUND, "threadId"), (OUTPUT, "threadId")):
        try:
            found = json.loads((job_dir / name).read_bytes())[key]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            continue
        if isinstance(found, str) and found:
            return found
    raise T3Error("the thread is not on record")


# T3 0.1.17 shows an instance (an owner's arbitrary label), never a provider session.
# Its local v2 projections do record the driver's native conversation id. Read only
# that reference for the chosen thread, never messages, settings or account data.
def _database(options: Mapping[str, Any]) -> Path:
    home = os.environ.get("T3CODE_HOME", "").strip()
    base = Path(home).expanduser() if home else Path.home() / ".t3"
    return Path(options["cwd"]) / base / "userdata" / "statev2.sqlite"


def _lookup(database: Path, thread: str, *, shown: Mapping[str, Any] | None = None,
            run: str | None = None) -> tuple[str, str]:
    """(driver, native id), each empty if unproven. A provider process can serve many
    conversations, so provider_session_id is deliberately not an identity here."""
    fields = """
        SELECT p.driver, json_extract(p.payload_json, '$.nativeThreadRef.driver'),
               json_extract(p.payload_json, '$.nativeThreadRef.strength'),
               json_extract(p.payload_json, '$.nativeThreadRef.nativeId')
        FROM orchestration_v2_projection_provider_threads AS p
    """
    if shown is not None:
        # T3 may resume an earlier conversation after a scheduled fresh run.
        # Multiple possibilities on this instance cannot prove a particular id.
        query = fields + """
            JOIN orchestration_v2_projection_threads AS t ON t.thread_id = p.thread_id
            WHERE t.thread_id = ? AND t.project_id = ? AND t.provider_instance_id = ?
              AND p.provider_instance_id = t.provider_instance_id AND p.owner_node_id IS NULL
              AND EXISTS (
                SELECT 1 FROM orchestration_v2_projection_provider_threads AS a
                WHERE a.provider_thread_id = t.active_provider_thread_id
                  AND a.thread_id = t.thread_id AND a.provider_instance_id = t.provider_instance_id)
        """
        args = (thread, shown.get("projectId"), shown.get("providerInstanceId"))
    else:
        # Do not consult the thread's current selection for a completed job.
        query = fields + """
            JOIN orchestration_v2_projection_runs AS r ON r.provider_thread_id = p.provider_thread_id
            WHERE r.thread_id = ? AND r.run_id = ? AND r.status = 'completed'
              AND p.thread_id = r.thread_id AND p.provider_instance_id = r.provider_instance_id
        """
        args = (thread, run)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            rows = db.execute(query, args).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return "", ""
    if not rows:
        return "", ""
    driver, ref, strength, native = rows[0]
    if (not isinstance(driver, str) or not driver or any(
            row[0] != driver or row[1] not in (None, driver) for row in rows)):
        return "", ""
    provider = "claude" if driver == "claudeAgent" else driver
    if (len(rows) != 1 or ref != driver or strength != "strong"
            or not isinstance(native, str) or not native.strip()):
        return provider, ""
    return provider, native


def _current_session(options: Mapping[str, Any], shown: Mapping[str, Any]) -> tuple[str, str]:
    return _lookup(_database(options), shown["threadId"], shown=shown)


def current_session(options: dict) -> tuple[str, str]:
    """The session that would receive a send now. No inference from model or instance names."""
    _arguments(options)
    return _current_session(options, _show(options, options["thread"], 0))


def _record_session(job_dir: Path, intent: Mapping[str, Any], thread: str, run: str) -> None:
    """Bind the first successful reply to its run. Recovery never reinterprets that
    binding using a later thread configuration or another T3 home."""
    path = job_dir / IDENTITY
    if path.exists():
        old = json.loads(path.read_bytes())
        if (old["thread"], old["run"]) != (thread, run):
            raise T3Error("another run is on record")
        return
    database = intent.get("database")
    driver, native = _lookup(Path(database), thread, run=run) if database else ("", "")
    # A provider-thread row can itself be rebound (e.g. Claude adopts another session).
    # Especially after a crash, conflicting snapshots cannot identify the run safely.
    prior = intent.get("prior")
    if prior and prior[0] and prior[0] != driver:
        driver = native = ""
    elif prior and prior[1] and prior[1] != native:
        native = ""
    _write_new(path, json.dumps({"thread": thread, "run": run,
                                "driver": driver, "native": native}).encode())


def recorded_session(job_dir: Path) -> tuple[str, str, str]:
    thread = session(job_dir)
    try:
        record = json.loads((job_dir / IDENTITY).read_bytes())
    except FileNotFoundError:  # a job made by a version that recorded only its wrapper
        return thread, "", ""
    if record["thread"] != thread:
        raise T3Error("the recorded thread changed")
    return thread, record["driver"], record["native"]


def ready(options: dict) -> bool:
    """Whether a message can be sent now without interrupting, queueing or answering
    anything. Reads the chosen thread only. For a new thread it checks the options and the
    command's presence, and does not contact T3."""
    try:
        _arguments(options)
        thread = options.get("thread")
        return thread is None or not _unavailable(options, _show(options, thread, 0))
    except T3Error:
        return False


# What is asked for

def validate_options(options: Mapping[str, Any]) -> None:
    """Raise `T3NotSent` if these options could never be sent, whatever is installed.
    Looks at the options alone: not at the disk, `executable` or T3. `cwd` may be absent."""
    _target(options)


def _arguments(options: Mapping[str, Any]) -> list[str]:
    """`_target`, once what it needs is known to be on this computer."""
    target = _target(options)
    executable, cwd = options.get("executable"), options.get("cwd")
    if not isinstance(executable, str) or not os.path.isabs(executable) or (
            not os.path.isfile(executable)):
        raise T3NotSent("executable must be the full path of the installed t3 command")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise T3NotSent("cwd must be the full path of a folder")
    project = _project(options)
    if not _ID.fullmatch(project) and not os.path.exists(project):
        raise T3NotSent("the project folder does not exist")
    return target


def _target(options: Mapping[str, Any]) -> list[str]:
    """Everything after the flags of `start` or `send`, except the message."""
    if options.get("provider", "t3") != "t3":
        raise T3NotSent("these options are not for T3")
    cwd = options.get("cwd")
    if cwd is not None and not (isinstance(cwd, str) and os.path.isabs(cwd)):
        raise T3NotSent("cwd must be the full path of a folder")
    project = _project(options)
    provider, model = options.get("provider_instance"), options.get("model")
    effort, extra = options.get("effort"), options.get("t3_options") or {}
    if not isinstance(extra, dict):
        raise T3NotSent("t3_options must be an object")

    if options.get("thread") is not None:
        if effort is not None or extra:
            raise T3NotSent("effort and t3_options are for new threads; this thread keeps the"
                            " settings it has in T3")
        return [_plain(options["thread"], "thread")]

    if (provider is None) != (model is None):
        raise T3NotSent("provider_instance and model go together")
    chosen = {_plain(key, "option"): _value(value) for key, value in extra.items()}
    if any("=" in key for key in chosen):
        raise T3NotSent("an option name cannot contain =")
    if effort is not None:
        name = _effort_option(provider)
        if chosen.setdefault(name, _value(effort)) != effort:
            raise T3NotSent(f"effort and t3_options.{name} differ")
    if provider is None:
        if chosen:
            raise T3NotSent("effort and t3_options need provider_instance and model")
        return [project]
    flags = ["--provider", _plain(provider, "provider_instance"), "--model", _plain(model, "model")]
    for key, value in chosen.items():
        flags += ["--option", f"{key}={value}"]
    return [*flags, project]


def _project(options: Mapping[str, Any]) -> str:
    """An id or the full path of a folder. T3 reads any other text as a relative path and then
    uses the project around it, so a name could start work in the wrong project."""
    project = options.get("project")
    if project in (None, "."):
        project = options.get("cwd")
        if project is None:
            return "."  # only while validating: `_arguments` requires cwd
    _plain(project, "project")
    if not _ID.fullmatch(project) and not os.path.isabs(project):
        raise T3NotSent("project must be a T3 project id or the full path of a folder;"
                        " the t3 command cannot look up a project by name")
    return project


def _effort_option(provider: object) -> str:
    name = provider.casefold() if isinstance(provider, str) else ""
    for word, option in (("codex", "reasoningEffort"), ("claude", "effort")):
        if word in name:
            return option
    raise T3NotSent("which option sets effort is known for Codex and Claude instances only;"
                    " name it in t3_options instead")


def _value(value: object) -> str:
    return str(value).lower() if isinstance(value, bool) else _plain(value, "option value")


def _plain(value: object, what: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip() or value[0] == "-"
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise T3NotSent(f"{what} must be plain text that does not start with -")
    return value


# What T3 says

def _query(options: Mapping[str, Any], arguments: Sequence[str],
           stop: threading.Event | None = None) -> Any:
    with (tempfile.TemporaryFile() as output, open(os.devnull, "rb") as nothing,
          open(os.devnull, "wb") as errors):
        try:
            child = _Child(options, arguments, nothing, output, errors)
        except OSError as exc:
            raise T3Error(f"the t3 command did not start: {type(exc).__name__}") from exc
        try:
            code = child.wait(stop, QUERY_SECONDS)
        finally:
            child.close()
        if code != 0:
            raise T3Error("t3 could not be read" if code is not None else "t3 did not answer")
        output.seek(0)
        try:
            return json.loads(output.read())
        except ValueError:
            raise T3Error("t3 printed something other than JSON") from None


def _show(options: Mapping[str, Any], thread: str, messages: int,
          stop: threading.Event | None = None) -> dict[str, Any]:
    """The thread's fields, with its latest messages under `messages`."""
    _plain(thread, "thread")
    shown = _query(options, ["show", "--json", "--messages", str(messages), thread], stop)
    state = shown.get("thread") if isinstance(shown, dict) else None
    if not isinstance(state, dict) or state.get("threadId") != thread or (
            not isinstance(shown.get("messages"), list)):
        raise T3Error("t3 did not show this thread")
    return {**state, "messages": shown["messages"]}


def _unavailable(options: Mapping[str, Any], shown: Mapping[str, Any]) -> str:
    """Why nothing may be sent now, or an empty string. A missing field is a reason too."""
    if shown.get("pendingRequestCount") != 0:
        return "the thread is waiting for a person"  # a message would become the answer
    if not _resting(shown):
        return "the thread is busy"
    if shown.get("archived") is not False or shown.get("readOnly"):
        return "the thread takes no messages"
    project = options.get("project")
    if isinstance(project, str) and _ID.fullmatch(project) and shown.get("projectId") != project:
        return "the thread belongs to another project"
    for option, field in (("provider_instance", "providerInstanceId"), ("model", "model")):
        if options.get(option) is not None and options[option] != shown.get(field):
            return f"the thread uses another {option}; change it in T3 or leave it out"
    return ""


def _resting(shown: Mapping[str, Any]) -> bool:
    return (shown.get("status") in _AT_REST and shown.get("activeRunId", "") is None
            and not shown.get("pendingBackgroundTasks") and not shown.get("blockedOnThreadWait"))


def _answer(job_dir: Path) -> dict[str, Any] | None:
    """What the sending command printed, once it is complete."""
    try:
        answer = json.loads((job_dir / OUTPUT).read_bytes())
    except (OSError, ValueError):
        return None
    return answer if isinstance(answer, dict) else None


def _reply(answer: Mapping[str, Any], intent: Mapping[str, Any]) -> bytes | None:
    run, thread = answer.get("runId"), answer.get("threadId")
    if (answer.get("status") != "completed" or not isinstance(run, str) or not run
            or run == intent["before"]):
        return None
    if not isinstance(thread, str) or not thread or intent["thread"] not in (None, thread):
        return None
    return _bytes(answer.get("reply"))


def _since(shown: Mapping[str, Any], before: object, digest: object) -> list[dict]:
    messages = shown["messages"]
    if not all(isinstance(m, dict) for m in messages):
        return []
    ours = [i for i, m in enumerate(messages) if m.get("role") == "user"
            and isinstance(m.get("text"), str) and _digest(m["text"]) == digest]
    if len(ours) != 1:
        return []
    since = messages[ours[0]:]
    if before is not None and any(m.get("runId") == before for m in since):
        return []  # the same text, sent before this job
    if (not isinstance(since[0].get("runId"), str) or not since[0]["runId"]
            or any(m.get("role") != "assistant" for m in since[1:])):
        return []
    return since


def _reply_in(shown: Mapping[str, Any], since: list[dict]) -> bytes | None:
    """The thread's last reply, if ours is the one matching message, nobody wrote after it
    and everything it caused has ended well."""
    latest = shown.get("latestRunId")
    if (not isinstance(latest, str) or not latest or shown.get("pendingRequestCount") != 0
            or shown.get("status") != "completed" or not _resting(shown)):
        return None
    last = since[-1]
    if last.get("role") != "assistant" or last.get("runId") != latest:
        return None
    return _bytes(last.get("text"))


def _bytes(text: object) -> bytes | None:
    try:
        return text.encode("utf-8") if isinstance(text, str) else None
    except UnicodeEncodeError:
        return None


def _trim(text: str) -> str:
    """T3 trims a message before it keeps it."""
    return re.sub(r"\A[\s﻿]+|[\s﻿]+\Z", "", text)


def _digest(text: str) -> str:
    return hashlib.sha256(_trim(text).encode("utf-8", "surrogatepass")).hexdigest()


def _word(status: object) -> str:
    return status if isinstance(status, str) and re.fullmatch(r"[a-z_]{1,32}", status) else "unclear"


def _write_new(path: Path, content: bytes) -> None:
    with open(path, "xb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())


# The command itself

def _command_line(executable: str, arguments: Sequence[str]) -> tuple[str | None, Any]:
    """(program, command line) for Popen. A .cmd file only runs in cmd.exe, which reads
    its line by its own rules. There everything is quoted, and a quote inside it is refused.

    Quotes do not stop %NAME%, and a T3 thread id can hold %3A. So each % is written as the
    variable _PERCENT, which `_Child` sets to %. cmd.exe expands a line once and does not look
    again at what it put in. The same holds for the %* that passes these on inside t3.cmd."""
    whole = [executable, "thread", *arguments]
    if sys.platform != "win32" or not executable.casefold().endswith((".cmd", ".bat")):
        return None, whole
    if any(c in part for part in whole for c in '"\r\n\0'):
        raise T3NotSent('t3.cmd cannot be given text with " or a line break')
    quoted = " ".join('"' + part + "\\" * (len(part) - len(part.rstrip("\\"))) + '"'
                      for part in whole).replace("%", f"%{_PERCENT}%")
    shell = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
    return shell, f'"{shell}" /d /v:off /s /c "{quoted}"'


class _Child:
    """One `t3 thread` command and the processes it starts. If this process dies the
    command goes on, so that its answer still reaches the file."""

    def __init__(self, options: Mapping[str, Any], arguments: Sequence[str], given: BinaryIO,
                 output: BinaryIO, errors: BinaryIO):
        program, line = _command_line(options["executable"], arguments)
        settings: dict[str, Any] = {"start_new_session": True}
        self._group = None
        if sys.platform == "win32":
            settings = {"creationflags": _SUSPENDED | subprocess.CREATE_NO_WINDOW}
            if program:
                settings["env"] = {**os.environ, _PERCENT: "%"}
            self._group = _create_job(None, None)
            if not self._group:
                raise OSError("no job object")
        try:
            self._process = subprocess.Popen(line, executable=program, cwd=options["cwd"],
                                             stdin=given, stdout=output, stderr=errors, **settings)
            if self._group:
                handle = int(self._process._handle)
                if not _assign(self._group, handle) or _resume(handle) != 0:
                    self._process.kill()  # it never ran an instruction
                    self._process.wait()
                    raise OSError("the command could not be placed in its job object")
        except BaseException:
            self.close()
            raise

    def wait(self, stop: threading.Event | None, seconds: float | None = None) -> int | None:
        """The exit code, or None if it was ended here: stopped or out of time."""
        end = None if seconds is None else time.monotonic() + seconds
        try:
            while True:
                try:
                    return self._process.wait(_POLL)
                except subprocess.TimeoutExpired:
                    pass
                if (stop is not None and stop.is_set()) or (
                        end is not None and time.monotonic() > end):
                    self._end()
                    return None
        except BaseException:
            self._end()
            raise

    def _end(self) -> None:
        if self._group:
            _end_job(self._group, 1)
        else:
            self._signal(signal.SIGTERM)  # t3 then gives back its session
        try:
            self._process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            if not self._group:
                self._signal(signal.SIGKILL)
                self._process.wait(STOP_SECONDS)

    def _signal(self, number: int) -> None:
        try:
            os.killpg(self._process.pid, number)
        except ProcessLookupError:
            pass

    def close(self) -> None:
        if self._group:
            _close(self._group)
            self._group = None


if sys.platform == "win32":
    import ctypes as _c
    from ctypes import wintypes as _w

    _SUSPENDED = 0x4
    _kernel = _c.WinDLL("kernel32", use_last_error=True)

    def _bind(library: Any, name: str, result: Any, *arguments: Any) -> Any:
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
        return function

    _create_job = _bind(_kernel, "CreateJobObjectW", _w.HANDLE, _c.c_void_p, _w.LPCWSTR)
    _assign = _bind(_kernel, "AssignProcessToJobObject", _w.BOOL, _w.HANDLE, _w.HANDLE)
    _end_job = _bind(_kernel, "TerminateJobObject", _w.BOOL, _w.HANDLE, _w.UINT)
    _close = _bind(_kernel, "CloseHandle", _w.BOOL, _w.HANDLE)
    # Popen keeps no thread handle, which the documented ResumeThread needs.
    _resume = _bind(_c.WinDLL("ntdll"), "NtResumeProcess", _w.LONG, _w.HANDLE)
