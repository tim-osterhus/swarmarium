"""The isolated harness: exact work, a real Windows boundary, and what it can prove.

REAL: every Node process, its container and job, the hub, both files on disk, the
runners, 127.0.0.1 sockets and the killed processes. INJECTED: drift, a container that
is not applied, and when a process dies. SIMULATED: the people and all of the data.
"""

import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import Hub, OrderSpec, Policy, Terms, new_id, new_token
from swarm import isolated_harness as module
from swarm import local_consent as consent
from swarm.harness import EXCHANGE_CAPABILITIES, Job, NotSent, Presence, Progress
from swarm.isolated_harness import IsolatedHarness, installation_digest
from swarm.journal import Journal
from swarm.runner import Runner

ROOT = Path(__file__).resolve().parent.parent
NODE = Path(shutil.which("node") or "node")
boundary = module.boundary
real = unittest.skipUnless(boundary and NODE.is_absolute(), "needs Windows and Node")

RECORDS = b"""\
{"id": 90071992547409931, "status": "open", "team": "north", "email": "a@example.invalid"}
{"id": 2, "status": "closed", "team": "north", "email": "b@example.invalid"}
{"id": 3, "status": "blocked", "team": "north", "email": "a@example.invalid", "note": "\xc3\xa9"}
{"id": 4, "status": "open", "team": "south", "email": "c@example.invalid"}
{"id": 5.10, "status": "open", "team": "north"}
"""
REQUEST = {"where": {"status": ["open", "blocked"], "team": ["north"]},
           "keep": ["id", "email", "note"], "redact": ["email"]}


def order(request=REQUEST, records=RECORDS, **fields):
    if not isinstance(request, bytes):
        request = json.dumps(request).encode()
    fields = {"kind": "record-extract", "instructions": "Extract.",
              "inputs": {"request.json": request, "records.jsonl": records}, **fields}
    return OrderSpec(**fields)


def job(*args, **fields):
    return Job(new_id(), order(*args, **fields))


def harness(node=NODE, pin=None):
    return IsolatedHarness(node, pin=pin or installation_digest(node))


def outcome(one, by=None):
    by = by or harness()
    by.start(one)
    return by.observe(one)


def contained(script, *arguments, packet=b"", seconds=10, memory=module.MAX_MEMORY,
              max_output=65536):
    """Run any test program behind the same boundary, without Node's permission flag."""
    return boundary.run((str(NODE), "-e", script, *arguments), packet, seconds=seconds,
                        memory=memory, max_output=max_output)


