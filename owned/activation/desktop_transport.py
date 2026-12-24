"""One trusted owner-selected Codex thread over a dedicated stdio or SSH pipe.

The owner supplies the command, verifies the enrollment and journals intent before
dispatch. On uncertainty, reconcile by request ID. Never launch a replacement.
"""

from contextlib import contextmanager
from copy import deepcopy
from queue import Empty, Queue
import subprocess
from threading import Thread
from time import monotonic
from uuid import uuid4

from .codex_activation import Busy, Hold, Interactions
from .codex_app_server import canonical_uuid, wire_json
from .models import parse_strict_json_object
from .review_stream import TurnStream


def _check(condition, reason):
    if not condition:
        raise Hold(reason)


def _idle(condition, reason):
    if not condition:
        raise Busy(reason)


def decision(record, accept):
    """The owner's yes or no for a command or file change. None when there is no such form."""
    choice = "accept" if accept is True else "decline"
    offered = record["params"].get("availableDecisions")
    if (record["method"] not in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval")
            or type(accept) is not bool or (offered is not None and choice not in offered)):
        return None
    return dict(decision=choice)


def _read_lines(pipe, frames):
    # Windows pipes cannot be polled with selectors. Frame by newline, not size.
    try:
        for line in pipe:
            if not line.endswith(b"\n"):
                break
            frames.put(line)
    finally:
        frames.put(None)


class _Transport(Interactions):
    # This dedicated connection subscribes during setup, including for notLoaded.
    persistent = False

    def __init__(self, process, thread_id, verify_identity):
        self.process = process
        self.thread_id = thread_id
        self.verify_identity = verify_identity
        self.frames = Queue()
        self.listener = self.binding = self.model = self.active = None
        self.ended = set()
        self._track_interactions()
        self.serial = 0
        self.failed = False
        self.used = set()
        self.reader = Thread(target=_read_lines, args=(process.stdout, self.frames), daemon=True)
        self.reader.start()

    def watch_notifications(self, listener):
        _check(self.listener is None and callable(listener), "writer_conflict")
        self.listener = listener

    def _send(self, frame):
        _check(not self.failed, "transport_held")
        try:
            self.process.stdin.write((wire_json(frame) + "\n").encode("ascii"))
            self.process.stdin.flush()
        except (OSError, ValueError):
            self.failed = True
            raise Hold("native_writer_lost") from None

    def receive(self, deadline):
        """Read one complete frame by an absolute monotonic deadline."""
        _check(not self.failed, "transport_held")
        try:
            line = self.frames.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            raise TimeoutError from None
        if line is None:
            self.failed = True
            raise Hold("native_reply_lost")
        try:
            return parse_strict_json_object(line.decode("utf-8"))
        except (ValueError, RecursionError):
            self.failed = True
            raise Hold("native_invalid_frame") from None

    def _notify(self, msg):
        if "id" in msg:
            self._request(msg)  # Pending for the owner, not a failure and never answered here.
            return
        method, params = msg.get("method"), msg.get("params", {})
        _check(isinstance(method, str) and isinstance(params, dict), "native_invalid_frame")
        if method == "serverRequest/resolved":
            self._clear(params.get("requestId"))
        if self.listener is not None:
            self.listener(method, params)
        if params.get("threadId") == self.thread_id and method == "turn/completed":
            turn = (params.get("turn") or {}).get("id")
            self._clear_turn(self.thread_id, turn)
            if self.active == "":
                self.ended.add(turn)  # May precede the start response that names our turn.
            elif self.active == turn:
                self.active = None

    def pump_notification(self, deadline):
        try:
            msg = self.receive(min(deadline, monotonic() + 1))
        except TimeoutError:
            self._ask(quiet=True)
            return  # Allow ConfiguredThread to check stop and consent on quiet turns.
        try:
            self._notify(msg)
        except Exception:
            self.failed = True
            raise
        self._ask()

    def _call(self, method, **params):
        self.serial += 1
        self._send(dict(id=self.serial, method=method, params=params))
        deadline = monotonic() + 60
        try:
            while monotonic() < deadline:
                msg = self.receive(deadline)
                if "method" in msg:
                    self._notify(msg)
                    continue
                _check(type(msg.get("id")) is int and msg["id"] == self.serial, "unexpected_response")
                if "error" in msg:
                    if "active writer" in str(msg["error"]).lower():
                        # Before a send this means another app has the thread open.
                        raise (Hold if method == "turn/start" else Busy)("writer_conflict")
                    raise Hold("native_refused")
                _check(isinstance(msg.get("result"), dict), "native_invalid_frame")
                return msg["result"]
            raise TimeoutError
        except TimeoutError:
            self.failed = True
            raise Hold("native_timeout") from None
        except Exception:
            self.failed = True
            raise

    def _identity(self, thread):
        _check(thread.get("id") == self.thread_id and not thread.get("ephemeral")
               and not thread.get("attachedToThreadId") and thread.get("model"), "thread_mismatch")
        account = self._call("account/read", refreshToken=False)
        who = account.get("account")
        _check(isinstance(who, dict) and who, "owner_mismatch")
        binding = (account.get("userId"), who.get("type"), who.get("email"), who.get("workspaceName"),
                   *(thread.get(k) for k in ("projectId", "cwd", "modelProvider")))
        metadata = {k: v for k, v in thread.items() if k not in ("preview", "turns")}
        _check(self.binding in (None, binding)
               and self.verify_identity(deepcopy(self.init), account, metadata) is True, "owner_mismatch")
        # Model, effort and other per-turn choices are not identity. _ready pins the model for a send.
        self.binding = binding

    def _ready(self, *, unloaded=False):
        thread = self._call("thread/read", threadId=self.thread_id, includeTurns=False)["thread"]
        self._identity(thread)
        _check(self.model in (None, thread["model"]), "model_changed")
        self.model = thread["model"]
        status = thread.get("status") or {}
        _idle(not status.get("activeFlags") and not thread.get("pendingRequestCount")
              and not thread.get("pendingQuestionRequestIds") and not thread.get("writerConflict")
              and ((status.get("type") == "idle" and thread.get("canAcceptDirectInput") is True)
                   or (unloaded and status.get("type") == "notLoaded")), "busy_or_locked")
        queued = self._call("thread/queue/list", threadId=self.thread_id, limit=1)
        _idle(queued.get("data") == [] and not queued.get("nextCursor"), "queue_occupied")
        return thread

    def subscribe(self):
        self.init = self._call("initialize", clientInfo=dict(name="swarmarium", version="1"),
                               capabilities={"experimentalApi": True})
        self._send(dict(method="initialized", params={}))
        before = self._ready(unloaded=True)
        reply = self._call("thread/resume", threadId=self.thread_id, excludeTurns=True)
        _check(reply["thread"]["id"] == self.thread_id, "thread_mismatch")
        for key in ("model", "modelProvider", "cwd"):
            for source in (reply, reply["thread"]):
                if key in source and key in before:
                    _check(source[key] == before[key], "settings_changed")
        self._ready()

    def rpc(self, method, *, start_deadline=None, **params):
        """Only the named worker operations. No configuration overrides or retries."""
        _check(params.get("threadId") == self.thread_id, "thread_mismatch")
        if method == "thread/read":
            result = self._call(method, **params)
            self._identity(result["thread"])
            return result
        if method == "thread/queue/list":
            return self._call(method, **params)
        if method == "turn/interrupt":
            _check(self.active and params.get("turnId") == self.active, "wrong_turn")
            result = self._call(method, **params)
            self._clear_turn(self.thread_id, params["turnId"])
            return result
        _check(method == "turn/start" and self.listener is not None
               and set(params) == {"threadId", "input", "clientUserMessageId"}, "unsupported_operation")
        request = canonical_uuid(params["clientUserMessageId"])
        _check(request not in self.used, "already_started")
        _idle(self.active is None, "writer_conflict")
        self._ready()
        # Final checks can span slow RPCs. Recheck the participant's live
        # consent and exact deadline here too, without sending controls to Codex.
        if getattr(self, "worker_window", None):
            guard, start_deadline = self.worker_window
            guard()
        _check(start_deadline is None or monotonic() < start_deadline, "window_expired")
        self.used.add(request)
        self.active = ""  # Notifications can arrive before the start response.
        self.ended.clear()
        result = self._call(method, **params)
        turn = canonical_uuid(result["turn"]["id"])
        self.active = None if turn in self.ended else turn  # A short turn may already have ended.
        return result


