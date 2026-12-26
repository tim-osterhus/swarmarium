"""Jobs through the owner's Codex or Claude Code: what is asked, what counts and what is kept.

REAL: every started process, its files, the ended descendants and the killed caller.
SIMULATED: Codex and Claude Code. A small script plays the events of a real run, whose shapes
follow codex 0.179 and Claude Code 2.1.322. No model is used and nothing is signed in to.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from swarm import _native as native
from swarm.harness import NotSent

ROOT = Path(__file__).resolve().parent.parent
THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a53"
OTHER = "0199a213-0000-7000-8000-000000000000"
MODEL = "claude-opus-5-6"

STUB = r'''
import json, os, subprocess, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text("utf-8"))
(here / "seen.json").write_text(json.dumps({
    "args": sys.argv[1:], "stdin": sys.stdin.buffer.read().hex(), "cwd": os.getcwd(),
    "owner": os.environ.get("OWNER_SETTING")}))
if plan["child"]:
    subprocess.Popen([sys.executable, "-c", plan["child"], str(here / "beat")])
sys.stdout.buffer.write(bytes.fromhex(plan["before"]))
sys.stdout.buffer.flush()
(here / "ready").touch()
time.sleep(plan["seconds"])
sys.stdout.buffer.write(bytes.fromhex(plan["out"]))
sys.stdout.buffer.flush()
sys.stderr.write(plan["err"])
if plan["last"] is not None:
    path = sys.argv[sys.argv.index("--output-last-message") + 1]
    Path(path).write_bytes(plan["last"].encode("utf-8"))
sys.exit(plan["code"])
'''
BEAT = "import sys, time\nwhile True:\n open(sys.argv[1], 'ab').write(b'.')\n time.sleep(0.02)"


def lines(*events):
    return b"".join(event if type(event) is bytes else
                    json.dumps(event, ensure_ascii=False).encode() + b"\n" for event in events)


# --- Codex ---

USAGE = {"input_tokens": 24763, "cached_input_tokens": 24448, "output_tokens": 122,
         "reasoning_output_tokens": 64}


def item(kind, **fields):
    return {"type": "item.completed", "item": {"id": "item_0", "type": kind, **fields}}


def codex(*items, thread=THREAD, end=None):
    return lines({"type": "thread.started", "thread_id": thread}, {"type": "turn.started"}, *items,
                 {"type": "turn.completed", "usage": USAGE} if end is None else end)


def message(text):
    return item("agent_message", text=text)


COMMAND = item("command_execution", command="pytest", aggregated_output="ok\n", exit_code=0,
               status="completed")


# --- Claude Code ---


def init(session=THREAD, model=MODEL, **changes):
    return {"type": "system", "subtype": "init", "cwd": "x", "session_id": session,
            "tools": ["Bash", "Read"], "mcp_servers": [], "model": model,
            "permissionMode": "default", "apiKeySource": "none",
            "claude_code_version": "2.1.322", "uuid": "u", **changes}


def said(*blocks, model=MODEL, parent=None):
    blocks = [{"type": "text", "text": b} if type(b) is str else b for b in blocks]
    return {"type": "assistant", "parent_tool_use_id": parent, "session_id": THREAD,
            "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                        "content": blocks, "stop_reason": None}}


def result(text="", session=THREAD, **changes):
    return {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
            "result": text, "stop_reason": "end_turn", "session_id": session,
            "total_cost_usd": 0.01, "usage": {"input_tokens": 3, "output_tokens": 9},
            "modelUsage": {MODEL: {}, "claude-haiku-5-5": {}}, "permission_denials": [],
            **changes}


TOOL = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "dir"}}
TOOL_RESULT = {"type": "user", "parent_tool_use_id": None, "session_id": THREAD, "message": {
    "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                 "content": "not the answer"}]}}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.job = self.root / "job"
        self.cwd = self.root / "the project"
        self.job.mkdir()
        self.cwd.mkdir()
        self.stub = self.root / "stub.py"
        self.stub.write_text(STUB, "utf-8")
        self.program = [sys.executable, "-B", str(self.stub)]
        self.stop = threading.Event()
        patch = mock.patch.object(native, "_program", lambda executable: list(self.program))
        self.real_program = native._program
        patch.start()
        self.addCleanup(patch.stop)

    def options(self, provider="codex", **changes):
        return {"provider": provider, "executable": sys.executable, "cwd": str(self.cwd),
                **changes}

    def plan(self, out=b"", *, before=b"", err="", exits=0, last=None, seconds=0, child=""):
        (self.root / "plan.json").write_text(json.dumps({
            "out": out.hex(), "before": before.hex(), "err": err, "code": exits, "last": last,
            "seconds": seconds, "child": child}), "utf-8")

    def run_it(self, out, provider="codex", prompt="Do it.", options=None, **plan):
        self.plan(out, **plan)
        self.asked = {**self.options(provider), **(options or {})}
        return native.invoke(self.asked, prompt, self.job, self.stop)

    def fails(self, code, *args, kind=native.NativeError, **kwargs):
        """It ended with this code, and nothing can be recovered from it."""
        with self.assertRaises(kind) as caught:
            self.run_it(*args, **kwargs)
        self.assertEqual(str(caught.exception), code)
        self.assertEqual(self.evidence()["state"], code)
        self.assertIsNone(native.recover(self.asked, self.job))
        self.fresh()

    def fresh(self):
        self.job = self.root / f"job-{len(list(self.root.iterdir()))}-{time.monotonic_ns()}"
        self.job.mkdir()

    def seen(self):
        return json.loads((self.root / "seen.json").read_text("utf-8"))

    def evidence(self):
        return json.loads((self.job / native.EVIDENCE).read_bytes())

    def wait_for(self, path):
        for _ in range(1000):
            if path.exists():
                return
            time.sleep(0.01)
        self.fail(f"{path.name} did not appear")


class CodexTest(Case):
    def test_an_ordinary_run_returns_the_last_message_exactly(self):
        answer = "\n  Größe: 5 → 6 \u2028\n```\r\ncode\r\n```\n\n"
        prompt = "Zeile 1\r\nZeile 2 & \"%PATH%\" $(x) ü\n"
        out = codex(message("I will look first."), COMMAND, message(answer))
        with mock.patch.dict(os.environ, {"OWNER_SETTING": "kept"}):
            self.assertEqual(self.run_it(out, prompt=prompt, last=answer), answer.encode())
        seen = self.seen()
        self.assertEqual(seen["args"], ["exec", "--json", "--output-last-message",
                                        str(self.job / native.LAST), "-"])
        self.assertEqual(bytes.fromhex(seen["stdin"]), prompt.encode())
        self.assertEqual((Path(seen["cwd"]), seen["owner"]), (self.cwd, "kept"))
        evidence = self.evidence()
        self.assertEqual((evidence["state"], evidence["exit_code"], evidence["session"],
                          evidence["usage"]), ("completed", 0, THREAD, USAGE))
        # Codex does not report these, and a request is not evidence.
        self.assertEqual((evidence["model"], evidence["effort"]), (None, None))
        self.assertEqual(native.recover(self.asked, self.job), answer.encode())

    def test_choices_and_an_existing_session_are_passed_on(self):
        chosen = {"model": "gpt-example", "effort": "high", "thread": THREAD}
        self.assertEqual(self.run_it(codex(message("Done.")), options=chosen), b"Done.")
        self.assertEqual(self.seen()["args"], [
            "exec", "resume", "--json", "--output-last-message", str(self.job / native.LAST),
            "--model", "gpt-example", "--config", 'model_reasoning_effort="high"', THREAD, "-"])
        request = json.loads((self.job / native.REQUEST).read_bytes())
        self.assertEqual({name: request[name] for name in chosen}, chosen)

    def test_another_session_than_the_one_asked_for_is_stopped(self):
        self.plan(codex(message("Done.")), seconds=60,
                  before=lines({"type": "thread.started", "thread_id": OTHER}))
        began = time.monotonic()
        with self.assertRaisesRegex(native.NativeError, "other_session"):
            native.invoke(self.options(thread=THREAD), "Do it.", self.job, self.stop)
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual(self.evidence()["state"], "other_session")
        self.assertTrue(native._abandoned(self.job / native.EVENTS))  # nobody can still write

    def test_the_programs_own_choice_of_last_message_counts(self):
        out = codex(message("The answer.\n"), COMMAND, message("A closing remark."))
        self.assertEqual(self.run_it(out, last="The answer."), b"The answer.\n")
        self.fresh()
        self.assertEqual(self.run_it(codex(COMMAND), last="Not in the events."),
                         b"Not in the events.")

    def test_a_completed_turn_without_a_message_is_empty(self):
        self.assertEqual(self.run_it(codex(COMMAND), last=""), b"")
        self.assertEqual(native.recover(self.asked, self.job), b"")

    def test_messages_and_tools_prove_nothing_without_a_completed_turn(self):
        started = codex(message("Looks done."), COMMAND, end=b"")
        self.fails("incomplete", started, last="Looks done.")
        self.fails("incomplete", started + b'{"type":"turn.compl', last="Looks done.")
        self.fails("incomplete", b"", last="Looks done.")
        failed = {"type": "turn.failed", "error": {"message": "usage limit"}}
        self.fails("provider_error", codex(message("Looks done."), end=failed), exits=1)
        self.fails("program_failed", codex(message("Done.")), exits=1)
        self.fails("no_session", lines({"type": "turn.completed"}))

    def test_passing_errors_and_unknown_output_do_not_matter(self):
        out = codex(b"a plain warning\n", {"type": "error", "message": "Reconnecting... 1/5"},
                    b"[1]\n", {"type": "new.event"}, item("error", message="deprecated: x"),
                    item("agent_message"), b"\xff\n", message("Done."))
        self.assertEqual(self.run_it(out), b"Done.")

    def test_a_reroute_is_recorded_and_refused_when_the_model_was_named(self):
        notice = item("error", message="model rerouted: gpt-a -> gpt-b (HighRisk)")
        self.assertEqual(self.run_it(codex(notice, message("Done."))), b"Done.")
        self.assertEqual(self.evidence()["model"], "gpt-b")
        self.fresh()
        self.fails("other_model", codex(notice, message("Done.")), options={"model": "gpt-a"})

    def test_its_refusal_of_the_folder_is_proof_that_nothing_was_sent(self):
        refusal = "Reading prompt from stdin...\n" + native._CODEX_REFUSAL + "\n"
        self.fails("codex_needs_git_repository", b"", kind=NotSent, err=refusal, exits=1)
        self.fails("program_failed", b"", err=refusal + "more\n", exits=1)
        self.fails("program_failed", codex(end=b""), err=refusal, exits=1)

    def test_text_that_is_not_unicode_is_not_changed_silently(self):
        self.fails("not_text", codex(b'{"type":"item.completed","item":{"type":"agent_message",'
                                     b'"text":"\\ud800"}}\n'))


class ClaudeTest(Case):
    def test_an_ordinary_run_returns_the_final_message_untrimmed(self):
        answer = "\nThe *answer*: ü\n"
        out = lines(
            {"type": "system", "subtype": "hook_started", "session_id": OTHER}, init(),
            {"type": "rate_limit_event", "session_id": THREAD, "rate_limit_info": {}},
            said({"type": "thinking", "thinking": "", "signature": "x"}), said("I will look."),
            said(TOOL), TOOL_RESULT, said("From a helper.", parent="toolu_1"), said(answer),
            result(answer.strip(), permission_denials=[{"tool_name": "Write"}]))
        self.assertEqual(self.run_it(out, "claude"), answer.encode())
        self.assertEqual(self.seen()["args"],
                         ["--print", "--output-format", "stream-json", "--verbose"])
        self.assertEqual(bytes.fromhex(self.seen()["stdin"]), b"Do it.")
        evidence = self.evidence()
        self.assertEqual(
            (evidence["session"], evidence["model"], evidence["models"], evidence["version"],
             evidence["permission_mode"], evidence["denied_tools"], evidence["effort"]),
            (THREAD, MODEL, ["claude-haiku-5-5", MODEL], "2.1.322", "default", ["Write"], None))
        self.assertEqual(native.recover(self.asked, self.job), answer.encode())

    def test_choices_and_an_existing_session_are_passed_on(self):
        chosen = {"model": "opus", "effort": "xhigh", "thread": THREAD}
        out = lines(init(model="claude-opus-5-6[1m]", effort="xhigh"), said("Hi"), result("Hi"))
        self.assertEqual(self.run_it(out, "claude", options=chosen), b"Hi")
        self.assertEqual(self.seen()["args"][4:], ["--model", "opus", "--effort", "xhigh",
                                                   "--resume", THREAD])
        self.assertEqual(self.evidence()["effort"], "xhigh")

    def test_another_session_model_or_effort_is_not_taken(self):
        good = said("Hi"), result("Hi")
        self.fails("other_session", lines(init(OTHER), *good), "claude",
                   options={"thread": THREAD})
        self.fails("other_session", lines(init(), said("Hi"), result("Hi", OTHER)), "claude")
        self.fails("other_model", lines(init(), *good), "claude",
                   options={"model": "claude-opus-5-5"})
        self.fails("other_effort", lines(init(effort="high"), *good), "claude",
                   options={"effort": "max"})

    def test_a_fallback_is_recorded_and_refused_when_the_model_was_named(self):
        switch = {"type": "system", "subtype": "model_fallback", "trigger": "overloaded",
                  "original_model": MODEL, "fallback_model": "claude-sonnet-5-5"}
        out = lines(init(), switch, said("Hi", model="claude-sonnet-5-5"), result("Hi"))
        self.assertEqual(self.run_it(out, "claude"), b"Hi")
        self.assertEqual(self.evidence()["model"], "claude-sonnet-5-5")
        self.assertEqual(self.evidence()["fallbacks"][0]["trigger"], "overloaded")
        for model in (MODEL, "opus"):
            self.fresh()
            self.fails("other_model", out, "claude", options={"model": model})

    def test_only_different_models_differ(self):
        for one, other in (("claude-opus-5-6[1m]", MODEL), ("opus", "claude-sonnet-5-5"),
                           ("claude-sonnet-4-0", "claude-sonnet-4-20250514"), (None, MODEL),
                           ("us.anthropic.claude-opus-4-5-20251101-v1:0", "claude-opus-4-5"),
                           ("claude-3-5-haiku-latest", "claude-3-5-haiku-20241022")):
            with self.subTest(one):
                self.assertFalse(native._differ(one, other))
        for other in ("claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-6"):
            self.assertTrue(native._differ(MODEL, other))

    def test_the_last_of_several_results_counts(self):
        first = init(), said("Waiting."), result("Waiting.")
        last = init(), said("All done."), result("All done.")
        self.assertEqual(self.run_it(lines(*first, *last), "claude"), b"All done.")
        self.fresh()
        self.fails("incomplete", lines(*first, init(), said("Not yet")), "claude")
        failed = result("API Error", is_error=True)
        self.fails("provider_error", lines(*first, init(), failed), "claude", exits=1)

    def test_an_unfinished_answer_is_not_a_result(self):
        self.fails("incomplete", lines(init(), said("Hi")), "claude")
        for changes in ({"stop_reason": "max_tokens"}, {"stop_reason": "refusal"},
                        {"stopped_by_permission_check": True}, {"deferred_tool_use": {"id": "x"}}):
            with self.subTest(changes):
                self.fails("incomplete", lines(init(), said("Hi"), result("Hi", **changes)),
                           "claude")
        ended = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                 "session_id": THREAD, "num_turns": 0, "errors": ["No conversation found"]}
        self.fails("provider_error", lines(ended), "claude", exits=1)


class SharingTest(Case):
    OUT = lines(init(), said("Hi"), result("Hi"))

    def sharing(self, configure):
        module = types.ModuleType("swarm.sharing")
        module.configure = configure
        module.ENVIRONMENT = {"OWNER_SETTING": "shared"}
        return mock.patch.dict(sys.modules, {"swarm.sharing": module})

    def test_the_limits_are_added_only_when_sharing_was_asked_for(self):
        given = []

        def configure(options):
            given.append(options)
            return ["--limit", "x"]

        with self.sharing(configure), mock.patch.dict(os.environ, {"OWNER_SETTING": "personal"}):
            self.run_it(self.OUT, "claude")
            self.assertEqual(self.seen()["owner"], "personal")
            self.assertEqual((given, self.seen()["args"][-1]), ([], "--verbose"))
            self.fresh()
            self.run_it(self.OUT, "claude", options={"share": str(self.cwd)})
            self.assertEqual(self.seen()["owner"], "shared")
            self.assertEqual(os.environ["OWNER_SETTING"], "personal")
            self.assertEqual((given, self.seen()["args"][-2:]), ([self.asked], ["--limit", "x"]))

    def test_nothing_starts_when_the_limits_are_not_certain(self):
        def broken(options):
            raise ValueError("SIMULATED")

        share = {"share": str(self.cwd)}
        for configure in (broken, lambda options: [], lambda options: None, lambda options: [1]):
            with self.sharing(configure), self.assertRaisesRegex(NotSent, "sharing_unavailable"):
                self.run_it(self.OUT, "claude", options=share)
        with mock.patch.dict(sys.modules, {"swarm.sharing": None}), \
                self.assertRaisesRegex(NotSent, "sharing_unavailable"):
            self.run_it(self.OUT, "claude", options=share)
        with self.sharing(lambda options: ["--limit"]), \
                self.assertRaisesRegex(NotSent, "sharing_unavailable"):
            self.run_it(codex(message("Hi")), options=share)
        self.assertFalse((self.root / "seen.json").exists())


class SendingTest(Case):
    def test_what_cannot_be_sent_is_refused_before_anything_starts(self):
        for code, changes in (
                ("unknown_provider", {"provider": "other"}), ("invalid_model", {"model": ""}),
                ("invalid_model", {"model": "--yolo"}), ("invalid_effort", {"effort": 3}),
                ("invalid_thread", {"thread": "--last"}), ("invalid_thread", {"thread": "a\nb"}),
                ("invalid_cwd", {"cwd": "."}), ("invalid_cwd", {"cwd": str(self.root / "no")}),
                ("invalid_executable", {"executable": "codex"})):
            with self.subTest(changes), self.assertRaisesRegex(NotSent, code):
                self.run_it(b"", options=changes)
        for code, prompt in (("empty_prompt", " \n"), ("invalid_prompt", "\ud800")):
            with self.assertRaisesRegex(NotSent, code):
                self.run_it(b"", prompt=prompt)
        self.stop.set()
        with self.assertRaisesRegex(NotSent, "stopped"):
            self.run_it(b"")
        self.assertEqual(list(self.job.iterdir()), [])

    def test_a_program_that_does_not_start_leaves_no_record(self):
        self.program = [str(self.cwd / "missing.exe")]
        with self.assertRaisesRegex(NotSent, "not_started"):
            self.run_it(b"")
        self.assertEqual(list(self.job.iterdir()), [])

    def test_one_folder_sends_at_most_once(self):
        self.run_it(codex(message("Done.")))
        (self.root / "seen.json").unlink()
        for changes in ({}, {"model": ""}):  # not even a refusal may claim it was not sent
            with self.assertRaisesRegex(native.NativeError, "already_started"):
                native.invoke(self.options(**changes), "Do it.", self.job, self.stop)
        self.assertFalse((self.root / "seen.json").exists())

    def test_a_stop_ends_the_program_and_what_it_started(self):
        self.plan(codex(message("Done.")), seconds=60, child=BEAT)
        beat, caught = self.root / "beat", []

        def work():
            try:
                native.invoke(self.options(), "Do it.", self.job, self.stop)
            except native.NativeError as exc:
                caught.append(exc.code)

        thread = threading.Thread(target=work)
        thread.start()
        self.wait_for(beat)
        self.stop.set()
        thread.join(30)
        self.assertEqual(caught, ["stopped"])
        self.assertEqual(self.evidence()["state"], "stopped")
        size = beat.stat().st_size
        time.sleep(0.3)
        self.assertEqual(beat.stat().st_size, size)
        self.assertIsNone(native.recover(self.options(), self.job))

    @unittest.skipUnless(os.name == "nt", "npm writes these on Windows")
    def test_a_command_file_from_npm_is_replaced_by_its_program(self):
        shim, package = self.root / "x.cmd", self.root / "node_modules" / "x"
        package.mkdir(parents=True)
        (package / "x.exe").touch()
        (package / "x.js").touch()
        (self.root / "node.exe").touch()
        shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\x\\x.exe"   %*\r\n')
        self.assertEqual(self.real_program(str(shim)), [str(package / "x.exe")])
        shim.write_text('IF EXIST "%dp0%\\node.exe" (\r\n'
                        '"%_prog%"  "%dp0%\\node_modules\\x\\x.js" %*')
        self.assertEqual(self.real_program(str(shim)),
                         [str(self.root / "node.exe"), str(package / "x.js")])
        for text in ("@codex %*", '"%dp0%\\node_modules\\x\\gone.exe" %*'):
            shim.write_text(text)
            with self.assertRaisesRegex(NotSent, "unsupported_command_file"):
                self.real_program(str(shim))


class RecoverTest(Case):
    def files(self):
        return {path.name: path.read_bytes() for path in self.job.iterdir()}

    def test_only_the_same_request_with_an_intact_record_is_recovered(self):
        chosen = {"model": "gpt-example", "thread": THREAD}
        self.run_it(codex(message("Done.")), last="Done.", options=chosen)
        before = self.files()
        self.assertEqual(native.recover(self.asked, self.job), b"Done.")
        for changes in ({"provider": "claude"}, {"model": "other"}, {"thread": OTHER},
                        {"cwd": str(self.root)}, {"effort": "low"}, {"share": "x"}):
            with self.subTest(changes):
                self.assertIsNone(native.recover({**self.asked, **changes}, self.job))
        self.assertEqual(self.files(), before)
        for name in (native.REQUEST, native.PROMPT, native.EVENTS, native.LAST, native.EVIDENCE):
            with self.subTest(name):
                (self.job / name).write_bytes(b"changed")
                self.assertIsNone(native.recover(self.asked, self.job))
                (self.job / name).write_bytes(before[name])
        self.assertEqual(native.recover(self.asked, self.job), b"Done.")
        self.assertIsNone(native.recover(self.asked, self.root / "never"))

    def test_a_run_outlives_its_caller_and_is_taken_only_once_it_has_ended(self):
        """The caller is killed while the program works. The program is not stopped by that."""
        for provider, before, out in (
                ("codex", codex(message("Early.")), codex(message("Done."))),
                ("claude", lines(init(), said("Early."), result("Early.")),
                 lines(init(), said("Done."), result("Done.")))):
            with self.subTest(provider):
                self.fresh()
                (self.root / "ready").unlink(missing_ok=True)
                self.plan(out, before=before, seconds=3)
                options = self.options(provider)
                code = ("import json, sys, threading; from pathlib import Path\n"
                        "from swarm import _native as n\n"
                        "options, program, job = json.loads(sys.argv[1])\n"
                        "n._program = lambda executable: program\n"
                        "n.invoke(options, 'Do it.', Path(job), threading.Event())")
                caller = subprocess.Popen(
                    [sys.executable, "-B", "-c", code,
                     json.dumps([options, self.program, str(self.job)])], cwd=ROOT)
                self.wait_for(self.root / "ready")
                caller.kill()
                caller.wait()
                # There is a completed turn already, but the program can still add to it.
                self.assertIsNone(native.recover(options, self.job))
                with self.assertRaises(native.NativeRunning):
                    native.recover(options, self.job, report_running=True)
                answer, deadline = None, time.monotonic() + 30
                while answer is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                    answer = native.recover(options, self.job)
                self.assertEqual(answer, b"Done.")
                self.assertFalse((self.job / native.EVIDENCE).exists())

    def test_a_program_that_died_with_its_caller_proves_nothing(self):
        self.run_it(codex(message("Done.")))
        (self.job / native.EVIDENCE).unlink()
        self.assertEqual(native.recover(self.asked, self.job), b"Done.")
        (self.job / native.EVENTS).write_bytes(codex(message("Done."), end=b""))
        self.assertIsNone(native.recover(self.asked, self.job))
        (self.job / native.EVENTS).unlink()
        self.assertIsNone(native.recover(self.asked, self.job, report_running=True))


if __name__ == "__main__":
    unittest.main()
