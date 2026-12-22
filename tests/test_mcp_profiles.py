"""Offline verification of the scoped MCP and authenticated loopback transport."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
import json
from secrets import token_urlsafe
import socket
import subprocess
import sys
from threading import Thread
import time

import pytest

pytest.importorskip("mcp")
pytest.importorskip("cryptography")
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
import uvicorn

from swarmarium import orchestration, peer_secrets
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.enrollment_cli import open_new_private_file
from swarmarium.http_api import create_server
from swarmarium.mcp_bridge import LoopbackBridge
from swarmarium.mcp_server import _ScopedProfile, _create_server
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock, REPO_ROOT
from tests.test_enrollment import invite, pair
from tests.test_mcp import _call, _error
from tests.test_orchestration import setup_launch


@contextmanager
def gateway(store):
    with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.base_url
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "project.db", clock_fn=clock) as store:
        store.initialize_project("owner", "mcp-fixture")
        with gateway(store) as endpoint:
            yield store, endpoint, clock


def creator(store, name):
    return pair(store, invite(store, name, ("work:read", "work:create")))[1]


def credentials(monkeypatch, root, endpoint, grant):
    keys = root / "keys"
    peer_secrets.create_keys(keys)
    worker = str(keys / "worker.wrap")
    monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", worker)
    monkeypatch.setenv("SWARMARIUM_DEVICE_WRAP_FILE", str(keys / "device.wrap"))
    path = root / "connector.token"
    with open_new_private_file(path) as stream:
        stream.write(peer_secrets.seal("worker", grant["token"], endpoint))
    me = grant["me"]
    return {
        "SWARMARIUM_URL": endpoint,
        "SWARMARIUM_TOKEN_FILE": str(path),
        "SWARMARIUM_WORKER_WRAP_FILE": worker,
        "SWARMARIUM_MCP_PROFILE": me["profile"],
        "SWARMARIUM_INSTALLATION_ID": me["installation_id"],
        "SWARMARIUM_PROJECT_ID": me["project_id"],
        "SWARMARIUM_ACTOR_ID": me["actor_id"],
    }


@asynccontextmanager
async def stdio(env):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "swarmarium.mcp_server"],
        cwd=REPO_ROOT,
        env=env,
    )
    async with stdio_client(parameters) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=10)) as session:
            await session.initialize()
            yield session


def test_orchestrator_stdio_and_direct_http_enforce_scope(project, monkeypatch, tmp_path):
    store, endpoint, clock = project
    ordinary = SwarmariumClient(endpoint, creator(store, "same-actor"))
    creator(store, "other-actor")
    grant = orchestration.issue_orchestrator(store, "same-actor", ttl_seconds=5)
    other = orchestration.issue_orchestrator(store, "other-actor")
    env = credentials(monkeypatch, tmp_path, endpoint, grant) | {"SWARMARIUM_MCP_CLIENT": "muse"}
    client = SwarmariumClient(endpoint, grant["token"])
    foreign = SwarmariumClient(endpoint, other["token"])
    payload = {"title": "Synthetic MCP fixture", "idempotency_key": "reconnect-1"}

    async def exercise():
        async with stdio(env) as session:
            assert {tool.name for tool in (await session.list_tools()).tools} == {
                "me", "create_work_order", "work_status",
            }
            result = await session.call_tool("me", {})
            assert not result.isError and result.meta is None
            assert json.loads(result.content[0].text) == result.structuredContent == grant["me"]
            await _error(session, "create_work_order", "INVALID_ARGUMENTS", **(payload | {"profile": "worker"}))
            await _error(session, "create_work_order", "INVALID_ARGUMENTS", **(payload | {"title": True}))
            await _error(session, "request_worker", "UNKNOWN_TOOL")
            order = await _call(session, "create_work_order", **payload)
        target = {"work_order_id": order["work_order_id"]}
        async with stdio(env) as session:
            assert await _call(session, "create_work_order", **payload) == order
            await _error(session, "create_work_order", "IDEMPOTENCY_KEY_MISMATCH",
                         **(payload | {"title": "Changed fixture"}))
            assert await _call(session, "work_status", **target) == order
            assert client.scoped_call("work_status", target) == order
            with pytest.raises(SwarmariumAPIError) as denied:
                foreign.scoped_call("work_status", target)
            assert denied.value.status_code == 404

            for transport_call, status in (
                (lambda: client.scoped_call("get_work_order", target), 403),
                (lambda: client.scoped_call("unknown_tool", {}), 403),
                (lambda: client.scoped_call("me", {"profile": "execution"}), 422),
                (lambda: client.request("POST", "/v1/scoped/me?profile=execution", body={}), 400),
                (lambda: client.request("POST", "/v1/scoped/me", body={}, idempotency_key="outer"), 400),
                (lambda: client.request("GET", "/v1/scoped/me"), 405),
                (lambda: client.get_work_order(order["work_order_id"]), 401),
                (lambda: ordinary.scoped_call("me", {}), 401),
            ):
                with pytest.raises(SwarmariumAPIError) as excinfo:
                    transport_call()
                assert excinfo.value.status_code == status
            assert ordinary.get_work_order(order["work_order_id"])["work_order"]["title"] == payload["title"]

            clock.advance(5000)
            await _error(session, "work_status", "UNAUTHORIZED", **target)
            with pytest.raises(McpError):
                await session.list_tools()

    asyncio.run(exercise())


def test_scoped_profile_startup_refuses_wrong_project_role_and_raw_credentials(project, monkeypatch, tmp_path):
    store, endpoint, _ = project
    creator(store, "same-actor")
    grant = orchestration.issue_orchestrator(store, "same-actor")
    env = credentials(monkeypatch, tmp_path, endpoint, grant)
    raw = tmp_path / "raw.token"
    with open_new_private_file(raw) as stream:
        stream.write(grant["token"].encode("ascii"))

    with SqliteStore(tmp_path / "foreign.db") as second:
        second.initialize_project("owner", "foreign-mcp")
        creator(second, "same-actor")
        foreign = orchestration.issue_orchestrator(second, "same-actor")
        with gateway(second) as foreign_endpoint:
            foreign_root = tmp_path / "foreign-connect"
            foreign_root.mkdir()
            foreign_env = credentials(monkeypatch, foreign_root, foreign_endpoint, foreign)
            for changes in (
                {"SWARMARIUM_MCP_PROFILE": "unknown"},
                {"SWARMARIUM_MCP_PROFILE": "execution"},
                {"SWARMARIUM_TOKEN": grant["token"]},
                {"SWARMARIUM_TOKEN_FILE": str(raw)},
                foreign_env | {"SWARMARIUM_PROJECT_ID": grant["me"]["project_id"]},
            ):
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "swarmarium.mcp_server"],
                    cwd=REPO_ROOT,
                    env={**get_default_environment(), **env, **changes},
                    stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=10,
                )
                assert result.returncode == 2, result.stderr
                assert not result.stdout and grant["token"] not in result.stderr and str(raw) not in result.stderr


def test_execution_stdio_releases_only_its_assignment_after_verified_readiness(project, monkeypatch, tmp_path):
    store, endpoint, _ = project
    requester, launch_id, policy = setup_launch(store)
    grant = orchestration.admit(store, launch_id, policy, available_ram_mb=4096, capable=True)
    env = credentials(monkeypatch, tmp_path, endpoint, grant)
    env["SWARMARIUM_MCP_INBOX_HINTS"] = str(tmp_path / "unused-hints")
    launch = store, launch_id, grant["attempt_id"]
    thread_id = "offline-stdio-fixture"
    order_id = orchestration.inspect_launch(store, launch_id)["request"]["work_order_id"]

    async def exercise():
        orchestration.begin_dispatch(*launch)
        async with stdio(env) as session:
            assert {tool.name for tool in (await session.list_tools()).tools} == set(grant["me"]["tools"])
            orchestration.record_thread(*launch, thread_id)
            me = await _call(session, "me")
            assert me == grant["me"]
            result = await session.call_tool("pickup", {})
            assert not result.isError and result.structuredContent == {"messages": []} and result.meta is None
            await _error(session, "get_work_order", "NOT_READY", work_order_id=order_id)
            await _error(session, "pickup", "INVALID_ARGUMENTS", wait_seconds=1)
            await _error(session, "pickup", "INVALID_ARGUMENTS", project_id="other")
            await _error(session, "review_work_order", "UNKNOWN_TOOL")
            await _error(session, "create_work_order", "UNKNOWN_TOOL")
            with pytest.raises(SwarmariumAPIError) as excinfo:
                SwarmariumClient(endpoint, grant["token"]).scoped_call("work_status", {"work_order_id": order_id})
            assert excinfo.value.status_code == 403

            release = orchestration.ready(*launch, thread_id, policy["generation"], me, result.structuredContent)
            assignment, = (await _call(session, "pickup"))["messages"]
            assert assignment["message_id"] == release["delivery_id"] and assignment["work_order_id"] == order_id
            await _error(session, "get_work_order", "NOT_FOUND", work_order_id="unassigned")
            detail = await _call(session, "get_work_order", work_order_id=order_id)
            assert detail["work_order"]["title"] == "Private"
            for stage in ("OBSERVED", "ACKNOWLEDGED"):
                receipt = await _call(session, "record_receipt", message_id=assignment["message_id"], stage=stage)
                assert receipt[stage.lower() + "_at_ms"] is not None

            orchestration.begin_hint(*launch, thread_id, release["delivery_id"])
            orchestration.record_turn(*launch, thread_id, release["delivery_id"], "simulated-turn")
            submission = {
                "work_order_id": order_id, "expected_version": assignment["version"],
                "fence_token": assignment["fence_token"], "artifact_ref": "fixture:artifact",
                "artifact_sha256": "a" * 64, "test_evidence": {"fixture": True}, "idempotency_key": "submit",
            }
            await _error(session, "submit_work_order", "INVALID_ARGUMENTS",
                         **submission, reviewer_actor_id="builder")
            assert await _call(session, "submit_work_order", **submission) == {
                "work_order_id": order_id, "revision": 1, "artifact_sha256": "a" * 64,
            }
            await _error(session, "pickup", "UNAUTHORIZED")
            orchestration.close_launch(*launch, thread_id, actual=1)
            assert SwarmariumClient(endpoint, requester).scoped_call(
                "work_status", {"work_order_id": order_id},
            )["review_state"] == "PENDING"

    asyncio.run(exercise())


@pytest.mark.parametrize("changes", [
    {"tools": ["me", "work_status"]},
    {"tools": ["me", "create_work_order", "work_status", "get_work_order"]},
    {"tools": ["me", "create_work_order", "work_status", "me"]},
    {"tools": ["me", ["bad-shape"]]},
    {"expires_at_ms": True},
    {"active": False},
    {"profile": "execution"},
    {"project_id": "other"},
    {"unexpected_field": "fixture"},
])
def test_scope_probe_rejects_malformed_or_unexpected_authority_claims(monkeypatch, changes):
    client = SwarmariumClient("http://127.0.0.1", "unused")
    pins = {"installation_id": "installation", "project_id": "project", "actor_id": "actor"}
    scope = pins | {
        "active": True, "profile": "orchestrator", "expires_at_ms": 12345,
        "tools": ["me", "create_work_order", "work_status"],
    } | changes
    monkeypatch.setattr(client, "scoped_call", lambda op, data: scope)
    with pytest.raises(SwarmariumAPIError) as excinfo:
        _ScopedProfile(client, "orchestrator", pins)
    assert excinfo.value.code == "MCP_SCOPE_MISMATCH"


@contextmanager
def bridge(client, grant, bearer):
    identity = {key: grant["me"][key] for key in ("installation_id", "project_id", "actor_id")}
    scoped = _ScopedProfile(client, "orchestrator", identity)
    mcp = _create_server(client, scoped=scoped, streamable_http=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        transport = LoopbackBridge(port, bearer)
        server = uvicorn.Server(uvicorn.Config(
            transport.wrap(mcp.streamable_http_app()), host=host, port=port, log_level="warning",
            proxy_headers=False, access_log=False, ws="none",
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            end = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < end:
                time.sleep(0.01)
            assert server.started
            yield f"http://{host}:{port}/mcp"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_loopback_streamable_http_isolates_local_clients(project):
    store, endpoint, _ = project
    creator(store, "dot")
    creator(store, "muse")
    dot = orchestration.issue_orchestrator(store, "dot")
    muse = orchestration.issue_orchestrator(store, "muse", allow_launch=True)
    dot_bearer, muse_bearer = token_urlsafe(32), token_urlsafe(32)
    dot_client, muse_client = (SwarmariumClient(endpoint, grant["token"]) for grant in (dot, muse))

    async def exercise(dot_url, muse_url):
        headers = {"Authorization": f"Bearer {dot_bearer}"}
        async with httpx.AsyncClient(trust_env=False, timeout=5) as raw:
            for url, supplied, expected in (
                (dot_url, {}, 401),
                (muse_url, headers, 401),
                (dot_url, {"Authorization": f"Bearer {dot['token']}"}, 401),
                (dot_url, [("Authorization", headers["Authorization"])] * 2, 401),
                (dot_url, headers | {"Origin": "http://127.0.0.1"}, 403),
                (dot_url, headers | {"Origin": ""}, 403),
                (dot_url, headers | {"X-Forwarded-For": "127.0.0.1"}, 403),
                (dot_url, headers | {"Host": "unapproved.invalid"}, 403),
                (dot_url + "?profile=execution", headers, 404),
                (dot_url + "/", headers, 404),
            ):
                response = await raw.post(url, headers=supplied, json={})
                assert response.status_code == expected
                assert not any(key.startswith("access-control-") for key in response.headers)
            preflight = await raw.options(dot_url, headers={
                "Origin": "https://unapproved.invalid", "Access-Control-Request-Method": "POST",
            })
            assert preflight.status_code == 403 and "access-control-allow-origin" not in preflight.headers

        order = None
        for url, bearer, grant in ((dot_url, dot_bearer, dot), (muse_url, muse_bearer, muse)):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {bearer}"}, trust_env=False, timeout=5,
            ) as http_client:
                async with streamable_http_client(url, http_client=http_client) as (receive, send, _):
                    async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=5)) as session:
                        await session.initialize()
                        expected = {"me", "create_work_order", "work_status"}
                        if grant is muse:
                            expected.update(("request_worker", "launch_status", "cancel_launch"))
                        assert {tool.name for tool in (await session.list_tools()).tools} == expected
                        assert await _call(session, "me") == grant["me"]
                        if order is None:
                            order = await _call(session, "create_work_order", title="Local bridge", idempotency_key="bridge")
                        else:
                            await _error(session, "work_status", "NOT_FOUND", work_order_id=order["work_order_id"])

    with bridge(dot_client, dot, dot_bearer) as dot_url, bridge(muse_client, muse, muse_bearer) as muse_url:
        asyncio.run(exercise(dot_url, muse_url))
