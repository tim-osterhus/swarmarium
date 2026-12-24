"""Expose a startup-pinned Swarmarium profile through MCP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sys
from collections.abc import Callable
from inspect import Signature, signature
from types import UnionType
from typing import Any, get_args, get_origin

from .client import SwarmariumAPIError, SwarmariumClient, token_from_env
from .creator_access import READS as _ORDER_READS


_PROFILES = frozenset({"worker", "orchestrator", "execution"})
_IDENTITY_FIELDS = ("installation_id", "project_id", "actor_id")
_EXECUTION_IDS = ("member_id", "device_id", "launch_id", "execution_id")
_ORCHESTRATOR_TOOLS = frozenset({"me", "create_work_order", "work_status"})
_LAUNCH_TOOLS = frozenset({"request_worker", "launch_status", "cancel_launch"})
_EXECUTION_TOOLS = frozenset({"me", "pickup", "get_work_order", "record_receipt", "submit_work_order"})


class _ScopedProfile:
    def __init__(self, client: SwarmariumClient, profile: str, identity: dict[str, str]) -> None:
        self.client = client
        self.profile = profile
        self.identity = identity
        self.initial = self.me()
        self.tools = frozenset(self.initial["tools"])

    def me(self) -> dict[str, Any]:
        scope = self.client.scoped_call("me", {})
        fields = {*self.identity, "profile", "active", "expires_at_ms", "tools"}
        allowed = (_ORCHESTRATOR_TOOLS, _ORCHESTRATOR_TOOLS | _LAUNCH_TOOLS)
        if self.profile == "execution":
            fields.update((*_EXECUTION_IDS, "role"))
            allowed = (_EXECUTION_TOOLS,)
        elif self.profile == "orchestrator" and "read_orders" in scope:
            fields.add("read_orders")
            allowed = tuple(item.union(_ORDER_READS) for item in allowed)
            orders = scope["read_orders"]
            if (not isinstance(orders, list) or len(orders) < 2
                    or not all(isinstance(o, dict) and set(o) == {"work_order_id", "generation"}
                               and isinstance(o["work_order_id"], str) and o["work_order_id"].strip()
                               and type(o["generation"]) is int and o["generation"] > 0 for o in orders)
                    or len({o["work_order_id"] for o in orders}) != len(orders)):
                raise SwarmariumAPIError(0, "MCP_SCOPE_MISMATCH", "Invalid order scopes")
        elif self.profile == "orchestrator" and "read_order_id" in scope:
            fields.update(("read_order_id", "read_generation"))
            allowed = tuple(item.union(_ORDER_READS) for item in allowed)
            if (not isinstance(scope["read_order_id"], str) or not scope["read_order_id"].strip()
                    or type(scope.get("read_generation")) is not int or scope["read_generation"] < 1):
                raise SwarmariumAPIError(0, "MCP_SCOPE_MISMATCH", "Invalid order scope")
        tools = scope.get("tools")
        until = scope.get("expires_at_ms")
        valid = (
            set(scope) == fields
            and scope["profile"] == self.profile and scope["active"] is True
            and all(scope[field] == value for field, value in self.identity.items())
            and type(until) is int and until > 0
            and isinstance(tools, list)
            and all(isinstance(tool, str) for tool in tools)
            and len(set(tools)) == len(tools)
            and frozenset(tools) in allowed
        )
        if self.profile == "execution":
            valid = valid and scope["role"] == "builder" and all(
                isinstance(scope[field], str) and scope[field].strip() for field in _EXECUTION_IDS
            )
        if not valid:
            raise SwarmariumAPIError(0, "MCP_SCOPE_MISMATCH", "Unexpected MCP identity or tools")
        return scope

    def verify(self) -> dict[str, Any]:
        scope = self.me()
        if scope != self.initial:
            raise SwarmariumAPIError(0, "MCP_SCOPE_CHANGED", "MCP identity or tools changed")
        return scope

    def call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        self.verify()
        return self.client.scoped_call(operation, data)


def _add_scoped_tools(scoped: _ScopedProfile, add_tool: Callable[..., None]) -> None:
    def me() -> dict[str, Any]:
        return scoped.verify()

    def create_work_order(title: str, idempotency_key: str, description: str = "", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return scoped.call("create_work_order", {
            "title": title, "description": description, "idempotency_key": idempotency_key,
            **({"payload": payload} if payload is not None else {}),
        })

    def project_snapshot(work_order_id: str) -> dict[str, Any]:
        return scoped.call("project_snapshot", {"work_order_id": work_order_id})

    def list_attention(work_order_id: str) -> dict[str, Any]:
        return scoped.call("list_attention", {"work_order_id": work_order_id})

    def get_briefing(work_order_id: str, since: dict[str, Any] | None = None) -> dict[str, Any]:
        return scoped.call("get_briefing", {"work_order_id": work_order_id, "since": since})

    def list_activity(work_order_id: str, since: dict[str, Any] | None = None) -> dict[str, Any]:
        return scoped.call("list_activity", {"work_order_id": work_order_id, "since": since})

    def get_attention(work_order_id: str, reference: dict[str, Any]) -> dict[str, Any]:
        return scoped.call("get_attention", {"work_order_id": work_order_id, "reference": reference})

    def get_evidence(work_order_id: str, reference: dict[str, Any]) -> dict[str, Any]:
        return scoped.call("get_evidence", {"work_order_id": work_order_id, "reference": reference})

    def work_status(work_order_id: str) -> dict[str, Any]:
        return scoped.call("work_status", {"work_order_id": work_order_id})

    def request_worker(
        work_order_id: str, expected_version: int, builder_id: str, model: str, idempotency_key: str,
    ) -> dict[str, Any]:
        return scoped.call("request_worker", {
            "work_order_id": work_order_id, "expected_version": expected_version, "builder_id": builder_id,
            "model": model, "idempotency_key": idempotency_key,
        })

    def launch_status(launch_id: str) -> dict[str, Any]:
        return scoped.call("launch_status", {"launch_id": launch_id})

    def cancel_launch(launch_id: str, idempotency_key: str) -> dict[str, Any]:
        return scoped.call("cancel_launch", {"launch_id": launch_id, "idempotency_key": idempotency_key})

    def pickup() -> dict[str, Any]:
        return scoped.call("pickup", {})

    def get_work_order(work_order_id: str) -> dict[str, Any]:
        return scoped.call("get_work_order", {"work_order_id": work_order_id})

    def record_receipt(message_id: str, stage: str) -> dict[str, Any]:
        return scoped.call("record_receipt", {"message_id": message_id, "stage": stage})

    def submit_work_order(
        work_order_id: str, expected_version: int, fence_token: int, artifact_ref: str, artifact_sha256: str,
        test_evidence: dict[str, Any], idempotency_key: str,
    ) -> dict[str, Any]:
        return scoped.call("submit_work_order", {
            "work_order_id": work_order_id, "expected_version": expected_version, "fence_token": fence_token,
            "artifact_ref": artifact_ref, "artifact_sha256": artifact_sha256, "test_evidence": test_evidence,
            "idempotency_key": idempotency_key,
        })

    for operation, description in (
        (me, "Verify the pinned identity, scope and permitted tools."),
        (create_work_order, "Open a work order with a stable operation key and return its safe status."),
        (project_snapshot, "Read the one authorized order snapshot."),
        (list_attention, "List this order’s attention items."),
        (get_briefing, "Read changes for this order since a scoped cutoff."),
        (list_activity, "Read this order’s recorded events."),
        (get_attention, "Resolve an exact attention revision."),
        (get_evidence, "Read exact approved bytes by revision and digest."),
        (work_status, "Read the safe status of a work order this identity created."),
        (request_worker, "Request one enrolled Codex worker for an authorized order, subject to owner approval."),
        (launch_status, "Read the safe status of a worker request this identity opened."),
        (cancel_launch, "Request cancellation of a worker launch this identity opened."),
        (pickup, "Check for this execution's one released assignment."),
        (get_work_order, "Read the work order released to this execution."),
        (record_receipt, "Record OBSERVED or ACKNOWLEDGED for this execution's assignment."),
        (submit_work_order, "Submit pinned artifact and test evidence for independent review."),
    ):
        if operation.__name__ in scoped.tools:
            add_tool(operation, description)


def _inbox_hint(directory, client):
    from .activation import cycle

    try:
        result = cycle(directory, mcp_client=client)
        return result if isinstance(result, dict) else None
    except Exception:
        # A secondary metadata check must not hide or retry a successful tool call.
        return None


def _create_server(
    client: SwarmariumClient,
    *,
    inbox_hints: Path | None = None,
    scoped: _ScopedProfile | None = None,
    streamable_http: bool = False,
):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    operations: dict[str, tuple[Callable[..., dict[str, Any]], Signature]] = {}

    class SwarmariumMCP(FastMCP):
        async def list_tools(self):
            if scoped is not None:
                try:
                    await asyncio.to_thread(scoped.verify)
                except (SwarmariumAPIError, ValueError, TypeError):
                    raise ToolError("[MCP_SCOPE_UNAVAILABLE] Could not verify the configured MCP scope.") from None
            return await super().list_tools()

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | types.CallToolResult:
            if name not in operations:
                raise ToolError("[UNKNOWN_TOOL] Swarmarium does not expose that tool.")
            operation, operation_signature = operations[name]
            try:
                bound = operation_signature.bind(**arguments)
            except TypeError:
                # Only describe the published schema. Caller-supplied arguments can contain secrets.
                fields = ", ".join(
                    p.name if p.default is Signature.empty else f"{p.name} (optional)"
                    for p in operation_signature.parameters.values()
                )
                raise ToolError(f"[INVALID_ARGUMENTS] Expected fields for {name}: {fields or 'none'}.") from None

            # Keep the exact JSON types. FastMCP otherwise coerces numbers and
            # parses some strings as JSON, which can alter fences or recipients.
            for key, value in bound.arguments.items():
                annotation = operation_signature.parameters[key].annotation
                origin = get_origin(annotation)
                accepted = tuple(get_origin(t) or t for t in get_args(annotation)) if origin is UnionType else (origin or annotation,)
                if type(value) not in accepted:
                    raise ToolError(f"[INVALID_ARGUMENTS] Invalid type for {key}.")

            try:
                result = await asyncio.to_thread(operation, **arguments)
                if scoped is None and inbox_hints is not None and inbox_hints.is_absolute() and name in (
                    "list_work_orders", "get_work_order", "list_sessions", "get_checkpoint",
                ):
                    hint = await asyncio.to_thread(_inbox_hint, inbox_hints, client)
                    if hint:
                        return types.CallToolResult(
                            structuredContent=result,
                            content=[types.TextContent(type="text", text=json.dumps(result, indent=2)),
                                     types.TextContent(type="text", text=json.dumps(hint))],
                            _meta={"swarmarium/inbox": hint},
                        )
                return result
            except SwarmariumAPIError as exc:
                # The gateway body and transport errors can contain private data.
                code = exc.code
                if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) or (
                    client.token and client.token in code
                ):
                    code = "HTTP_ERROR"
                if code == "CONNECTION_ERROR":
                    message = f"[{code}] Could not reach the Swarmarium authority."
                elif exc.status_code == 0:
                    message = f"[{code}] Could not verify the Swarmarium authority response."
                else:
                    message = f"HTTP {exc.status_code} [{code}]"
                raise ToolError(message) from None
            except Exception:
                raise ToolError("[INTERNAL_ERROR] Swarmarium tool request failed.") from None

    server = SwarmariumMCP("Swarmarium", stateless_http=streamable_http, json_response=streamable_http)

    def add_tool(operation: Callable[..., dict[str, Any]], description: str) -> None:
        server.add_tool(operation, description=description)
        operations[operation.__name__] = operation, signature(operation, eval_str=True)

    if scoped is not None:
        _add_scoped_tools(scoped, add_tool)
        return server

    def get_submission_evidence(
        work_order_id: str, submission_revision: int, artifact_sha256: str
    ) -> dict[str, Any]:
        detail = client.get_work_order(work_order_id)
        for submission in detail["submissions"]:
            if submission["revision"] == submission_revision:
                if submission["artifact_sha256"] != artifact_sha256:
                    raise SwarmariumAPIError(
                        409, "ARTIFACT_SHA256_MISMATCH", "The pinned digest does not match."
                    )
                return {"submission": submission}
        raise SwarmariumAPIError(404, "SUBMISSION_NOT_FOUND", "Submission revision was not found.")

    def publish_checkpoint(
        work_order_id: str,
        expected_version: int,
        fence_token: int,
        manifest: dict[str, Any],
        idempotency_key: str,
        successor_actor_id: str | None = None,
        reviewer_actor_id: str | None = None,
    ) -> dict[str, Any]:
        return client.publish_checkpoint(
            work_order_id,
            expected_version=expected_version,
            fence_token=fence_token,
            manifest=manifest,
            idempotency_key=idempotency_key,
            successor_actor_id=successor_actor_id,
            reviewer_actor_id=reviewer_actor_id,
        )

    def get_checkpoint(work_order_id: str, version: int | None = None) -> dict[str, Any]:
        result = client.get_checkpoint(work_order_id, version=version)
        manifest = result["manifest"]
        return {
            "checkpoint": result["checkpoint"],
            "entrypoint": manifest["entrypoint"],
            "progress": manifest["progress"],
            "files": [
                {"path": file["path"], "sha256": file["sha256"]}
                for file in manifest["files"]
            ],
        }

    def read_checkpoint_file(work_order_id: str, version: int, path: str) -> dict[str, Any]:
        result = client.get_checkpoint(work_order_id, version=version)
        for file in result["manifest"]["files"]:
            if file["path"] == path:
                return {"checkpoint": result["checkpoint"], "file": file}
        raise SwarmariumAPIError(404, "CHECKPOINT_FILE_NOT_FOUND", "Checkpoint file was not found.")

    def resume_checkpoint(work_order_id: str) -> dict[str, Any]:
        result = client.resume_checkpoint(work_order_id)
        return {
            "checkpoint": result["checkpoint"],
            "progress": result["manifest"]["progress"],
            "work_order": result["work_order"],
            "lease": result["lease"],
        }

    add_tool(client.me, "Read the authenticated actor's identity and current permissions.")
    add_tool(client.list_sessions, "Discover recent enrolled sessions. Capabilities are untrusted hints, never grants.")
    add_tool(client.list_work_orders, "Find orders by lease availability. Check assignment and checkpoint access before takeover.")
    add_tool(client.get_work_order, "Read a work order, its current lease, submissions and reviews.")
    add_tool(client.claim_work_order, "Acquire a lease using the current work order version.")
    add_tool(client.list_inbox, "Read the actor's inbox after a sequence cursor. Set sent to list sent messages.")
    add_tool(client.pickup, "Find the first batch of unacknowledged messages on reconnect. Optional wait_seconds, 0 to 300.")
    add_tool(client.record_receipt, "Record an OBSERVED or ACKNOWLEDGED receipt for an inbox message.")
    add_tool(get_submission_evidence, "Read evidence for the exact submission revision and artifact digest.")
    add_tool(client.submit_work_order, "Submit an artifact reference, digest and test evidence under a current lease.")
    add_tool(client.review_work_order, "Record APPROVE or REQUEST_CHANGES for the current pinned submission.")
    add_tool(client.get_work_order_audit, "Read ordered audit events for one work order.")
    add_tool(client.get_audit, "Read ordered project audit events after a sequence cursor.")
    add_tool(
        publish_checkpoint,
        "Publish a manifest with entrypoint, progress, and files containing path, sha256 and base64 data. "
        "Supply the current lease version and fence and a stable operation key.",
    )
    add_tool(get_checkpoint, "Read a checkpoint's progress, entrypoint, and file paths and digests.")
    add_tool(read_checkpoint_file, "Read one authorized file's exact base64 bytes from a pinned checkpoint version.")
    add_tool(resume_checkpoint, "Check the current lease and latest checkpoint before resuming work.")
    return server


def main() -> int:
    if len(sys.argv) != 1:
        print("Swarmarium MCP accepts no command line arguments.", file=sys.stderr)
        return 2
    profile = os.environ.get("SWARMARIUM_MCP_PROFILE", "worker")
    transport = os.environ.get("SWARMARIUM_MCP_TRANSPORT", "stdio")
    frontend = os.environ.get("SWARMARIUM_MCP_CLIENT")
    if profile not in _PROFILES:
        print("Unknown SWARMARIUM_MCP_PROFILE.", file=sys.stderr)
        return 2
    if frontend is not None and (profile != "orchestrator" or frontend not in ("dot", "muse")):
        print("SWARMARIUM_MCP_CLIENT must identify a Dot or Muse orchestrator.", file=sys.stderr)
        return 2
    if transport not in ("stdio", "streamable-http") or (transport == "streamable-http" and frontend is None):
        print("Streamable HTTP requires a pinned Dot or Muse orchestrator.", file=sys.stderr)
        return 2
    url = os.environ.get("SWARMARIUM_URL", "")
    try:
        token = token_from_env(url, protected=profile != "worker")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not url.strip() or not token or not token.strip():
        print("Set SWARMARIUM_URL and SWARMARIUM_TOKEN or SWARMARIUM_TOKEN_FILE for Swarmarium MCP.", file=sys.stderr)
        return 2
    try:
        client = SwarmariumClient(url, token)
    except ValueError:
        print("SWARMARIUM_URL must be a valid HTTP or HTTPS URL.", file=sys.stderr)
        return 2
    scoped = None
    bridge = None
    if profile != "worker":
        identity = {field: os.environ.get("SWARMARIUM_" + field.upper(), "") for field in _IDENTITY_FIELDS}
        if not all(value.strip() for value in identity.values()):
            print("Set the local Swarmarium installation, project and actor IDs.", file=sys.stderr)
            return 2
        if transport == "streamable-http":
            from .mcp_bridge import LoopbackBridge

            try:
                bridge = LoopbackBridge.from_env(token)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        try:
            scoped = _ScopedProfile(client, profile, identity)
        except (SwarmariumAPIError, ValueError, TypeError):
            print("Could not verify the configured Swarmarium MCP identity and tools.", file=sys.stderr)
            return 2
        # The SDK logs unknown caller-supplied tool names at warning level.
        logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.ERROR)
    try:
        hints = os.environ.get("SWARMARIUM_MCP_INBOX_HINTS") if profile == "worker" else None
        server = _create_server(
            client, inbox_hints=Path(hints) if hints else None, scoped=scoped, streamable_http=bridge is not None,
        )
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        print("Install the Swarmarium MCP extra (swarmarium[mcp]).", file=sys.stderr)
        return 2
    if bridge is None:
        server.run(transport="stdio")
    else:
        bridge.run(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
