"""The folder handoff on its own. Workers and their answers are SIMULATED."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swarm import OrderSpec, new_id
from swarm import dropbox_harness as dropbox
from swarm.dropbox_harness import DropboxHarness, ExchangeError
from swarm.harness import Job, NotSent, Presence, Progress, UnsafeInput, check_input_names

ROOT = Path(__file__).resolve().parent.parent


class DropboxTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.root = self.dir / "exchange"
        dropbox.create_exchange(self.root, thread_ref="thread-1", ready_until=1000)
        self.harness = DropboxHarness(self.root, clock=lambda: 1.0)
        self.job = Job(new_id(), OrderSpec("citation", "Do it.", inputs={"a/b.txt": b"\x00\r\n"}))
        self.id = self.job.attempt_id

    def deliver(self, content=b"answer", worker="s1"):
        pickup_id, _ = dropbox.pickup(self.root, self.id, worker=worker)
        dropbox.deliver(self.root, self.id, pickup_id=pickup_id, result=content)
        return pickup_id

    def test_start_is_visible_whole_and_only_once(self):
        first = self.harness.start(self.job)
        order = self.root / "outbox" / self.id / "order.json"
        before = order.stat().st_mtime_ns
        self.assertEqual(self.harness.start(self.job), first)
        self.assertEqual(order.stat().st_mtime_ns, before)
        self.assertEqual(self.harness.lookup(self.job).presence, Presence.FOUND)
        other = Job(self.id, OrderSpec("citation", "Something else."))
        with self.assertRaises(ExchangeError):
            self.harness.start(other)
        self.assertEqual(self.harness.lookup(other).presence, Presence.UNKNOWN)

    def test_failed_staging_is_proven_unsent(self):
        os.rmdir(self.root / "outbox")
        with self.assertRaises(NotSent):
            self.harness.start(self.job)
        self.assertEqual(self.harness.lookup(self.job).presence, Presence.ABSENT)
        self.assertFalse(self.harness.probe().ready)

    def test_absence_without_evidence_is_unknown(self):
        self.assertEqual(self.harness.lookup(self.job).presence, Presence.UNKNOWN)
        self.harness.start(self.job)
        os.rename(self.root / "outbox" / self.id, self.dir / "tidied-away")
        self.assertEqual(self.harness.lookup(self.job).presence, Presence.UNKNOWN)

    def test_replaced_exchange_is_not_mistaken_for_this_one(self):
        self.harness.start(self.job)
        os.rename(self.root, self.dir / "old")
        dropbox.create_exchange(self.root, thread_ref="thread-1", ready_until=1000)
        self.assertEqual(self.harness.lookup(self.job).presence, Presence.UNKNOWN)
        self.assertFalse(self.harness.probe().ready)

    def test_one_worker_session_holds_the_pickup(self):
        self.harness.start(self.job)
        self.assertEqual(dropbox.pending(self.root), [self.id])
        won, lost = [], []

        def take(name):
            try:
                won.append(dropbox.pickup(self.root, self.id, worker=name)[0])
            except ExchangeError:
                lost.append(name)

        threads = [threading.Thread(target=take, args=(f"s{n}",)) for n in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len(won), len(lost)), (1, 5))
        self.assertEqual(dropbox.pending(self.root), [])

    def test_altered_order_is_refused_at_pickup(self):
        self.harness.start(self.job)
        (self.root / "outbox" / self.id / "files" / "a" / "b.txt").write_bytes(b"changed")
        with self.assertRaisesRegex(ExchangeError, "digest"):
            dropbox.pickup(self.root, self.id, worker="s1")

    def test_result_is_exact_and_first_delivery_stands(self):
        self.harness.start(self.job)
        self.assertEqual(self.harness.observe(self.job).progress, Progress.RUNNING)
        pickup_id = self.deliver(b"\xff\r\n")
        dropbox.deliver(self.root, self.id, pickup_id=pickup_id, result=b"\xff\r\n")
        with self.assertRaisesRegex(ExchangeError, "different result"):
            dropbox.deliver(self.root, self.id, pickup_id=pickup_id, result=b"other")
        seen = self.harness.observe(self.job)
        self.assertEqual((seen.progress, seen.result, seen.refs["pickup_id"]),
                         (Progress.RESULT, b"\xff\r\n", pickup_id))

    def test_uncorrelated_result_is_not_a_result(self):
        self.harness.start(self.job)
        with self.assertRaises(ExchangeError):
            dropbox.deliver(self.root, self.id, pickup_id="none", result=b"x")
        self.deliver()
        receipt = self.root / "inbox" / self.id / "result.json"
        good = json.loads(receipt.read_text())
        for key in good:
            with self.subTest(key):
                receipt.write_text(json.dumps(good | {key: "0" * 64}))
                self.assertEqual(self.harness.observe(self.job).progress, Progress.UNKNOWN)
        receipt.write_text(json.dumps(good))
        (self.root / "inbox" / self.id / "result.bin").write_bytes(b"swapped")
        self.assertEqual(self.harness.observe(self.job).progress, Progress.UNKNOWN)

    def test_linked_result_is_not_followed(self):
        self.harness.start(self.job)
        self.deliver(b"secret")
        secret, result = self.dir / "secret", self.root / "inbox" / self.id / "result.bin"
        secret.write_bytes(b"secret")
        result.unlink()
        try:
            os.symlink(secret, result)
        except OSError as exc:
            self.skipTest(f"cannot create symlinks here: {exc}")
        self.assertEqual(self.harness.observe(self.job).progress, Progress.UNKNOWN)

    @unittest.skipUnless(os.name == "nt", "junctions are Windows only")
    def test_junction_folder_is_not_followed(self):
        self.harness.start(self.job)
        self.deliver()
        inbox = self.root / "inbox" / self.id
        os.rename(inbox, self.dir / "elsewhere")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(inbox), str(self.dir / "elsewhere")],
                       check=True, capture_output=True)
        self.addCleanup(os.rmdir, inbox)
        self.assertEqual(self.harness.observe(self.job).progress, Progress.UNKNOWN)

    def test_withdrawal_reports_only_what_it_did(self):
        self.harness.start(self.job)
        pickup_id, _ = dropbox.pickup(self.root, self.id, worker="s1")
        for _ in range(2):
            self.assertEqual(self.harness.withdraw(self.job), "withdrawal_posted_after_pickup")
        with self.assertRaisesRegex(ExchangeError, "withdrawn"):
            dropbox.deliver(self.root, self.id, pickup_id=pickup_id, result=b"x")

    def test_readiness_is_measured_and_states_its_limits(self):
        ready = self.harness.probe()
        self.assertTrue(ready.ready)
        self.assertEqual(ready.confined, frozenset())
        self.assertFalse(self.harness.capabilities.autonomous)
        self.assertIn("not confined", " ".join(ready.limits))
        self.assertFalse(DropboxHarness(self.root, clock=lambda: 1000.0).probe().ready)
        self.assertFalse(DropboxHarness(self.root, min_free_bytes=2**62,
                                        clock=lambda: 1.0).probe().ready)
        self.assertEqual(os.listdir(self.root / "staging"), [])

    def refused(self, *names, destination=None):
        with self.subTest(names), self.assertRaises(UnsafeInput):
            check_input_names(names, destination)

    def test_input_names_are_judged_by_this_system(self):
        check_input_names(["a.txt", "dir/b.txt", ".gitignore", "\u00e9/\u00fc",
                           "~$a b;c & 'd' [1] #%`.txt", "com10",
                           "console.log", "auxiliary/nul-values", "...a", "x\x7f"])
        for name in ("", ".", "..", "../a", "a/../b", "/a", "a//b", "a/", "a\x00", 5):
            self.refused(name)
        only_elsewhere = ("a\\b", "..\\a", "C:x", "a:stream", "a?", "a\n", "a.", "a ", "...")
        if os.name == "nt":
            for name in (*only_elsewhere, "nul", "b/nul"):
                self.refused(name)
        else:
            check_input_names([*only_elsewhere, "nul.txt", "COM1", "aux/con"])

    def test_names_that_meet_in_one_file(self):
        self.refused("a", "a")
        self.refused("a", "a/b")
        self.refused("a/b/c", "a/b")
        # What folds to the same text is still two files on every usual file system.
        check_input_names(["stra\u00dfe", "strasse", "\u212a", "k"], self.dir)
        check_input_names(["Dir/a", "dir/b"], self.dir / "not" / "yet")
        (self.dir / "case").touch()
        if (self.dir / "CASE").exists():
            self.refused("a", "A", destination=self.dir)
            self.refused("a", "A/b", destination=self.dir)
        else:
            check_input_names(["a", "A", "B/b", "b"], self.dir)
        self.assertEqual({p.name for p in self.dir.iterdir()}, {"case", "exchange"})

    def test_ordinary_names_and_large_inputs_arrive_exactly(self):
        inputs = {"stra\u00dfe": b"1", "strasse": b"2", "Dir/a `b`.txt": b"\x00\r\n", "dir/c": b"",
                  "large.bin": bytes(17 * 1024 * 1024)}
        job = Job(new_id(), OrderSpec("citation", "Do it.", inputs=inputs))
        self.harness.start(job)
        task = (self.root / "outbox" / job.attempt_id / "TASK.md").read_text("utf-8")
        self.assertIn('- "files/Dir/a `b`.txt"\n', task)
        self.assertIn("- `files/dir/c`\n", task)
        work = self.dir / "work"
        pickup_id, spec = dropbox.pickup(self.root, job.attempt_id, worker="s1", workdir=work)
        self.assertEqual(spec, job.spec)
        self.assertEqual({name: (work / name).read_bytes() for name in inputs}, inputs)
        dropbox.deliver(self.root, job.attempt_id, pickup_id=pickup_id,
                        result=inputs["large.bin"])
        self.assertEqual(self.harness.observe(job).result, inputs["large.bin"])
        self.assertEqual(os.listdir(self.root / "staging"), [])

    def test_unwritable_names_are_never_sent(self):
        for names in (["../../escaped"], ["a", "a/b"]):
            job = Job(new_id(), OrderSpec("citation", "", inputs=dict.fromkeys(names, b"x")))
            with self.subTest(names), self.assertRaisesRegex(NotSent, "UnsafeInput"):
                self.harness.start(job)
        self.assertEqual(os.listdir(self.root / "outbox"), [])
        self.assertFalse((self.root / "escaped").exists())

    def test_altered_names_are_refused_before_the_pickup_is_recorded(self):
        self.harness.start(self.job)
        path = self.root / "outbox" / self.id / "order.json"
        path.write_text(json.dumps(json.loads(path.read_bytes()) | {"inputs": ["../order.json"]}))
        with self.assertRaises(UnsafeInput):
            dropbox.pickup(self.root, self.id, worker="s1", workdir=self.dir / "work")
        self.assertEqual(dropbox.pending(self.root), [self.id])
        self.assertFalse((self.dir / "work").exists())

    def test_failed_copy_leaves_nothing_and_can_be_repeated(self):
        self.harness.start(self.job)
        work, real = self.dir / "work", dropbox._write

        def full(path, content):
            if work in path.parents:
                raise OSError("disk full")
            real(path, content)

        with mock.patch.object(dropbox, "_write", full), self.assertRaises(OSError):
            dropbox.pickup(self.root, self.id, worker="s1", workdir=work)
        self.assertFalse(work.exists())
        dropbox.pickup(self.root, self.id, worker="s1", workdir=work)
        self.assertEqual((work / "a/b.txt").read_bytes(), b"\x00\r\n")
        with self.assertRaises(FileExistsError):  # and what is there is never replaced
            dropbox.pickup(self.root, self.id, worker="s1", workdir=work)
        self.assertTrue((work / "a/b.txt").exists())

    @unittest.skipUnless(os.name == "nt", "junctions are Windows only")
    def test_junctions_among_the_inputs_are_not_followed(self):
        job = Job(new_id(), OrderSpec("citation", "", inputs={"a/b/c.txt": b"x"}))
        self.harness.start(job)
        folder, away = self.root / "outbox" / job.attempt_id / "files" / "a", self.dir / "away"
        os.rename(folder, away)

        def link(path):
            subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(away)],
                           check=True, capture_output=True)

        link(folder)
        self.addCleanup(os.rmdir, folder)
        with self.assertRaisesRegex(ExchangeError, "plain folder"):
            dropbox.pickup(self.root, job.attempt_id, worker="s1")

        work, real = self.dir / "work", dropbox._write

        def planted(path, content):  # someone adds a link while the inputs are written
            real(path, content)
            link(work / "a")

        with mock.patch.object(dropbox, "_write", planted):
            with self.assertRaisesRegex(ExchangeError, "plain folder"):
                dropbox._write_inputs(work, {"first": b"1", "a/b/evil": b"2"})
        self.assertFalse(work.exists())
        self.assertEqual([p.name for p in away.rglob("*")], ["b", "c.txt"])

    def test_command_line_as_written_in_the_task(self):
        """A REAL separate process follows TASK.md. The answer is SIMULATED."""
        self.harness.start(self.job)
        task = (self.root / "outbox" / self.id / "TASK.md").read_text(encoding="utf-8")
        self.assertIn("Do it.", task)

        def run(*args):
            done = subprocess.run([sys.executable, "-m", "swarm.dropbox_harness", *map(str, args)],
                                  cwd=ROOT, capture_output=True, timeout=60)
            return done.returncode, json.loads(done.stdout or done.stderr)

        common = ("--exchange", self.root, "--attempt", self.id)
        for text in (f"pickup --exchange \"{self.root}\" --attempt {self.id}",
                     f"deliver --exchange \"{self.root}\" --attempt {self.id}"):
            self.assertIn(text, task)
        code, taken = run("pickup", *common, "--worker", "s1", "--workdir", self.dir / "work")
        self.assertEqual(code, 0)
        self.assertEqual((self.dir / "work" / "a" / "b.txt").read_bytes(), b"\x00\r\n")
        (self.dir / "answer.txt").write_bytes(b"no newline")
        deliver = ("deliver", *common, "--pickup", taken["pickup_id"], "--result",
                   self.dir / "answer.txt")
        self.assertEqual(run(*deliver)[0], 0)
        self.assertEqual(self.harness.observe(self.job).result, b"no newline")
        (self.dir / "answer.txt").write_bytes(b"changed")
        self.assertEqual(run(*deliver)[0], 1)


if __name__ == "__main__":
    unittest.main()
