"""Exercise Swarmarium's optional MCP server with the official stdio client."""

import asyncio
import base64
import hashlib
from contextlib import asynccontextmanager
from datetime import timedelta
import socket
import sys
import threading

import pytest

pytest.importorskip("mcp")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from swarmarium.client import SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.store import SqliteStore
from swarmarium.workspace import build_manifest
from tests.conftest import FakeClock, REPO_ROOT, run_cli_json


@pytest.fixture
def project():
    clock = FakeClock()
    with SqliteStore(":memory:", clock_fn=clock) as store:
        with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
            clients = {
                actor["actor_id"]: SwarmariumClient(server.base_url, actor["token"])
                for actor in store.seed_default_test_actors()
            }
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield store, clients, clock
            finally:
                server.shutdown()
                thread.join(timeout=5)


def _env(client):
    return {"SWARMARIUM_URL": client.base_url, "SWARMARIUM_TOKEN": client.token}


@asynccontextmanager
async def _session(client, *, token_file=None):
    env = _env(client)
    if token_file is not None:
        env = {"SWARMARIUM_URL": client.base_url, "SWARMARIUM_TOKEN_FILE": str(token_file)}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "swarmarium.mcp_server"],
        cwd=REPO_ROOT,
        env=env,
    )
    async with stdio_client(params) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=15)) as session:
            await session.initialize()
            yield session


async def _call(session, tool, **args):
    result = await session.call_tool(tool, args)
    assert not result.isError, result.content
    return result.structuredContent


async def _error(session, tool, code, **args):
    result = await session.call_tool(tool, args)
    assert result.isError, result
    assert result.structuredContent is None
    message = "\n".join(block.text for block in result.content)
    assert f"[{code}]" in message, message
    return message


def test_mcp_stdio_work_review_and_cli_parity(project, tmp_path):
    _, clients, _ = project
    worker, reviewer = clients["worker-a"], clients["reviewer-1"]
    work = clients["creator-1"].create_work_order("Portable review")["work_order"]
    oid = work["work_order_id"]
    artifact = tmp_path / "result.bin"
    artifact.write_bytes(b"review this exact evidence\r\n\xff")
    sha = hashlib.sha256(artifact.read_bytes()).hexdigest()

    async def exercise():
        async with _session(worker) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert tools.keys() == {
                "me", "list_sessions", "list_work_orders", "get_work_order", "claim_work_order", "list_inbox", "pickup",
                "record_receipt", "get_submission_evidence", "submit_work_order", "review_work_order",
                "get_work_order_audit", "get_audit", "publish_checkpoint", "get_checkpoint",
                "read_checkpoint_file", "resume_checkpoint",
            }
            assert all(tool.description and tool.outputSchema for tool in tools.values())
            assert all(
                {"token", "url", "root", "destination"}.isdisjoint(tool.inputSchema["properties"])
                for tool in tools.values()
            )
            assert set(tools["read_checkpoint_file"].inputSchema["required"]) == {
                "work_order_id", "version", "path",
            }
            error = await _error(
                session, "read_checkpoint_file", "INVALID_ARGUMENTS",
                work_order_id=oid, checkpoint_version=3, path="private/map",
            )
            assert "work_order_id, version, path" in error and "private/map" not in error
            error = await _error(
                session, "get_submission_evidence", "INVALID_ARGUMENTS", work_order_id=oid, revision=1,
            )
            assert "submission_revision, artifact_sha256" in error and oid not in error
            assert await _call(session, "me") == worker.me()
            _, pulled, _ = run_cli_json(["pull", "--available"], env=_env(worker))
            assert await _call(session, "list_work_orders", available=True) == pulled
            claim = {"work_order_id": oid, "expected_version": 1, "idempotency_key": "claim"}
            await _error(session, "claim_work_order", "INVALID_ARGUMENTS", **(claim | {"expected_version": True}))
            assert await _call(session, "claim_work_order", **claim) == worker.claim_work_order(**claim)
            submit = {
                "work_order_id": oid, "expected_version": 2, "fence_token": 1,
                "artifact_ref": "fixture:result.bin", "artifact_sha256": sha,
                "test_evidence": {"tests": 1, "passed": True}, "idempotency_key": "submit",
                "reviewer_actor_id": "reviewer-1", "context_ref": "fixture:review-procedure",
            }
            await _error(session, "submit_work_order", "FENCE_TOKEN_MISMATCH", **(submit | {"fence_token": 2}))
            submitted = await _call(session, "submit_work_order", **submit)
            assert submitted == worker.submit_work_order(**submit)

        async with _session(reviewer) as session:
            _, inbox, _ = run_cli_json(["inbox"], env=_env(reviewer))
            assert (await _call(session, "pickup"))["messages"] == inbox["messages"]
            assert await _call(session, "list_inbox") == inbox
            message, = inbox["messages"]
            mid = message["message_id"]
            observed = await _call(session, "record_receipt", message_id=mid, stage="OBSERVED")
            assert observed == reviewer.record_receipt(mid, "OBSERVED")

        # The first process stopped after observation. Reconnect without its cursor.
        token_file = tmp_path / "worker.token"
        token_file.write_text(reviewer.token + "\n", encoding="ascii")
        async with _session(reviewer, token_file=token_file) as session:
            _, pending, _ = run_cli_json(["pickup"], env=_env(reviewer))
            assert await _call(session, "pickup") == pending
            recovered, = pending["messages"]
            assert recovered["message_id"] == mid
            assert recovered["observed_at_ms"] is not None
            assert recovered["acknowledged_at_ms"] is None
            _, ack, _ = run_cli_json(["receipt", str(mid), "--stage", "ACKNOWLEDGED"], env=_env(reviewer))
            assert await _call(session, "record_receipt", message_id=mid, stage="ACKNOWLEDGED") == ack
            assert await _call(session, "pickup") == {"messages": []}
            pin = {
                "work_order_id": oid, "submission_revision": message["submission_revision"],
                "artifact_sha256": sha,
            }
            _, verified, _ = run_cli_json(["verify", oid, str(artifact)], env=_env(reviewer))
            assert verified["matches"] and verified["artifact_sha256"] == sha
            assert (await _call(session, "get_submission_evidence", **pin))["submission"] == submitted["submission"]
            await _error(
                session, "get_submission_evidence", "ARTIFACT_SHA256_MISMATCH",
                **(pin | {"artifact_sha256": "0" * 64}),
            )
            review = pin | {"expected_version": 3, "verdict": "APPROVE", "idempotency_key": "review"}
            await _error(session, "review_work_order", "VERSION_CONFLICT", **(review | {"expected_version": 2}))
            assert await _call(session, "review_work_order", **review) == reviewer.review_work_order(**review)
            assert await _call(session, "get_work_order", work_order_id=oid) == reviewer.get_work_order(oid)
            _, audit, _ = run_cli_json(["audit", "--work-order-id", oid], env=_env(reviewer))
            assert await _call(session, "get_work_order_audit", work_order_id=oid) == audit
            assert await _call(session, "get_audit") == audit

    asyncio.run(exercise())


