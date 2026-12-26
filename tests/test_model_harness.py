"""The model harness: one durable intent, at most one model run, exact results. As many jobs
at once as the model takes, and lost answers only from the provider's own record.

REAL: the ledger, threads, the runner with its hub and journal, and a killed process.
SIMULATED: every model. No provider is contacted anywhere.
"""

import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import OrderSpec, model_harness
from swarm._native import NativeRunning
from swarm._t3 import T3Error, T3Running
from swarm.harness import (EXCHANGE_CAPABILITIES, Check, Job, NotSent, Presence, Progress,
                           Readiness)
from swarm.model_harness import LedgerError, ModelHarness, create_ledger
from test_runner import Base

ROOT = Path(__file__).resolve().parent.parent
WAIT = 20
ANSWER = b'\x00{"answer":"\xc3\xa9"}\r\n'


class FakeModel:
    """SIMULATED. `hold` keeps runs open until `release`, or until `stop` if they heed it."""

    def __init__(self, answer=ANSWER, *, hold=False, heeds_stop=True, readiness=None):
        self.answer, self.heeds_stop, self.readiness = answer, heeds_stop, readiness
        self.jobs, self.stops, self.probes = [], [], 0
        self.entered, self.release = threading.Event(), threading.Event()
        if not hold:
            self.release.set()

    def probe(self):
        self.probes += 1
        if isinstance(self.readiness, Exception):
            raise self.readiness
        return self.readiness or Readiness((Check("fake", True),), EXCHANGE_CAPABILITIES)

    def run(self, job, stop):
        self.jobs.append(job)
        self.stops.append(stop)
        self.entered.set()
        while not self.release.wait(0.005):
            if self.heeds_stop and stop.is_set():
                raise TimeoutError("SIMULATED: stopped, outcome unclear")
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def job(attempt="a1", instructions="Do it.", **refs):
    return Job(attempt, OrderSpec("text", instructions, inputs={"in.txt": b"\r\n\xff"}), refs)


def finish(harness):
    """Wait until every run and every search for an answer is recorded."""
    end = time.monotonic() + WAIT
    while harness.active:
        assert time.monotonic() < end, "never finished"
        time.sleep(0.002)


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.ledger = self.dir / "runs #1.db"
        create_ledger(self.ledger)

    def harness(self, model=None):
        model = model or FakeModel()
        harness = ModelHarness(model, self.ledger)
        self.addCleanup(harness.close)
        self.addCleanup(model.release.set)
        return harness

    def until(self, condition):
        end = time.monotonic() + WAIT
        while not condition():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.002)

    def sql(self, statement, *values):
        db = sqlite3.connect(self.ledger)
        try:
            with db:
                return db.execute(statement, values).fetchall()
        finally:
            db.close()


class Ledger(Folder):
    def test_setup_happens_once_and_never_by_use(self):
        before = self.ledger.read_bytes()
        with self.assertRaises(FileExistsError):
            create_ledger(self.ledger)
        self.assertEqual(self.ledger.read_bytes(), before)
        missing = self.dir / "missing.db"
        with self.assertRaises(LedgerError):
            ModelHarness(FakeModel(), missing)
        self.assertFalse(missing.exists())

    def test_leftovers_of_an_earlier_ledger_are_not_adopted(self):
        path = self.dir / "new.db"
        leftover = self.dir / "new.db-wal"
        leftover.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            create_ledger(path)
        self.assertFalse(path.exists())

    def test_foreign_empty_and_damaged_files_are_refused(self):
        foreign = self.dir / "foreign.db"
        db = sqlite3.connect(foreign)
        db.execute("CREATE TABLE runs (attempt_id TEXT)")
        db.close()
        (self.dir / "empty.db").write_bytes(b"")
        (self.dir / "noise.db").write_bytes(b"not a database" * 100)
        for name in ("foreign.db", "empty.db", "noise.db"):
            with self.subTest(name), self.assertRaises(LedgerError):
                ModelHarness(FakeModel(), self.dir / name)

    def test_a_ledger_lost_in_use_stops_everything_without_a_false_proof(self):
        model = FakeModel()
        harness = self.harness(model)
        self.ledger.unlink()
        self.assertFalse(harness.probe().ready)
        # Not NotSent: without the ledger nobody can say that it never ran.
        with self.assertRaises(LedgerError):
            harness.start(job())
        self.assertIs(harness.lookup(job()).presence, Presence.UNKNOWN)
        self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
        for call in (harness.usage, lambda: harness.withdraw(job())):
            with self.assertRaises(LedgerError):
                call()
        self.assertEqual((model.jobs, model.probes), ([], 0))
        self.assertFalse(self.ledger.exists())


