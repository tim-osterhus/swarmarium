"""What the runner does when it no longer knows something: whether a confirmed send
still has a result, or whether the hub already has the submission.

REAL: the hub, the journal, local consent, and `ManifestHarness` where named.
SIMULATED: lost answers (`FlakyPort`), harness evidence (`Lossy`) and crashes.
"""

import unittest
from dataclasses import replace

from swarm import local_consent as consent
from swarm.harness import Observation, Presence, Progress
from swarm.loopback import LoopbackClient, serve
from swarm.manifest_harness import ManifestHarness
from swarm import NotFound, new_token, sha256_hex
from test_runner import Base, Crash, ScriptedHarness


class Lossy(ScriptedHarness):
    """SIMULATED harness whose `observe` says exactly what the test chooses."""

    seen = Observation(Progress.UNKNOWN, detail="lost track of the run")

    def observe(self, job):
        if isinstance(self.seen, Exception):
            raise self.seen
        return self.seen


class LostResult(Base):
    """The send is certain. Only its result is not."""

    def running(self):
        self.harness = Lossy()
        self.order(units=5)
        self.restart()
        return self.runner.tick()

    def test_a_lost_result_is_held_and_nothing_else_happens(self):
        tick = self.running()
        attempt = self.only("running")
        self.assertEqual(tick.held, {attempt.attempt_id: "result_unknown"})
        events = self.journal.events(attempt.attempt_id)
        hub_events = self.ana.events().cursor
        for _ in range(3):
            self.assertEqual(self.restart().tick().held, {attempt.attempt_id: "result_unknown"})
        self.assertEqual(self.journal.events(attempt.attempt_id), events)
        self.assertEqual(self.ana.events().cursor, hub_events)
        self.assertEqual(self.harness.sent, [attempt.attempt_id])
        self.assertEqual(self.harness.withdrawn, [])
        self.assertEqual([args[1] for op, args in self.laptop_port.calls if op == "report"],
                         ["sent"])
        [seen] = self.ana.attempts()
        self.assertEqual((seen.state, seen.settled), ("running", False))

    def test_a_later_real_observation_finishes_the_same_attempt(self):
        self.running()
        attempt = self.only("running")
        self.harness.seen = Observation(Progress.RUNNING)
        self.assertEqual(self.runner.tick().held, {})
        self.harness.seen = Observation(Progress.UNKNOWN)
        self.assertEqual(self.runner.tick().held, {attempt.attempt_id: "result_unknown"})
        self.harness.seen = Observation(Progress.RESULT, b"late answer")
        self.assertEqual(self.runner.tick().held, {})
        self.assertEqual(self.only("settled").attempt_id, attempt.attempt_id)
        self.assertEqual(self.harness.sent, [attempt.attempt_id])

    def test_failed_probing_and_unusable_results_are_unknown_not_healthy(self):
        self.running()
        attempt = self.only("running")
        for seen in (OSError("SIMULATED"), Observation(Progress.RESULT, None)):
            with self.subTest(seen):
                self.harness.seen = seen
                self.assertEqual(self.runner.tick().held, {attempt.attempt_id: "result_unknown"})
                self.only("running")

    def test_not_knowing_whether_it_was_sent_is_a_different_answer(self):
        self.harness = Lossy()
        self.harness.start_error = TimeoutError("SIMULATED")
        self.order()
        self.restart()
        self.assertEqual(list(self.runner.tick().held.values()), ["uncertain"])
        self.harness.presence = Presence.FOUND
        self.assertEqual(list(self.runner.tick().held.values()), ["result_unknown"])
        self.assertEqual(self.hub_state(), "working")

    def test_a_withdrawn_permission_does_not_hide_the_lost_result(self):
        self.running()
        self.ana.withdraw("own")
        for _ in range(2):
            self.assertEqual(list(self.runner.tick().held.values()), ["result_unknown"])
        attempt = self.only("running")
        self.assertEqual((attempt.denied, attempt.withdrawal), ("withdrawn", "scripted"))
        self.assertEqual(self.harness.withdrawn, [attempt.attempt_id])

    def test_real_manifest_adapter_restarted_between_start_and_result(self):
        class Dies(ManifestHarness):
            def observe(self, job):
                raise Crash()

        self.order(kind="manifest")
        with self.assertRaises(Crash):
            self.restart(Dies()).tick()
        self.only("running")
        attempt = self.only()
        self.assertEqual(self.restart(ManifestHarness()).tick().held,
                         {attempt.attempt_id: "result_unknown"})


