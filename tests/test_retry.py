"""Work proven unsent is tried again for as long as it takes. Work that may have been sent is
not, whatever the hub offers.

REAL: the hub, the journal, local consent and restarts on the same files.
SIMULATED: harness evidence (`ScriptedHarness`, `Fickle`), lost answers and copied journals.
"""

import sqlite3
import unittest
from types import SimpleNamespace

from swarm import local_consent as consent
from swarm.harness import NotSent, Presence
from swarm.journal import Journal
from swarm.runner import Runner, explain
from test_runner import Base, Crash, ScriptedHarness

MANY = 12  # non-sends, far above the three that used to end an order for good


def answering(**options):
    harness = ScriptedHarness(**options)
    harness.results = {"citation": b"answer"}
    return harness


class Retry(Base):
    def attempts(self, order="o1"):
        return [a for a in self.journal.attempts("demo") if a.order_id == order]

    def states(self, order="o1"):
        return [a.state for a in self.attempts(order)]

    def reoffer(self):
        """SIMULATED: the hub offers `o1` whatever it knows about it, as an older copy might."""
        [offer] = [o for o in self.laptop_port.port.offers() if o.order_id == "o1"]
        self.laptop_port.offers = lambda: (offer,)

    def assertSettledOnce(self, harness, order="o1"):
        [settled] = [a for a in self.attempts(order) if a.state == "settled"]
        self.assertEqual(harness.sent, [settled.attempt_id])
        self.assertEqual(self.laptop_port.count("submit"), 1)
        self.assertEqual(self.hub_state(order), "in_review")


class ProvenUnsent(Retry):
    def refused(self, harness, times=MANY, restart=True):
        harness.start_error = NotSent("SIMULATED")
        for _ in range(times):
            if restart:
                self.restart(harness)
            tick = self.runner.tick()
            self.assertEqual((tick.skipped, tick.held), ({"o1": "harness_not_sent"}, {}))
            self.assertEqual(tick.needs_person(), {})
        harness.start_error = None

    def test_many_non_sends_do_not_stop_a_later_send(self):
        harness = answering()
        self.order()
        self.restart(harness)
        self.refused(harness, restart=False)
        self.assertEqual(self.states(), ["released"] * MANY)
        self.assertEqual(self.runner.tick().skipped, {})
        self.assertEqual(self.states(), ["released"] * MANY + ["settled"])
        self.assertSettledOnce(harness)

    def test_nor_do_they_across_restarts(self):
        harness = answering()
        self.order(units=5)
        self.refused(harness)
        self.restart(harness).tick()
        self.assertSettledOnce(harness)
        self.assertEqual([a.settled_units for a in self.ana.attempts() if a.settled], [5])

    def test_every_kind_of_non_send_in_turn(self):
        harness = answering()
        self.order()
        for _ in range(4):
            self.laptop_port.lose = {"begin": 1}  # permission lost
            self.assertEqual(self.restart(harness).tick().skipped,
                             {"o1": "begin_unacknowledged"})
            harness.start, harness.presence = _raise(TimeoutError()), Presence.ABSENT
            self.assertEqual(self.restart(harness).tick().skipped, {"o1": "proven_absent"})
            del harness.start
            move, self.journal.move = self.journal.move, _raise(Crash(), when="sending",
                                                                otherwise=self.journal.move)
            with self.assertRaises(Crash):  # stopped with permission, before sending
                self.runner.tick()
            self.journal.move = move
            self.refused(harness, times=1)
        self.assertEqual(self.states(), ["released"] * 16)
        self.restart(harness).tick()
        self.assertSettledOnce(harness)

    def test_a_harness_that_is_not_ready_costs_no_attempt(self):
        harness = answering(ready=False)
        self.order()
        for _ in range(MANY):
            self.assertEqual(self.restart(harness).tick().skipped, {"o1": "harness_not_ready"})
        self.assertEqual(self.states(), [])
        harness.ready = True
        self.runner.tick()
        self.assertSettledOnce(harness)

    def test_other_orders_do_not_wait_for_it(self):
        class Fickle(ScriptedHarness):
            def start(self, job):
                if job.spec.kind == "stuck":
                    raise NotSent("SIMULATED")
                return super().start(job)

        harness = Fickle()
        harness.results = {"citation": b"answer"}
        self.order("o1", kind="stuck")
        self.restart(harness)
        for number in range(5):
            self.order(f"next-{number}")
            self.assertEqual(self.runner.tick().skipped, {"o1": "harness_not_sent"})
            self.only("settled", f"next-{number}")
        self.assertEqual(self.states(), ["released"] * 5)

    def test_limits_the_owner_chose_still_hold_and_count_no_non_sends(self):
        self.allow(consent.LocalShare("own", "demo", "handoff", max_total=1, max_open=1))
        harness = answering()
        self.order()
        self.refused(harness)
        self.restart(harness).tick()
        self.assertSettledOnce(harness)
        self.order("o2")
        tick = self.runner.tick()
        self.assertEqual(tick.skipped, {"o2": "local_total_reached"})
        self.assertEqual(list(tick.needs_person()), ["o2"])

    def test_revocation_ends_the_retries(self):
        harness = answering()
        self.order()
        self.refused(harness)
        consent.revoke(self.consent_path, "ana", "demo", "own")
        self.assertEqual(self.restart(harness).tick().skipped, {"o1": "local_share_revoked"})
        self.assertEqual((harness.sent, len(self.attempts())), ([], MANY))

    def test_a_non_send_leaves_no_copy_of_the_input_behind(self):
        harness = answering()
        self.order()
        self.refused(harness, times=2)
        self.runner.tick()
        self.assertEqual([a.spec is None for a in self.attempts()], [True, True, False])


