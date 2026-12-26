"""An offline Codex app-server stand-in, real file tools and native records. No model sends."""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swarm import OrderSpec, _native, sharing
from swarm._shared_codex import SharedCodex
from swarm._shared_files import Folder
from swarm.agents import make_model
from swarm.harness import Job, NotSent, UnsafeInput

# This program is started through the same pipes as the installed app-server. Withhold
# confirmation on request and leave a trace of anything the client actually sent.
PROGRAM = r'''
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
if "generate-json-schema" in sys.argv:
    out = Path(sys.argv[-1]) / "v2"
    out.mkdir()
    for name in ("ThreadStartParams", "ThreadStartResponse"):
        props = {"isolatedDynamicTools": {"type": "boolean"}}
        if (here / "old").exists() and name == "ThreadStartResponse":
            props.clear()
        (out / (name + ".json")).write_text(json.dumps({"properties": props}))
    sys.exit()

assert "SWARM_TOKEN" not in os.environ and "NODE_OPTIONS" not in os.environ
assert "app-server" in sys.argv and "--stdio" in sys.argv
assert "plugins" in sys.argv and "hooks" in sys.argv and "apps" in sys.argv
assert Path.cwd() != here / "project"
def send(**body):
    print(json.dumps(body), flush=True)
def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit()
    with (here / "sent").open("a") as record:
        record.write(line)
    return json.loads(line)

assert read()["method"] == "initialize"
send(id="init", result={})
assert read()["method"] == "initialized"
params = read()["params"]
assert params["isolatedDynamicTools"] is params["ephemeral"] is True
assert params["environments"] == [] and params["model"] == "my-model"
assert params["approvalPolicy"] == "never"
send(id="thread", result={
    "thread": {"id": "Session", "ephemeral": True, "environments": []},
    "approvalPolicy": "never", "model": "my-model",
    "isolatedDynamicTools": not (here / "unconfirmed").exists()})
turn = read()["params"]
assert turn["effort"] == "high" and turn["threadId"] == "Session"
send(id="turn", result={"turn": {"id": "turn1"}})
print("  \t ", flush=True)
send(method="new/notification", params=None)
for kind in ("dynamicToolCall", "newItem"):
    send(method="item/completed", params={"threadId": "Session", "turnId": "turn1",
         "item": {"type": kind}})
for i, (name, args) in enumerate([
    ("read_file", {"path": "inside"}),
    ("read_file", {"path": "../outside"}),
    ("write_file", {"path": "changed", "content": "change"}),
    ("exec_command", {}), ("spawn_agent", {})]):
    send(id=i, method="item/tool/call", params={
        "threadId": "Session", "turnId": "turn1", "tool": name, "arguments": args})
    reply = read()
    assert reply["id"] == i
send(method="item/completed", params={"threadId": "Session", "turnId": "turn1",
     "item": {"type": "agentMessage", "text": " result\r\n"}})
send(method="turn/completed", params={"threadId": "Session",
     "turn": {"id": "turn1", "status": "completed"}})
assert not sys.stdin.read()
'''


