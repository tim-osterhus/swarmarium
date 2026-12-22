"""Bounded JSON-lines transport for a dedicated POSIX Codex app server."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
from threading import Timer
import time

from uuid import UUID

from .codex_activation import HINT, Hold
from .models import StrictJSONDecodeError, parse_strict_json_object

_TURN_STATES = {'inProgress', 'completed', 'interrupted', 'failed'}

_MAX_FRAME = 1 << 20


class AppServer:
    """Own one child session. No inherited stdin, credentials, or daemon socket."""

    inference_surface_proven = False

    def __init__(self, executable, *, cwd, env, deadline):
        if os.name != "posix":
            raise Hold("isolated_stdio_unsupported")
        self.process = subprocess.Popen(
            [str(executable), "app-server", "--listen", "stdio://"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
        self.deadline = deadline
        self.serial = 0
        self.pending = bytearray()
        self.stopped = False
        self.watchdog = Timer(max(0, deadline - time.monotonic()), self._signal_group, args=(signal.SIGKILL,))
        self.watchdog.daemon = True
        self.watchdog.start()
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        except OSError:
            self.stop()
            raise

    def _wait(self, stream, event, deadline):
        with selectors.DefaultSelector() as selector:
            selector.register(stream, event)
            if not selector.select(max(0, deadline - time.monotonic())):
                raise Hold("native_timeout")

    def _send(self, message, deadline):
        pending = memoryview((json.dumps(message, ensure_ascii=True) + "\n").encode("ascii"))
        if len(pending) > _MAX_FRAME:
            raise Hold("native_request_limit")
        while pending:
            self._wait(self.process.stdin, selectors.EVENT_WRITE, deadline)
            try:
                count = os.write(self.process.stdin.fileno(), pending)
            except BlockingIOError:
                continue
            except OSError:
                raise Hold("native_writer_lost") from None
            pending = pending[count:]

    def _receive(self, deadline):
        while time.monotonic() < deadline:
            boundary = self.pending.find(b"\n")
            if boundary >= 0:
                line = bytes(self.pending[:boundary])
                del self.pending[:boundary + 1]
                try:
                    reply = parse_strict_json_object(line.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    raise Hold("native_invalid_frame") from None
                if not isinstance(reply, dict):
                    raise Hold("native_invalid_frame")
                return reply
            if len(self.pending) >= _MAX_FRAME:
                raise Hold("native_reply_limit")
            self._wait(self.process.stdout, selectors.EVENT_READ, deadline)
            try:
                data = os.read(self.process.stdout.fileno(), min(16384, _MAX_FRAME - len(self.pending)))
            except BlockingIOError:
                continue
            except OSError:
                raise Hold("native_reply_lost") from None
            if not data:
                raise Hold("native_reply_lost")
            self.pending.extend(data)
        raise Hold("native_timeout")

    def rpc(self, method, **params):
        deadline = min(self.deadline, time.monotonic() + 8)
        self.serial += 1
        self._send({"id": self.serial, "method": method, "params": params}, deadline)
        while time.monotonic() < deadline:
            frame = self._receive(deadline)
            if "method" in frame:
                # Server-initiated approval, credential or input requests stop
                # the run. Ignore notifications only. Never reply to a request.
                if "id" in frame:
                    raise Hold("native_server_request")
                continue
            if type(frame.get("id")) is not int or frame["id"] != self.serial:
                # A late response to an earlier timed-out invocation cannot
                # qualify the current call. Read-only reconciliation may continue.
                if type(frame.get("id")) is int and 0 < frame["id"] < self.serial:
                    continue
                raise Hold("native_unexpected_response")
            if "error" in frame:
                error = frame["error"]
                if not isinstance(error, dict):
                    raise Hold("native_invalid_frame")
                if error.get("code") == -32601:
                    raise Hold("native_method_unsupported")
                if "active writer" in str(error.get("message", "")).lower():
                    raise Hold("native_writer_conflict")
                raise Hold("native_refused")
            if not isinstance(frame.get("result"), dict):
                raise Hold("native_invalid_frame")
            return frame["result"]
        raise Hold("native_timeout")

    def initialized(self):
        self._send({"method": "initialized", "params": {}}, min(self.deadline, time.monotonic() + 2))

    def _signal_group(self, signum):
        process = self.process
        if process.poll() is not None:
            return True
        try:
            if os.getpgid(process.pid) != process.pid:
                return False
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return True

    def stop(self):
        """Prove the exact owner-launched process and its original group are gone."""
        if self.stopped:
            return True
        process = self.process
        process.stdin.close()
        for signum in (None, signal.SIGTERM, signal.SIGKILL):
            if process.poll() is not None:
                break
            if signum is not None and not self._signal_group(signum):
                return False
            try:
                process.wait(timeout=0.75)
            except subprocess.TimeoutExpired:
                continue
        process.stdout.close()
        if process.poll() is None:
            return False
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            self.stopped = True
            self.watchdog.cancel()
        except OSError:
            return False
        return self.stopped


class NativeChild:
    """Validate observations against the one thread owned by this connection."""

    def __init__(self, transport, registration, workspace):
        self.transport = transport
        self.cfg = registration
        self.workspace = str(workspace)
        self.thread_id = None

    def preflight(self):
        cfg = self.cfg
        reply = self.transport.rpc(
            "initialize",
            clientInfo={"name": "swarmarium", "version": "0.2.0"},
            capabilities={"experimentalApi": True},
        )
        if (reply.get("codexHome") != cfg["home"] or reply.get("userAgent") != cfg["user_agent"]
                or reply.get("platformFamily") != "unix" or reply.get("platformOs") != cfg["platform"]):
            raise Hold("native_build_mismatch")
        self.transport.initialized()
        self.check_config()
        self.check_account()
        result = self.transport.rpc("model/list", includeHidden=False, limit=100)
        models = result.get("data")
        if not isinstance(models, list) or not any(
            isinstance(model, dict) and model.get("model") == cfg["model"] and model.get("hidden") is False
            for model in models
        ):
            raise Hold("native_model_unavailable")

    def check_account(self, *, before_hint=False):
        result = self.transport.rpc("account/read", refreshToken=False)
        account = result.get("account") or {}
        routing = result.get("workspaceRouting") or {}
        if (result.get("requiresOpenaiAuth") is not True or result.get("userId") != self.cfg["account"]
                or account.get("type") != "chatgpt" or account.get("planType") != self.cfg["plan"]
                or routing.get("chatgptAccountId") != self.cfg["billing_account"]
                or routing.get("backendOrigin") != self.cfg["backend_origin"]):
            raise Hold("native_account_mismatch")
        if before_hint:
            usage = self.transport.rpc("account/rateLimits/read")
            limits = usage.get("rateLimits") or {}
            credits = limits.get("credits") or {}
            if (usage.get("ordinaryUsageAllowed") is not True
                    or usage.get("accountId") != self.cfg["billing_account"]
                    or credits.get("hasCredits") is not False or credits.get("unlimited") is not False
                    or limits.get("spendControlReached") is not False):
                raise Hold("included_usage_unproven")

    def check_config(self):
        result = self.transport.rpc("config/read", cwd=self.workspace, includeLayers=True)
        layers = result.get("layers")
        config = result.get("config") or {}
        expected = self.cfg["base_config"]
        if not isinstance(layers, list) or not layers:
            raise Hold("native_config_unproven")
        user_layers = []
        for layer in layers:
            source = layer.get("name") or {}
            if layer.get("disabledReason"):
                continue
            if source.get("type") == "user":
                user_layers.append(layer)
                if source.get("file") != self.cfg["config_path"] or source.get("profile") is not None:
                    raise Hold("native_config_mismatch")
            elif source.get("type") != "packagedDefaults":
                raise Hold("native_config_mismatch")
        if (len(user_layers) != 1 or user_layers[0].get("config") != expected
                or any(config.get(key) != value for key, value in expected.items())
                or any(config.get(key) for key in (
                    "apps", "browser_use", "computer_use", "developer_instructions", "hooks", "instructions",
                    "mcp_servers", "model_providers", "permissions", "plugins", "profiles", "service_tier",
                ))):
            raise Hold("native_config_mismatch")

    def create(self, mcp):
        reply = self.transport.rpc(
            "thread/start",
            model=self.cfg["model"],
            modelProvider="openai",
            allowProviderModelFallback=False,
            cwd=self.workspace,
            runtimeWorkspaceRoots=[self.workspace],
            approvalPolicy="never",
            sandbox="read-only",
            environments=[],
            ephemeral=True,
            dynamicTools=[],
            config={"mcp_servers": {"swarmarium": mcp}},
        )
        self.thread_id = canonical_uuid((reply.get("thread") or {}).get("id"))
        # The caller must persist this native ID before validating other fields.
        return reply

    def check_start(self, reply):
        sandbox = reply.get("sandbox") or {}
        if (reply.get("model") != self.cfg["model"] or reply.get("modelProvider") != "openai"
                or reply.get("cwd") != self.workspace or reply.get("approvalPolicy") != "never"
                or sandbox.get("type") != "readOnly" or sandbox.get("networkAccess", False) is not False
                or reply.get("instructionSources") != [] or reply.get("serviceTier") not in (None, "default")
                or reply.get("reasoningEffort") != self.cfg["base_config"]["model_reasoning_effort"]
                or reply.get("runtimeWorkspaceRoots") != [self.workspace]):
            raise Hold("native_thread_config_mismatch")
        self.check_thread(reply.get("thread"), idle=True)

    def check_thread(self, thread, *, idle=False):
        if not isinstance(thread, dict):
            raise Hold("native_thread_unproven")
        status = (thread.get("status") or {}).get("type")
        if (thread.get("id") != self.thread_id or thread.get("cwd") != self.workspace
                or thread.get("ephemeral") is not True or thread.get("modelProvider") != "openai"
                or thread.get("model") != self.cfg["model"] or thread.get("source") != "appServer"
                or thread.get("environments") != [] or thread.get("path") is not None
                or thread.get("attachedToThreadId") is not None or thread.get("forkedFromId") is not None
                or thread.get("parentThreadId") is not None or status not in ("idle", "active")
                or (idle and (status != "idle" or thread.get("canAcceptDirectInput") is not True
                              or thread.get("preview") != "" or thread.get("turns") != []))):
            raise Hold("native_thread_mismatch")
        return thread

    def read(self, *, idle=False):
        reply = self.transport.rpc("thread/read", threadId=self.thread_id, includeTurns=True)
        return self.check_thread(reply.get("thread"), idle=idle)

    def catalog(self, expected_names):
        reply = self.transport.rpc("mcpServerStatus/list", threadId=self.thread_id, limit=10)
        data = reply.get("data")
        if not isinstance(data, list) or len(data) != 1 or reply.get("nextCursor") is not None:
            raise Hold("native_mcp_inventory_unproven")
        server = data[0]
        tools = server.get("tools")
        if (server.get("name") != "swarmarium" or server.get("environmentId") is not None
                or server.get("httpOrigin") is not None or server.get("httpUrl") is not None
                or server.get("pluginId") is not None or server.get("toolsError") is not None
                or server.get("runtimeStatus") != "connected"
                or server.get("resources") != [] or server.get("resourceTemplates") != []
                or not isinstance(tools, dict) or set(tools) != set(expected_names)
                or any(tool.get("name") != name for name, tool in tools.items())):
            raise Hold("native_mcp_inventory_mismatch")

    def tool(self, name):
        reply = self.transport.rpc(
            "mcpServer/tool/call", threadId=self.thread_id, server="swarmarium", tool=name, arguments={},
        )
        value = reply.get("structuredContent")
        content = reply.get("content")
        if ((reply.get("isError") is not None and reply["isError"] is not False) or not isinstance(value, dict)
                or not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
                or content[0].get("type") != "text"):
            raise Hold("native_mcp_call_unproven")
        try:
            text_result = parse_strict_json_object(content[0]["text"])
        except (KeyError, TypeError, StrictJSONDecodeError):
            raise Hold("native_mcp_call_unproven") from None
        if wire_json(value) != wire_json(text_result):
            raise Hold("native_mcp_call_unproven")
        return value

    def send_hint(self, delivery_id):
        reply = self.transport.rpc(
            "turn/start", threadId=self.thread_id, clientUserMessageId=delivery_id,
            input=[{"type": "text", "text": HINT, "text_elements": []}],
            approvalPolicy="never", environments=[], serviceTierForTurn="default",
        )
        turn = reply.get("turn") or {}
        if turn.get("status") not in _TURN_STATES:
            raise Hold("native_turn_reply_unproven")
        return canonical_uuid(turn.get("id"))

    def observe(self, delivery_id, turn_id):
        thread = self.read()
        turns = thread.get("turns")
        if not isinstance(turns, list) or len(turns) != 1:
            raise Hold("native_turn_unproven")
        turn = turns[0]
        native_id = canonical_uuid(turn.get("id"))
        users = [item for item in turn.get("items", []) if item.get("type") == "userMessage"]
        if ((turn_id is not None and native_id != turn_id) or turn.get("status") not in _TURN_STATES
                or len(users) != 1 or users[0].get("clientId") != delivery_id
                or len(users[0].get("content", [])) != 1
                or users[0]["content"][0] != {"type": "text", "text": HINT, "text_elements": []}):
            raise Hold("native_turn_unproven")
        return native_id, turn["status"]

    def interrupt(self, turn_id):
        self.transport.rpc("turn/interrupt", threadId=self.thread_id, turnId=turn_id)


def canonical_uuid(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (TypeError, AttributeError, ValueError):
        pass
    raise Hold("native_id_invalid")


def wire_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
