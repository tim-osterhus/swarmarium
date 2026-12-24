"""Optional owner-side adapter for one existing Codex CLI thread. No daemon management."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import UUID

HINT = "Use Swarmarium pickup and check eligible assignments. Recheck authorization before acting."


class Hold(Exception):
    """A fixed diagnostic safe to display locally."""


class Busy(Hold):
    """The thread is in ordinary use. Nothing was sent. Try again later."""

    code = "WRITER_BUSY"


@dataclass(frozen=True)
class ActiveTurn:
    id: str


class SteerRefused(Hold):
    """A definite protocol rejection. A timeout or ambiguous reply never enters this path."""


def validate_target(t):
    if str(UUID(t["thread"])) != t["thread"]:
        raise ValueError("Expected a canonical UUID")
    if not re.fullmatch(r"ws://127\.0\.0\.1:[1-9][0-9]{0,4}", t["daemon"]) or int(t["daemon"].split(":")[-1]) > 65535:
        raise ValueError("Use an explicit loopback daemon")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", t["profile"]):
        raise ValueError("Invalid profile")
    for name in ("home", "cwd", "cli"):
        p = Path(t[name])
        if not p.is_absolute() or p.resolve(strict=True) != p:
            raise ValueError("Expected absolute local paths")
    if not Path(t["cli"]).is_file() or not Path(t["cwd"]).is_dir():
        raise ValueError("Missing executable or workspace")
    if os.name == "nt" and Path(t["cli"]).suffix.lower() != ".exe":
        raise ValueError("Use the native executable")
    profile = Path(t["home"]) / (t["profile"] + ".config.toml")
    if profile.is_symlink() or hashlib.sha256(profile.read_bytes()).hexdigest() != t["profile_sha256"]:
        raise Hold("profile_mismatch")


def check_owner(account, thread, t):
    if ((account.get("account") or {}).get("type") != "chatgpt"
            or account.get("userId") != t["user_id"] or thread.get("modelProvider") != "openai"):
        raise Hold("owner_mismatch")


class Interactions:
    """Questions and approvals that Codex addresses to the thread's owner.

    A request stays pending until its owner answers or Codex withdraws it. Nothing here
    chooses an answer. The transport supplies _send(frame).
    """

    on_interaction = None

    def _track_interactions(self):
        self.interactions = {}
        self._answered = {}
        self._asked = set()
        self._asked_at = 0

    def _request(self, msg):
        key, method, params = msg["id"], msg.get("method"), msg.get("params")
        params = {} if params is None else params
        if type(key) not in (int, str) or not isinstance(method, str) or not isinstance(params, dict):
            raise Hold("native_invalid_frame")
        known = self.interactions.get(key) or self._answered.get(key)
        if known is not None:
            # A replay of the same request is not a second question.
            if (known["method"], known["params"]) != (method, params):
                raise Hold("native_invalid_frame")
            return
        self.interactions[key] = dict(method=method, params=params, at_ms=time.time_ns() // 1_000_000)

    def _clear(self, key):
        if type(key) not in (int, str):
            return
        self.interactions.pop(key, None)
        self._asked.discard(key)

    def _clear_turn(self, thread, turn):
        for key, record in list(self.interactions.items()):
            p = record["params"]
            if p.get("threadId") == thread and p.get("turnId") in (None, turn):
                self._clear(key)

    def answer(self, request_id, result):
        """Send one owner decision once. An uncertain write is never repeated."""
        if type(request_id) not in (int, str) or request_id not in self.interactions:
            raise Hold("request_not_pending")
        if not isinstance(result, dict):
            raise Hold("invalid_answer")
        self._answered[request_id] = self.interactions[request_id]
        self._clear(request_id)
        self._send(dict(id=request_id, result=result))

    def _ask(self, *, quiet=False):
        if self.on_interaction is None or not self.interactions:
            return
        due = quiet or time.monotonic() - self._asked_at >= 1
        if due:
            self._asked_at = time.monotonic()
        for key, record in list(self.interactions.items()):
            if key not in self.interactions or (key in self._asked and not due):
                continue
            self._asked.add(key)
            try:
                result = self.on_interaction(key, deepcopy(record))
            except Hold:
                raise
            except Exception as exc:
                raise Hold("owner_prompt_failed") from exc
            if result is not None:
                self.answer(key, result)


class Codex(Interactions):
    def __init__(self, target, ws, *, persistent=False):
        self.t, self.ws = target, ws
        self.seq = 0
        self.persistent = persistent
        self.listener = None
        self.deadline = time.monotonic() + 8
        self._track_interactions()

    def _send(self, frame):
        self.ws.send(json.dumps(frame))

    def watch_notifications(self, listener):
        if self.listener is not None or not self.persistent:
            raise Hold("writer_conflict")
        self.listener = listener

    def _notify(self,msg):
        if "method" not in msg:
            return
        params = msg.get("params") or {}
        if "id" in msg:
            # A shared daemon also serves the owner's other threads.
            if self.persistent and params.get("threadId") == self.t["thread"]:
                self._request(msg)
            return
        if msg["method"] == "serverRequest/resolved":
            self._clear(params.get("requestId"))
        if self.listener:
            self.listener(msg["method"], params)
        if msg["method"] == "turn/completed":
            self._clear_turn(params.get("threadId"), (params.get("turn") or {}).get("id"))

    def pump_notification(self, deadline):
        # Return periodically even on a quiet turn to recheck the assignment.
        try:
            msg=json.loads(self.ws.recv(timeout=min(1.0,max(0,deadline-time.monotonic()))))
        except TimeoutError:
            self._ask(quiet=True)
            return
        self._notify(msg)
        self._ask()

    def rpc(self, method, **params):
        if self.persistent:
            self.deadline=time.monotonic()+self.t.get("rpc_timeout",30)
        self.seq += 1
        self.ws.send(json.dumps(dict(method=method, id=self.seq, params=params)))
        while time.monotonic() < self.deadline:
            msg = json.loads(self.ws.recv(timeout=max(0, self.deadline - time.monotonic())))
            if msg.get("id") != self.seq or "method" in msg:
                self._notify(msg)
                continue
            if "error" in msg:
                code = msg["error"].get("code")
                message = msg["error"].get("message", "").lower()
                if method == "turn/steer":
                    if code == -32601:
                        raise SteerRefused("unsupported")
                    if code == -32600 and (message.startswith("expected active turn id") or
                                           message == "no active turn to steer"):
                        raise SteerRefused("turn_changed")
                if "active writer" in message:
                    raise Hold("writer_conflict")
                raise Hold("daemon_refused")
            return msg["result"]
        raise Hold("daemon_timeout")

    def identity(self):
        t = self.t
        thread = self.rpc("thread/read", threadId=t["thread"], includeTurns=False)["thread"]
        check_owner(self.rpc("account/read", refreshToken=False), thread, t)
        if (thread["id"] != t["thread"] or thread.get("model") != t["model"]
                or not Path(thread["cwd"]).samefile(t["cwd"]) or thread.get("ephemeral")
                or thread.get("attachedToThreadId") or not thread.get("path")
                or not any(parent.samefile(Path(t["home"]) / "sessions")
                           for parent in Path(thread["path"]).resolve(strict=True).parents)):
            raise Hold("thread_mismatch")
        return thread

    def inspect(self):
        thread = self.identity()
        tid = self.t["thread"]
        queued = self.rpc("thread/queue/list", threadId=tid, limit=1)["data"]
        turns = self.rpc("thread/turns/list", threadId=tid, itemsView="summary", limit=2,
                         sortDirection="desc")["data"]
        return thread, queued, turns

    def prepare(self, *, restore=False, allow_active=False):
        thread, queued, turns = self.inspect()
        if queued:
            raise Hold("queue_occupied")
        if (allow_active and thread["status"]["type"] == "active"
                and thread["status"].get("activeFlags") == [] and thread.get("canAcceptDirectInput") is True
                and turns and turns[0]["status"] == "inProgress" and turns[0].get("id")):
            return ActiveTurn(turns[0]["id"])
        if thread["status"]["type"] == "notLoaded" and restore:
            # A second writer can look unloaded to this daemon. Fail closed on conflict.
            resumed = self.rpc("thread/resume", threadId=self.t["thread"], excludeTurns=True)
            if resumed["thread"]["id"] != self.t["thread"]:
                raise Hold("thread_mismatch")
            return self.prepare()
        if thread["status"]["type"] != "idle" or thread.get("canAcceptDirectInput") is not True:
            if not restore and thread["status"]["type"] == "notLoaded":
                return None
            raise Hold("busy_or_locked")
        return turns[0]["id"] if turns else ""

    def steer(self, turn_id):
        result = self.rpc("turn/steer", threadId=self.t["thread"], expectedTurnId=turn_id,
                          input=[{"type": "text", "text": HINT, "text_elements": []}])
        if result.get("turnId") != turn_id:
            raise Hold("steer_unconfirmed")
        return dict(writer="replied", delivery="accepted", turn_id=turn_id)

    def dispatch(self):
        t = self.t
        cmd = [t["cli"], "queue", "--resume", "--thread", t["thread"], "--profile", t["profile"],
               "--remote", t["daemon"], "--message", HINT]
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "HOME", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR",
        }}
        env["CODEX_HOME"] = t["home"]
        # Only a normal return confirms this CLI writer exited. The daemon is separate.
        result = subprocess.run(cmd, env=env, cwd=t["cwd"], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        output = result.stdout.decode("utf-8", "replace").strip()
        match = re.fullmatch(r"Queued message ([0-9a-f-]{36}) for thread " + re.escape(t["thread"]) + r"\.", output)
        accepted = match is not None and result.returncode == 0
        return dict(exit_code=result.returncode, queue_id=match[1] if match else None,
                    delivery="accepted" if accepted else "uncertain",
                    resume="warning" if result.stderr.strip() else "unconfirmed", writer="exited")

    def reconcile(self, attempt):
        # Never resume, delete, steer or retry on this path. Do not persist user text.
        thread, queue, turns = self.inspect()
        attempt["thread_status"] = thread["status"]["type"]
        if attempt.get("path") == "steer":
            for turn in turns:
                if turn["id"] == attempt["expected_turn_id"]:
                    attempt["activity"] = turn["status"]
            return
        if queue:
            attempt["pending_queue_id"] = queue[0]["id"]
        if queue and queue[0]["id"] == attempt.get("queue_id"):
            attempt["queue_seen"] = True
            attempt["client_id"] = queue[0].get("clientUserMessageId")
        if not turns or attempt.get("activity") in ("completed", "failed", "interrupted"):
            return
        last = turns[0]
        previous = turns[1]["id"] if len(turns) > 1 else ""
        if previous != attempt["prior_turn"] or last["id"] == attempt["prior_turn"]:
            return
        users = [item for item in last["items"] if item["type"] == "userMessage"]
        if (len(users) != 1 or len(users[0]["content"]) != 1 or users[0]["content"][0].get("text") != HINT
                or (attempt.get("client_id") and users[0].get("clientId") != attempt["client_id"])):
            return
        # Matching activity is a separate observation, never proof for a lost CLI reply.
        if attempt.get("turn_id", last["id"]) == last["id"]:
            attempt.update(turn_id=last["id"], activity=last["status"])


@contextmanager
def connect(target, *, persistent=False):
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect as open_socket

    try:
        if not re.fullmatch(r"ws://127\.0\.0\.1:[1-9][0-9]{0,4}",target["daemon"]) or int(target["daemon"].split(":")[-1])>65535:
            raise Hold("wrong_daemon")
        with open_socket(target["daemon"], open_timeout=3, close_timeout=1, max_size=target.get("frame_bytes")) as ws:
            client = Codex(target, ws, persistent=persistent)
            result = client.rpc("initialize", clientInfo=dict(name="swarmarium", version="1"),
                                capabilities={"experimentalApi": True})
            ws.send(json.dumps(dict(method="initialized", params={})))
            if not Path(result["codexHome"]).samefile(target["home"]):
                raise Hold("home_mismatch")
            yield client
    except (WebSocketException, OSError) as exc:
        raise Hold("daemon_unavailable") from exc
