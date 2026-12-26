"""A fresh Codex app-server thread with only the contributor's dynamic file tools.

The protocol is experimental. Inspect the installed program's own schema offline, then
require its explicit acknowledgment on the actual thread before sending any prompt.
An ordinary read-only sandbox would still let an agent read other people's files.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from ._native import PROMPT, NativeError, _Stream
from ._shared_files import Folder, Refused
from .harness import NotSent

SERVER = ("app-server", "--stdio", "--disable", "plugins", "--disable", "apps",
          "--disable", "hooks", "-c", "mcp_servers={}", "-c", "notify=[]",
          "-c", "check_for_update_on_startup=false", "-c", "analytics.enabled=false")
BUILT_IN_ITEMS = {"commandExecution", "collabAgentToolCall", "subAgentActivity",
                  "fileChange", "webSearch", "mcpToolCall"}


def environment() -> dict[str, str]:
    """Let Codex use its own sign-in. Do not forward unrelated service credentials,
    runtime injection options or the caller's agent session."""
    keep = {"PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "APPDATA", "LOCALAPPDATA",
            "HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR", "CODEX_HOME", "LANG",
            "LC_ALL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"}
    return {k: v for k, v in os.environ.items() if k.upper() in keep}


@functools.lru_cache(maxsize=8)
def supports_isolation(command: tuple[str, ...], files: tuple) -> bool:
    """No account, session or model needed. Recheck after a program update."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        subprocess.run(
            [*command, "app-server", "generate-json-schema", "--experimental", "--out", directory],
            cwd=root, env={**environment(), "CODEX_HOME": directory}, check=True, timeout=60,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        for name in ("ThreadStartParams", "ThreadStartResponse"):
            schema = json.loads((root / "v2" / f"{name}.json").read_bytes())
            setting = schema.get("properties", {}).get("isolatedDynamicTools", {})
            if setting.get("type") != "boolean":
                return False
        return True


class SharedCodex(_Stream):
    """One JSON-RPC conversation. Only a live run has a pipe and a Folder. Recovery
    reads the same events without opening the project, answering calls or sending work."""

    def __init__(self, asked: Mapping[str, Any], job_dir: Path):
        super().__init__(asked, job_dir)
        self.pipe: BinaryIO | None = None
        self.turn: str | None = None
        self.sent = False

    def start(self, pipe: BinaryIO, stop: threading.Event) -> None:
        self.pipe, self.stop = pipe, stop
        try:
            self.folder = Folder(self.asked["share"], self.asked["writes"])
        except (Refused, OSError) as error:
            raise NotSent("sharing_unavailable") from error
        try:
            self._send(id="init", method="initialize", params={
                "clientInfo": {"name": "swarm", "version": "1"},
                "capabilities": {"experimentalApi": True}})
        except OSError as error:
            raise NotSent("sharing_unavailable") from error

    def _send(self, **message: Any) -> None:
        if self.stop.is_set():
            raise NativeError("stopped") if self.sent else NotSent("stopped")
        if message.get("method") == "turn/start":
            self.sent = True  # even if the pipe breaks during this write, never retry
        self.pipe.write(json.dumps(message).encode("ascii") + b"\n")
        self.pipe.flush()

    def _open(self) -> None:
        self._send(method="initialized")
        self._send(id="thread", method="thread/start", params={
            "ephemeral": True, "isolatedDynamicTools": True, "environments": [],
            "approvalPolicy": "never", "sandbox": "read-only",
            "baseInstructions": "You are an agent working on a single shared project.",
            "developerInstructions": "Use the supplied file tools. Relative paths start at"
                                     " the shared folder. Return the requested result.",
            "dynamicTools": self.folder.listed(), "model": self.asked["model"]})

    def _thread(self, result: dict) -> None:
        thread = result["thread"]
        if (result.get("isolatedDynamicTools") is not True or thread.get("ephemeral") is not True
                or thread.get("environments") != [] or result.get("instructionSources")
                or not thread.get("id") or result.get("approvalPolicy") != "never"):
            raise NotSent("sharing_unavailable")
        self.model = result.get("model")
        if self.asked["model"] and self.asked["model"] != self.model:
            raise NotSent("other_model")
        self._in_session(thread["id"])
        if self.pipe:
            prompt = (self.job_dir / PROMPT).read_bytes().decode("utf-8")
            self._send(id="turn", method="turn/start", params={
                "threadId": self.session, "effort": self.asked["effort"],
                "input": [{"type": "text", "text": prompt}]})

    def hear(self, raw: bytes) -> None:
        if self._completed or not raw.strip():
            return
        try:
            event = json.loads(raw)
            self._receive(event, event.get("method"), event.get("params", {}))
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError) as error:
            if self.pipe and not self.sent:
                raise NotSent("sharing_unavailable") from error
            raise NativeError("invalid_app_server_response") from error

    def _receive(self, event: dict, method: str | None, params: dict | None) -> None:
        if method is None:
            if event.get("id") == "init" and self.pipe and not self.session:
                if "result" not in event:
                    raise NotSent("sharing_unavailable")
                self._open()
            elif event.get("id") == "thread" and not self.session:
                self._thread(event["result"])
            elif event.get("id") == "turn" and self.session and not self.turn:
                self.turn = event["result"]["turn"]["id"]
            return
        if "id" in event:
            if self.pipe and not self.sent:
                raise NotSent("stopped" if self.stop.is_set() else "sharing_unavailable")
            if (method != "item/tool/call" or not self.turn or not params
                    or params.get("namespace") or params.get("threadId") != self.session
                    or params.get("turnId") != self.turn):
                raise NativeError("unexpected_app_server_request")
            if self.pipe:  # Recovery validates the request without repeating its effects.
                if self.stop.is_set():
                    raise NativeError("stopped")
                result = self.folder.call(params["tool"], params["arguments"])
                self._send(id=event["id"], result=result)
            return
        if params is None:
            return
        # Item notifications can precede the turn/start reply. A live prompt may
        # already have gone out even though we don't have a turn id yet.
        if (method in ("item/started", "item/completed")
                and params.get("item", {}).get("type") in BUILT_IN_ITEMS):
            if self.pipe and not self.sent:
                raise NotSent("sharing_unavailable")
            raise NativeError("unexpected_app_server_item")
        if not self.session or params.get("threadId") != self.session:
            return
        if method == "thread/settings/updated":
            settings = params["threadSettings"]
            self.effort = settings.get("effort")
            if self.asked["effort"] and self.effort and self.effort != self.asked["effort"]:
                raise NativeError("other_effort")
            if self.asked["model"] and settings.get("model") != self.asked["model"]:
                raise NativeError("other_model")
        if not self.turn:
            return
        if method == "model/rerouted" and params.get("turnId") == self.turn:
            self.model = params["toModel"]
            if self.asked["model"]:
                raise NativeError("other_model")
        elif method == "thread/tokenUsage/updated" and params.get("turnId") == self.turn:
            self.notes["usage"] = params["tokenUsage"]["total"]
        elif method == "item/completed" and params.get("turnId") == self.turn:
            item = params["item"]
            if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                self._texts.append(item["text"])
        elif method == "turn/completed" and params["turn"]["id"] == self.turn:
            if params["turn"]["status"] != "completed" or params["turn"].get("error"):
                raise NativeError("provider_error")
            self._completed = True
            if self.pipe:
                self.pipe.close()  # EOF lets this one stdio server exit

    def _final(self) -> str:
        return self._texts[-1] if self._texts else ""
