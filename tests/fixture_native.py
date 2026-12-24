"""Reproduce the original zero-tool pilot contract on test doubles only."""
from swarmarium.codex_activation import Hold
from swarmarium.codex_app_server import canonical_uuid, wire_json, NativeChild as Child


def base_settings(model, effort):
    return {
        "model": model, "model_provider": "openai", "model_reasoning_effort": effort,
        "approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled",
        "forced_login_method": "chatgpt", "cli_auth_credentials_store": "file",
        "features": {"shell_tool": False},
    }


class NativeChild(Child):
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

    def check_start(self, reply, *, isolated=False):
        sandbox = reply.get("sandbox") or {}
        if (reply.get("model") != self.cfg["model"] or reply.get("modelProvider") != "openai"
                or reply.get("cwd") != self.workspace or reply.get("approvalPolicy") != "never"
                or sandbox.get("type") != "readOnly" or sandbox.get("networkAccess", False) is not False
                or reply.get("instructionSources") != [] or reply.get("serviceTier") not in (None, "default")
                or reply.get("reasoningEffort") != self.cfg["base_config"]["model_reasoning_effort"]
                or (reply.get("runtimeWorkspaceRoots") != [self.workspace]
                    and not (isolated and reply.get("isolatedDynamicTools") is True
                             and reply.get("runtimeWorkspaceRoots") == []))):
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


# A stand-in `codex app-server` process for one existing thread. It keeps its turns on disk, so a new
# process reads back what an earlier one was sent. fixture.json in the Codex home chooses its behavior.
CODEX = '''
import json, os, sys
from pathlib import Path
from uuid import uuid4
home = Path(os.environ["CODEX_HOME"])
cfg = json.loads((home / "fixture.json").read_text())
store, log = home / "turns.json", (home / "calls.log").open("a", buffering=1)
turns = json.loads(store.read_text()) if store.exists() else []
for old in turns:
    if old["status"] == "inProgress":
        old["status"] = "interrupted"
tid, turn = cfg["thread"], None

def save():
    store.write_text(json.dumps(turns))

def send(**frame):
    print(json.dumps(frame), flush=True)

def event(method, **params):
    send(method=method, params=dict(threadId=tid, **params))

def item(**data):
    data = dict(id=str(uuid4()), **data)
    turn["items"].append(data)
    save()
    event("item/completed", turnId=turn["id"], item=data)

def end(status, text=None):
    global turn
    if text is not None:
        item(type="agentMessage", phase="final_answer", text=text)
    turn["status"] = status
    save()
    done, turn = turn, None
    event("turn/completed", turn=dict(id=done["id"], status=status))

save()
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg.get("method"), msg.get("params")
    if method is None:
        log.write("answer " + json.dumps(msg["result"]) + "\\n")
        end("completed", "owner said " + msg["result"]["decision"])
        continue
    log.write(method + "\\n")
    if method == "initialized":
        continue
    result = {}
    if method == "initialize":
        result = dict(codexHome=str(home))
    elif method == "account/read":
        result = dict(account=dict(type="chatgpt", email="fixture.invalid", planType="plus"), userId=cfg["account"],
                      requiresOpenaiAuth=True, workspaceRouting=dict(chatgptAccountId="billing",
                                                                     backendOrigin="https://chatgpt.com"))
    elif method == "account/rateLimits/read":
        result = dict(accountId="billing", ordinaryUsageAllowed=cfg["included"], rateLimits=dict(
            spendControlReached=False, credits=dict(hasCredits=False, unlimited=False)))
    elif method in ("thread/read", "thread/resume"):
        if params["threadId"] != tid:
            send(id=msg["id"], error=dict(code=-32600, message="no such thread"))
            continue
        result = dict(thread=dict(
            id=tid, model=cfg["model"], modelProvider="openai", cwd=cfg["cwd"], projectId="project",
            reasoningEffort="high", status=dict(type="active" if cfg["mode"] == "busy" or turn else "idle"),
            canAcceptDirectInput=True, turns=turns if params.get("includeTurns") else []))
    elif method == "thread/queue/list":
        result = dict(data=[], nextCursor=None)
    elif method == "turn/interrupt":
        assert params == dict(threadId=tid, turnId=turn["id"])
        end("interrupted")
    elif method == "turn/start":
        assert set(params) == {"threadId", "clientUserMessageId", "input"} and params["threadId"] == tid
        if cfg["mode"] == "silent":
            break
        if cfg["mode"] == "refuse":
            send(id=msg["id"], error=dict(code=-32600, message="cannot start"))
            continue
        turn = dict(id=str(uuid4()), status="inProgress", items=[])
        turns.append(turn)
        if cfg["mode"] != "lost":
            send(id=msg["id"], result=dict(turn=dict(id=turn["id"], status="inProgress")))
        item(type="userMessage", clientId=params["clientUserMessageId"], content=params["input"])
        task = json.loads(params["input"][0]["text"])
        if cfg["mode"] == "ask":
            send(id=1001, method="item/commandExecution/requestApproval", params=dict(
                threadId=tid, turnId=turn["id"], command="make report", availableDecisions=["accept", "decline"]))
        elif cfg["mode"] != "hold":
            item(type="commandExecution")
            end("completed", str(len(task["description"].split())) + " words")
        if cfg["mode"] == "lost":
            break
        continue
    else:
        raise AssertionError(method)
    send(id=msg["id"], result=result)
'''