class MayHaveBeenSent(Retry):
    """The contrast: one send without an answer is never repeated."""

    def test_an_uncertain_send_after_many_non_sends_is_the_last(self):
        harness = answering()
        self.order()
        self.restart(harness)
        self.reoffer()
        harness.start_error = NotSent("SIMULATED")
        for _ in range(MANY):
            self.runner.tick()
        harness.start_error = TimeoutError("SIMULATED lost provider answer")
        tick = self.runner.tick()
        attempt = self.attempts()[-1]
        self.assertEqual(tick.held, {attempt.attempt_id: "uncertain"})
        harness.start_error = None  # healthy again, which says nothing about that send
        for _ in range(MANY):
            tick = self.restart(harness).tick()
            self.assertEqual((tick.held, tick.skipped),
                             ({attempt.attempt_id: "uncertain"}, {"o1": "uncertain"}))
            self.assertEqual(set(tick.needs_person()), {attempt.attempt_id, "o1"})
        self.assertEqual(harness.sent, [attempt.attempt_id])
        harness.presence = Presence.FOUND  # evidence finishes the same attempt
        self.runner.tick()
        self.assertSettledOnce(harness)

    def test_proof_of_absence_later_frees_the_order(self):
        harness = answering()
        self.order()
        harness.start = _raise(TimeoutError())
        self.restart(harness).tick()
        self.assertEqual(self.states(), ["uncertain"])
        del harness.start
        harness.presence = Presence.ABSENT
        self.restart(harness).tick()
        self.assertEqual(self.states(), ["released", "settled"])
        self.assertSettledOnce(harness)

    def test_running_and_settled_work_is_not_taken_again(self):
        harness = ScriptedHarness()
        self.order()
        self.restart(harness)
        self.reoffer()
        self.runner.tick()
        self.assertEqual(self.runner.tick().skipped, {"o1": "already_handled"})
        harness.results = {"citation": b"answer"}
        for _ in range(3):
            tick = self.restart(harness).tick()
            self.assertEqual(tick.skipped, {"o1": "already_handled"})
            self.assertIn("o1", tick.needs_person())
        self.assertSettledOnce(harness)

    def test_an_attempt_begun_elsewhere_frees_the_order_only_once_the_hub_says_so(self):
        harness = answering()
        self.order()
        self.restart(harness)
        copy = self.laptop_port.port  # SIMULATED second holder of this journal
        self.laptop_port.before["begin"] = lambda: copy.begin(self.only().attempt_id)
        self.runner.tick()
        attempt = self.only("conflict")
        for _ in range(2):
            tick = self.restart(harness).tick()
            self.assertEqual(tick.held, {attempt.attempt_id: "already_begun"})
            self.assertEqual(list(tick.needs_person()), [attempt.attempt_id])
        self.assertEqual((harness.sent, self.states()), ([], ["conflict"]))
        copy.report(attempt.attempt_id, "unsent")  # the copy proved it
        self.assertEqual(self.restart(harness).tick().held, {})
        self.assertEqual(self.states(), ["conflict", "settled"])
        self.assertSettledOnce(harness)

    def test_a_claim_still_without_an_answer_is_not_called_sent(self):
        self.order()
        self.restart(answering())
        self.reoffer()
        self.laptop_port.drop = {"claim": 2}
        self.runner.tick()
        tick = self.runner.tick()
        self.assertEqual(tick.skipped, {"o1": "hub_unreachable:TimeoutError"})
        self.assertEqual(tick.needs_person(), {})

    def test_an_end_that_the_hub_refused_to_record_is_named(self):
        harness = ScriptedHarness()
        harness.start_error = NotSent("SIMULATED")
        self.order()
        self.restart(harness)
        copy = self.laptop_port.port  # SIMULATED: a copied journal says that it did send
        self.laptop_port.before["report"] = lambda: copy.report(
            self.only().attempt_id, "sent", evidence={})
        self.runner.tick()
        attempt = self.only("released")
        for _ in range(2):
            tick = self.restart(harness).tick()
            self.assertEqual(tick.held, {attempt.attempt_id: "still_open_at_hub"})
            self.assertEqual(list(tick.needs_person()), [attempt.attempt_id])
        self.assertEqual(len(self.attempts()), 1)


