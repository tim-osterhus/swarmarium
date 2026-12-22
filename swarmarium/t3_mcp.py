"""Opt-in diagnostic for T3 Code's outside-agent MCP on a disposable loopback host.

The live transport has a read-only allowlist. An outside-agent grant covers the
whole T3 environment. Never pass it into Swarmarium's worker or a model.
"""
from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re

from .enrollment_cli import EnrollmentFileError, read_private_json, require_private
from .models import parse_strict_json_object

MODEL = "gpt-6.2-sol"
PROVIDER = "codex"
EFFORT = "medium"
MODE = "approval-required"
_READ = {"t3_environment_read", "t3_project_list", "orchestrator_capabilities", "t3_thread_list",
         "t3_thread_configure", "t3_thread_read", "t3_thread_wait"}
_MAX = 2**20


class Hold(Exception):
    """Only static diagnostic labels may cross the CLI boundary."""


def require(ok, reason="unexpected_t3_reply"):
    if not ok:
        raise Hold(reason)


def selection():
    return {"instanceId": PROVIDER, "model": MODEL, "options": [{"id": "reasoningEffort", "value": EFFORT}]}


class Outside:
    """Small JSON-only Streamable HTTP client for the observed T3 0.1.17 profile."""

    def __init__(self, port: int, bearer: str):
        require(type(port) is int and 1024 <= port <= 65535, "invalid_loopback_port")
        require(isinstance(bearer, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{24,4096}", bearer),
                "invalid_outside_credential")
        self._port = port
        self._headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                         "Authorization": "Bearer " + bearer}
        self._seq = 0
        info = self._rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "swarmarium-t3-probe", "version": "0.3.0"},
        })
        require(info["protocolVersion"] == "2025-06-18" and info["serverInfo"]["name"] == "T3 Code"
                and "tools" in info["capabilities"], "unsupported_mcp_server")
        self._headers["MCP-Protocol-Version"] = info["protocolVersion"]
        self._rpc("notifications/initialized", {})
        page = self._rpc("tools/list", {})
        require(not page.get("nextCursor") and isinstance(page["tools"], list), "partial_catalog")
        self.schemas = {t["name"]: t["inputSchema"] for t in page["tools"]}
        require(len(self.schemas) == len(page["tools"]), "duplicate_tools")

    def _rpc(self, method, params):
        self._seq += 1
        packet = {"jsonrpc": "2.0", "method": method, "params": params}
        notification = method == "notifications/initialized"
        if not notification:
            packet["id"] = self._seq
        conn = HTTPConnection("127.0.0.1", self._port, timeout=8)
        try:
            conn.request("POST", "/mcp", json.dumps(packet).encode(), headers=self._headers)
            resp = conn.getresponse()
            require(resp.status not in (401, 403), "outside_access_denied")
            if notification:
                require(resp.status == 202)
                return
            require(resp.status == 200 and resp.headers.get_content_type() == "application/json")
            sid = resp.getheader("Mcp-Session-Id")
            if sid is not None:
                require(re.fullmatch(r"[!-~]{1,256}", sid) and self._headers.setdefault("Mcp-Session-Id", sid) == sid)
            raw = resp.read(_MAX + 1)
            require(len(raw) <= _MAX)
            reply = parse_strict_json_object(raw.decode("utf-8"))
            require(reply.get("jsonrpc") == "2.0" and type(reply.get("id")) is int and reply["id"] == self._seq
                    and "error" not in reply and isinstance(reply.get("result"), dict))
            return reply["result"]
        except (HTTPException, OSError, ValueError, RecursionError):
            raise Hold("outside_transport_failed") from None
        finally:
            conn.close()

    def call(self, name, **args):
        require(name in _READ and name in self.schemas and "environmentId" not in args, "outside_read_only")
        if name == "t3_thread_configure":
            require(args.keys() == {"threadId"}, "outside_read_only")
        result = self._rpc("tools/call", {"name": name, "arguments": args})
        require(result.get("isError") is False and isinstance(result.get("structuredContent"), dict),
                "outside_tool_failed")
        return result["structuredContent"]


def scope(client, environment, project):
    env = client.call("t3_environment_read")
    require(env["environmentId"] == environment and environment and env["serverVersion"] == "0.1.17",
            "wrong_environment_or_version")
    page = client.call("t3_project_list", limit=2)
    require(page["nextCursor"] is None and len(page["projects"]) == 1, "dedicated_project_required")
    record = page["projects"][0]
    require(record["id"] == project and project and record["archivedAt"] is None and record["deletedAt"] is None
            and record["trackedFolders"] == [] and not record["scripts"], "wrong_or_extended_project")


def lookup(client, project, attempt):
    page = client.call("t3_thread_list", projectId=project, clientRequestId=attempt, limit=2)
    rows = page["threads"]
    require(page["projectId"] == project and page["currentThreadId"] is None and page["nextCursor"] is None
            and page["total"] == len(rows) and len(rows) <= 1, "ambiguous_launch")
    if not rows:
        return None  # It may still be in flight. This never authorizes another launch.
    require(rows[0]["projectId"] == project and rows[0]["threadId"], "wrong_project")
    return rows[0]["threadId"]


def probe(client, environment, project):
    scope(client, environment, project)
    caps = client.call("orchestrator_capabilities", search=MODEL)
    require(caps["parentThreadId"] is None, "outside_client_required")
    providers = [p for p in caps["providers"] if p["providerInstanceId"] == PROVIDER]
    models = []
    if len(providers) == 1 and providers[0]["driverKind"] == PROVIDER:
        models = [m for m in providers[0]["models"] if m["id"] == MODEL]
    efforts = [o["values"] for m in models for o in m.get("options", []) if o["id"] == "reasoningEffort"]
    launch = client.schemas.get("t3_thread_launch", {})
    props = launch.get("properties", {})
    return {
        "version": "0.1.17", "tools": len(client.schemas), "supervised": caps["runtimeMode"] == MODE,
        "model_listed": len(models) == 1,
        "medium_listed": len(efforts) == 1 and EFFORT in efforts[0],
        "idle_contract": {"projectId", "modelSelection", "clientRequestId", "generateTitle", "message"} <= props.keys()
                         and not {"message", "attachments"}.intersection(launch.get("required", [])),
        "interrupt_by_run": "runId" in client.schemas.get("t3_thread_interrupt", {}).get("properties", {}),
        "steer_by_run": "targetRunId" in client.schemas.get("t3_thread_send", {}).get("properties", {}),
        "worker_binding_proven": False, "live_turns_enabled": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        require_private(args.registration.parent, directory=True)
        cfg = read_private_json(args.registration)
        require(cfg.keys() == {"port", "bearer", "environment", "project"}, "invalid_registration")
        result = probe(Outside(cfg["port"], cfg["bearer"]), cfg["environment"], cfg["project"])
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Hold, EnrollmentFileError, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        print(json.dumps({"held": str(exc) if isinstance(exc, Hold) else "t3_check_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