def test_mcp_checkpoint_pins_bytes_and_rechecks_roles_and_lease(project, tmp_path):
    store, clients, clock = project
    author, successor = clients["worker-a"], clients["worker-b"]
    oid = clients["creator-1"].create_work_order("Portable checkpoint")["work_order"]["work_order_id"]
    author.claim_work_order(oid, 1, lease_seconds=2)
    progress = {
        "objective": "Finish validation", "criteria": "Keep the exact binary", "stage": "validate",
        "procedure": "fixture:procedure-v1", "completed": "Fixture written", "next_action": "Run checks",
        "review_stop": "Await independent review",
    }
    path = "AGENTS.md"
    file = tmp_path / path
    first_bytes = b"# Project map\r\n\xff\x00"
    file.write_bytes(first_bytes)
    first = build_manifest(tmp_path, path, [], progress)
    file.write_bytes(b"# Updated map\n")
    second = build_manifest(tmp_path, path, [], progress)

    async def exercise():
        args = {
            "work_order_id": oid, "expected_version": 2, "fence_token": 1, "manifest": first,
            "idempotency_key": "checkpoint-1", "successor_actor_id": "worker-b",
            "reviewer_actor_id": "reviewer-1",
        }
        async with _session(author) as session:
            await _error(session, "publish_checkpoint", "INVALID_RECIPIENT", **(args | {"successor_actor_id": "null"}))
            receipt = await _call(session, "publish_checkpoint", **args)
            assert receipt == author.publish_checkpoint(**args)
            await _error(session, "publish_checkpoint", "VERSION_CONFLICT", **(args | {"idempotency_key": "stale"}))
            await _call(session, "publish_checkpoint", **(args | {
                "expected_version": 3, "manifest": second, "idempotency_key": "checkpoint-2",
            }))
            assert await _call(session, "publish_checkpoint", **args) == receipt
            message = await _error(
                session, "publish_checkpoint", "IDEMPOTENCY_KEY_MISMATCH", **(args | {"manifest": second}),
            )
            assert args["idempotency_key"] not in message
            resumed = await _call(session, "resume_checkpoint", work_order_id=oid)
            assert resumed["lease"]["fence_token"] == 1 and resumed["work_order"]["version"] == 4
            assert resumed["progress"] == progress
            assert "manifest" not in resumed

        async with _session(clients["reader-1"]) as session:
            await _error(session, "get_checkpoint", "CHECKPOINT_ACCESS_DENIED", work_order_id=oid)
            await _error(
                session, "read_checkpoint_file", "CHECKPOINT_ACCESS_DENIED",
                work_order_id=oid, version=3, path=path,
            )
            audit = await _call(session, "get_work_order_audit", work_order_id=oid)
            assert audit["events"][-2]["payload"] == {"manifest_sha256": receipt["checkpoint"]["manifest_sha256"]}

        reviewer = clients["reviewer-1"]
        async with _session(reviewer) as session:
            detail = await _call(session, "get_checkpoint", work_order_id=oid)
            expected = reviewer.get_checkpoint(oid)
            assert detail == {
                "checkpoint": expected["checkpoint"], "progress": progress, "entrypoint": path,
                "files": [{"path": path, "sha256": second["files"][0]["sha256"]}],
            }
            pinned = await _call(session, "read_checkpoint_file", work_order_id=oid, version=3, path=path)
            assert pinned == {"checkpoint": receipt["checkpoint"], "file": first["files"][0]}
            output = tmp_path / "recovered"
            _, recovered, _ = run_cli_json(
                ["recover", oid, "--version", "3", "--output", str(output)], env=_env(reviewer),
            )
            assert pinned["checkpoint"] == recovered["checkpoint"]
            assert base64.b64decode(pinned["file"]["data"]) == (output / path).read_bytes() == first_bytes
            await _error(
                session, "read_checkpoint_file", "CHECKPOINT_FILE_NOT_FOUND",
                work_order_id=oid, version=3, path="../AGENTS.md",
            )
            store.revoke_actor_permission("reviewer-1", "work:review")
            message = await _error(
                session, "read_checkpoint_file", "CHECKPOINT_ACCESS_DENIED",
                work_order_id=oid, version=3, path=path,
            )
            assert first["files"][0]["data"] not in message and reviewer.token not in message

        clock.advance(3000)
        async with _session(successor) as session:
            await _error(session, "resume_checkpoint", "ACTIVE_CLAIM_REQUIRED", work_order_id=oid)
            claim = await _call(session, "claim_work_order", work_order_id=oid, expected_version=4)
            resumed = await _call(session, "resume_checkpoint", work_order_id=oid)
            assert resumed["checkpoint"]["version"] == 4
            assert resumed["work_order"] == claim["work_order"]
            assert resumed["lease"]["fence_token"] == 2
            _, cli_resume, _ = run_cli_json(["resume", oid], env=_env(successor))
            assert resumed == {key: cli_resume[key] for key in ("checkpoint", "progress", "work_order", "lease")}
            unknown = second | {"progress": progress | {"effects": [{"status": "unknown", "reference": "receipt:1"}]}}
            await _call(
                session, "publish_checkpoint", work_order_id=oid, expected_version=5, fence_token=2,
                manifest=unknown, idempotency_key="unknown-effect",
            )
            await _error(session, "resume_checkpoint", "UNKNOWN_EFFECT", work_order_id=oid)
            store.revoke_actor_permission("worker-b", "work:submit")
            await _error(session, "get_checkpoint", "CHECKPOINT_ACCESS_DENIED", work_order_id=oid)

        async with _session(author) as session:
            await _error(session, "publish_checkpoint", "VERSION_CONFLICT", **(args | {
                "idempotency_key": "old-worker", "successor_actor_id": None, "reviewer_actor_id": None,
            }))
            store.revoke_actor_permission("worker-a", "work:submit")
            await _error(session, "publish_checkpoint", "PERMISSION_DENIED", **args)

    asyncio.run(exercise())


def test_mcp_connection_error_omits_configured_authority_and_token():
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        client = SwarmariumClient(f"http://127.0.0.1:{port}/private-gateway", "fixture-secret")

        async def exercise():
            async with _session(client) as session:
                message = await _error(session, "me", "CONNECTION_ERROR")
                assert client.base_url not in message and client.token not in message

        asyncio.run(exercise())