class SubmissionReceipt(Base):
    """The hub took the bytes, or it did not. The runner asks before it sends again."""

    def submitting(self, **fault):
        """A result whose `submit` got no answer. `fault` is `lose` or `drop`."""
        self.order(units=5)
        self.runner.tick()
        self.answer(self.only("running").attempt_id, b"answer")
        for how, count in fault.items():
            getattr(self.laptop_port, how)["submit"] = count
        self.runner.tick()
        return self.only("submitting")

    def counts(self):
        return self.laptop_port.count("submit"), self.laptop_port.count("submission_receipt")

    def test_lost_answer_is_settled_from_the_receipt_without_sending_bytes(self):
        attempt = self.submitting(lose=1)
        self.restart().tick()
        self.runner.tick()
        settled = self.only("settled")
        receipt = self.laptop_port.port.submission_receipt(attempt.attempt_id)
        self.assertEqual(settled.receipt_id, str(receipt.receipt_id))
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(self.ana.attempts()[0].settled_units, 5)

    def test_receipt_survives_every_kind_of_withdrawal(self):
        cases = {
            "local": lambda: consent.revoke(self.consent_path, "ana", "demo", "own"),
            "missing": self.consent_path.unlink,
            "unreadable": lambda: self.consent_path.write_bytes(b"{"),
        }
        attempt = self.submitting(lose=1)
        self.ana.withdraw("own")
        good = self.consent_path.read_bytes()
        for name, end in cases.items():
            with self.subTest(name):
                self.consent_path.write_bytes(good)
                end()
                self.laptop_port.lose["submission_receipt"] = 1
                self.assertIn("hub_unreachable", self.restart().tick().held[attempt.attempt_id])
                self.only("submitting")
        self.runner.tick()
        self.assertEqual(self.only("settled").denied, None)
        self.assertEqual(self.laptop_port.count("submit"), 1)

    def test_over_the_loopback_transport(self):
        """REAL sockets. The worker is a second device of the same owner."""
        code, token = new_token(), new_token()
        self.ana.enroll("ana-tower", "ana", ("worker",), code)
        self.hub.join(code, token)
        self.ana.withdraw("own")
        self.share("tower", "ana-tower")
        self.allow(consent.LocalShare("tower", "demo", "handoff"))
        with serve(self.hub.access) as port:
            self.laptop_port.port = LoopbackClient(port, token)
            self.submitting(lose=1)
            self.ana.withdraw("tower")
            consent.revoke(self.consent_path, "ana", "demo", "tower")
            self.restart().tick()
        self.only("settled")
        self.assertEqual(self.counts(), (1, 1))

    def test_a_submit_that_never_arrived_is_retried_while_permitted(self):
        self.submitting(drop=1)
        self.restart().tick()
        self.only("settled")
        self.assertEqual(self.counts(), (2, 0))

    def test_a_submit_that_never_arrived_is_not_retried_after_revocation(self):
        self.submitting(drop=1)
        consent.revoke(self.consent_path, "ana", "demo", "own")
        self.restart().tick()
        self.assertEqual(self.only("withheld").reason, "local_share_revoked")
        self.runner.tick()
        self.assertEqual(self.counts(), (1, 0))

    def test_no_receipt_means_no_settlement_and_no_bytes(self):
        attempt = self.submitting(lose=1)

        def missing(attempt_id):
            raise NotFound("receipt")

        self.laptop_port.submission_receipt = missing  # SIMULATED: the hub cannot prove it
        for _ in range(2):
            self.assertEqual(self.restart().tick().held,
                             {attempt.attempt_id: "submission_unproven"})
        self.only("submitting")
        del self.laptop_port.submission_receipt
        self.runner.tick()
        self.only("settled")
        self.assertEqual(self.laptop_port.count("submit"), 1)

    def test_a_receipt_must_match_this_attempt_exactly(self):
        attempt = self.submitting(lose=1)
        real = self.laptop_port.port.submission_receipt(attempt.attempt_id)
        wrong = [replace(real, op="report"), replace(real, subject="other")] + [
            replace(real, result={**real.result, name: value}) for name, value in (
                ("digest", sha256_hex(b"other")), ("attempt_id", "other"), ("order_id", "other"),
                ("revision", 2), ("input_digest", "0" * 64))]
        wrong.append(replace(real, result={"digest": attempt.result_digest}))
        for receipt in wrong:
            with self.subTest(receipt):
                self.assertFalse(self.runner._proves(receipt, attempt))
        self.assertTrue(self.runner._proves(real, attempt))
        self.laptop_port.submission_receipt = lambda _: wrong[2]
        self.runner.tick()
        self.assertEqual(self.only("conflict").reason, "receipt_mismatch")

    def test_a_slow_submit_that_lands_after_withholding_still_gets_its_receipt(self):
        """The request was in flight, the runner saw an open attempt with no
        permission, and only then did the hub take the bytes."""
        attempt = self.submitting(drop=1)
        consent.revoke(self.consent_path, "ana", "demo", "own")
        self.runner.tick()
        self.only("withheld")
        self.laptop_port.port.submit(attempt.attempt_id, b"answer", sha256_hex(b"answer"))
        self.restart().tick()
        self.only("settled")
        self.assertEqual(self.counts(), (1, 1))

    def test_a_journal_stranded_by_the_previous_release_is_settled(self):
        attempt = self.submitting(lose=1)
        attempt = self.journal.deny(attempt, "local_share_revoked")
        self.journal.move(attempt, "withheld", reason="submitted_without_receipt")
        self.restart().tick()
        self.only("settled")
        self.assertEqual(self.counts(), (1, 1))


