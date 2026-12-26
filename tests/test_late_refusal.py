"""A model that proves only after `start` returned that it sent nothing. Its order is tried again
for as long as it takes, because the hub was not yet told that it was sent. What may have been
sent is still never sent again.

REAL: the hub, the runner, its journal, local consent, `ModelHarness` with its ledger and
threads, and restarts on the same files.
SIMULATED: every model, `ScriptedHarness`, lost hub answers and the time that paces refusals.
"""

import threading
import unittest

from swarm import OrderSpec, model_harness
from swarm.harness import Lookup, NotSent, Observation, Presence, Progress
from swarm.journal import StaleTransition
from swarm.model_harness import ModelHarness, create_ledger
from swarm.service import _Gate
from test_model_harness import ANSWER, Clock, FakeModel, Provider, finish
from test_runner import Base, Crash, ScriptedHarness

MANY = 7


class Late(Base):
    def setUp(self):
        super().setUp()
        self.pace = Clock(self)
        self.ledger = self.dir / "runs.db"
        create_ledger(self.ledger)

    def afresh(self):
        """Another project, for the next of several cases in one test."""
        self.doCleanups()
        self.setUp()

    def use(self, model, kind=ModelHarness, gate=False):
        """A new process: only files survive."""
        harness = kind(model, self.ledger)
        self.addCleanup(harness.close)
        self.addCleanup(model.release.set)
        self.restart(_Gate(harness, threading.Event()) if gate else harness)
        return harness

    def tick(self):
        """One tick, after every wait for a refused order is over."""
        self.pace.now += 2 * model_harness.RETRY_SECONDS
        return self.runner.tick()

    def attempts(self):
        return [a for a in self.journal.attempts("demo") if a.order_id == "o1"]

    def states(self):
        return [a.state for a in self.attempts()]

    def reports(self, attempt_id):
        """What the hub was told about this attempt, without repeats."""
        return list(dict.fromkeys(args[1] for op, args in self.laptop_port.calls
                                  if op == "report" and args[0] == attempt_id))

    def at_hub(self):
        return {a.attempt_id: a.state for a in self.ana.attempts()}

    def assertSettledOnce(self, released):
        *unsent, last = self.attempts()
        self.assertEqual([a.state for a in unsent], ["released"] * released)
        self.assertEqual((last.state, self.hub_state()), ("settled", "in_review"))
        self.assertEqual(self.at_hub(), {**{a.attempt_id: "released" for a in unsent},
                                         last.attempt_id: "submitted"})
        self.assertEqual([self.reports(a.attempt_id) for a in unsent], [["unsent"]] * released)
        self.assertEqual(self.reports(last.attempt_id)[-1], "sent")
        self.assertEqual([args[0] for op, args in self.laptop_port.calls if op == "submit"],
                         [last.attempt_id])
        settled = [a.attempt_id for a in self.ana.attempts() if a.settled]
        self.assertEqual(settled, [last.attempt_id])
        return last


class Refused(Late):
    def test_many_late_refusals_with_restarts_and_then_one_settlement(self):
        for gate in (False, True):  # directly, and as the installed service uses it
            with self.subTest(gate=gate):
                self.afresh()
                self.order(units=5)
                for n in range(1, MANY + 1):
                    harness = self.use(FakeModel(NotSent("busy")), gate=gate)
                    self.tick()
                    finish(harness)
                    self.use(FakeModel(NotSent("busy")), gate=gate).close()  # takes nothing new
                    tick = self.tick()
                    self.assertEqual((tick.held, self.states()), ({}, ["released"] * n))
                    self.assertEqual(self.hub_state(), "open")
                healthy = Provider(self.dir)
                harness = self.use(healthy, gate=gate)
                self.tick()
                finish(harness)
                harness = self.use(healthy, gate=gate)
                for _ in range(3):
                    self.tick()
                    finish(harness)
                last = self.assertSettledOnce(MANY)
                self.assertEqual(last.result, ANSWER + last.attempt_id.encode())
                self.assertEqual(healthy.sends(), [last.attempt_id])
                self.assertEqual([a.settled_units for a in self.ana.attempts() if a.settled], [5])

    def test_the_same_process_recovers_too(self):
        model = FakeModel(NotSent("busy"))
        harness = self.use(model)
        self.order()
        for _ in range(MANY):
            self.assertEqual(self.tick().needs_person(), {})
            finish(harness)
        model.answer = ANSWER
        for _ in range(3):
            self.tick()
            finish(harness)
        self.assertSettledOnce(MANY)
        self.assertEqual(len(model.jobs), MANY + 1)

    def test_nothing_is_called_sent_while_it_runs_and_the_result_proves_it(self):
        model = FakeModel(hold=True)
        harness = self.use(model)
        self.order()
        for _ in range(3):
            self.assertEqual((self.tick().held, self.hub_state()), ({}, "working"))
        attempt = self.only("running")
        self.assertEqual(self.reports(attempt.attempt_id), [])
        self.assertEqual(self.at_hub(), {attempt.attempt_id: "started"})
        model.release.set()
        finish(harness)
        self.tick()
        self.assertSettledOnce(0)
        self.assertIn("run", attempt.refs)

    def test_a_lost_or_unanswered_report_of_the_refusal(self):
        # If the hub did record it and only its answer was lost, the order is open again at once.
        for fault, released in (("drop", 1), ("lose", 2)):
            with self.subTest(fault):
                self.afresh()
                harness = self.use(FakeModel(NotSent("busy")))
                self.order()
                self.tick()
                finish(harness)
                setattr(self.laptop_port, fault, {"report": 5})
                self.tick()
                finish(harness)
                self.assertEqual((self.states()[0], len(self.states())), ("released", released))
                setattr(self.laptop_port, fault, {})
                harness = self.use(FakeModel())
                for _ in range(2):
                    self.tick()
                    finish(harness)
                self.assertSettledOnce(released)

    def test_the_process_stops_before_the_refusal_is_in_the_journal(self):
        harness = self.use(FakeModel(NotSent("busy")))
        self.order()
        self.tick()
        finish(harness)

        def stops(*args, **kwargs):
            raise Crash
        self.journal.move = stops
        with self.assertRaises(Crash):
            self.tick()
        harness = self.use(FakeModel())
        self.only("running")
        for _ in range(2):
            self.tick()
            finish(harness)
        self.assertSettledOnce(1)