class Contributor(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project, self.program = self.root / "project", self.root / "program.exe"
        self.project.mkdir()
        (self.project / "inside").write_text("public")
        (self.root / "outside").write_text("private")
        self.program.write_text(PROGRAM)
        self.program.chmod(0o700)
        self.enterContext(mock.patch.object(_native, "_program",
                                            lambda name: [sys.executable, name]))
        self.options = {"provider": "codex", "cwd": str(self.project), "share": str(self.project),
                        "executable": str(self.program), "state": str(self.root / "state"),
                        "model": "my-model", "effort": "high", "capabilities": [sharing.READ]}

    def job(self):
        return Job("a", OrderSpec("text", "Order with @attachment", needs=(sharing.READ,)))

    def test_only_confirmed_tools_and_no_replay_of_writes(self):
        self.options["capabilities"].append(sharing.WRITE)
        agent = make_model(self.options)
        with mock.patch.dict(os.environ, {"NODE_OPTIONS": "private", "SWARM_TOKEN": "private"}):
            self.assertEqual(agent.run(self.job(), threading.Event()), b" result\r\n")
        sent = (self.root / "sent").read_text()
        self.assertNotIn("private", sent)
        self.assertNotIn("@attachment", sent)
        trace = list(map(json.loads, sent.splitlines()))
        names = {t["name"] for t in trace[2]["params"]["dynamicTools"]}
        self.assertEqual(names, {"list_files", "search_files", "read_file", "write_file", "edit_file"})
        self.assertIn("order.txt", trace[3]["params"]["input"][0]["text"])
        self.assertEqual([x["result"]["success"] for x in trace[4:]], [True, False, True, False, False])
        self.assertEqual((self.project / "changed").read_text(), "change")
        (self.project / "changed").write_text("later")
        events, = (self.root / "state").glob("*/provider/events.jsonl")
        self.assertEqual(_native.session(events.parent), "Session")
        self.assertEqual(agent.recover(self.job()), b" result\r\n")
        self.assertEqual((self.project / "changed").read_text(), "later")
        self.assertEqual((self.root / "sent").read_text(), sent)
        events.with_name("evidence.json").unlink()
        self.assertEqual(agent.recover(self.job()), b" result\r\n")
        original = events.read_bytes()
        self.assertIn(b"item/tool/call", original)
        events.write_bytes(original.replace(b"item/tool/call", b"other/request", 1))
        self.assertIsNone(agent.recover(self.job()))
        self.assertEqual((self.project / "changed").read_text(), "later")
        events.write_bytes(b"\n".join(original.splitlines()[:-1]))
        self.assertIsNone(agent.recover(self.job()))

    def test_read_only_agent_has_no_writes_even_when_called_directly(self):
        agent = make_model(self.options)
        self.assertEqual(agent.run(self.job(), threading.Event()), b" result\r\n")
        trace = list(map(json.loads, (self.root / "sent").read_text().splitlines()))
        names = {t["name"] for t in trace[2]["params"]["dynamicTools"]}
        self.assertEqual(names, {"list_files", "search_files", "read_file"})
        self.assertFalse(trace[6]["result"]["success"])
        self.assertFalse((self.project / "changed").exists())

    def test_unconfirmed_isolation_never_gets_a_prompt(self):
        (self.root / "unconfirmed").touch()
        with self.assertRaisesRegex(NotSent, "sharing_unavailable"):
            make_model(self.options).run(self.job(), threading.Event())
        self.assertNotIn("turn/start", (self.root / "sent").read_text())

    def test_initial_broken_pipe_never_sent_a_turn(self):
        stream = SharedCodex({**self.options, "writes": False}, self.root)
        pipe = mock.Mock()
        pipe.write.side_effect = BrokenPipeError
        with self.assertRaisesRegex(NotSent, "sharing_unavailable"):
            stream.start(pipe, threading.Event())
        self.assertFalse(stream.sent)

    def test_builtin_items_before_and_after_sending_and_on_replay(self):
        (self.root / _native.PROMPT).write_text("prompt")
        thread = json.dumps({"id": "thread", "result": {
            "thread": {"id": "Session", "ephemeral": True, "environments": []},
            "approvalPolicy": "never", "model": "my-model", "isolatedDynamicTools": True
        }}).encode()
        turn = b'{"id":"turn","result":{"turn":{"id":"turn1"}}}'
        for method in ("item/started", "item/completed"):
            for kind in ("commandExecution", "collabAgentToolCall", "subAgentActivity",
                         "fileChange", "webSearch", "mcpToolCall"):
                event = json.dumps({"method": method, "params": {
                    "threadId": "Session", "turnId": "turn1", "item": {"type": kind}
                }}).encode()
                for stage in ("before", "sent", "running", "replay"):
                    with self.subTest(method=method, kind=kind, stage=stage):
                        stream = SharedCodex({**self.options, "thread": None, "writes": False},
                                             self.root)
                        if stage != "replay":
                            stream.start(io.BytesIO(), threading.Event())
                        if stage != "before":
                            stream.hear(thread)
                        if stage in ("running", "replay"):
                            stream.hear(turn)
                        self.assertEqual(stream.sent, stage in ("sent", "running"))
                        with self.assertRaises(NotSent if stage == "before" else _native.NativeError):
                            stream.hear(event)

    def test_stop_during_a_tool_call_never_runs_the_next_tool_or_retries(self):
        self.options["capabilities"].append(sharing.WRITE)
        agent, stop = make_model(self.options), threading.Event()

        def withdraw(*args):
            stop.set()
            return {"success": False, "contentItems": []}

        with mock.patch.object(Folder, "call", side_effect=withdraw) as calls, \
                self.assertRaisesRegex(_native.NativeError, "stopped"):
            agent.run(self.job(), stop)
        calls.assert_called_once()
        self.assertFalse((self.project / "changed").exists())
        self.assertIsNone(agent.recover(self.job()))
        self.assertEqual((self.root / "sent").read_text().count("turn/start"), 1)

    def test_readiness_checks_both_directions_and_rechecks_a_changed_executable(self):
        agent = make_model(self.options)
        self.assertTrue(agent.probe().ready)
        (self.root / "old").touch()
        self.program.write_text(PROGRAM + "\n# replacement\n")
        self.assertFalse(agent.probe().ready)
        with self.assertRaises(NotSent):
            agent.run(self.job(), threading.Event())
        self.assertFalse((self.root / "sent").exists())

    def test_folder_checks_each_call_and_keeps_edits_inside(self):
        tools = Folder(str(self.project), writes=True)
        self.assertEqual(tools.write_file("src/test.py", "a\r\nb\r\n"), "wrote 6 bytes to src/test.py")
        tools.edit_file("src/test.py", "a\nb", "one\ntwo")
        self.assertEqual((self.project / "src/test.py").read_bytes(), b"one\r\ntwo\r\n")
        self.assertIn("src/test.py:2: two", tools.search_files("two", pattern="*.py"))
        self.assertEqual(tools.read_file(str(self.project / "inside")), "public")
        self.assertFalse(tools.call("read_file", {"path": "inside", "limit": 0})["success"])
        self.assertEqual(tools.read_file("inside", limit=5000), "public")
        for path in ("../outside", str(self.root / "outside"), ".codex/config.toml",
                     ".git/config", ".env", ".ssh/id_rsa"):
            with self.subTest(path):
                self.assertFalse(tools.call("write_file", {"path": path, "content": "x"})["success"])
        self.assertEqual((self.root / "outside").read_text(), "private")
        self.assertFalse(tools.call("list_files", {"offset": True})["success"])
        self.assertFalse(tools.call("read_file", {"path": "inside", "cwd": ".."})["success"])
        (self.project / "auth.json").write_text('{"tokens":{"access_token":"private"}}')
        self.assertFalse(tools.call("read_file", {"path": "auth.json"})["success"])
        (self.project / "auth.json").unlink()
        if os.name == "nt":
            for name in ("inside:stream", "nul.txt", ".git./config"):
                self.assertFalse(tools.call("write_file", {"path": name, "content": "x"})["success"])
        link = self.project / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.root), str(link))
        else:
            link.symlink_to(self.root, target_is_directory=True)
        self.assertFalse(tools.call("read_file", {"path": "link/outside"})["success"])
        self.assertFalse(tools.call("write_file", {"path": "link/new", "content": "x"})["success"])
        self.assertNotIn("private", tools.search_files("private"))
        (self.project / "alias").hardlink_to(self.root / "outside")
        self.assertFalse(tools.call("read_file", {"path": "alias"})["success"])

    def test_guarded_files_and_their_hard_links_are_private(self):
        tools = Folder(str(self.project), writes=True)
        (self.project / "ordinary").hardlink_to(self.project / "inside")
        for name in (".git/config", ".codex/config.toml", ".MCP.json", ".env",
                     ".env.local", ".ENV.PRODUCTION.LOCAL", "src/.env.example.local"):
            with self.subTest(name):
                private = self.project / name
                private.parent.mkdir(exist_ok=True)
                private.write_text("hidden")
                alias = self.project / "alias"
                alias.hardlink_to(private)
                for path in (name, "alias"):
                    for tool, args in (("read_file", {}), ("list_files", {}),
                                       ("search_files", {"text": "hidden"}),
                                       ("write_file", {"content": "x"}),
                                       ("edit_file", {"old": "hidden", "new": "x"})):
                        self.assertFalse(tools.call(tool, {"path": path, **args})["success"])
                self.assertEqual(tools.list_files(), "inside\nordinary")
                self.assertEqual(tools.search_files("hidden"), "")
                self.assertEqual(tools.read_file("ordinary"), "public")
                self.assertEqual(private.read_text(), "hidden")
                alias.unlink()
        tools.edit_file("ordinary", "public", "changed")
        self.assertEqual(tools.read_file("inside"), "public")
        self.assertEqual(tools.read_file("ordinary"), "changed")
        for name in (".env.example", ".env.sample", ".env.template", "src/.env.dev.example"):
            tools.write_file(name, "template")
            self.assertIn(name, tools.list_files().splitlines())
            self.assertIn(f"{name}:1: template", tools.search_files("template"))

    def test_missing_paths_and_single_file_patterns(self):
        tools = Folder(str(self.project), writes=True)
        tools.write_file("src/file.txt", "match")
        for name, args in (("list_files", {}), ("search_files", {"text": "match"})):
            with self.subTest(name):
                self.assertFalse(tools.call(name, {**args, "path": "missing"})["success"])
                run = getattr(tools, name)
                self.assertEqual(run(path="src/file.txt", pattern="*.py", **args), "")
                for pattern in ("*.txt", "src/*.txt"):
                    self.assertIn("src/file.txt", run(path="src/file.txt", pattern=pattern, **args))

    def test_one_unusable_name_does_not_hide_other_files(self):
        tools = Folder(str(self.project), writes=False)
        (self.project / "unusable").write_text("public")

        def check(names):
            if "unusable" in names:
                raise UnsafeInput("unusable")

        with mock.patch("swarm._shared_files.check_input_names", check):
            self.assertEqual(tools.list_files(), "inside")
            self.assertEqual(tools.search_files("public"), "inside:1: public")

    def test_provider_homes_service_records_and_extra_settings_are_private(self):
        for key in ("CODEX_HOME", "T3CODE_HOME", "CLAUDE_CONFIG_DIR"):
            with self.subTest(key), mock.patch.dict(os.environ, {key: str(self.project)}):
                self.assertFalse(sharing.scope(self.options))
        for extra in ({"thread": "old"}, {"project": "another"}, {"t3_options": {}},
                      {"capabilities": ["shell"]}, {"provider": "t3"}):
            self.assertFalse(sharing.scope({**self.options, **extra}))
        (self.project / "participant-token").write_text("x" * 44)
        self.assertFalse(sharing.scope(self.options))


if __name__ == "__main__":
    unittest.main()