class TooLargeForOneShare(Retry):
    """`own` is the older share, so it is preferred, and takes four bytes."""

    def setUp(self):
        super().setUp()
        self.share("wide", "ana-laptop")
        self.harness = answering()
        self.narrow, self.wide = (consent.LocalShare("own", "demo", "handoff", max_input_bytes=4),
                                  consent.LocalShare("wide", "demo", "handoff"))
        self.order(inputs={"a": b"12345", "b": b"678"})

    def state_size(self, size):
        """The hub states the size with its offers. SIMULATED until every hub does."""
        fields = ("order_id", "revision", "input_digest", "share_id", "kind", "needs", "units",
                  "project_id", "requester_principal", "worker_principal")
        self.laptop_port.offers = lambda: tuple(
            SimpleNamespace(**{n: getattr(o, n) for n in fields}, input_bytes=size)
            for o in self.laptop_port.port.offers())

    def taken(self):
        return [(a.share_id, a.state) for a in self.attempts()]

    def test_a_stated_size_goes_straight_to_the_share_that_fits(self):
        self.allow(self.narrow, self.wide)
        self.state_size(8)
        self.assertEqual(self.restart().tick().skipped, {})
        self.assertEqual(self.taken(), [("wide", "settled")])
        self.assertEqual(self.laptop_port.count("claim"), 1)

    def test_a_stated_size_that_fits_nowhere_costs_no_claim(self):
        self.allow(self.narrow)
        self.state_size(8)
        tick = self.restart().tick()
        self.assertEqual(tick.skipped, {"o1": "local_input_too_large"})
        self.assertIn("max_input_bytes", tick.needs_person()["o1"])
        self.assertEqual(self.laptop_port.count("claim"), 0)

    def test_an_exact_fit_is_taken(self):
        self.allow(consent.LocalShare("own", "demo", "handoff", max_input_bytes=8), self.wide)
        self.state_size(8)
        self.restart().tick()
        self.assertEqual(self.taken(), [("own", "settled")])

    def test_an_unstated_size_is_measured_once_and_then_falls_back(self):
        for size in (None, 1):  # not stated, and stated wrongly
            with self.subTest(size):
                self.allow(self.narrow)
                self.state_size(size)
                for _ in range(MANY):
                    self.assertEqual(self.restart().tick().skipped,
                                     {"o1": "local_input_too_large"})
                self.assertEqual(self.taken(), [("own", "rejected")])
                self.assertEqual(self.harness.sent, [])
        self.allow(self.narrow, self.wide)
        self.assertEqual(self.restart().tick().skipped, {})
        self.assertEqual(self.taken(), [("own", "rejected"), ("wide", "settled")])
        self.assertSettledOnce(self.harness)

    def test_raising_the_limit_is_enough(self):
        self.allow(self.narrow)
        self.state_size(None)
        self.restart().tick()
        self.allow(consent.LocalShare("own", "demo", "handoff"))
        self.runner.tick()
        self.assertEqual(self.taken(), [("own", "rejected"), ("own", "settled")])

    def test_a_revision_locked_by_the_previous_release_is_freed(self):
        self.allow(self.narrow)
        self.state_size(None)
        self.restart().tick()
        self.journal.close()
        db = sqlite3.connect(self.dir / "runner.db")
        with db:  # as that release left it: its index, and no measured size
            db.execute("DROP INDEX one_possible_send_per_revision")
            db.execute("CREATE UNIQUE INDEX one_attempt_per_revision ON attempts"
                       " (project, order_id, revision) WHERE state NOT IN ('refused','released')")
            db.execute("DELETE FROM events WHERE event='input_bytes'")
        db.close()
        self.allow(self.wide)
        self.restart().tick()
        self.assertEqual(self.taken(), [("own", "rejected"), ("wide", "settled")])