class OneRun(Folder):
    def test_exact_bytes_come_back_after_restarts_without_the_model(self):
        for answer in (ANSWER, b""):
            with self.subTest(answer):
                model, sent = FakeModel(answer), job(f"a{len(answer)}")
                harness = self.harness(model)
                refs = harness.start(sent)
                finish(harness)
                self.assertEqual(model.jobs, [sent])
                again = FakeModel(b"other")
                later = self.harness(again)
                for _ in range(2):
                    seen = later.observe(sent)
                    self.assertEqual((seen.progress, seen.result, seen.refs),
                                     (Progress.RESULT, answer, refs))
                self.assertEqual(later.start(sent), refs)
                self.assertEqual(later.lookup(sent).presence, Presence.FOUND)
                self.assertEqual(later.withdraw(sent), "already_ended")
                self.assertEqual(again.jobs, [])
        self.assertEqual(later.usage(), (0, 2))

    def test_intent_is_durable_before_the_model_is_called(self):
        seen = []

        class Looks(FakeModel):
            def run(inner, job, stop):
                seen.extend(self.sql("SELECT attempt_id, input_digest, state FROM runs"))
                return b"ok"

        harness = self.harness(Looks())
        harness.start(job())
        finish(harness)
        self.assertEqual(seen, [("a1", job().spec.digest, "sent")])

    def test_running_is_said_only_by_the_object_that_runs_it(self):
        model = FakeModel(hold=True)
        harness, other = self.harness(model), self.harness(FakeModel(b"other"))
        refs = harness.start(job())
        self.assertEqual(harness.start(job()), refs)
        self.assertIs(harness.observe(job()).progress, Progress.RUNNING)
        self.assertIs(harness.lookup(job()).presence, Presence.FOUND)
        self.assertIs(other.observe(job()).progress, Progress.UNKNOWN)
        self.assertIs(other.lookup(job()).presence, Presence.UNKNOWN)
        self.assertEqual(other.withdraw(job()), "unknown_if_stopped")
        with self.assertRaises(RuntimeError):
            other.start(job())
        self.assertEqual(other.usage(), (1, 1))
        model.release.set()
        finish(harness)
        self.assertEqual(other.observe(job()).result, ANSWER)
        self.assertEqual((len(model.jobs), other.usage()), (1, (0, 1)))

    def test_concurrent_starts_across_objects_run_the_model_once(self):
        model = FakeModel(hold=True)
        handles = [self.harness(model) for _ in range(4)]
        gate, answers = threading.Barrier(12), []

        def go(harness):
            gate.wait(WAIT)
            try:
                answers.append(harness.start(job())["run"])
            except Exception as exc:
                answers.append(type(exc))

        threads = [threading.Thread(target=go, args=(handles[i % 4],)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT * 2)
        self.assertEqual(len(answers), 12)
        self.assertTrue(model.entered.wait(WAIT))
        runs = [a for a in answers if isinstance(a, str)]
        self.assertEqual((len(runs), len(set(runs))), (3, 1))  # every call on one handle
        self.assertEqual({a for a in answers if not isinstance(a, str)}, {RuntimeError})
        self.assertEqual((len(model.jobs), handles[0].usage()), (1, (1, 1)))

    def test_a_second_job_waits_for_a_serial_model_and_is_provably_unsent(self):
        model = FakeModel(hold=True)
        model.capacity = 1
        harness = self.harness(model)
        harness.start(job())
        self.assertTrue(model.entered.wait(WAIT))
        self.assertFalse(harness.probe().ready)
        self.assertEqual(model.probes, 0)
        with self.assertRaises(NotSent):
            harness.start(job("a2"))
        self.assertEqual(harness.usage(), (1, 1))
        model.release.set()
        finish(harness)
        self.assertTrue(harness.probe().ready)
        harness.start(job("a2"))
        finish(harness)
        self.assertEqual([j.attempt_id for j in model.jobs], ["a1", "a2"])

    def test_a_reused_attempt_with_another_order_or_run_is_refused(self):
        model = FakeModel(hold=True)
        harness = self.harness(model)
        harness.start(job())
        self.assertTrue(model.entered.wait(WAIT))
        for phase in ("running", "answered"):
            for wrong in (job(instructions="Other."), job(run="another-run")):
                with self.subTest(phase, wrong=wrong):
                    with self.assertRaises(RuntimeError):
                        harness.start(wrong)
                    self.assertIs(harness.observe(wrong).progress, Progress.UNKNOWN)
                    self.assertIsNone(harness.observe(wrong).result)
                    self.assertIs(harness.lookup(wrong).presence, Presence.UNKNOWN)
                    self.assertEqual(harness.withdraw(wrong), "unknown_if_stopped")
            self.assertFalse(model.stops[0].is_set())
            model.release.set()
            finish(harness)
        self.assertEqual(harness.observe(job()).result, ANSWER)
        self.assertEqual(len(model.jobs), 1)

    def test_a_run_from_another_ledger_is_not_repeated(self):
        model = FakeModel()
        harness = self.harness(model)
        with self.assertRaises(RuntimeError):
            harness.start(job(run="known-to-the-journal"))
        self.assertIs(harness.lookup(job("never")).presence, Presence.UNKNOWN)
        self.assertEqual((model.jobs, harness.usage()), ([], (0, 0)))

    def test_no_result_stays_unknown_and_is_never_retried(self):
        for i, answer in enumerate((TimeoutError("secret text"), SystemExit(1), "text", None)):
            with self.subTest(repr(answer)):
                model, sent = FakeModel(answer), job(f"a{i}")
                harness = self.harness(model)
                harness.start(sent)
                finish(harness)
                for handle in (harness, self.harness(model)):
                    seen = handle.observe(sent)
                    self.assertEqual((seen.progress, seen.result), (Progress.UNKNOWN, None))
                    self.assertNotIn("secret", seen.detail)
                    self.assertIs(handle.lookup(sent).presence, Presence.UNKNOWN)
                    with self.assertRaises(RuntimeError):
                        handle.start(sent)
                self.assertEqual(len(model.jobs), 1)
        self.assertEqual(harness.usage(), (0, 4))

    def test_a_damaged_result_is_not_handed_out(self):
        harness = self.harness()
        harness.start(job())
        finish(harness)
        self.sql("UPDATE runs SET result=?", b"changed")
        self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
        with self.assertRaises(RuntimeError):
            harness.start(job())

    def test_failures_before_the_model_is_called_are_provably_unsent(self):
        model = FakeModel()
        harness = self.harness(model)
        with mock.patch.object(model_harness.threading.Thread, "start",
                               side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(NotSent):
                harness.start(job())
        self.assertEqual(harness.usage(), (0, 0))
        self.sql("CREATE TRIGGER full BEFORE INSERT ON runs"
                 " BEGIN SELECT RAISE(ABORT, 'SIMULATED disk full'); END")
        with self.assertRaises(NotSent):
            harness.start(job())
        self.assertEqual(model.jobs, [])
        self.sql("DROP TRIGGER full")
        harness.start(job())
        finish(harness)
        self.assertEqual(harness.observe(job()).result, ANSWER)

    def test_a_result_that_cannot_be_recorded_stays_unknown(self):
        model = FakeModel()
        harness = self.harness(model)
        self.sql("CREATE TRIGGER full BEFORE UPDATE ON runs"
                 " BEGIN SELECT RAISE(ABORT, 'SIMULATED disk full'); END")
        harness.start(job())
        finish(harness)
        self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
        with self.assertRaises(RuntimeError):
            harness.start(job())
        self.assertEqual((len(model.jobs), harness.usage()), (1, (1, 1)))


class Together(Folder):
    def test_all_jobs_run_at_the_same_time_and_keep_their_own_answers(self):
        many = 24
        meet = threading.Barrier(many)  # passes only once all of them are inside `run`

        class Meets(FakeModel):
            def run(self, job, stop):
                meet.wait(WAIT)
                return job.attempt_id.encode()

        harness = self.harness(Meets())
        jobs = [job(f"a{n}", f"Do {n}.") for n in range(many)]
        refs = [harness.start(j) for j in jobs]
        finish(harness)
        self.assertEqual(len({r["run"] for r in refs}), many)
        for j, ref in zip(jobs, refs):
            seen = harness.observe(j)
            self.assertEqual((seen.result, seen.refs), (j.attempt_id.encode(), ref))
        self.assertEqual((harness.usage(), harness.account()), ((0, many), (0, 0, many)))

    def test_one_that_is_withdrawn_or_fails_leaves_the_others_alone(self):
        class Mixed(FakeModel):
            def run(self, job, stop):
                if job.attempt_id == "fails":
                    raise TimeoutError("SIMULATED")
                return super().run(job, stop)

        model = Mixed(hold=True)
        harness = self.harness(model)
        for name in ("a1", "fails", "a2", "a3"):
            harness.start(job(name))
        self.until(lambda: harness.running == 3 and len(model.jobs) == 3)
        self.assertEqual(harness.withdraw(job("a2")), "stop_requested")
        self.until(lambda: harness.running == 2)
        stopped = {j.attempt_id: s.is_set() for j, s in zip(model.jobs, model.stops)}
        self.assertEqual(stopped, {"a1": False, "a2": True, "a3": False})
        self.assertTrue(harness.probe().ready)
        model.release.set()
        finish(harness)
        self.assertEqual([harness.observe(job(n)).result for n in ("a1", "fails", "a2", "a3")],
                         [ANSWER, None, None, ANSWER])

    def test_close_stops_all_of_them_within_one_wait(self):
        model = FakeModel(hold=True, heeds_stop=False)
        harness = self.harness(model)
        for n in range(5):
            harness.start(job(f"a{n}"))
        self.until(lambda: len(model.jobs) == 5)
        began = time.monotonic()
        with mock.patch.object(model_harness, "CLOSE_SECONDS", 0.3):
            harness.close()
        self.assertLess(time.monotonic() - began, 1.2)  # not 5 times 0.3
        self.assertTrue(all(stop.is_set() for stop in model.stops))

    def test_capacity_is_the_models_own_and_may_change(self):
        model = FakeModel(hold=True)
        model.capacity = 2
        harness = self.harness(model)
        for name in ("a1", "a2"):
            self.assertTrue(harness.probe().ready)
            harness.start(job(name))
        self.assertEqual([c.name for c in harness.probe().checks if not c.ok], ["capacity"])
        with self.assertRaisesRegex(NotSent, "at_capacity"):
            harness.start(job("a3"))
        model.capacity = 3
        harness.start(job("a3"))
        self.until(lambda: len(model.jobs) == 3)
        for broken in (0, True, "4", -1):
            model.capacity = broken
            self.assertFalse(harness.probe().ready)
            with self.assertRaises(NotSent):
                harness.start(job("a4"))
            if broken != 0:  # taking nothing for now is a capacity
                with self.assertRaises(ValueError):
                    ModelHarness(model, self.ledger)
        self.assertEqual(harness.usage(), (3, 3))

    def test_a_serial_model_is_never_entered_twice(self):
        class Serial(Provider):
            """Fails the test if any two calls overlap."""
            capacity, inside, overlaps = 1, threading.Lock(), 0

            def alone(self, call, *args):
                if not self.inside.acquire(blocking=False):
                    Serial.overlaps += 1
                    return call(*args)
                try:
                    time.sleep(0.003)
                    return call(*args)
                finally:
                    self.inside.release()

            def probe(self):
                return self.alone(super().probe)

            def prepare(self, job):
                self.alone(lambda: None)

            def run(self, job, stop):
                return self.alone(super().run, job, stop)

            def recover(self, job):
                return self.alone(super().recover, job)

        lost = [job(f"lost{n}") for n in range(3)]
        provider = Provider(self.dir, dies=True)
        for j in lost:
            before = self.harness(provider)
            before.start(j)
            finish(before)
        harness = self.harness(Serial(self.dir))
        waiting = [job(f"new{n}") for n in range(5)]

        def drive():  # as a runner does: first what is open, then new work if there is room
            for j in lost:
                harness.observe(j)
            if waiting and harness.probe().ready:
                harness.start(waiting.pop())
            return not waiting and all(harness.observe(j).result for j in lost)
        self.until(drive)
        finish(harness)
        self.assertEqual((Serial.overlaps, harness.usage()), (0, (0, 8)))
        self.assertEqual(len(provider.sends()), 8)


class Provider(FakeModel):
    """SIMULATED provider with a record of its own, in files, that outlives any process. `run`
    sends, which it writes down first. `dies`: then the answer never comes back. `answers`:
    is there an answer on the provider's record at all?"""

    def __init__(self, folder, *, dies=False, answers=True):
        super().__init__()
        self.folder, self.dies, self.answers, self.asked = Path(folder), dies, answers, []

    def run(self, job, stop):
        with open(self.folder / "sends", "a") as log:
            log.write(job.attempt_id + "\n")
        answer = ANSWER + job.attempt_id.encode()
        if self.answers:
            (self.folder / f"answer-{job.attempt_id}").write_bytes(answer)
        if self.dies:
            raise ConnectionError("SIMULATED: secret text")
        return answer

    def recover(self, job):
        self.asked.append(job.attempt_id)
        path = self.folder / f"answer-{job.attempt_id}"
        return path.read_bytes() if path.exists() else None

    def sends(self):
        return (self.folder / "sends").read_text().split()


class Clock:
    """The time by which refused jobs and searches are paced."""
    def __init__(self, case):
        self.now = 1000.0
        case.enterContext(mock.patch.object(model_harness, "_now", lambda: self.now))


class Preparing(Folder):
    class Refuses(FakeModel):
        error, prepared = NotSent("signed_out"), ()

        def prepare(self, job):
            self.prepared += (job.attempt_id,)
            if self.error:
                raise self.error

    def test_a_refusal_sends_nothing_and_the_job_runs_once_the_route_is_back(self):
        model = self.Refuses()
        harness = self.harness(model)
        for _ in range(2):
            with self.assertRaisesRegex(NotSent, "^signed_out$"):
                harness.start(job())
        self.assertEqual((harness.usage(), harness.refusal(job().spec.digest)),
                         ((0, 0), "signed_out"))
        model.error = None
        with mock.patch.object(model_harness, "RETRY_SECONDS", 0):
            harness.start(job())
        finish(harness)
        self.assertEqual((harness.observe(job()).result, len(model.jobs)), (ANSWER, 1))
        self.assertIsNone(harness.refusal(job().spec.digest))

    def test_refusals_are_paced_for_that_input_only(self):
        clock, model = Clock(self), self.Refuses()
        harness, tried = self.harness(model), []
        for _ in range(2000):
            before = len(model.prepared)
            with self.assertRaises(NotSent):
                harness.start(job())
            if len(model.prepared) > before:
                tried.append(int(clock.now - 1000))
            clock.now += 1
        self.assertEqual(tried[:8], [0, 1, 2, 4, 8, 16, 32, 64])
        self.assertEqual({b - a for a, b in zip(tried[-3:], tried[-2:])}, {300})
        self.assertTrue(harness.waiting(job().spec.digest))
        model.error = None
        harness.start(job("other", "Something else."))
        finish(harness)
        self.assertEqual(len(model.jobs), 1)

    def test_the_text_of_a_refusal_is_only_repeated_if_it_is_a_code(self):
        model = self.Refuses()
        harness = self.harness(model)
        for text in ("Token abc", "", "a" * 41, "secret: 1"):
            model.error = NotSent(text)
            with self.subTest(text), self.assertRaisesRegex(NotSent, "^refused$"):
                harness.start(job("a", text))

    def test_any_other_error_proves_nothing(self):
        model = self.Refuses()
        model.error = ConnectionError("secret text")
        harness = self.harness(model)
        with self.assertRaises(RuntimeError) as caught:
            harness.start(job())
        self.assertNotIn("secret", str(caught.exception))
        model.error = None
        for handle in (harness, self.harness(model)):
            self.assertIs(handle.lookup(job()).presence, Presence.UNKNOWN)
            with self.assertRaises(RuntimeError):
                handle.start(job())
        self.assertEqual((model.jobs, harness.running), ([], 0))

    def test_intent_is_durable_before_it_and_its_loss_is_not_a_proof(self):
        class Dies(FakeModel):
            def prepare(inner, job):
                self.assertEqual(self.sql("SELECT state FROM runs"), [("sent",)])
                raise KeyboardInterrupt  # SIMULATED end of the process

        with self.assertRaises(KeyboardInterrupt):
            self.harness(Dies()).start(job())
        self.assertIs(self.harness().lookup(job()).presence, Presence.UNKNOWN)


class ProvenUnsentByRun(Folder):
    """`run` raised `NotSent`, which comes after `start` returned."""

    def setUp(self):
        super().setUp()
        self.model = FakeModel(NotSent("no_session"))
        self.first = self.harness(self.model)
        self.refs = self.first.start(job())
        finish(self.first)

    def test_it_failed_for_the_caller_who_holds_that_run(self):
        held = job(**self.refs)
        for harness in (self.first, self.harness(self.model)):
            seen = harness.observe(held)
            self.assertEqual((seen.progress, seen.detail),
                             (Progress.FAILED, "not_sent:no_session"))
            with self.assertRaises(RuntimeError):
                harness.start(held)
        self.assertEqual(len(self.model.jobs), 1)

    def test_it_never_happened_for_any_other_caller(self):
        model = FakeModel()
        harness = self.harness(model)
        seen = harness.observe(job())
        self.assertEqual((seen.progress, seen.refs), (Progress.UNKNOWN, {}))
        self.assertIs(harness.lookup(job()).presence, Presence.ABSENT)
        self.assertIs(harness.lookup(job(instructions="Other.")).presence, Presence.UNKNOWN)
        self.assertEqual((harness.usage(), harness.account()), ((0, 0), (0, 0, 0)))
        harness.start(job())
        finish(harness)
        self.assertEqual((harness.observe(job()).result, len(model.jobs)), (ANSWER, 1))
        self.assertIs(harness.lookup(job()).presence, Presence.FOUND)

    def test_repeating_it_is_paced(self):
        clock, harness, tried = Clock(self), self.first, []
        harness._refused.clear()
        for second in range(20):
            try:
                harness.start(job())
                tried.append(second)
                finish(harness)
            except NotSent:
                pass
            clock.now += 1
        self.assertEqual(tried, [0, 1, 2, 4, 8, 16])

    def test_an_error_that_only_looks_like_it_is_no_proof(self):
        odd = type("not_sent", (Exception,), {})
        for n, error in enumerate((RuntimeError("not_sent:x"), odd())):
            harness = self.harness(FakeModel(error))
            harness.start(job(f"b{n}"))
            finish(harness)
            self.assertIs(harness.lookup(job(f"b{n}")).presence, Presence.UNKNOWN)


class Recovering(Folder):
    def lose(self, *names, answers=True):
        """Sent, and the answer never came back. Returns the provider."""
        provider = Provider(self.dir, dies=True, answers=answers)
        for name in names:
            harness = self.harness(provider)
            harness.start(job(name))
            finish(harness)
        return provider

    def look(self, harness, sent):
        """Ask once, wait for the model, and ask again."""
        harness.observe(sent)
        finish(harness)
        return harness.observe(sent)

    def test_the_exact_answer_comes_from_the_providers_record(self):
        self.lose("a1", "a2")
        provider = Provider(self.dir)
        harness = self.harness(provider)
        self.assertIs(harness.lookup(job("a1")).presence, Presence.UNKNOWN)
        finish(harness)
        self.assertIs(harness.lookup(job("a1")).presence, Presence.FOUND)
        self.assertEqual(harness.observe(job("a1")).result, ANSWER + b"a1")
        self.assertEqual(self.look(harness, job("a2")).result, ANSWER + b"a2")
        self.assertEqual((provider.asked, provider.sends()), (["a1", "a2"], ["a1", "a2"]))
        again = self.harness(FakeModel())  # it is on record now
        self.assertEqual(again.observe(job("a1")).result, ANSWER + b"a1")

    def test_a_killed_process_after_the_send(self):
        """REAL process kill. The provider had written its answer down, or it had not."""
        for name, answers in (("a1", True), ("a2", False)):
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", LOST, str(self.ledger), name, str(int(answers))],
                cwd=ROOT, stdout=subprocess.PIPE)
            try:
                self.assertEqual(child.stdout.readline().strip(), b"sent")
            finally:
                child.kill()
                child.wait(WAIT)
                child.stdout.close()
        for _ in range(3):  # restarts
            provider = Provider(self.dir)
            harness = self.harness(provider)
            self.assertEqual(self.look(harness, job("a1")).result, ANSWER + b"a1")
            self.assertIs(self.look(harness, job("a2")).progress, Progress.UNKNOWN)
            with self.assertRaises(RuntimeError):
                harness.start(job("a2"))
            self.assertEqual(harness.account(), (0, 1, 2))
        self.assertEqual(provider.sends(), ["a1", "a2"])

    def test_no_evidence_leaves_it_unknown(self):
        self.lose("a1", answers=False)
        for answer in (None, "text", bytearray(ANSWER), ConnectionError("secret text")):
            model = FakeModel()
            model.recover = mock.Mock(side_effect=[answer])
            harness = self.harness(model)
            with self.subTest(answer):
                seen = self.look(harness, job("a1"))
                self.assertEqual((seen.progress, seen.result), (Progress.UNKNOWN, None))
                self.assertIs(harness.lookup(job("a1")).presence, Presence.UNKNOWN)
                with self.assertRaises(RuntimeError):
                    harness.start(job("a1"))
                finish(harness)
                self.assertNotIn("secret", str(harness.unresolved("a1")))
                self.assertEqual((harness.unresolved("a1")[1], model.jobs), (True, []))
                self.assertEqual(harness.open_runs, 0)

    def test_only_for_the_same_order_and_run(self):
        self.lose("a1")
        provider = Provider(self.dir)
        harness = self.harness(provider)
        for wrong in (job("a1", "Other."), job("a1", run="another-run"), job("never")):
            self.assertIs(self.look(harness, wrong).progress, Progress.UNKNOWN)
        self.assertEqual(provider.asked, [])

    def test_neither_answered_nor_unsent_nor_running_jobs_are_looked_for(self):
        for model, hold in ((FakeModel(), False), (FakeModel(NotSent("x")), False),
                            (FakeModel(hold=True), True)):
            model.recover = mock.Mock(return_value=b"wrong")
            sent = job(f"a{id(model)}")
            harness = self.harness(model)
            harness.start(sent)
            hold or finish(harness)
            for _ in range(3):
                harness.observe(sent)
                harness.lookup(sent)
            model.recover.assert_not_called()

    def test_the_first_recorded_answer_stands(self):
        self.lose("a1", answers=False)
        slow, asked = threading.Event(), threading.Event()
        self.addCleanup(slow.set)

        def late(job):
            asked.set()
            slow.wait(WAIT)
            return b"second"
        models = FakeModel(), FakeModel()
        models[0].recover, models[1].recover = late, lambda job: b"first"
        behind, ahead = map(self.harness, models)
        behind.observe(job("a1"))
        self.assertTrue(asked.wait(WAIT))
        self.assertEqual(self.look(ahead, job("a1")).result, b"first")
        slow.set()
        finish(behind)
        for handle in (behind, ahead):
            self.assertEqual(handle.observe(job("a1")).result, b"first")
        self.assertEqual(ahead.usage(), (0, 1))

    def test_a_run_that_returns_after_its_answer_was_found_changes_nothing(self):
        model = FakeModel(b"late", hold=True)
        running = self.harness(model)
        running.start(job("a1"))
        other = FakeModel()
        other.recover = lambda job: b"found"
        self.assertEqual(self.look(self.harness(other), job("a1")).result, b"found")
        model.release.set()
        finish(running)
        self.assertEqual(running.observe(job("a1")).result, b"found")

    def test_searches_are_paced_and_one_that_hangs_holds_up_no_other_work(self):
        self.lose("a1", "a2", answers=False)
        clock, hang = Clock(self), threading.Event()
        self.addCleanup(hang.set)
        provider = Provider(self.dir)
        look = provider.recover

        def recover(job):
            look(job)
            if job.attempt_id == "a2":
                hang.wait(WAIT)
        provider.recover = recover
        harness, asked = self.harness(provider), []
        harness.observe(job("a2"))
        for second in range(20):
            before = provider.asked.count("a1")
            harness.observe(job("a1"))
            self.until(lambda: harness.active == 1)
            if provider.asked.count("a1") > before:
                asked.append(second)
            clock.now += 1
        self.assertEqual(asked, [0, 1, 2, 4, 8, 16])
        self.assertEqual(provider.asked.count("a2"), 1)
        harness.start(job("a3"))
        self.until(lambda: harness.running == 0)
        self.assertEqual(harness.observe(job("a3")).result, ANSWER + b"a3")

    def test_search_once(self):
        self.lose("a1", answers=False)
        provider = Provider(self.dir)
        harness = ModelHarness(provider, self.ledger, search_once=True)
        for _ in range(4):
            self.look(harness, job("a1"))
        self.assertEqual(provider.asked, ["a1"])

    def test_one_slot_while_checking_and_while_the_provider_is_still_running(self):
        self.lose("a1", answers=False)
        clock, model = Clock(self), FakeModel()
        model.capacity = 1
        checked, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        def recover(sent):
            checked.set()
            resume.wait(WAIT)
            raise T3Running("still running")

        model.recover = recover
        harness = self.harness(model)
        self.assertEqual(harness.pending(), {"a1"})
        for _ in range(2):
            self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
            self.assertTrue(checked.wait(WAIT))
            self.assertEqual((harness.active, harness.open_runs), (1, 1))
            resume.set()
            finish(harness)
            self.assertEqual((harness.active, harness.running, harness.open_runs), (0, 0, 1))
            self.assertFalse(harness.probe().ready)
            with self.assertRaisesRegex(NotSent, "at_capacity"):
                harness.start(job("a2"))
            checked.clear()
            resume.clear()
            clock.now += 1
        model.recover = lambda sent: ANSWER
        self.assertEqual(self.look(harness, job()).result, ANSWER)
        self.assertEqual((harness.pending(), harness.open_runs, harness.usage()), (set(), 0, (0, 1)))
        self.assertTrue(harness.probe().ready)
        self.assertEqual(model.jobs, [])

    def test_a_native_writer_holds_only_its_model_until_the_evidence_is_gone(self):
        self.lose("a1", answers=False)
        model = FakeModel()
        model.own = FakeModel()
        model.capacity = model.own.capacity = 1
        model.recover = mock.Mock(side_effect=[NativeRunning("events_open"), None])
        harness = self.harness(model)
        harness.observe(job())
        finish(harness)
        self.assertEqual(harness.open_runs, 1)
        self.assertFalse(harness.probe().ready)
        self.assertTrue(harness.probe(own_work=True).ready)
        harness.start(Job("personal", job().spec, own_work=True))
        finish(harness)
        self.assertIs(harness.lookup(job()).presence, Presence.UNKNOWN)
        finish(harness)
        self.assertEqual((harness.open_runs, model.recover.call_count), (0, 2))
        self.assertTrue(harness.probe().ready)
        with self.assertRaises(RuntimeError):
            harness.start(job())
        self.assertEqual((model.jobs, len(model.own.jobs)), ([], 1))

    def test_a_failed_wait_keeps_its_slot_until_the_first_check(self):
        model = FakeModel(T3Error())
        model.recover = mock.Mock(return_value=None)
        harness = self.harness(model)
        harness.start(job())
        finish(harness)
        self.assertEqual((harness.running, harness.open_runs), (0, 1))
        harness.observe(job())
        finish(harness)
        self.assertEqual(harness.open_runs, 0)
        model.recover.assert_called_once()


class Stopping(Folder):
    def test_withdraw_stops_only_the_named_job(self):
        first, second = FakeModel(hold=True), FakeModel(hold=True)
        one, two = self.harness(first), self.harness(second)
        one.start(job("a1"))
        two.start(job("a2"))
        self.assertTrue(first.entered.wait(WAIT) and second.entered.wait(WAIT))
        self.assertEqual(one.withdraw(job("a2")), "unknown_if_stopped")
        self.assertFalse(first.stops[0].is_set() or second.stops[0].is_set())
        self.assertEqual(one.withdraw(job("a1")), "stop_requested")
        finish(one)
        self.assertEqual(one.withdraw(job("a1")), "already_ended")
        self.assertIs(one.observe(job("a1")).progress, Progress.UNKNOWN)
        self.assertFalse(second.stops[0].is_set())
        second.release.set()
        finish(two)
        self.assertEqual(two.observe(job("a2")).result, ANSWER)

    def test_a_result_that_arrives_after_withdrawal_is_kept(self):
        model = FakeModel(hold=True, heeds_stop=False)
        harness = self.harness(model)
        harness.start(job())
        self.assertEqual([harness.withdraw(job()) for _ in range(2)], ["stop_requested"] * 2)
        self.assertIs(harness.observe(job()).progress, Progress.RUNNING)
        model.release.set()
        finish(harness)
        # The stop may have come before the model was called at all.
        self.assertEqual(harness.observe(job()).result, ANSWER if model.jobs else None)

    def test_close_stops_the_run_and_refuses_new_ones(self):
        model = FakeModel(hold=True)
        harness = self.harness(model)
        harness.start(job())
        self.assertTrue(model.entered.wait(WAIT))
        harness.close()
        harness.close()
        self.assertTrue(model.stops[0].is_set())
        self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
        self.assertFalse(harness.probe().ready)
        with self.assertRaises(NotSent):
            harness.start(job("a2"))
        with self.assertRaises(RuntimeError):  # not NotSent: this one was sent
            harness.start(job())
        self.assertEqual(harness.usage(), (0, 1))

    def test_close_does_not_wait_forever(self):
        model = FakeModel(hold=True, heeds_stop=False)
        harness = self.harness(model)
        harness.start(job())
        self.assertTrue(model.entered.wait(WAIT))
        thread = harness._live["a1"].thread
        with mock.patch.object(model_harness, "CLOSE_SECONDS", 0.05):
            harness.close()
        self.assertTrue(thread.is_alive() and thread.daemon)
        self.assertEqual(self.harness().usage(), (1, 1))
        model.release.set()
        thread.join(WAIT)
        self.assertEqual(harness.observe(job()).result, ANSWER)


class Probing(Folder):
    def test_confinement_is_only_ever_the_models_claim(self):
        plain = self.harness().probe()
        self.assertTrue(plain.ready)
        self.assertEqual((plain.capabilities, plain.confined, plain.kinds),
                         (EXCHANGE_CAPABILITIES, frozenset(), None))
        claims = Readiness((Check("fake", True),), EXCHANGE_CAPABILITIES, EXCHANGE_CAPABILITIES,
                           ("limit",), frozenset({"text"}))
        seen = self.harness(FakeModel(readiness=claims)).probe()
        self.assertEqual((seen.confined, seen.kinds, seen.limits[0]),
                         (EXCHANGE_CAPABILITIES, frozenset({"text"}), "limit"))

    def test_a_model_that_is_not_ready_or_checked_nothing_is_not_ready(self):
        for readiness in (Readiness(()), Readiness((Check("login", False),)), OSError("gone")):
            with self.subTest(readiness):
                model = FakeModel(readiness=readiness)
                self.assertFalse(self.harness(model).probe().ready)
                self.assertEqual(model.jobs, [])


CHILD = """
import sys, threading
from pathlib import Path
from swarm import OrderSpec
from swarm.harness import Job
from swarm.model_harness import ModelHarness

class Model:  # SIMULATED
    def run(self, job, stop):
        print("called", flush=True)
        threading.Event().wait()

harness = ModelHarness(Model(), Path(sys.argv[1]))
harness.start(Job("a1", OrderSpec("text", "Do it.", inputs={"in.txt": b"\\r\\n\\xff"})))
threading.Event().wait()
"""


LOST = """
import sys, threading
from pathlib import Path
sys.path.insert(0, "tests")
from test_model_harness import Provider, job
from swarm.model_harness import ModelHarness

class Hangs(Provider):  # SIMULATED: sent, and the answer never comes back
    def run(self, job, stop):
        super().run(job, stop)
        print("sent", flush=True)
        threading.Event().wait()

ledger = Path(sys.argv[1])
ModelHarness(Hangs(ledger.parent, answers=sys.argv[3] == "1"), ledger).start(job(sys.argv[2]))
threading.Event().wait()
"""


class ProcessLoss(Folder):
    def test_a_killed_process_leaves_an_unknown_run_that_is_never_repeated(self):
        """REAL process, killed while its simulated model runs."""
        child = subprocess.Popen([sys.executable, "-B", "-c", CHILD, str(self.ledger)], cwd=ROOT,
                                 stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(), b"called")
        finally:
            child.kill()
            child.wait(WAIT)
            child.stdout.close()
        model = FakeModel()
        for _ in range(3):
            harness = self.harness(model)
            self.assertIs(harness.lookup(job()).presence, Presence.UNKNOWN)
            self.assertIs(harness.observe(job()).progress, Progress.UNKNOWN)
            self.assertEqual(harness.withdraw(job()), "unknown_if_stopped")
            with self.assertRaises(RuntimeError):
                harness.start(job())
            self.assertEqual(harness.usage(), (1, 1))
        self.assertEqual(model.jobs, [])
        self.assertTrue(harness.probe().ready)  # other work may go on
        harness.start(job("a2"))
        finish(harness)
        self.assertEqual(harness.observe(job("a2")).result, ANSWER)


class WithRunner(Base):
    """REAL runner, hub, journal and consent around a SIMULATED model."""

    def setUp(self):
        super().setUp()
        self.ledger = self.dir / "runs.db"
        create_ledger(self.ledger)

    def use(self, model):
        """A new process: only files survive."""
        harness = ModelHarness(model, self.ledger)
        self.addCleanup(harness.close)
        self.addCleanup(model.release.set)
        self.restart(harness)
        return harness

    def test_a_serial_model_gets_two_orders_in_turn(self):
        model = FakeModel(hold=True)
        model.capacity = 1
        harness = self.use(model)
        self.order("o1")
        self.order("o2")
        tick = self.runner.tick()
        self.assertEqual(tick.skipped, {"o2": "harness_not_ready"})
        self.assertEqual(self.runner.tick().held, {})
        self.only("running", "o1")
        model.release.set()
        finish(harness)
        self.runner.tick()  # delivers o1 and starts o2
        finish(harness)
        self.runner.tick()
        for order in ("o1", "o2"):
            self.assertEqual(self.only("settled", order).result, ANSWER)
        self.assertEqual([j.attempt_id for j in model.jobs],
                         [self.only(order=o).attempt_id for o in ("o1", "o2")])

    def test_restart_with_a_recorded_result_delivers_it(self):
        model = FakeModel()
        harness = self.use(model)
        self.order()
        self.runner.tick()
        finish(harness)
        later = FakeModel(b"other")
        self.use(later)
        self.runner.tick()
        self.assertEqual(self.only("settled").result, ANSWER)
        self.assertEqual((len(model.jobs), later.jobs), (1, []))

    def test_restart_during_a_run_holds_it_without_another_run(self):
        model = FakeModel(hold=True)
        self.use(model)
        self.order()
        self.runner.tick()
        attempt = self.only("running").attempt_id
        later = FakeModel()
        self.use(later)
        for _ in range(3):
            self.assertEqual(self.runner.tick().held, {attempt: "result_unknown"})
        self.only("running")
        self.assertEqual(later.jobs, [])

    def test_lost_between_intent_and_answer_stays_uncertain(self):
        class Dies(ModelHarness):
            """SIMULATED: recorded, but the caller never hears back and the run is gone."""
            def start(self, job):
                super().start(job)
                self.close()
                raise ConnectionError("SIMULATED")

        model = FakeModel(hold=True)
        harness = Dies(model, self.ledger)
        self.order()
        self.restart(harness).tick()
        attempt = self.only("uncertain").attempt_id
        later = FakeModel()
        self.use(later)
        for _ in range(3):
            self.assertEqual(self.runner.tick().held, {attempt: "uncertain"})
        self.assertEqual(later.jobs, [])

    def test_orders_run_together_and_each_settles_once(self):
        model = FakeModel(hold=True)
        harness = self.use(model)
        orders = [f"o{n}" for n in range(6)]
        for order in orders:
            self.order(order)
        self.assertEqual(self.runner.tick().skipped, {})
        self.assertEqual((harness.running, {self.only("running", o).state for o in orders}),
                         (6, {"running"}))
        model.release.set()
        finish(harness)
        for _ in range(3):
            self.runner.tick()
        for order in orders:
            self.assertEqual(self.only("settled", order).result, ANSWER)
        self.assertEqual((len(model.jobs), self.laptop_port.count("submit")), (6, 6))

    def settles_once(self, provider, harness):
        """From the provider's record, with one send ever, also after its answer was lost."""
        self.runner.tick()  # has the model look
        finish(harness)
        self.laptop_port.lose = {"submit": 1}
        for _ in range(4):
            self.runner.tick()
        attempt = self.only("settled")
        self.assertEqual(attempt.result, ANSWER + attempt.attempt_id.encode())
        self.assertEqual(provider.sends(), [attempt.attempt_id])
        events = [event for event, _ in self.journal.events(attempt.attempt_id)]
        self.assertEqual(events.count("settled"), 1)
        self.assertEqual(self.planner.order("o1").status, "in_review")
        self.assertEqual(len(self.ana.attempts()), 1)

    def test_a_lost_run_is_settled_from_the_providers_record(self):
        lost = self.use(Provider(self.dir, dies=True))
        self.order()
        self.runner.tick()
        finish(lost)
        provider = Provider(self.dir)
        self.settles_once(provider, self.use(provider))

    def test_an_uncertain_send_is_settled_from_the_providers_record(self):
        class Dies(ModelHarness):
            """SIMULATED: it was sent, but the caller never hears back."""
            def start(self, job):
                super().start(job)
                finish(self)
                raise ConnectionError("SIMULATED")

        self.order()
        first = Provider(self.dir, dies=True)
        first.recover = lambda job: None  # only the restarted provider can look up the answer
        self.restart(Dies(first, self.ledger)).tick()
        self.only("uncertain")
        provider = Provider(self.dir)
        self.settles_once(provider, self.use(provider))

    def test_a_refused_order_is_released_and_done_later(self):
        model = Preparing.Refuses()
        harness = self.use(model)
        self.order()
        self.assertEqual(self.runner.tick().skipped, {"o1": "harness_not_sent"})
        self.only("released")
        model.error = None
        self.runner.tick()
        finish(harness)
        self.runner.tick()
        self.assertEqual([a.state for a in self.journal.attempts("demo")], ["released", "settled"])
        self.assertEqual(len(model.jobs), 1)

    def test_a_run_whose_start_was_not_heard_of_and_proved_unsent_is_offered_again(self):
        class Dies(ModelHarness):
            def start(self, job):
                super().start(job)
                finish(self)
                raise ConnectionError("SIMULATED")

        self.order()
        self.restart(Dies(FakeModel(NotSent("no_session")), self.ledger)).tick()
        model = FakeModel()
        harness = self.use(model)
        self.runner.tick()
        self.runner.tick()
        finish(harness)
        self.runner.tick()
        self.assertEqual([a.state for a in self.journal.attempts("demo")], ["released", "settled"])
        self.assertEqual(len(model.jobs), 1)

    def test_withdrawn_permission_stops_the_run_once(self):
        model = FakeModel(hold=True)
        harness = self.use(model)
        self.order()
        self.runner.tick()
        self.assertTrue(model.entered.wait(WAIT))
        self.ana.withdraw("own")
        self.runner.tick()
        attempt = self.only("running")
        self.assertEqual((attempt.denied, attempt.withdrawal), ("withdrawn", "stop_requested"))
        finish(harness)
        self.assertEqual(self.runner.tick().held, {attempt.attempt_id: "result_unknown"})
        self.assertEqual((len(model.jobs), self.laptop_port.count("submit")), (1, 0))


if __name__ == "__main__":
    unittest.main()
