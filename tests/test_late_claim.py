"""A `claim` that reaches the hub after its own repeat was refused.

The first request is delayed, the repeat is refused and the journal closes the attempt.
Then the first request arrives and succeeds: the hub holds a claim nobody will use.

REAL: the hub, the journal, and the sockets and timeout where named.
SIMULATED: the delay (`FlakyPort`, or a held request) and the harness.
"""

import threading
import unittest
from dataclasses import replace

from swarm import Invalid, Policy, new_token, sha256_hex
from swarm import local_consent as consent
from swarm.loopback import LoopbackClient, serve
from test_runner import Base, ScriptedHarness


class LateClaim(Base):
    def setUp(self):
        super().setUp()
        self.scripted = ScriptedHarness()
        self.restart(self.scripted)

    def unanswered(self):
        """A claim the hub has not seen, though the runner cannot tell. Its arguments."""
        self.order()
        self.laptop_port.drop = {"claim": 1}
        self.runner.tick()
        self.only("claiming")
        [request] = [args for op, args in self.laptop_port.calls if op == "claim"]
        return request

    def late(self):
        """The repeat was refused, then the first request was accepted."""
        request = self.unanswered()
        self.ana.set_policy(1, Policy(kinds=()))  # for a moment, nothing is allowed
        self.restart().tick()
        self.assertEqual(self.only("refused").reason, "kind_not_in_policy")
        self.ana.set_policy(2, Policy())
        self.laptop_port.port.claim(*request)
        self.assertEqual(self.hub_state(), "claimed")
        self.laptop_port.calls.clear()
        return self.only("refused")

    def hub_states(self):
        return {a.attempt_id: a.state for a in self.ana.attempts()}


class GivenBack(LateClaim):
    def test_the_order_is_freed_and_taken_afresh_with_one_send(self):
        late = self.late()
        tick = self.restart().tick()
        self.assertEqual((tick.held, tick.skipped, tick.unknown), ({}, {}, []))
        [first, second] = self.journal.attempts("demo")
        self.assertEqual((first, second.state), (late, "running"))  # the old row is untouched
        self.assertEqual(self.hub_states(),
                         {late.attempt_id: "released", second.attempt_id: "running"})
        self.assertEqual(self.scripted.sent, [second.attempt_id])
        self.assertEqual([args for op, args in self.laptop_port.calls if op == "begin"],
                         [(second.attempt_id,)])
        self.runner.tick()
        self.assertEqual([args for op, args in self.laptop_port.calls if op == "report"],
                         [(late.attempt_id, "unbegun"), (second.attempt_id, "sent")])

    def test_another_worker_held_the_order_in_between(self):
        request = self.unanswered()
        tower = self.enroll(self.ana, "tower", "ana", "worker")
        self.share("tower", "tower")
        tower.claim("theirs", *request[1:4], "tower")
        self.runner.tick()
        self.assertEqual(self.only("refused").reason, "already_claimed")
        tower.report("theirs", "unsent")
        self.laptop_port.port.claim(*request)
        self.assertEqual(tower.offers(), ())  # stuck for everyone
        self.consent_path.unlink()  # and this machine wants no more work
        self.assertEqual(self.runner.tick().skipped, {"o1": "local_share_missing"})
        self.assertEqual([o.order_id for o in tower.offers()], ["o1"])
        self.assertEqual(self.scripted.sent, [])

    def without_permission(self, end):
        late = self.late()
        end()
        self.assertEqual(self.runner.tick().held, {})
        self.assertEqual(self.hub_states(), {late.attempt_id: "released"})
        self.assertEqual((self.laptop_port.count("claim"), self.laptop_port.count("begin")), (0, 0))
        self.assertEqual(self.scripted.sent, [])

    def test_after_local_revocation(self):
        self.without_permission(
            lambda: consent.revoke(self.consent_path, "ana", "demo", "own"))

    def test_with_unreadable_consent(self):
        self.without_permission(lambda: self.consent_path.write_bytes(b"{"))

    def test_after_the_project_stopped_allowing_it(self):
        self.without_permission(lambda: self.ana.set_policy(3, Policy(kinds=())))

    def interrupted(self, reports, **fault):
        late = self.late()
        self.consent_path.unlink()
        for how, count in fault.items():
            getattr(self.laptop_port, how)["report"] = count
        self.assertIn("hub_unreachable", self.runner.tick().held[late.attempt_id])
        self.assertEqual(self.restart().tick().held, {})
        self.assertEqual(self.hub_states(), {late.attempt_id: "released"})
        self.assertEqual(self.laptop_port.count("report"), reports)

    def test_its_answer_is_lost(self):
        self.interrupted(1, lose=1)  # `resume` shows it is done, so nothing is repeated

    def test_its_request_is_lost(self):
        self.interrupted(2, drop=1)

    def test_over_the_loopback_transport(self):
        """REAL sockets and a REAL timeout, with the first request held inside the hub."""
        code, token = new_token(), new_token()
        self.ana.enroll("tower", "ana", ("worker",), code)
        self.hub.join(code, token)
        self.ana.withdraw("own")
        self.share("tower", "tower")
        self.allow(consent.LocalShare("tower", "demo", "handoff"))
        self.order()
        arrive, arrived, first = threading.Event(), threading.Event(), [True]
        self.addCleanup(arrive.set)

        class Held:
            def __init__(self, access):
                self.access = access

            def __getattr__(self, op):
                return getattr(self.access, op)

            def claim(self, **args):
                if not first:
                    return self.access.claim(**args)
                first.clear()
                arrive.wait(60)
                try:
                    return self.access.claim(**args)
                finally:
                    arrived.set()

        with serve(lambda bearer: Held(self.hub.access(bearer))) as port:
            self.laptop_port.port = client = LoopbackClient(port, token)
            self.laptop_port.before["claim"] = lambda: setattr(client, "_timeout", 0.2)
            self.assertEqual(list(self.runner.tick().held.values()), ["hub_unreachable:no_answer"])
            client._timeout = 60.0
            self.ana.set_policy(1, Policy(kinds=()))
            self.runner.tick()
            late = self.only("refused")
            self.ana.set_policy(2, Policy())
            arrive.set()
            self.assertTrue(arrived.wait(60))
            self.assertEqual(self.hub_states(), {late.attempt_id: "claimed"})
            self.assertEqual(self.runner.tick().held, {})
        [_, fresh] = self.journal.attempts("demo")
        self.assertEqual(self.hub_states(),
                         {late.attempt_id: "released", fresh.attempt_id: "running"})
        self.assertEqual(self.scripted.sent, [fresh.attempt_id])


