"""The T3 adapter against a stand-in for the `t3` command. T3 itself is never contacted."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import _t3
from swarm._t3 import T3Error, T3NotSent, invoke, ready, recover

PROJECT = "11111111-2222-3333-4444-555555555555"
THREAD = "thread:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
# The form T3 gives the thread of a delegated task
CHILD = ("thread:delegated-task:command%3Amcp%3Adelegate-task%3Aaaaaaaaa-bbbb-cccc-dddd-"
         "eeeeeeeeeeee%3Atoolu_01AbCdEfGh")

# Prints what world.json says, after noting how it was called.
STUB = r'''
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
verb = args[1]
sent = sys.stdin.buffer.read() if args[-1] == "-" else None
with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd(),
                          "sent": None if sent is None else sent.decode("utf-8")}) + "\n")
with open(os.path.join(here, "world.json"), encoding="utf-8") as file:
    world = json.load(file)
answer = world.get(verb, {})
time.sleep(answer.get("sleep", 0))
sys.stderr.write(answer.get("errors", ""))
sys.stdout.buffer.write(answer.get("raw", json.dumps(answer.get("json"))).encode("utf-8"))
if "late" in answer:
    sys.stdout.flush(); time.sleep(answer["late"])
    open(os.path.join(here, "survived"), "w").close()
sys.exit(answer.get("code", 0))
'''


def done(reply="All done", **changes):
    return {"json": {"threadId": THREAD, "runId": "run:new", "status": "completed",
                     "reply": reply, "error": None, **changes}}


def state(messages=(), **changes):
    return {"json": {"messages": list(messages), "error": None, "thread": {
        "threadId": THREAD, "projectId": PROJECT, "title": "Mine", "status": "completed",
        "latestRunId": "run:old", "activeRunId": None, "providerInstanceId": "codex",
        "model": "some-model", "pendingRequestCount": 0, "archived": False, **changes}}}


def said(role, text, run="run:new"):
    return {"role": role, "runId": run, "text": text}


class T3Test(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, T3CODE_HOME=str(self.root / "T3 home")))
        self.bin = self.root / "a bin & 5% %PATH% more"  # the shell must not read this
        self.bin.mkdir()
        (self.bin / "stub.py").write_text(STUB, encoding="utf-8")
        if sys.platform == "win32":
            self.command = self.bin / "t3.cmd"
            self.command.write_text(  # the shape of the launcher that T3 Code installs
                "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
                'set "T3CODE_DESKTOP_CLI_LAUNCHER=1"\r\n'
                f'if exist "{sys.executable}" goto run\r\nexit /b 127\r\n:run\r\n'
                f'"{sys.executable}" -B "%~dp0stub.py" %*\r\n'
                'set "t3_exit=%ERRORLEVEL%"\r\nexit /b %t3_exit%\r\n', encoding="ascii")
        else:
            self.command = self.bin / "t3"
            self.command.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" -B "$(dirname "$0")/stub.py" "$@"\n')
            self.command.chmod(0o755)
        self.job = self.root / "job"
        self.stop = threading.Event()
        self.new = {"provider": "t3", "executable": str(self.command), "cwd": str(self.root),
                    "project": PROJECT}
        self.old = {**self.new, "thread": THREAD}

    def world(self, **answers):
        (self.bin / "world.json").write_text(json.dumps(answers), encoding="utf-8")

    def calls(self, verb=None):
        path = self.bin / "calls.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        calls = [json.loads(line) for line in lines]
        return [call for call in calls if verb in (None, call["args"][1])]

    def fail(self, error, options, prompt="Do it"):
        with self.assertRaises(error) as caught:
            invoke(options, prompt, self.job, self.stop)
        self.assertIs(type(caught.exception), error)
        return str(caught.exception)

    # Sending

    def test_a_new_thread_inherits_what_was_not_chosen(self):
        self.world(start=done("Reply é\r\n  \"quoted\" \n"))
        prompt = "  Zeile é \"&|%PATH%^!\r\n-- $(x) `y`\n"
        self.assertEqual(invoke(self.new, prompt, self.job, self.stop),
                         "Reply é\r\n  \"quoted\" \n".encode())
        [call] = self.calls()
        self.assertEqual(call["sent"], prompt)
        self.assertEqual(Path(call["cwd"]), self.root)
        title = call["args"][5]
        self.assertRegex(title, r"^Swarm job [0-9a-f]{16}$")
        self.assertEqual(call["args"],
                         ["thread", "start", "--wait", "--json", "--title", title, PROJECT, "-"])

    def test_choices_for_a_new_thread(self):
        self.world(start=done())
        options = {**self.new, "project": str(self.root), "provider_instance": "codex_work",
                   "model": "m & echo x", "effort": "high", "t3_options": {"fast": True, "a": "b c"}}
        invoke(options, "Do it", self.job, self.stop)
        self.assertEqual(self.calls()[0]["args"][6:], [
            "--provider", "codex_work", "--model", "m & echo x", "--option", "fast=true",
            "--option", "a=b c", "--option", "reasoningEffort=high", str(self.root), "-"])

    def test_effort_is_named_for_the_provider(self):
        self.assertEqual(_t3._effort_option("claudeAgent"), "effort")
        with self.assertRaises(T3NotSent):
            _t3._effort_option("cursor")

    def test_no_project_means_the_working_folder(self):
        self.world(start=done())
        invoke({**self.new, "project": None}, "Do it", self.job, self.stop)
        self.assertEqual(self.calls()[0]["args"][-2], str(self.root))

    def test_an_existing_thread_is_looked_at_and_keeps_its_settings(self):
        self.world(show=state(), send=done())
        options = {**self.old, "provider_instance": "codex", "model": "some-model"}
        self.assertEqual(invoke(options, "Do it", self.job, self.stop), b"All done")
        self.assertEqual([call["args"] for call in self.calls()], [
            ["thread", "show", "--json", "--messages", "0", THREAD],
            ["thread", "send", "--wait", "--json", THREAD, "-"]])

    def test_options_can_be_validated_without_t3_or_the_disk(self):
        both = {"provider_instance": "codex", "model": "m"}
        gone = str(self.root / "gone")
        for options in (
                {}, {"provider": "t3", "cwd": gone}, {"project": gone}, {"project": PROJECT},
                {"executable": "t3"}, {**both, "effort": "high", "t3_options": {"fast": True}},
                {"thread": CHILD}, {"thread": CHILD, "model": "m"}):
            with self.subTest(options=options), mock.patch.object(_t3, "_Child") as child:
                self.assertIsNone(_t3.validate_options(options))
                child.assert_not_called()
        for options in (
                {"provider": "codex"}, {"cwd": "."}, {"cwd": 1}, {"project": "My project"},
                {"model": "m"}, {"provider_instance": "codex"}, {"effort": "high"},
                {"t3_options": {"a": "b"}}, {"t3_options": "a=b"}, {**both, "t3_options": {"a": 1}},
                {**both, "provider_instance": "cursor", "effort": "high"},
                {**both, "effort": "low", "t3_options": {"reasoningEffort": "high"}},
                {"thread": CHILD, "effort": "high"}, {"thread": CHILD, "t3_options": {"a": "b"}},
                {"thread": ""}, {"thread": "--json"}):
            with self.subTest(options=options), self.assertRaises(T3NotSent):
                _t3.validate_options(options)

    def test_bad_options_send_nothing(self):
        self.world(start=done(), show=state(), send=done())
        both = {"provider_instance": "codex", "model": "m"}
        for options in (
                {**self.new, "provider": "other"}, {**self.new, "executable": "t3"},
                {**self.new, "executable": str(self.root / "gone.cmd")},
                {**self.new, "cwd": "."}, {**self.new, "project": "My project"},
                {**self.new, "project": str(self.root / "gone")}, {**self.new, "project": "--json"},
                {**self.new, "model": "m"}, {**self.new, "effort": "high"},
                {**self.new, "t3_options": {"a": "b"}}, {**self.new, **both, "model": "m\nn"},
                {**self.new, **both, "t3_options": {"a=b": "c"}},
                {**self.new, **both, "t3_options": {"a": None}},
                {**self.new, **both, "effort": "low", "t3_options": {"reasoningEffort": "high"}},
                {**self.old, "effort": "high"}, {**self.old, "t3_options": {"a": "b"}},
                {**self.old, "thread": ""}):
            with self.subTest(options=options):
                self.fail(T3NotSent, options)
                self.assertFalse(ready(options))
        for prompt in ("", " \n", "x" * (_t3.MAX_PROMPT + 1), "\ud800"):
            self.fail(T3NotSent, self.new, prompt)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.job / _t3.INTENT).exists())

    @unittest.skipUnless(sys.platform == "win32", "cmd.exe")
    def test_text_that_cmd_would_change_is_refused_before_sending(self):
        self.world(start=done())
        for model in ('a" & echo b', '%3A" & echo b'):
            self.fail(T3NotSent, {**self.new, "provider_instance": "codex", "model": model})
            self.assertFalse(ready({**self.old, "thread": model}))
        self.assertEqual(self.calls(), [])
        self.assertEqual(list(self.job.iterdir()), [])  # so it can be corrected and sent

    def test_a_thread_id_with_percent_signs_arrives_unchanged(self):
        # Variables that a shell would find in the id, one of them with a command in it
        trap = {"3Amcp": f'" & echo x> "{self.root / "ran"}" & "', "3Adelegate-task": "changed"}
        with mock.patch.dict(os.environ, trap):
            self.world(show=state(threadId=CHILD), send=done(threadId=CHILD))
            options = {**self.old, "thread": CHILD}
            self.assertTrue(ready(options))
            self.assertEqual(invoke(options, "Do it", self.job, self.stop), b"All done")
            (self.job / _t3.OUTPUT).unlink()  # so that `recover` asks for the thread
            self.world(show=state([said("user", "Do it"), said("assistant", "Final")],
                                  threadId=CHILD, latestRunId="run:new"))
            self.assertEqual(recover(options, self.job), b"Final")
        look = ["thread", "show", "--json", "--messages"]
        self.assertEqual([call["args"] for call in self.calls()], [
            [*look, "0", CHILD], [*look, "0", CHILD],
            ["thread", "send", "--wait", "--json", CHILD, "-"],
            [*look, str(_t3.RECENT_MESSAGES), CHILD]])
        self.assertFalse((self.root / "ran").exists())

    def test_text_that_means_something_to_a_shell_arrives_unchanged(self):
        texts = ["%", "%%", "100%", "%PATH%", "%%PATH%%", "^%PATH^%", "%PATH:~0,5%", "%*", "%1",
                 "%~dp0", "%SWARM_PERCENT%", "!PATH!", "%3A & echo x> ran", "a|b<c>d^e(f)", "%3A\\",
                 "é%3A"]
        self.world(start=done())
        invoke({**self.new, "provider_instance": "codex", "model": CHILD,
                "t3_options": {f"o{i}": text for i, text in enumerate(texts)}},
               "Do it", self.job, self.stop)
        [call] = self.calls()
        self.assertEqual(call["args"][9], CHILD)
        self.assertEqual(call["args"][11:-2:2], [f"o{i}={text}" for i, text in enumerate(texts)])
        self.assertFalse((self.root / "ran").exists())

    # Availability

    def test_ready_only_when_nothing_is_disturbed(self):
        self.world(show=state())
        self.assertTrue(ready(self.old))
        for change in (
                {"status": "running"}, {"status": "waiting"}, {"status": "new word"},
                {"activeRunId": "run:x"}, {"pendingRequestCount": 1}, {"pendingRequestCount": None},
                {"pendingBackgroundTasks": [{"taskId": "x"}]}, {"blockedOnThreadWait": True},
                {"archived": True}, {"archived": None}, {"readOnly": True},
                {"projectId": "other"}, {"threadId": "other"}):
            with self.subTest(change=change):
                self.world(show=state(**change), send=done())
                self.assertFalse(ready(self.old))
                self.fail(T3NotSent, self.old)
        for option in ({"model": "another"}, {"provider_instance": "another"}):
            self.world(show=state())
            self.assertFalse(ready({**self.old, **option}))
        for answer in ({"code": 1, "errors": "down"}, {"raw": "no"}, {"json": []}):
            self.world(show=answer)
            self.assertFalse(ready(self.old))
        self.assertEqual({call["args"][1] for call in self.calls()}, {"show"})

    def test_ready_for_a_new_thread_does_not_run_the_command(self):
        self.assertTrue(ready(self.new))
        self.assertEqual(self.calls(), [])

    def test_a_command_that_does_not_answer_is_ended(self):
        self.world(show={"sleep": 60})
        with mock.patch.object(_t3, "QUERY_SECONDS", 0.5):
            started = time.monotonic()
            self.assertFalse(ready(self.old))
        self.assertLess(time.monotonic() - started, 15)

    # Outcomes that are not a reply

    def test_no_reply_is_an_error_and_is_never_sent_again(self):
        for answer in (done(None, status="failed") | {"code": 1},
                       done(None, status="waiting") | {"code": 2}, done(None),
                       done() | {"code": 1}, done(runId=None),
                       {"raw": '{"threadId": "x"'}, {"json": []}, {"code": 1, "errors": "secret"}):
            with self.subTest(answer=answer):
                before = len(self.calls("start"))
                self.job = self.root / f"job{before}"
                self.world(start=answer, list={"json": []}, show=state())
                self.assertNotIn("secret", self.fail(T3Error, self.new))
                self.assertIn("already", self.fail(T3Error, self.new))
                self.assertEqual(len(self.calls("start")), before + 1)

    def test_an_answer_about_something_else_is_refused(self):
        for change in ({"threadId": "thread:other"}, {"runId": "run:old"}):
            self.job = self.root / next(iter(change))
            self.world(show=state(), send=done(**change))
            self.fail(T3Error, self.old)
            self.assertIsNone(recover(self.old, self.job))

    def test_stop_ends_the_command_and_its_child(self):
        self.world(start={**done(), "raw": "", "late": 4})
        threading.Timer(1.5, self.stop.set).start()
        started = time.monotonic()
        self.fail(T3Error, self.new)
        self.assertLess(time.monotonic() - started, 4)
        time.sleep(4)
        self.assertEqual(len(self.calls("start")), 1)
        self.assertFalse((self.bin / "survived").exists())

    def test_stopped_before_sending(self):
        self.stop.set()
        self.fail(T3NotSent, self.new)
        self.assertEqual(self.calls(), [])

    def test_a_command_that_cannot_start_can_be_tried_again(self):
        self.world(start=done())
        with mock.patch.object(_t3.subprocess, "Popen", side_effect=OSError):
            self.fail(T3NotSent, self.new)
        self.assertEqual(invoke(self.new, "Do it", self.job, self.stop), b"All done")

    # Recovery

    def interrupted(self, options, prompt="Do it"):
        """Sent, and this process ended before the answer was printed."""
        self.world(show=state(), start={"raw": ""}, send={"raw": ""})
        self.fail(T3Error, options, prompt)
        return self.calls()[-1]["args"]

    def test_recover_reads_the_finished_answer_first(self):
        self.world(show=state(), send=done("é "))
        invoke(self.old, "Do it", self.job, self.stop)
        count = len(self.calls())
        self.assertEqual(recover(self.old, self.job), "é ".encode())
        self.assertEqual(len(self.calls()), count)
        self.assertIsNone(recover({**self.old, "thread": "other"}, self.job))
        self.assertIsNone(recover(self.new, self.job))

    def test_recover_finds_the_new_thread_by_its_title(self):
        title = self.interrupted(self.new, " Do it\r\nnow \n")[5]
        item = {"threadId": THREAD, "title": title}
        shown = state([said("user", "Do it\r\nnow"), said("assistant", "Working"),
                       said("assistant", " Final\n")], latestRunId="run:new")
        self.world(list={"json": [{"threadId": "x", "title": "Mine"}, item]}, show=shown)
        self.assertEqual(recover(self.new, self.job), b" Final\n")
        self.assertEqual(self.calls("list")[0]["args"],
                         ["thread", "list", "--json", "--project", PROJECT])
        for listed in ([], [item, item], {}):
            self.world(list={"json": listed}, show=shown)
            self.assertIsNone(recover(self.new, self.job))
        self.assertEqual(len(self.calls("start")), 1)

    def test_recover_in_an_existing_thread_needs_an_exact_match(self):
        self.interrupted(self.old)
        earlier = [said("user", "Before", "run:old"), said("assistant", "Old", "run:old")]
        ours = [said("user", "Do it"), said("assistant", "Final")]
        new = {"latestRunId": "run:new"}
        self.world(show=state(earlier + ours, **new))
        self.assertEqual(recover(self.old, self.job), b"Final")
        # A later run cannot replace an answer we already attributed to this run.
        self.world(show=state(ours + [said("assistant", "Later", "run:wake")],
                              latestRunId="run:wake"))
        self.assertIsNone(recover(self.old, self.job))
        for name, shown in {
            "not there": state(earlier),
            "other text": state([said("user", "Do it!"), ours[1]], **new),
            "twice": state(ours + ours, **new),
            "sent before this job": state([said("user", "Do it", "run:old"),
                                           said("assistant", "Old", "run:old")]),
            "sent before, then other work": state([said("user", "Do it", "run:older"), *earlier]),
            "someone wrote after it": state(ours + [said("user", "More", "run:x"),
                                                    said("assistant", "Ok", "run:x")],
                                            latestRunId="run:x"),
            "no reply": state(ours[:1], **new),
            "reply of another run": state(ours, latestRunId="run:x"),
            "running": state(ours, status="running", activeRunId="run:new", **new),
            "background work": state(ours, pendingBackgroundTasks=[{}], **new),
            "failed": state(ours, status="failed", **new),
            "needs a person": state(ours, pendingRequestCount=1, **new),
            "unreadable": {"code": 1},
        }.items():
            with self.subTest(name):
                self.world(show=shown)
                self.assertIsNone(recover(self.old, self.job))
        self.assertEqual(len(self.calls("send")), 1)

    def test_recover_a_reply_continued_by_background_work(self):
        self.interrupted(self.old)
        self.world(show=state([said("user", "Do it"), said("assistant", "Working"),
                               said("assistant", "Later", "run:wake")],
                              latestRunId="run:wake"))
        self.assertEqual(recover(self.old, self.job), b"Later")
        self.assertEqual(len(self.calls("send")), 1)

    def test_only_the_exact_active_message_counts_as_still_running(self):
        self.interrupted(self.old)
        ours = said("user", "Do it")
        for messages, active, expected in (
                ([ours], "run:new", True), ([ours], "run:other", False),
                ([ours, ours], "run:new", False), ([], "run:new", False),
                ([said("user", "Other")], "run:new", False),
                ([said("user", "Do it", "run:old")], "run:old", False)):
            with self.subTest(messages=messages, active=active):
                self.world(show=state(messages, status="running", activeRunId=active,
                                      latestRunId=active))
                if expected:
                    with self.assertRaises(_t3.T3Running):
                        recover(self.old, self.job, report_running=True)
                else:
                    self.assertIsNone(recover(self.old, self.job, report_running=True))
        self.assertEqual(len(self.calls("send")), 1)

    def test_recover_after_a_person_answered(self):
        self.world(show=state(), send=done(None, status="waiting") | {"code": 2})
        self.fail(T3Error, self.old)
        self.world(show=state([said("user", "Do it"), said("assistant", "Final")],
                              latestRunId="run:new"))
        self.assertEqual(recover(self.old, self.job), b"Final")

    def test_running_or_complete_history_must_agree_with_the_waiting_run(self):
        self.world(show=state(), send=done(None, status="waiting") | {"code": 2})
        self.fail(T3Error, self.old)
        messages = [said("user", "Do it", "other"), said("assistant", "Final", "other")]
        for status, active in (("running", "other"), ("completed", None)):
            self.world(show=state(messages, status=status, activeRunId=active,
                                  latestRunId="other"))
            self.assertIsNone(recover(self.old, self.job, report_running=True))
        self.assertEqual(len(self.calls("send")), 1)

    def test_recover_without_a_record(self):
        self.assertIsNone(recover(self.new, self.job))
        self.job.mkdir()
        (self.job / _t3.INTENT).write_bytes(b"[]")
        self.assertIsNone(recover(self.new, self.job))
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
