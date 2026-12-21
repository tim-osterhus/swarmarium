"""Expose the Swarmarium HTTP client through the optional stdio MCP server."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
from collections.abc import Callable
from inspect import Signature, signature
from types import UnionType
from typing import Any, get_args, get_origin

from .client import SwarmariumAPIError, SwarmariumClient, token_from_env


def _inbox_hint(directory, client):
    from .activation import cycle

    try:
        result = cycle(directory, mcp_client=client)
        return result if isinstance(result, dict) else None
    except Exception:
        # A secondary metadata check must not hide or retry a successful tool call.
        return None


def _create_server(client: SwarmariumClient, *, inbox_hints: Path | None = None):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    operations: dict[str, tuple[Callable[..., dict[str, Any]], Signature]] = {}

    class SwarmariumMCP(FastMCP):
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
                accepted = get_args(annotation) if origin is UnionType else (origin or annotation,)
                if type(value) not in accepted:
                    raise ToolError(f"[INVALID_ARGUMENTS] Invalid type for {key}.")

            try:
                result = await asyncio.to_thread(operation, **arguments)
                if inbox_hints is not None and inbox_hints.is_absolute() and name in (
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

    server = SwarmariumMCP("Swarmarium")

    def add_tool(operation: Callable[..., dict[str, Any]], description: str) -> None:
        server.add_tool(operation, description=description)
        operations[operation.__name__] = operation, signature(operation, eval_str=True)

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
    url = os.environ.get("SWARMARIUM_URL", "")
    try:
        token = token_from_env()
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
    try:
        hints = os.environ.get("SWARMARIUM_MCP_INBOX_HINTS")
        server = _create_server(client, inbox_hints=Path(hints) if hints else None)
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        print("Install the Swarmarium MCP extra (swarmarium[mcp]).", file=sys.stderr)
        return 2
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