class SendingWithoutIdentifiers(Late):
    """`start` never answered, so the journal has no run to ask about."""

    class Dies(ModelHarness):
        def start(self, job):
            super().start(job)
            raise ConnectionError("SIMULATED")

    def test_found_while_running_is_no_proof_of_a_send(self):
        model = FakeModel(NotSent("busy"), hold=True)
        harness = self.use(model, self.Dies)
        self.order()
        self.tick()
        attempt = self.only("running")  # `lookup` found the run in progress
        self.assertIn("run", attempt.refs)
        self.assertEqual(self.reports(attempt.attempt_id), [])
        model.release.set()
        finish(harness)
        harness = self.use(FakeModel())
        for _ in range(2):
            self.tick()
            finish(harness)
        self.assertSettledOnce(1)

    def test_the_process_stops_right_after_start(self):
        for answer, released in ((NotSent("busy"), 1), (ANSWER, 0)):
            with self.subTest(answer):
                self.afresh()
                harness = self.use(FakeModel(answer))
                self.order()
                move = self.journal.move

                def stops(attempt, to, **facts):
                    if to == "running":
                        raise Crash
                    return move(attempt, to, **facts)
                self.journal.move = stops
                with self.assertRaises(Crash):
                    self.tick()
                finish(harness)
                harness = self.use(FakeModel())
                self.only("sending")
                for _ in range(2):
                    self.tick()
                    finish(harness)
                self.assertSettledOnce(released)

    def test_uncertain_and_then_found_again(self):
        self.order()
        model = Provider(self.dir, dies=True)
        model.recover = lambda job: None  # its answer is on file, but only a later process finds it
        first = self.use(model, self.Dies)
        start = first.start

        def start_and_end(job):
            try:
                start(job)
            finally:
                finish(first)
        first.start = start_and_end
        self.tick()
        self.only("uncertain")
        provider = Provider(self.dir)
        harness = self.use(provider)
        for _ in range(3):
            self.tick()
            finish(harness)
        last = self.assertSettledOnce(0)
        self.assertEqual(self.reports(last.attempt_id), ["uncertain", "sent"])
        self.assertEqual(provider.sends(), [last.attempt_id])


class MayHaveBeenSent(Late):
    def reoffer(self):
        """SIMULATED: the hub offers `o1` whatever it knows about it."""
        [offer] = [o for o in self.laptop_port.port.offers() if o.order_id == "o1"]
        self.laptop_port.offers = lambda: (offer,)

    def test_an_unclear_end_after_refusals_is_never_sent_again(self):
        self.order()
        self.reoffer()
        harness = self.use(FakeModel(NotSent("busy")))
        for _ in range(MANY):
            self.tick()
            finish(harness)
        lost = Provider(self.dir, dies=True, answers=False)
        harness = self.use(lost)
        self.tick()  # releases the last refusal and sends
        finish(harness)
        attempt = self.attempts()[-1]
        provider = Provider(self.dir)
        for _ in range(MANY):
            harness = self.use(provider)
            tick = self.tick()
            finish(harness)
            self.assertEqual((tick.held, tick.skipped),
                             ({attempt.attempt_id: "result_unknown"}, {"o1": "result_unknown"}))
        self.assertEqual(self.states(), ["released"] * MANY + ["running"])
        self.assertEqual(provider.sends(), [attempt.attempt_id])
        self.assertEqual((self.reports(attempt.attempt_id), self.hub_state()), ([], "working"))
        (self.dir / f"answer-{attempt.attempt_id}").write_bytes(b"found")  # evidence at last
        for _ in range(3):
            self.tick()
            finish(harness)
        self.assertEqual(self.assertSettledOnce(MANY).result, b"found")
        self.assertEqual(provider.sends(), [attempt.attempt_id])

    def test_a_run_lost_with_its_process_stays_unknown(self):
        self.use(FakeModel(hold=True))
        self.order()
        self.reoffer()
        self.tick()
        attempt = self.only("running")
        later = FakeModel()
        for _ in range(MANY):
            self.use(later)
            self.assertEqual(self.tick().held, {attempt.attempt_id: "result_unknown"})
        self.only("running")
        self.assertEqual((later.jobs, self.reports(attempt.attempt_id)), ([], []))

    def test_an_unreadable_ledger_ends_nothing(self):
        harness = self.use(FakeModel(NotSent("busy")))
        self.order()
        self.tick()
        finish(harness)
        look = harness.lookup
        harness.lookup = lambda job: Lookup(Presence.UNKNOWN, detail="ledger: SIMULATED")
        attempt = self.only()
        for _ in range(3):
            self.assertEqual(self.tick().held, {attempt.attempt_id: "result_unknown"})
        self.only("running")
        harness.lookup = look
        harness.close()
        self.tick()
        self.only("released")