class RecoveryDuringATick(Base):
    """The owner recovers an attempt onto `late`, and `late` ends, after the tick has
    asked the hub where things stand. `own` stands throughout, here and at the hub, so
    the tick's first answer names a share that would still allow delivery."""

    MOST_RESUMES = 20  # far above any tick here; it only stops an endless one

    def setUp(self):
        super().setUp()
        self.share("late", "ana-laptop", max_attempts=0)
        self.allow(*(consent.LocalShare(name, "demo", "handoff") for name in ("own", "late")))
        self.order("o1")
        self.restart(ScriptedHarness()).tick()
        self.attempt = self.only("running")
        self.harness.results = {"citation": b"answer"}

    def tick(self, then=lambda: None):
        """One tick. `then` happens just after the hub's first answer to it."""
        resume, count = self.laptop_port.port.resume, 0

        def counted(*args):
            nonlocal count
            count += 1
            if count > self.MOST_RESUMES:
                raise Crash()  # not an Exception, so the runner cannot carry on
            page = resume(*args)
            if count == 1:
                then()
            return page

        self.laptop_port.resume = counted
        try:
            return self.runner.tick()
        except Crash:
            self.fail(f"tick did not return within {self.MOST_RESUMES} resumes;"
                      f" {len(self.events())} events, {self.submits()} submits")
        finally:
            del self.laptop_port.resume

    def recover(self):
        self.ana.recover(self.attempt.attempt_id, "late")

    def recover_then_withdraw(self):
        self.recover()
        self.ana.withdraw("late")

    def events(self):
        return self.journal.events(self.attempt.attempt_id)

    def submits(self):
        return sum(op == "submit" and args[0] == self.attempt.attempt_id
                   for op, args in self.laptop_port.calls)

    def assertWithheldUnderLate(self, tick):
        held = self.only("withheld")
        self.assertEqual((held.share_id, held.denied, held.result), ("late", "withdrawn", b"answer"))
        self.assertEqual(tick.held, {held.attempt_id: "withdrawn"})
        self.assertEqual([e for e in self.events() if e[0] == "recovered"], [("recovered", "late")])

    def assertStable(self):
        """Nothing more happens, here or at the hub, however often it is asked."""
        before = self.events(), self.ana.events().cursor, self.submits()
        for _ in range(3):
            self.assertWithheldUnderLate(self.tick())
            self.restart()
        self.assertEqual((self.events(), self.ana.events().cursor, self.submits()), before)

    def test_the_tick_ends_and_the_older_answer_restores_nothing(self):
        before = len(self.events())
        self.assertWithheldUnderLate(self.tick(self.recover_then_withdraw))
        self.assertEqual(self.events()[before:], [
            ("captured", None), ("recovered", "late"), ("denied", "withdrawn"),
            ("withheld", "withdrawn")])
        self.assertStable()
        self.assertEqual((self.submits(), self.hub_state()), (0, "withheld"))

    def test_other_orders_advance_in_the_same_tick(self):
        self.harness.results = {}
        self.order("o2")
        self.tick()
        self.only("running", "o2")
        self.order("o3")
        self.harness.results = {"citation": b"answer"}
        self.assertWithheldUnderLate(self.tick(self.recover_then_withdraw))
        self.only("settled", "o2")  # already under way, and after the withheld one
        self.only("settled", "o3")  # only offered until now
        self.assertEqual(self.submits(), 0)

    def test_a_later_recovery_still_delivers_once(self):
        self.share("third", "ana-laptop", max_attempts=0)
        self.tick(self.recover_then_withdraw)
        self.ana.recover(self.attempt.attempt_id, "third")
        self.assertWithheldUnderLate(self.tick())  # this machine has not agreed to it
        self.allow(consent.LocalShare("third", "demo", "handoff"))
        self.assertEqual(self.tick().held, {})
        self.assertEqual(self.only("settled").share_id, "third")
        self.assertEqual((self.submits(), self.harness.sent), (1, [self.attempt.attempt_id]))

    def test_recovery_back_onto_the_first_share_delivers_once(self):
        self.tick(self.recover_then_withdraw)
        self.ana.recover(self.attempt.attempt_id, "own")
        self.assertEqual(self.tick().held, {})
        self.assertEqual(self.only("settled").share_id, "own")
        self.assertEqual((self.submits(), self.harness.sent), (1, [self.attempt.attempt_id]))

    def test_a_submit_the_hub_refuses_is_not_repeated(self):
        """`late` ends one step later: after the export's own check, before the submit."""
        self.laptop_port.before["submit"] = lambda: self.ana.withdraw("late")
        self.assertWithheldUnderLate(self.tick(self.recover))
        self.assertStable()
        self.assertEqual(self.submits(), 1)

    def test_a_lost_submit_is_still_settled_from_its_receipt(self):
        self.laptop_port.drop["submit"] = 1
        self.tick()
        self.only("submitting")
        self.assertWithheldUnderLate(self.tick(self.recover_then_withdraw))
        self.assertStable()
        # The first request was only slow. It lands once the owner recovers the attempt.
        self.ana.recover(self.attempt.attempt_id, "own")
        self.laptop_port.port.submit(self.attempt.attempt_id, b"answer", sha256_hex(b"answer"))
        self.assertEqual(self.tick().held, {})
        self.only("settled")
        self.assertEqual((self.submits(), self.laptop_port.count("submission_receipt")), (1, 1))

    # An unanswered `submit` is still in flight when its share ends, the result is withheld,
    # and the owner recovers it onto `late`, which this machine also allows. The hub then
    # takes those bytes while the result waits here as captured.

    def recovered_with_a_submit_in_flight(self):
        self.laptop_port.drop["submit"] = 1
        self.tick()
        self.only("submitting")
        self.ana.withdraw("own")
        self.tick()
        self.only("withheld")
        self.recover()

    def land(self):
        """The first request reaches the hub at last."""
        return self.laptop_port.port.submit(
            self.attempt.attempt_id, b"answer", sha256_hex(b"answer"))

    def stop_in_captured(self, fault):
        """`fault` strikes when `_export` asks the hub again, after the recovery."""
        self.recovered_with_a_submit_in_flight()

        def strike():
            raise fault

        self.laptop_port.before["resume"] = lambda: self.laptop_port.before.update(resume=strike)
        try:
            self.runner.tick()
        except Crash:
            pass
        stopped = self.only("captured")
        self.assertEqual((stopped.share_id, stopped.denied), ("late", None))

    def receipts(self):
        return self.laptop_port.count("submission_receipt")

    def assertSettledOnce(self, submits=1, receipts=1):
        settled = self.only("settled")
        receipt = self.laptop_port.port.submission_receipt(self.attempt.attempt_id)
        self.assertEqual(settled.receipt_id, str(receipt.receipt_id))
        before = self.events(), self.ana.events().cursor
        for _ in range(2):
            self.assertEqual(self.restart().tick().held, {})
        self.assertEqual((self.events(), self.ana.events().cursor), before)
        self.assertEqual((self.submits(), self.receipts()), (submits, receipts))
        self.assertEqual([e[0] for e in self.events()].count("settled"), 1)
        self.assertEqual(len([e for e in self.ana.events().events if e.kind == "submission.recorded"
                              and e.data["attempt_id"] == self.attempt.attempt_id]), 1)
        self.assertEqual(self.harness.sent.count(self.attempt.attempt_id), 1)

    def test_it_lands_between_the_first_answer_and_the_export(self):
        self.recovered_with_a_submit_in_flight()
        self.share("third", "ana-laptop")
        self.allow(*(consent.LocalShare(name, "demo", "handoff") for name in ("late", "third")))
        self.order("o2")
        self.assertEqual(self.tick(self.land).held, {})
        self.assertSettledOnce()
        self.only("settled", "o2")  # nothing else waited for it

    def test_it_lands_after_an_outage_left_the_result_captured(self):
        self.stop_in_captured(ConnectionError("SIMULATED"))
        self.land()
        self.assertEqual(self.tick().held, {})
        self.assertSettledOnce()

    def test_it_lands_after_a_crash_and_needs_no_permission_to_be_settled(self):
        self.stop_in_captured(Crash())
        self.land()
        self.ana.withdraw("late")
        consent.revoke(self.consent_path, "ana", "demo", "late")
        self.assertEqual(self.restart().tick().held, {})
        self.assertSettledOnce()

    def test_a_missing_receipt_is_held_and_settles_nothing(self):
        def missing(attempt_id):
            raise NotFound("receipt")

        self.stop_in_captured(Crash())
        self.land()
        self.laptop_port.submission_receipt = missing  # SIMULATED: the hub cannot prove it
        before = self.events()
        for _ in range(2):
            self.assertEqual(self.restart().tick().held,
                             {self.attempt.attempt_id: "submission_unproven"})
        self.only("captured")
        self.assertEqual((self.events(), self.submits()), (before, 1))
        del self.laptop_port.submission_receipt
        self.tick()
        self.assertSettledOnce()

    def test_an_unanswered_receipt_is_asked_for_again(self):
        self.stop_in_captured(Crash())
        self.land()
        self.laptop_port.lose["submission_receipt"] = 1
        self.assertIn("hub_unreachable", self.restart().tick().held[self.attempt.attempt_id])
        self.only("captured")
        self.tick()
        self.assertSettledOnce(receipts=2)

    def test_a_receipt_for_other_bytes_is_not_a_settlement(self):
        self.stop_in_captured(Crash())
        real = self.land()
        self.laptop_port.submission_receipt = lambda _: replace(
            real, result={**real.result, "digest": sha256_hex(b"other")})
        self.restart().tick()
        found = self.only("conflict")
        self.assertEqual((found.reason, found.receipt_id), ("receipt_mismatch", None))
        self.assertEqual(self.submits(), 1)

    def test_while_the_hub_has_nothing_it_is_sent_again_under_the_new_share(self):
        self.stop_in_captured(Crash())
        self.assertEqual(self.restart().tick().held, {})
        self.land()  # the slow copy is only a replay by now
        self.assertSettledOnce(submits=2, receipts=0)

    def test_bytes_this_journal_never_submitted_are_not_settled(self):
        """The hub has a matching receipt, but nothing here says that this runner sent it."""
        self.tick(self.land)
        self.assertEqual(self.only("conflict").reason, "not_open_at_hub")
        self.assertEqual((self.submits(), self.receipts()), (0, 0))


if __name__ == "__main__":
    unittest.main()
