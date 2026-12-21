"""Session discovery across actual client, CLI and optional MCP boundaries."""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from swarmarium.capabilities import load_profile, validate_capabilities
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import ValidationError
from swarmarium.store import SqliteStore
from tests.conftest import run_cli, run_cli_json
from tests.test_sessions import CAPABILITIES, enroll


@pytest.fixture
def directory(tmp_path):
    with SqliteStore(tmp_path / "project.db") as store:
        store.initialize_project("owner", "project")
        _, worker = enroll(store, "worker")
        _, reader = enroll(store, "reader")
        with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield store, SwarmariumClient(server.base_url, worker), SwarmariumClient(server.base_url, reader)
            finally:
                server.shutdown()
                thread.join(5)


def test_profile_is_bounded_and_explicit(tmp_path):
    for bad in [
        {"member_id": "spoof"}, {"delivery": "wake"}, {"harness": None}, {"cpu_count": True},
        {"ram_mib": -1}, {"tools": ["git"] * 2}, {"simulators": [123]}, {"data": ["/home/user"]},
        {"checks": ["bad\nvalue"]}, {"tools": ["t" + str(i) for i in range(25)]},
    ]:
        with pytest.raises(ValidationError):
            validate_capabilities(CAPABILITIES | bad)
    path = tmp_path / "profile.json"
    for invalid in [b'{"secret":1,"secret":2}', b" " * 16385, b"\xff"]:
        path.write_bytes(invalid)
        with pytest.raises(ValidationError, match="Profile|profile") as err:
            load_profile(path)
        assert "secret" not in str(err.value)
    example = Path(__file__).resolve().parents[1] / "examples" / "codex" / "profile.json"
    assert load_profile(example)["delivery"] == "next-turn"


def test_cli_directory_and_status(directory, tmp_path):
    store, worker, reader = directory
    env = {"SWARMARIUM_TOKEN": worker.token, "SWARMARIUM_URL": worker.base_url}
    profile = tmp_path / "worker.json"
    profile.write_text(json.dumps(CAPABILITIES), encoding="utf-8")
    _, status, _ = run_cli_json(["connect"], env=env)
    assert status == {"state": "connected", "actor_id": "worker"}
    _, result, _ = run_cli_json(["announce", "--profile", str(profile)], env=env)
    session = result["session"]
    assert session["member_id"] == "member-worker" and session["capabilities"] == CAPABILITIES
    assert reader.list_sessions() == {"sessions": [session]}
    _, from_cli, _ = run_cli_json(["sessions"], env=env)
    assert from_cli == reader.list_sessions()
    assert reader.withdraw_session(session["session_id"]) == {"withdrawn": False}
    _, withdrawn, _ = run_cli_json(["withdraw", "--session-id", session["session_id"]], env=env)
    assert withdrawn == {"withdrawn": True} and reader.list_sessions() == {"sessions": []}
    store.revoke_access(agent_id="worker")
    denied = run_cli(["connect"], env=env)
    assert denied.returncode == 1 and json.loads(denied.stdout)["state"] == "access_denied"
    assert worker.token not in denied.stdout + denied.stderr


def test_session_api_rejects_ambient_fields_and_unauthenticated_access(directory):
    _, worker, _ = directory
    with pytest.raises(SwarmariumAPIError) as err:
        SwarmariumClient(worker.base_url).list_sessions()
    assert err.value.status_code == 401
    valid = {"session_id": "session", "capabilities": CAPABILITIES}
    with pytest.raises(SwarmariumAPIError) as err:
        worker.publish_session(worker.token, CAPABILITIES)
    assert worker.token not in str(err.value)
    for fields in [{"agent_id": "spoof"}, {"secret": "private"}, {"capabilities": {"secret": "private"}}]:
        with pytest.raises(SwarmariumAPIError) as err:
            worker.request("POST", "/v1/sessions", body=valid | fields)
        assert err.value.status_code in (400, 422)
        assert "private" not in str(err.value)
    assert worker.list_sessions() == {"sessions": []}


def test_connection_probe_is_safe_without_an_authority(monkeypatch):
    client = SwarmariumClient("http://127.0.0.1", "private")
    for code, expected in ((0, "unreachable"), (503, "gateway_error"), (401, "access_denied")):
        def unavailable():
            raise SwarmariumAPIError(code, "CONNECTION_ERROR", "private")
        monkeypatch.setattr(client, "me", unavailable)
        result = client.connection_status()
        assert result["state"] == expected and "private" not in str(result)
    assert SwarmariumClient("http://invalid.invalid", "private").connection_status()["state"] == "unsafe_route"


def test_mcp_discovery_is_read_only_and_rechecks_the_grant(directory):
    pytest.importorskip("mcp")
    from tests.test_mcp import _call, _session

    store, worker, reader = directory
    declared = worker.publish_session("session", CAPABILITIES)["session"]

    async def check():
        async with _session(reader) as session:
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert tools.isdisjoint({"publish_session", "withdraw_session"})
            assert await _call(session, "list_sessions") == {"sessions": [declared]}
            store.revoke_access(agent_id="worker")
            assert await _call(session, "list_sessions") == {"sessions": []}
            store.revoke_access(agent_id="reader")
            assert (await session.call_tool("list_sessions", {})).isError

    asyncio.run(check())