class LeftAlone(LateClaim):
    def test_work_begun_by_a_copy_of_this_journal(self):
        late = self.late()
        copy = self.laptop_port.port  # SIMULATED second process holding the same attempt
        copy.begin(late.attempt_id)
        for _ in range(2):
            self.assertEqual(self.runner.tick().held, {late.attempt_id: "wrong_state"})
        self.assertEqual(self.hub_states(), {late.attempt_id: "started"})
        copy.report(late.attempt_id, "sent")
        copy.submit(late.attempt_id, b"real", sha256_hex(b"real"))
        self.assertEqual(self.runner.tick().held, {})
        self.assertEqual((self.hub_state(), self.scripted.sent), ("in_review", []))

    def test_work_begun_by_a_copy_after_this_runner_looked(self):
        late = self.late()
        self.laptop_port.before["report"] = lambda: self.laptop_port.port.begin(late.attempt_id)
        self.assertEqual(self.runner.tick().held, {late.attempt_id: "wrong_state"})
        self.assertEqual(self.hub_states(), {late.attempt_id: "started"})

    def test_a_claim_that_differs_from_the_refused_one(self):
        late = self.late()
        resume = self.laptop_port.port.resume
        for change in ({"order_id": "o2"}, {"revision": 2}, {"input_digest": "0" * 64},
                       {"share_id": "other"}):
            with self.subTest(change):
                def altered(after):  # SIMULATED
                    page = resume(after)
                    return replace(page, unresolved=tuple(
                        replace(a, **change) for a in page.unresolved))
                self.laptop_port.resume = altered
                self.assertEqual(self.runner.tick().held, {late.attempt_id: "late_claim_mismatch"})
        self.assertEqual((self.laptop_port.count("report"), self.hub_states()),
                         (0, {late.attempt_id: "claimed"}))

    def test_a_hub_that_does_not_know_the_report(self):
        late = self.late()

        def older(*_, **__):  # SIMULATED
            raise Invalid("bad_outcome")

        self.laptop_port.report = older
        self.assertEqual(self.runner.tick().held, {late.attempt_id: "bad_outcome"})
        self.assertEqual(self.hub_states(), {late.attempt_id: "claimed"})

    def test_a_claim_this_journal_never_made(self):
        spec = self.order()
        self.laptop_port.port.claim("other-journal", "o1", 1, spec.digest, "own")
        self.assertEqual(self.runner.tick().unknown, ["other-journal"])
        self.assertEqual((self.hub_states(), self.laptop_port.count("report")),
                         ({"other-journal": "claimed"}, 0))


if __name__ == "__main__":
    unittest.main()