@contextmanager
def connected(command, *, thread_id, verify_identity):
    """Open a trusted argv without a shell. Verify current ownership before and after resume."""
    thread_id = canonical_uuid(thread_id)
    _check(isinstance(command, list) and command and callable(verify_identity), "invalid_target")
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    transport = _Transport(process, thread_id, verify_identity)
    try:
        transport.subscribe()
        yield transport
    finally:
        transport.failed = True
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()  # Only our stdio child, never a shared daemon or remote process group.
            process.wait()
        transport.reader.join(timeout=2)
        if not transport.reader.is_alive():
            process.stdout.close()


def review(transport, prompt, *, deadline, request_id=None):
    """Run one prompt on a separately enrolled reviewer connection. Return (text, turn_id).

    deadline is absolute time.monotonic(). Persist a canonical request_id before
    calling for later reconciliation. This function never records a verdict.
    """
    _check(isinstance(prompt, str) and prompt.strip(), "empty_prompt")
    request = canonical_uuid(request_id if request_id is not None else str(uuid4()))
    inputs = [dict(type="text", text=prompt, text_elements=[])]
    stream = TurnStream(transport.thread_id, request, inputs, lambda: None)
    transport.watch_notifications(stream)
    _check(monotonic() < deadline, "window_expired")
    stream.accepted(transport.rpc("turn/start", start_deadline=deadline, threadId=transport.thread_id,
                                  clientUserMessageId=request, input=inputs))
    while not stream.ended:
        _check(monotonic() < deadline, "window_expired")
        transport.pump_notification(deadline)
    answer, _ = stream.finish()
    # Confirm the owner and thread. Later activity in the thread does not undo a finished answer.
    transport.rpc("thread/read", threadId=transport.thread_id, includeTurns=False)
    return answer, stream.turn
