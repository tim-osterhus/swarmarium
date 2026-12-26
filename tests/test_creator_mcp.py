"""The connector's tools and how it starts. The parts that need the optional `mcp` package are
skipped without it. No client, network or model is involved."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from swarm import OrderSpec, creator_mcp, project_port

if __package__:
    from .test_creator_queues import CreatorCase
else:
    from test_creator_queues import CreatorCase

ROOT = Path(__file__).resolve().parent.parent
HAS_MCP = importlib.util.find_spec("mcp") is not None

# Clients rely on these names and arguments. "?" marks an optional one.
ORDER = "project:str work_order_id:str"
EXPECTED = {
    "projects": "", "me": "project:str",
    "create_work_order": "project:str title:str idempotency_key:str description:str? payload:dict?",
    "work_status": ORDER,
    "request_worker": f"{ORDER} expected_version:int builder_id:str model:str idempotency_key:str",
    "launch_status": "project:str launch_id:str",
    "cancel_launch": "project:str launch_id:str idempotency_key:str",
    "project_snapshot": ORDER, "list_attention": ORDER,
    "get_attention": f"{ORDER} reference:dict", "list_activity": f"{ORDER} since:dict?",
    "get_briefing": f"{ORDER} since:dict?", "get_evidence": f"{ORDER} reference:dict",
}
WRITES = {"create_work_order", "request_worker", "cancel_launch"}
OBJECT = {"additionalProperties": True, "type": "object"}


def expected(name: str) -> dict:
    """The full listing of this tool, without its description."""
    properties, required = {}, []
    for argument in EXPECTED[name].split():
        key, kind = argument.rstrip("?").split(":")
        schema = {"str": {"type": "string"}, "int": {"type": "integer"}, "dict": OBJECT}[kind]
        if not argument.endswith("?"):
            required.append(key)
        elif kind == "dict":
            schema = {"anyOf": [OBJECT, {"type": "null"}], "default": None}
        else:
            schema = {**schema, "default": ""}
        properties[key] = {**schema, "title": key.replace("_", " ").title()}
    given = {"properties": properties, "title": f"{name}Arguments", "type": "object"}
    if required:
        given["required"] = required
    answer = {**OBJECT, "title": f"{name}DictOutput"}
    if name == "projects":
        answer = {"properties": {"result": {"items": {"type": "string"}, "title": "Result",
                                            "type": "array"}},
                  "required": ["result"], "title": "projectsOutput", "type": "object"}
    hints = {"readOnlyHint": name not in WRITES, "destructiveHint": name == "cancel_launch",
             "openWorldHint": False}
    if name in WRITES:
        hints["idempotentHint"] = True
    return {"name": name, "inputSchema": given, "outputSchema": answer, "annotations": hints}


class Tools(CreatorCase):
    def test_the_tools_and_their_arguments(self):
        self.assertEqual([tool.__name__ for tool, _ in creator_mcp.TOOLS], list(EXPECTED))
        for tool, hints in creator_mcp.TOOLS:
            with self.subTest(tool.__name__):
                found = " ".join(
                    f"{p.name}:{'dict' if 'dict' in str(p.annotation) else p.annotation.__name__}"
                    + ("" if p.default is p.empty else "?")
                    for p in inspect.signature(tool).parameters.values())
                self.assertEqual(found, EXPECTED[tool.__name__])
                self.assertEqual(hints, expected(tool.__name__)["annotations"])

    @unittest.skipUnless(HAS_MCP, "needs the mcp package")
    def test_the_listed_schemas(self):
        listed = asyncio.run(creator_mcp.server().list_tools())
        self.assertEqual([
            {key: value for key, value in tool.model_dump(mode="json", exclude_none=True).items()
             if key != "description"} for tool in listed], [expected(name) for name in EXPECTED])

    def test_an_order_through_the_tools_as_a_client_sends_it(self):
        self.write({"projects": [{**self.config, "project": "gone", "endpoint": "none",
                                  "expires_at_ms": 1}, self.config]})
        self.assertEqual(creator_mcp.projects(), ["demo"])
        me = creator_mcp.me("demo")
        self.assertEqual((me["queue"], me["identity_scope"], me["dispatch"]["delivery"]),
                         ("production", "shared-connector", "pull"))
        four = {"project": "demo", "title": "Any task", "idempotency_key": "k", "description": "x"}
        made = creator_mcp.create_work_order(**four)
        order = made["work_order_id"]
        self.assertEqual((made["replayed"], made["pickup"]["status"]), (False, "open"))
        self.assertTrue(creator_mcp.create_work_order(**four)["replayed"])
        self.decide(order, b"\xff\x00")
        reference = creator_mcp.get_briefing("demo", order)["evidence_ref"]
        self.assertEqual(creator_mcp.get_evidence("demo", order, reference)["base64"], "/wA=")
        later = creator_mcp.create_work_order(**{
            **four, "idempotency_key": "k2", "description": f"Follow-up to: {order} version 1"})
        self.assertEqual(later["follows"]["work_order_id"], order)

    def test_every_refusal_looks_the_same(self):
        order = self.create()
        seen = set()
        for call in (lambda: creator_mcp.me("other"), lambda: creator_mcp.work_status("demo", "x"),
                     lambda: creator_mcp.get_evidence("demo", order, {}),
                     lambda: creator_mcp.create_work_order("demo", "", "k")):
            with self.assertRaises(creator_mcp.Unavailable) as caught:
                call()
            self.assertIsNone(caught.exception.__cause__)
            seen.add(str(caught.exception))
        self.assertEqual(len(seen), 1)

    def test_no_tool_acts_as_a_person(self):
        # Ana's own creator, bound by hand: its orders would be own work for her worker.
        self.as_("mine").create_order("mine", OrderSpec("text", "Private"))
        self.configure(actor="mine")
        (self.root / "token").write_text(self.tokens["mine"], "ascii")
        before = self.as_("owner").events().cursor
        self.assertEqual(creator_mcp.projects(), [])
        given = {"project": "demo", "work_order_id": "mine", "launch_id": "x", "title": "T",
                 "idempotency_key": "k", "expected_version": 1, "builder_id": "worker",
                 "model": "m", "reference": {}}
        for tool, _ in creator_mcp.TOOLS[1:]:
            with self.subTest(tool.__name__):
                self.calls.clear()
                with self.assertRaises(creator_mcp.Unavailable):
                    tool(**{p.name: given[p.name] for p in inspect.signature(tool).parameters.values()
                            if p.default is p.empty})
                self.assertEqual(self.calls, ["connector_identity"])
        self.assertEqual(self.as_("owner").events().cursor, before)
        self.assertEqual([order.order_id for order in self.as_("owner").orders()], ["mine"])


class Start(CreatorCase):
    def main(self, *args):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            return creator_mcp.main(list(args)), errors.getvalue()

    def test_without_the_package_it_says_what_to_install(self):
        with mock.patch.dict(sys.modules, {"mcp": None, "mcp.server.fastmcp": None}):
            code, said = self.main("--config", str(self.root / "config.json"))
        self.assertEqual(code, 2)
        self.assertIn("creator extra", said)

    def test_a_config_that_cannot_be_used_is_reported_without_its_path(self):
        code, said = self.main("--config", str(self.root / "missing.json"))
        self.assertEqual(code, 2)
        self.assertIn("bad_config", said)
        self.assertNotIn(str(self.root), said)

    def test_importing_it_needs_no_package(self):
        done = subprocess.run(
            [sys.executable, "-B", "-c", "import sys, swarm.creator_mcp; print('mcp' in sys.modules)"],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "False"), done.stderr)

    @unittest.skipUnless(HAS_MCP, "needs the mcp package")
    def test_a_client_over_standard_input_and_output(self):
        def call(number, method, **params):
            return {"jsonrpc": "2.0", "id": number, "method": method, "params": params}

        create = {"project": "demo", "title": "Any task", "idempotency_key": "k",
                  "description": "Do it"}
        with project_port.serve_project(self.hub, self.root / "port"):
            server = subprocess.Popen(
                [sys.executable, "-B", "-m", "swarm.creator_mcp", "--config",
                 str(self.root / "config.json")], cwd=ROOT, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
            try:
                def ask(message):
                    server.stdin.write(json.dumps(message) + "\n")
                    server.stdin.flush()
                    return json.loads(server.stdout.readline())["result"]

                ask(call(1, "initialize", protocolVersion="2025-06-18", capabilities={},
                         clientInfo={"name": "test", "version": "0"}))
                server.stdin.write('{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
                self.assertEqual([t["name"] for t in ask(call(2, "tools/list"))["tools"]],
                                 list(EXPECTED))
                found = ask(call(3, "tools/call", name="me", arguments={"project": "demo"}))
                self.assertEqual(found["structuredContent"]["agents"][0]["agent_id"], "worker")
                made = [ask(call(n, "tools/call", name="create_work_order", arguments=create))
                        ["structuredContent"] for n in (4, 5)]
                self.assertEqual([one["replayed"] for one in made], [False, True])
                refused = ask(call(6, "tools/call", name="me", arguments={"project": "other"}))
                self.assertTrue(refused["isError"])
                # Another token takes effect at once, and a person's own one is of no use.
                self.configure(actor="mine")
                (self.root / "token").write_text(self.tokens["mine"], "ascii")
                self.assertEqual(ask(call(7, "tools/call", name="projects", arguments={}))
                                 ["structuredContent"], {"result": []})
                refused = ask(call(8, "tools/call", name="create_work_order",
                                   arguments={**create, "idempotency_key": "k2"}))
                self.assertTrue(refused["isError"])
                self.assertNotIn("PRIVATE", json.dumps(refused))
            finally:
                server.stdin.close()
                try:
                    server.wait(30)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(30)
                server.stdout.close()
        [order] = self.as_("owner").orders()
        self.assertEqual((order.creator, order.kind), ("client", "text"))


if __name__ == "__main__":
    unittest.main()