class Permission(Late):
    def test_a_run_stopped_with_an_unclear_end_stays_unknown(self):
        model = FakeModel(hold=True)
        harness = self.use(model)
        self.order()
        self.tick()
        self.assertTrue(model.entered.wait(20))
        self.ana.withdraw("own")
        self.tick()
        self.assertEqual(self.only("running").withdrawal, "stop_requested")
        finish(harness)
        self.assertEqual(list(self.tick().held.values()), ["result_unknown"])
        self.assertEqual(len(model.jobs), 1)

    def test_refused_after_the_share_ended(self):
        model = FakeModel(NotSent("stopped"), hold=True, heeds_stop=False)
        harness = self.use(model)
        self.order()
        self.tick()
        self.assertTrue(model.entered.wait(20))
        self.ana.withdraw("own")
        self.tick()
        model.release.set()
        finish(harness)
        for _ in range(3):
            tick = self.tick()
            self.assertEqual((tick.held, tick.skipped), ({}, {}))
        attempt = self.only("released")
        self.assertEqual(self.at_hub(), {attempt.attempt_id: "released"})
        self.assertEqual(len(model.jobs), 1)

    def test_refused_after_the_order_was_revised(self):
        model = FakeModel(NotSent("busy"), hold=True, heeds_stop=False)
        model.capacity = 1
        harness = self.use(model)
        self.order()
        self.tick()
        self.assertTrue(model.entered.wait(20))
        self.planner.revise("o1", 1, OrderSpec("citation", "Do it better."))
        self.tick()
        model.release.set()
        finish(harness)
        model.answer = ANSWER
        for _ in range(3):
            self.tick()
            finish(harness)
        self.assertEqual({(a.revision, a.state) for a in self.attempts()},
                         {(1, "released"), (2, "settled")})
        self.assertEqual(len(model.jobs), 2)


class Scripted(ScriptedHarness):
    """SIMULATED: ends without a result, with chosen evidence about the send."""

    def observe(self, job):
        return Observation(Progress.FAILED, units=2)


class AnyHarness(Late):
    def ended(self, presence, late):
        self.afresh()
        harness = Scripted()
        harness.presence = presence
        if late is not None:
            harness.may_refuse_late = late
        self.order()
        self.restart(harness).tick()
        return harness, self.runner.tick()

    def test_only_proof_of_absence_makes_a_failure_unsent(self):
        _, tick = self.ended(Presence.FOUND, True)
        attempt = self.only("failed")
        self.assertEqual((tick.held, self.hub_state()), ({}, "failed"))
        self.assertEqual((attempt.units, self.reports(attempt.attempt_id)), (2, ["failed"]))
        _, tick = self.ended(Presence.UNKNOWN, True)
        attempt = self.only("running")
        self.assertEqual(tick.held, {attempt.attempt_id: "result_unknown"})
        self.assertEqual(self.reports(attempt.attempt_id), [])
        self.ended(Presence.ABSENT, True)
        self.assertNotIn("failed", self.states())
        self.assertIn("released", self.states())

    def test_other_harnesses_report_the_send_at_once_and_cannot_take_it_back(self):
        for late in (None, False):
            harness, _ = self.ended(Presence.ABSENT, late)
            attempt = self.only("failed")
            self.assertEqual(self.reports(attempt.attempt_id), ["sent", "failed"])
            self.assertEqual(harness.sent, [attempt.attempt_id])

    def test_what_an_earlier_release_reported_as_sent_is_not_released(self):
        model = FakeModel(NotSent("busy"), hold=True)
        harness = self.use(model)
        harness.may_refuse_late = False  # as that release did
        self.order()
        self.tick()
        attempt = self.only("running")
        self.assertEqual(self.reports(attempt.attempt_id), ["sent"])
        with self.assertRaises(StaleTransition):
            self.journal.move(attempt, "released", report="unsent")
        model.release.set()
        finish(harness)
        self.use(FakeModel())
        self.tick()
        self.only("failed")
        self.assertEqual((self.hub_state(), self.reports(attempt.attempt_id)),
                         ("failed", ["sent", "failed"]))


if __name__ == "__main__":
    unittest.main()
