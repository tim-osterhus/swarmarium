"""The diagnostic speaks a small, read-only subset of outside-agent MCP."""
from email.message import Message
import json

import pytest

from swarmarium import t3_mcp as t3
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file
from tests.test_t3_evaluation import Server


@pytest.fixture
def wire(tmp_path, monkeypatch):
    root = tmp_path / "local"
    make_private_directory(root)
    path = root / "registration.json"
    cfg = {"port": 60123, "bearer": "synthetic" * 4, "environment": "home", "project": "sandbox"}
    with open_new_private_file(path) as file:
        file.write(json.dumps(cfg).encode())
    server = Server()

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 60123, 8)

        def request(self, verb, endpoint, body, headers):
            assert (verb, endpoint) == ("POST", "/mcp")
            assert headers["Authorization"] == "Bearer " + cfg["bearer"]
            assert cfg["bearer"].encode() not in body
            self.packet = json.loads(body)
            if self.packet["method"] != "initialize":
                assert headers["MCP-Protocol-Version"] == "2025-06-18"
                assert headers["Mcp-Session-Id"] == "isolated"

        def getresponse(self):
            p = self.packet
            self.headers = Message()
            self.headers["Content-Type"] = "application/json"
            self.status = 200
            if p["method"] == "initialize":
                result = {"serverInfo": {"name": "T3 Code"}, "protocolVersion": "2025-06-18",
                          "capabilities": {"tools": {}}}
            elif p["method"] == "notifications/initialized":
                assert "id" not in p
                self.status = 202
                return self
            elif p["method"] == "tools/list":
                schemas = dict.fromkeys(t3._READ, {}) | server.schemas
                result = {"tools": [{"name": k, "inputSchema": v} for k, v in schemas.items()]}
                if server.fault == "truncated":
                    result["nextCursor"] = "more"
                if server.fault == "duplicate":
                    result["tools"].append(result["tools"][0])
            else:
                assert p["method"] == "tools/call"
                params = p["params"]
                answer = server.call(params["name"], **params["arguments"])
                result = {"isError": server.fault == "tool", "structuredContent": answer}
                self.status = {"redirect": 307, "revoked": 401}.get(server.fault, 200)
            self.raw = json.dumps({"jsonrpc": "2.0", "id": p["id"], "result": result}).encode()
            if server.fault == "wrong_id":
                self.raw = self.raw.replace(b'"id": 1', b'"id": 0')
            if server.fault == "malformed":
                self.raw = b'{"id":1,"id":1}'
            return self

        def read(self):
            return b"x" * (2**20 + 1) if server.fault == "large" else self.raw

        def getheader(self, name):
            assert name == "Mcp-Session-Id"
            return "other" if server.fault == "swapped" and self.packet["method"] == "tools/list" else "isolated"

        def close(self):
            pass

    monkeypatch.setattr(t3, "HTTPConnection", Connection)
    return server, path, cfg


def test_loopback_read_only_and_sanitized(wire, capsys):
    server, path, cfg = wire
    assert t3.main(["--registration", str(path)]) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["medium_listed"] and report["idle_contract"] and report["interrupt_by_run"]
    assert not any(report[k] for k in ("steer_by_run", "worker_binding_proven", "live_turns_enabled"))
    assert all(v not in output for v in (cfg["bearer"], cfg["environment"], cfg["project"]))
    client = t3.Outside(cfg["port"], cfg["bearer"])
    for op, data in [
        ("t3_thread_configure", {"threadId": "test", "modelSelection": t3.selection()}),
        ("t3_project_list", {"environmentId": "linked"}),
        ("t3_thread_launch", {}), ("t3_thread_send", {}), ("t3_thread_interrupt", {}),
    ]:
        with pytest.raises(t3.Hold, match="outside_read_only"):
            client.call(op, **data)
    assert [n for n, _ in server.calls] == ["t3_environment_read", "t3_project_list", "orchestrator_capabilities"]


@pytest.mark.parametrize("fault", [
    "truncated", "duplicate", "swapped", "wrong_id", "malformed", "redirect", "revoked", "tool", "large",
])
def test_bad_wire_or_catalog_never_discloses_registration(wire, fault, capsys):
    server, path, cfg = wire
    server.fault = fault
    assert t3.main(["--registration", str(path)]) == 1
    output = capsys.readouterr().out
    assert list(json.loads(output)) == ["held"] and cfg["bearer"] not in output and str(path) not in output
    assert len(server.calls) <= 1

def test_scope_across_project_pages():
    class Projects:
        def call(self, name, **args):
            if name=="t3_environment_read":
                return dict(environmentId="normal",serverVersion="0.1.42")
            if not args.get("cursor"):
                return dict(projects=[dict(id="sibling")],nextCursor="next")
            return dict(projects=[dict(id="target",scripts=["present"],trackedFolders=["existing"],
                                       archivedAt=None,deletedAt=None)], nextCursor=None)
    assert t3.scope(Projects(),"normal","target")=="0.1.42"