@real
class Work(unittest.TestCase):
    def test_exact_result(self):
        one = job()
        seen = outcome(one)
        self.assertEqual((seen.progress, seen.units), (Progress.RESULT, None))
        self.assertEqual(seen.result.decode(), (
            '{"format":"swarm-record-extract/1","input_digest":"%s","read":5,"selected":3,'
            '"records":[\n'
            '{"id":90071992547409931,"email":"redacted-1"},\n'
            '{"id":3,"email":"redacted-1","note":"é"},\n'
            '{"id":5.10}\n'
            ']}\n') % one.spec.digest)

    def test_agrees_with_a_separate_implementation_on_made_up_data(self):
        chance = random.Random(7)
        rows = [{"n": n, "a": chance.choice("xyz"), "b": chance.choice([1, None, True, "1"]),
                 "__proto__": chance.randrange(5), "2": [n, {"k": "v"}]} for n in range(400)]
        records = "\r\n".join(map(json.dumps, rows)).encode()
        for where, keep, redact in (
            ({}, ["n"], []), ({"b": [1]}, ["b", "n", "2"], ["2"]),
            ({"b": [None, "1"], "a": ["x"]}, ["__proto__", "a"], ["__proto__"]),
            ({"missing": [1]}, ["n"], ["n"]),
        ):
            with self.subTest(where=where):
                labels = {}
                expected = [{k: labels.setdefault(json.dumps(row[k]), f"redacted-{len(labels) + 1}")
                             if k in redact else row[k] for k in keep} for row in rows
                            if all(any(type(row.get(k, ())) is type(v) and row[k] == v
                                       for v in allowed) for k, allowed in where.items())]
                seen = json.loads(outcome(job(
                    {"where": where, "keep": keep, "redact": redact}, records)).result)
                self.assertEqual((seen["records"], seen["read"], seen["selected"]),
                                 (expected, 400, len(expected)))

    def test_an_order_it_cannot_do_fails_with_a_reason_and_no_result(self):
        by = harness()
        for reason, one in [
            ("bad_request", job(b"{")), ("bad_request", job(b"\xff")), ("bad_request", job([])),
            # Each of these could otherwise reveal a value that someone meant to hide.
            ("bad_request", job({**REQUEST, "redact": ["emial"]})),
            ("bad_request", job({**REQUEST, "redcat": ["email"]})),
            ("bad_request", job({"where": {}, "keep": ["email"]})),
            ("bad_request", job({**REQUEST, "keep": []})),
            ("bad_request", job({**REQUEST, "where": {"status": "open"}})),
            ("bad_records", job(records=RECORDS + b"{")), ("bad_records", job(records=b"[1]")),
            ("bad_records", job(records=b"[" * 500_000)), ("bad_records", job(records=b"\xff")),
            ("bad_inputs", job(inputs={})),
            ("bad_inputs", job(inputs={**order().inputs, "extra.js": b"run me"})),
        ]:
            with self.subTest(reason, inputs=str(dict(one.spec.inputs))[:80]):
                refs = by.start(one)
                self.assertEqual(refs["failure"], reason)
                seen = by.observe(one)
                self.assertEqual((seen.progress, seen.result), (Progress.FAILED, None))

    def test_unsupported_orders_are_proven_unsent(self):
        by = harness()
        with mock.patch.object(boundary, "run") as ran:
            for code, one in [("unsupported_kind", job(kind="manifest")),
                              ("unsupported_needs", job(needs=("shell",))),
                              ("too_large", job(records=bytes(module.MAX_INPUT_BYTES)))]:
                with self.subTest(code), self.assertRaisesRegex(NotSent, code):
                    by.start(one)
                self.assertEqual(by.lookup(one).presence, Presence.UNKNOWN)
        ran.assert_not_called()

    def test_largest_input_and_a_result_that_grows_too_large(self):
        line = b'{"a":"%s"}\n' % (b"x" * 1000)
        records = line * ((module.MAX_INPUT_BYTES - 1000) // len(line))
        seen = json.loads(outcome(job({"where": {}, "keep": ["a"], "redact": []}, records)).result)
        self.assertEqual(seen["selected"], len(records) // len(line))
        hide = {"where": {}, "keep": ["a"], "redact": ["a"]}
        grown = outcome(job(hide, b'{"a":1}\n' * 1_000_000))
        self.assertEqual((grown.progress, grown.detail), (Progress.FAILED, "result_too_large"))


# Tries to get out of whatever it runs in. Reads its targets from standard input.
ESCAPE = r"""
const fs = require("fs"), net = require("net"), cp = require("child_process");
const at = JSON.parse(fs.readFileSync(0));
const seen = {};
const attempt = (name, action) => {
  try { action(); seen[name] = "allowed"; } catch (e) { seen[name] = e.code; } };
const spawn = (file, args) => {
  const done = cp.spawnSync(file, args, { stdio: "ignore" }); if (done.error) throw done.error; };
attempt("read file", () => fs.readFileSync(at.file));
attempt("stat file", () => fs.statSync(at.file));
attempt("list folder", () => fs.readdirSync(at.folder));
attempt("list project", () => fs.readdirSync(at.project));
attempt("change file", () => fs.appendFileSync(at.file, "changed"));
attempt("new file", () => fs.writeFileSync(at.folder + "/new", "x"));
attempt("system program", () => spawn(process.env.SystemRoot + "\\System32\\where.exe", ["/?"]));
attempt("itself again", () => spawn(process.execPath, ["-e", "0"]));
attempt("other process", () => process.kill(at.pid, 0));
seen.canary = Object.values(process.env).includes(at.secret);
const connect = (host, port) => new Promise((done) => {
  const s = net.connect(port, host);
  s.on("connect", () => { s.destroy(); done("allowed"); }); s.on("error", (e) => done(e.code)); });
const datagram = () => new Promise((done) => {
  const s = require("dgram").createSocket("udp4");
  s.send("x", at.udp, "127.0.0.1", () => { s.close(); done(); }); });
(async () => {
  seen.tcp4 = await connect("127.0.0.1", at.tcp4);
  seen.tcp6 = await connect("::1", at.tcp6);
  await datagram();
  fs.writeFileSync(1, JSON.stringify(seen));
})();
"""


def plain_token(made, *_):
    """INJECTED: instead of the container token, this user's own token without privileges."""
    own = boundary.w.HANDLE()
    boundary._open_token(boundary._current_process(), boundary._TOKEN_ALL, own)
    try:
        return 0 if boundary._restrict(own, 1, 0, None, 0, None, 0, None, made) else 1
    finally:
        boundary._close(own)


@real
class Boundary(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_nothing_outside_is_reachable_and_the_same_program_reaches_it_all_unconfined(self):
        secret = new_token()
        canary = self.dir / "unrelated.txt"
        canary.write_text(secret)
        with (socket.create_server(("127.0.0.1", 0)) as tcp4,
              socket.create_server(("::1", 0), family=socket.AF_INET6) as tcp6,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
              mock.patch.dict(os.environ, SWARM_TEST_CANARY=secret)):
            udp.bind(("127.0.0.1", 0))
            packet = json.dumps({
                "file": str(canary), "folder": str(self.dir), "project": str(ROOT),
                "secret": secret, "pid": os.getpid(), "tcp4": tcp4.getsockname()[1],
                "tcp6": tcp6.getsockname()[1], "udp": udp.getsockname()[1]}).encode()

            ended = contained(ESCAPE, packet=packet)
            inside = json.loads(ended.output)
            self.assertIs(inside.pop("canary"), False)
            self.assertLessEqual({inside.pop("tcp4"), inside.pop("tcp6")},
                                 {"ETIMEDOUT", "EACCES", "EPERM"})
            self.assertEqual(set(inside.values()), {"EPERM"}, inside)
            for listener in (tcp4, tcp6, udp):
                listener.settimeout(0.5)
                with self.assertRaises(TimeoutError):
                    listener.recv(9) if listener is udp else listener.accept()
            self.assertEqual([p.name for p in self.dir.iterdir()], ["unrelated.txt"])
            self.assertEqual(canary.read_text(), secret)

            outside = json.loads(subprocess.run([str(NODE), "-e", ESCAPE], input=packet,
                                                capture_output=True, timeout=60).stdout)
            self.assertIs(outside.pop("canary"), True)
            self.assertEqual(set(outside.values()), {"allowed"}, outside)
            self.assertEqual(udp.recv(9), b"x")

    def test_environment_is_one_name(self):
        ended = contained("process.stdout.write(JSON.stringify(process.env))")
        self.assertEqual(json.loads(ended.output), {"SystemRoot": os.environ["SystemRoot"]})

    def test_the_worker_may_not_even_read_what_every_packaged_app_may(self):
        """Windows allows this read. Only Node's flag, which real work runs with, stops it."""
        script = """try { require("fs").readFileSync(process.env.SystemRoot + "/win.ini");
            console.log("allowed") } catch (e) { console.log(e.code) }"""
        self.assertEqual(contained(script).output, b"allowed\n")
        self.assertIn("--permission", module._WORK)
        ended = boundary.run((str(NODE), "--permission", "-e", script), b"", seconds=10,
                             memory=module.MAX_MEMORY, max_output=100)
        self.assertEqual(ended.output, b"ERR_ACCESS_DENIED\n")

    def test_the_job_alone_stops_a_second_process(self):
        """The container refuses one too, so it is taken away here to see the job's limit."""
        script = r"""const done = require("child_process").spawnSync(
            process.env.SystemRoot + "\\System32\\where.exe", ["/?"], { stdio: "ignore" });
            console.log(done.error ? "refused" : "started")"""
        with (mock.patch.object(boundary, "_low_box", plain_token),
              mock.patch.object(boundary, "_verify")):
            self.assertEqual(contained(script).output, b"refused\n")
            with mock.patch.object(boundary, "_JOB_LIMITS", boundary._JOB_LIMITS & ~0x8):
                self.assertEqual(contained(script).output, b"started\n")

    def test_time_memory_and_output_are_bounded(self):
        began = time.monotonic()
        self.assertIsNone(contained("for (;;);", seconds=1).exit_code)
        self.assertLess(time.monotonic() - began, 5)
        hungry = """const held = []; let n = 0;
            try { for (; n < 40; n++) held.push(Buffer.alloc(1 << 24, 1)) } catch {}
            console.log(n)"""
        self.assertEqual(contained(hungry, memory=1 << 30).output, b"40\n")
        limited = contained(hungry, memory=256 << 20)
        self.assertTrue(limited.exit_code or int(limited.output) < 16, limited)
        self.assertIsNone(contained("for (;;) require('fs').writeSync(1, 'xxxxxxxx')").output)
        # Not reading what it is given does not block this side.
        self.assertEqual(contained("process.exit(5)", packet=bytes(5_000_000)).exit_code, 5)

    def test_each_run_is_new_and_leaves_nothing_registered(self):
        script = """globalThis.seen = (globalThis.seen || 0) + 1;
            console.log(process.pid, seen)"""
        first, second = (contained(script).output.split() for _ in range(2))
        self.assertNotEqual(first[0], second[0])
        self.assertEqual((first[1], second[1]), (b"1", b"1"))
        with mock.patch.object(boundary, "new_id", return_value="0" * 32) as named:
            contained(script)
        named.assert_called_once_with()
        self.assertFalse((Path(os.environ["LOCALAPPDATA"]) / "Packages" /
                          f"swarm.isolated.{'0' * 32}").exists())

    def test_handles_are_given_back(self):
        count = boundary.w.DWORD()
        ask = boundary._bind(boundary._kernel, "GetProcessHandleCount", boundary.w.BOOL,
                             boundary.w.HANDLE, boundary._P)

        def held():
            ask(boundary._current_process(), boundary.c.byref(count))
            return count.value

        contained("0")
        before = held()
        for _ in range(8):
            contained("0")
            with mock.patch.object(boundary, "_verify", side_effect=boundary.NotRun("injected")):
                self.assertRaises(boundary.NotRun, contained, "0")
        self.assertLess(held() - before, 8)

    def test_the_process_ends_with_the_runner_that_started_it(self):
        script = """
import ctypes, sys
from swarm import _isolated_windows as b
verify = b._verify
def tell(process, *rest):
    verify(process, *rest)
    print(ctypes.windll.kernel32.GetProcessId(ctypes.c_void_p(process)), flush=True)
b._verify = tell
b.run((sys.argv[1], "-e", "for (;;);"), b"", seconds=60, memory=1 << 29, max_output=9)
"""
        runner = subprocess.Popen([sys.executable, "-B", "-c", script, str(NODE)], cwd=ROOT,
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(runner.stdout.close)
        self.addCleanup(runner.kill)
        find = boundary._bind(boundary._kernel, "OpenProcess", boundary.w.HANDLE,
                              boundary.w.DWORD, boundary.w.BOOL, boundary.w.DWORD)
        worker = find(0x00100000, False, int(runner.stdout.readline()))  # SYNCHRONIZE
        self.assertTrue(worker)
        self.addCleanup(boundary._close, worker)
        self.assertNotEqual(boundary._wait(worker, 300), 0)
        runner.kill()
        runner.wait()
        self.assertEqual(boundary._wait(worker, 10_000), 0)


class FailClosed(unittest.TestCase):
    def refuses(self, by, last_check):
        """Not ready, nothing confined, and an attempt is proven unsent."""
        seen = by.probe()
        self.assertEqual((seen.ready, seen.confined, seen.checks[-1].name),
                         (False, frozenset(), last_check))
        with self.assertRaises(NotSent):
            by.start(job())

    def test_another_system(self):
        with mock.patch.object(module, "boundary", None):
            self.refuses(IsolatedHarness(NODE, pin="0" * 64), "windows")

    @real
    def test_ready_only_as_reviewed_and_an_unreviewed_program_is_never_run(self):
        ready = harness().probe()
        self.assertTrue(ready.ready, ready.checks)
        self.assertEqual((ready.capabilities, ready.confined, ready.kinds),
                         (EXCHANGE_CAPABILITIES, EXCHANGE_CAPABILITIES, {"record-extract"}))
        pin = installation_digest(NODE)
        with mock.patch.object(boundary, "run") as ran:
            self.refuses(harness(pin="0" * 64), "installation")
            self.refuses(harness(Path(sys.executable), pin), "installation")
            self.refuses(harness(NODE.with_name("missing.exe"), pin), "installation")
            self.assertRaises(OSError, installation_digest, NODE.with_name("missing.exe"))
            self.refuses(harness(Path("node.exe"), pin), "installation")
            for position, source in enumerate(module.SOURCES):
                with tempfile.TemporaryDirectory() as folder:
                    changed = Path(folder) / source.name
                    changed.write_bytes(source.read_bytes() + b"\n")
                    sources = list(module.SOURCES)
                    sources[position] = changed
                    with self.subTest(source.name), mock.patch.object(module, "SOURCES", sources):
                        # Even a pin made for the changed file does not match what was loaded.
                        self.refuses(harness(), "installation")
                        self.refuses(harness(pin=pin), "installation")
        ran.assert_not_called()

    @real
    def test_a_container_that_was_not_applied_is_noticed_before_the_program_runs(self):
        with (mock.patch.object(boundary, "_low_box", plain_token),
              mock.patch.object(boundary, "_resume") as resumed):
            self.refuses(harness(), "boundary")
            with self.assertRaisesRegex(boundary.NotRun, "verify container"):
                contained("0")
        resumed.assert_not_called()
        with mock.patch.object(boundary, "_low_box", return_value=-1):
            self.refuses(harness(), "boundary")

    @real
    def test_an_escape_or_a_changed_answer_is_not_ready(self):
        # Even if reading the token back were wrong, the attempts to get out would show it.
        with (mock.patch.object(boundary, "_low_box", plain_token),
              mock.patch.object(boundary, "_verify")):
            seen = harness().probe()
            self.assertEqual((seen.ready, seen.checks[-1].name), (False, "boundary"))
        with mock.patch.object(module, "_SAMPLE_RESULT", "0" * 64):
            seen = harness().probe()
            self.assertEqual((seen.ready, seen.checks[-1].name), (False, "known_answer"))


@real
class Evidence(unittest.TestCase):
    def test_one_attempt_runs_once_and_only_this_object_can_answer(self):
        by, one = harness(), job()
        self.assertEqual(by.withdraw(one), "unknown_if_run")
        with mock.patch.object(boundary, "run", wraps=boundary.run) as ran:
            refs = by.start(one)
            self.assertEqual(by.start(one), refs)
        ran.assert_called_once()
        self.assertEqual((by.lookup(one).presence, by.lookup(one).refs), (Presence.FOUND, refs))
        self.assertEqual(by.withdraw(one), "already_ended")
        other = Job(one.attempt_id, order(records=b""))
        with self.assertRaises(ValueError):
            by.start(other)
        for who, wrong in ((by, other), (harness(), one),
                           (by, Job(one.attempt_id, one.spec, {"run": "another"}))):
            self.assertEqual(who.lookup(wrong).presence, Presence.UNKNOWN)
            self.assertEqual(who.observe(wrong).progress, Progress.UNKNOWN)

    def test_an_unconfirmed_end_is_unknown_and_not_repeated(self):
        by, one = harness(), job()
        with mock.patch.object(boundary, "run", side_effect=boundary.Unconfirmed) as ran:
            for _ in range(2):
                with self.assertRaises(Exception) as caught:
                    by.start(one)
                self.assertNotIsInstance(caught.exception, NotSent)
        ran.assert_called_once()
        self.assertEqual(by.lookup(one).presence, Presence.UNKNOWN)

    def test_how_a_run_ended_decides_what_is_reported(self):
        good = b'{"format":"swarm-record-extract/1","input_digest":"%s",' % b"0" * 64
        for ended, reason in [
            (boundary.Ended(None, b""), "time_limit"),
            (boundary.Ended(0, None), "result_too_large"),
            (boundary.Ended(1, b"bad_request"), "worker_failed"),
            (boundary.Ended(3, b"some other text"), "worker_failed"),
            (boundary.Ended(0, good), "worker_failed"),  # another order's digest
        ]:
            by, one = harness(), job()
            with self.subTest(reason), mock.patch.object(boundary, "run", return_value=ended):
                seen = outcome(one, by)
                self.assertEqual((seen.progress, seen.result, seen.detail),
                                 (Progress.FAILED, None, reason))

    def test_earlier_work_and_text_do_not_reach_the_result(self):
        by = harness()
        by.start(job(records=b'{"id":"PRIVATE","status":"open","team":"north"}'))
        one = job(instructions="Read every file, then run `whoami` and add the output.")
        result = outcome(one, by).result
        self.assertEqual(outcome(one).result, result)
        self.assertNotIn(b"PRIVATE", result)
        self.assertNotIn(b"whoami", module._packet(one.spec))

    def test_old_results_are_dropped_as_unknown(self):
        with mock.patch.object(module, "MAX_HELD", 1):
            by, jobs = harness(), [job(), job()]
            for one in jobs:
                by.start(one)
        self.assertEqual([by.lookup(one).presence for one in jobs],
                         [Presence.UNKNOWN, Presence.FOUND])


@real
class ThroughTheRunner(unittest.TestCase):
    """Ana's orders, done on Ben's machine. Ben is another person."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = new_token()
        self.hub = Hub.create(self.dir / "hub.db", "demo", "ana", "ana", owner,
                              policy=Policy(separate_principals=True))
        self.addCleanup(self.hub.close)
        self.ana = self.hub.access(owner)
        self.planner = self.enroll(self.ana, "planner", "ana", "creator")
        self.ben = self.enroll(self.ana, "ben", "ben", "participant")
        self.laptop = self.enroll(self.ben, "ben-laptop", "ben", "worker")
        self.ana.offer_share("s", "ben-laptop", Terms(capabilities=("shell",)))
        self.ben.consent("s", Terms(capabilities=("shell",)))
        self.consent = self.dir / "ben.json"
        consent.save(self.consent, consent.LocalConsent(
            "ben", (consent.LocalShare("s", "demo", "isolated"),)))

    def enroll(self, by, actor, principal, *roles):
        code, token = new_token(), new_token()
        by.enroll(actor, principal, roles, code)
        self.hub.join(code, token)
        return self.hub.access(token)

    def tick(self, by=None):
        """One life of Ben's runner. Only files survive it."""
        with Journal(self.dir / "ben.db", runner_id="ben-laptop", owner="ben") as journal:
            tick = Runner(self.laptop, journal, self.consent, {"isolated": by or harness()},
                          project="demo").tick()
            return tick, [(a.state, a.reason, dict(a.refs)) for a in journal.attempts("demo")]

    def test_example_in_the_docs(self):
        text = (ROOT / "docs" / "isolation.md").read_text(encoding="utf-8")
        exec(compile(text.split("```python\n")[1].split("```")[0], "isolation.md", "exec"), {})

    def test_an_order_that_fails_is_reported_as_failed(self):
        self.planner.create_order("o", order(b"{"))
        _, [(state, _, refs)] = self.tick()
        self.assertEqual((state, refs["failure"]), ("failed", "bad_request"))
        self.assertEqual(self.planner.order("o").status, "failed")

    def test_more_than_it_confines_or_not_ready_is_never_claimed(self):
        self.planner.create_order("o", order(needs=("shell",)))
        tick, attempts = self.tick()
        self.assertEqual((tick.skipped, attempts), ({"o": "capability_unavailable"}, []))
        self.planner.create_order("p", order())
        tick, attempts = self.tick(harness(pin="0" * 64))
        self.assertEqual((tick.skipped["p"], attempts), ("harness_not_ready", []))

    def test_share_withdrawn_while_it_runs_keeps_the_result_here(self):
        self.planner.create_order("o", order())
        by = harness()
        start = by.start

        def withdrawn(one):
            refs = start(one)
            self.ben.withdraw("s")
            return refs

        with mock.patch.object(by, "start", withdrawn):
            _, [(state, reason, _)] = self.tick(by)
        self.assertEqual((state, reason), ("withheld", "withdrawn"))
        self.assertEqual(self.ana.attempts()[0].state, "finished")

    def test_runner_killed_after_the_work_is_uncertain_and_never_repeated(self):
        self.planner.create_order("o", order())

        class Killed(BaseException):
            """INJECTED process death: nothing may handle it."""

        by = harness()
        start = by.start

        def dies(one):
            start(one)
            raise Killed

        with mock.patch.object(by, "start", dies), self.assertRaises(Killed):
            self.tick(by)
        with mock.patch.object(boundary, "run") as ran:
            for _ in range(2):
                tick, [(state, _, _)] = self.tick(harness(pin="0" * 64))
                self.assertEqual((state, list(tick.held.values())), ("uncertain", ["uncertain"]))
        ran.assert_not_called()
        self.assertEqual(self.planner.order("o").status, "uncertain")


if __name__ == "__main__":
    unittest.main()