class SeveralAtOnce(Retry):
    def test_a_harness_with_room_gets_every_order_it_has_room_for(self):
        class Slots(ScriptedHarness):
            """SIMULATED: `room` jobs at once, and ready while there is room."""
            room = 2

            def probe(self):
                self.ready = len(self.sent) - len(self.results) < self.room
                return super().probe()

        harness = Slots()
        orders = [f"o{n}" for n in range(1, 5)]
        for order in orders:
            self.order(order, kind=f"kind-{order}")
        self.restart(harness)
        self.assertEqual(self.runner.tick().skipped,
                         {"o3": "harness_not_ready", "o4": "harness_not_ready"})
        self.assertEqual([self.states(o) for o in orders], [["running"], ["running"], [], []])
        harness.results["kind-o2"] = b"answer"  # one finishes, so one more is taken
        self.assertEqual(self.runner.tick().skipped, {"o4": "harness_not_ready"})
        self.assertEqual([self.states(o) for o in orders],
                         [["running"], ["settled"], ["running"], []])
        self.assertEqual(len(set(harness.sent)), 3)

    def test_room_that_ran_out_after_the_check_is_only_a_delay(self):
        harness = ScriptedHarness()
        start = harness.start

        def one_at_a_time(job):
            if len(harness.sent) > len(harness.results):
                raise NotSent("busy")
            return start(job)

        harness.start = one_at_a_time
        for n in range(1, 6):
            self.order(f"o{n}", kind=f"kind-{n}")
        self.restart(harness)
        for n in range(1, 6):  # the last one is turned away more than three times
            self.runner.tick()
            harness.results[f"kind-{n}"] = b"answer"
        self.runner.tick()
        for n in range(1, 6):
            self.assertEqual(self.states(f"o{n}").count("settled"), 1)
        self.assertEqual(self.states("o5"), ["released"] * 4 + ["settled"])
        self.assertEqual(len(harness.sent), 5)


class TwoOwners(Retry):
    def test_one_owners_non_sends_do_not_touch_the_others_work(self):
        ben = self.enroll(self.ana, "ben", "ben", "participant")
        port = self.enroll(ben, "ben-laptop", "ben", "worker")
        self.share("s-ben", "ben-laptop", ben)
        path = self.dir / "ben.json"
        consent.save(path, consent.LocalConsent("ben", (
            consent.LocalShare("s-ben", "demo", "handoff"),)))
        self.order()
        mine, theirs = answering(), answering()  # `theirs` confines nothing
        mine.start_error = NotSent("SIMULATED")
        self.restart(mine)
        with Journal(self.dir / "ben.db", runner_id="ben-laptop", owner="ben") as journal:
            runner = Runner(port, journal, path, {"handoff": theirs}, project="demo",
                            clock=self.clock)
            for _ in range(5):
                self.runner.tick()
                self.assertEqual(runner.tick().skipped, {"o1": "unconfined_cross_owner"})
            self.assertEqual((theirs.sent, journal.attempts("demo")), ([], []))
        mine.start_error = None
        self.runner.tick()
        self.assertSettledOnce(mine)


class Explanations(unittest.TestCase):
    def test_what_passes_and_what_needs_a_person(self):
        for code in ("harness_not_sent", "harness_not_ready", "proven_absent", "local_busy",
                     "hub_unreachable:TimeoutError"):
            self.assertFalse(explain(code).needs_person, code)
        for code in ("uncertain", "result_unknown", "local_share_missing", "already_begun",
                     "unconfined_cross_owner", "hub_unreachable:unauthenticated"):
            self.assertTrue(explain(code).needs_person, code)

    def test_an_unexpected_code_is_never_passed_over(self):
        found = explain("something_new")
        self.assertTrue(found.needs_person)
        self.assertIn("something_new", found.text)


def _raise(error, *, when=None, otherwise=None):
    """A stand-in for `start`, or for a journal's `move` to the state `when`."""
    def raising(*args, **kwargs):
        if when is None or args[1] == when:
            raise error
        return otherwise(*args, **kwargs)
    return raising


if __name__ == "__main__":
    unittest.main()
