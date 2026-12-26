"""The hub's rules, exercised only through its public interface. See `hub_contract.py`."""

from __future__ import annotations

import unittest
from dataclasses import astuple

if __package__:
    from .hub_contract import SPEC, HubCase
else:
    from hub_contract import SPEC, HubCase

from swarm import (
    Conflict, Denied, Invalid, NotFound, OrderSpec, Policy, Stale, Terms, new_id, new_token,
    sha256_hex,
)


class Identity(HubCase):
    def test_project_is_never_created_or_replaced_by_accident(self):
        empty = self.factory()
        self.addCleanup(empty.remove)
        for _ in range(2):  # asking did not create it
            with self.assertRaises(NotFound):
                empty.open(clock=self.clock)
        self.refuses(Conflict, "exists", self.project.create, "x", "x", "x", new_token())
        self.restart()
        self.assertEqual(self.as_("ana").me().actor_id, "ana")

    def test_joining_can_be_retried_but_not_repeated_by_someone_else(self):
        code, token = new_token(), new_token()
        self.as_("ana").enroll("extra", "ana", ["worker"], code)
        self.assertEqual(self.hub.join(code, token), self.hub.join(code, token))
        self.refuses(Denied, "bad_code", self.hub.join, code, new_token())
        self.refuses(Denied, "unauthenticated", self.hub.access, new_token())

    def test_nobody_can_enroll_their_way_into_authority(self):
        def enroll(by, principal, *roles):
            return self.as_(by).enroll(new_id(), principal, roles, new_token())

        self.refuses(Denied, "principal_taken", enroll, "ana", "ben", "worker")
        self.refuses(Denied, "principal_taken", enroll, "ana", "ben", "participant")
        self.refuses(Denied, "role_required", enroll, "ben", "ben", "reviewer")
        self.refuses(Denied, "role_required", enroll, "ben", "ana", "worker")
        self.refuses(Denied, "role_required", enroll, "planner", "ana", "owner")
        self.refuses(Denied, "worker_cannot_authorize", enroll, "ana", "ana", "worker", "owner")

    def test_only_owner_shares_and_only_the_other_side_consents(self):
        for actor in ("planner", "ben", "ben-laptop", "checker"):
            self.refuses(
                Denied, "role_required", self.as_(actor).offer_share, "s1", "ben-laptop", Terms()
            )
        self.as_("ana").offer_share("s1", "ben-laptop", Terms())
        self.refuses(Denied, "not_yours", self.as_("ana").consent, "s1", Terms())
        self.refuses(Denied, "not_yours", self.as_("ben-laptop").consent, "s1", Terms())
        self.refuses(NotFound, "share", self.as_("planner").consent, "s1", Terms())
        self.order()
        self.assertEqual(self.as_("ben-laptop").offers(), ())
        self.refuses(Denied, "not_consented", self.claim)

    def test_retiring_ends_access_and_shares_at_once(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.claim()
        laptop = self.as_("ben-laptop")
        self.refuses(NotFound, "actor", self.as_("ben").retire, "ana-desk")
        self.refuses(Denied, "self_retirement", self.as_("ana").retire, "ana")
        self.as_("ben").retire("ben-laptop")
        self.refuses(Denied, "unauthenticated", laptop.begin, attempt_id)
        self.assertEqual(self.status(), "open")

    def test_retiring_a_person_stops_their_devices(self):
        self.share("s1", "ben-laptop")
        self.order()
        self.as_("ana").retire("ben")
        self.refuses(Denied, "withdrawn", self.claim)


class Visibility(HubCase):
    def test_participants_see_their_workers_attempts_and_only_their_own_orders(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.claim()
        self.assertEqual([a.attempt_id for a in self.as_("ben").attempts()], [attempt_id])
        self.enroll("ana", "ana-reader", "ana", "participant")
        self.assertEqual(self.as_("ana-reader").orders(), ())

    def test_offer_carries_authoritative_identity(self):
        self.enroll("ana", "cara", "cara", "creator")
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        self.order()
        text = OrderSpec("citation", '{"requester_principal": "ben", "project_id": "other"}')
        self.as_("cara").create_order("o2", text)

        def seen(worker):
            return [(o.order_id, o.project_id, o.requester_principal, o.worker_principal)
                    for o in self.as_(worker).offers()]

        self.assertEqual(
            seen("ben-laptop"), [("o1", "demo", "ana", "ben"), ("o2", "demo", "cara", "ben")]
        )
        self.assertEqual(
            seen("ana-desk"), [("o1", "demo", "ana", "ana"), ("o2", "demo", "cara", "ana")]
        )
        for actor in ("ana", "ben", "planner", "checker"):
            self.assertEqual(self.as_(actor).offers(), ())

    def test_actors_see_only_their_part(self):
        self.enroll("ana", "cara", "cara", "creator")
        self.share("s1", "ben-laptop", Terms(kinds=("citation",)))
        self.share("s2", "ana-desk")
        self.order("o1")
        self.order("secret", OrderSpec("finance", "Private."))
        mine = self.begun("ana-desk", "secret", "s2")
        ben, laptop, cara = self.as_("ben"), self.as_("ben-laptop"), self.as_("cara")
        for actor in (ben, laptop, cara, self.as_("checker")):
            self.refuses(NotFound, "order", actor.order, "secret")
            self.refuses(NotFound, "order", actor.brief, "secret", 1)
            self.assertNotIn(mine, [a.attempt_id for a in actor.attempts()])
            self.assertNotIn("secret", str(actor.events().events))
        self.refuses(NotFound, "attempt", laptop.begin, mine)
        self.refuses(NotFound, "attempt", laptop.report, mine, "failed")
        self.refuses(NotFound, "attempt", self.submit, mine)
        self.refuses(NotFound, "share", laptop.withdraw, "s2")
        self.refuses(NotFound, "order", cara.revise, "o1", 1, SPEC)
        self.refuses(NotFound, "order", cara.cancel, "o1")
        self.refuses(NotFound, "order", cara.result, "o1", 1)
        self.assertEqual([s.share_id for s in ben.shares()], ["s1"])
        self.assertEqual([o.order_id for o in laptop.offers()], ["o1"])
        self.assertEqual(cara.orders(), ())

    def test_worker_reads_inputs_only_while_authorized(self):
        self.share("s1", "ben-laptop")
        self.order()
        laptop = self.as_("ben-laptop")
        self.refuses(NotFound, "order", laptop.brief, "o1", 1)
        self.begun()
        self.assertEqual(laptop.brief("o1", 1), SPEC)
        self.as_("ben").withdraw("s1")
        self.refuses(Denied, "withdrawn", laptop.brief, "o1", 1)


class Permission(HubCase):
    def test_refused_claim_rolls_back_the_release_of_a_lapsed_claim(self):
        self.as_("ana").set_policy(1, Policy(begin_within=60))
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk", Terms(max_attempts=0))
        self.order()
        held = self.claim()
        self.clock.now += 60
        before = self.as_("ana").events()
        self.refuses(Denied, "attempt_limit", self.claim, "ana-desk", "o1", "s2")
        self.assertEqual(self.attempt(held).state, "claimed")
        self.assertEqual(self.as_("ana").events(), before)

    def test_both_sides_and_the_project_must_cover_the_work(self):
        self.order("o1", OrderSpec("patch", "Fix it.", needs=("files",)))
        files = Terms(capabilities=("files",))
        self.share("neither", "ben-laptop")
        self.share("owner-only", "ben-laptop", files)
        self.share("wrong-kind", "ben-laptop", files, Terms(("citation",), ("files",)))
        self.share("both", "ben-laptop", files, files)
        for share_id in ("neither", "owner-only"):
            self.refuses(Denied, "capability_not_shared", self.claim, share_id=share_id)
        self.refuses(Denied, "kind_not_shared", self.claim, share_id="wrong-kind")
        self.as_("ana").set_policy(1, Policy(kinds=("citation",)))
        self.refuses(Denied, "kind_not_in_policy", self.claim, share_id="both")
        self.as_("ana").set_policy(2, Policy())
        self.assertEqual([o.share_id for o in self.as_("ben-laptop").offers()], ["both"])
        self.claim(share_id="both")

    def test_an_order_is_offered_once_for_each_share_that_covers_it(self):
        self.share("wide", "ben-laptop")
        self.share("cites", "ben-laptop", Terms(("citation",)))
        self.share("full", "ben-laptop", Terms(max_attempts=0))
        self.share("mine", "ana-desk")
        self.order("o1", OrderSpec("patch", "x"))
        self.order("o2")
        laptop = self.as_("ben-laptop")
        seen = [(o.order_id, o.share_id) for o in laptop.offers()]
        self.assertEqual(seen, [("o1", "wide"), ("o2", "wide"), ("o2", "cites")])
        self.claim(order_id="o2", share_id="cites")
        self.assertEqual([(o.order_id, o.share_id) for o in laptop.offers()], [("o1", "wide")])
        self.refuses(Conflict, "already_claimed", self.claim, order_id="o2", share_id="wide")

    def test_policy_change_applies_to_a_waiting_claim(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.claim()
        self.refuses(Denied, "role_required", self.as_("planner").set_policy, 1, Policy())
        self.as_("ana").set_policy(1, Policy(kinds=()))
        self.refuses(Denied, "kind_not_in_policy", self.as_("ben-laptop").begin, attempt_id)
        change = self.as_("ana").set_policy
        self.refuses(Conflict, "different_request", change, 1, Policy(kinds=("x",)))
        self.refuses(Stale, "policy_changed", change, 7, Policy(kinds=("x",)))

    def test_claim_names_the_exact_revision_and_digest(self):
        self.share("s1", "ben-laptop")
        self.order()
        laptop = self.as_("ben-laptop")
        self.refuses(Conflict, "digest_mismatch", laptop.claim, new_id(), "o1", 1, "0" * 64, "s1")
        self.as_("planner").revise("o1", 1, OrderSpec("citation", "Something else."))
        self.refuses(Stale, "superseded", laptop.claim, new_id(), "o1", 1, SPEC.digest, "s1")

    def test_digest_covers_every_field(self):
        base = ("patch", "do", "ok", {"a": b"1"}, ("x",), 5)
        specs = {OrderSpec(*base).digest}
        for index, value in enumerate(("other", "x", "y", {"b": b"1"}, ("x", "y"), None)):
            specs.add(OrderSpec(*base[:index], value, *base[index + 1:]).digest)
        specs.add(OrderSpec(*base[:3], {"a": b"2"}, *base[4:]).digest)
        self.assertEqual(len(specs), 8)

    def test_no_limits_unless_chosen(self):
        self.share("s1", "ben-laptop")
        for number in range(30):
            self.order(f"o{number}", OrderSpec("citation", "x", units=10**9))
            self.begun(order_id=f"o{number}")
        self.clock.now += 10 * 365 * 86400
        self.order("later")
        self.claim(order_id="later")

    def test_limits_from_either_side(self):
        for number in range(1, 5):
            self.order(f"o{number}", OrderSpec("citation", "x", units=10))
        self.order("unknown", SPEC)

        self.share("serial", "ben-laptop", consented=Terms(max_open=1))
        first = self.begun(order_id="o1", share_id="serial")
        self.refuses(Denied, "open_limit", self.claim, order_id="o2", share_id="serial")
        self.as_("ben-laptop").report(first, "failed")
        second = self.claim(order_id="o2", share_id="serial")
        self.as_("ben-laptop").report(second, "unsent")

        self.share("once", "ben-laptop", Terms(max_attempts=1))
        third = self.claim(order_id="o2", share_id="once")
        self.refuses(Denied, "attempt_limit", self.claim, order_id="o3", share_id="once")
        self.as_("ben-laptop").report(third, "unsent")          # an unsent attempt costs nothing
        self.claim(order_id="o3", share_id="once")

        self.share("budget", "ben-laptop", Terms(max_units=25))
        self.refuses(
            Denied, "units_unknown", self.claim, order_id="unknown", share_id="budget"
        )
        fourth = self.begun(order_id="o2", share_id="budget")
        self.submit(fourth, units=16)                             # measured use replaces the 10
        self.refuses(Denied, "unit_limit", self.claim, order_id="o4", share_id="budget")

    def test_expiry_stops_new_work_but_not_review(self):
        self.share("s1", "ben-laptop", Terms(expires_at=self.clock.now + 60))
        for order_id in ("o1", "o2", "o3", "o4"):
            self.order(order_id)
        submitted, running, waiting = (self.begun(), self.begun(order_id="o2"),
                                       self.claim(order_id="o3"))
        self.submit(submitted)
        self.clock.now += 60
        laptop = self.as_("ben-laptop")
        self.refuses(Denied, "expired", laptop.begin, waiting)
        self.refuses(Denied, "expired", self.submit, running)
        self.refuses(Denied, "expired", self.claim, order_id="o4")
        self.assertEqual(laptop.offers(), ())
        self.clock.now += 25 * 3600
        self.as_("checker").review(submitted, 1, sha256_hex(b"answer"), "approved")
        self.assertEqual(self.as_("planner").result("o1", 1).content, b"answer")

    def test_expired_claim_is_released_to_the_next_worker_but_a_begun_one_is_not(self):
        self.share("s1", "ben-laptop", consented=Terms(expires_at=self.clock.now + 60))
        self.share("s2", "ana-desk")
        self.order("o1")
        self.order("o2")
        waiting, begun = self.claim(), self.begun(order_id="o2")
        self.assertEqual(self.as_("ana-desk").offers(), ())
        self.clock.now += 86400
        self.assertEqual([o.order_id for o in self.as_("ana-desk").offers()], ["o1"])
        self.claim("ana-desk", "o1", "s2")
        self.refuses(Conflict, "already_claimed", self.claim, "ana-desk", "o2", "s2")
        self.assertEqual(self.attempt(waiting).state, "released")
        self.assertEqual(self.attempt(begun).state, "started")

    def test_optional_begin_deadline(self):
        self.as_("ana").set_policy(1, Policy(begin_within=30))
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        self.order()
        late = self.claim()
        self.clock.now += 30
        self.refuses(Denied, "begin_late", self.as_("ben-laptop").begin, late)
        self.claim("ana-desk", "o1", "s2")

    def test_permit_states_the_earliest_expiry(self):
        now = self.clock.now
        self.share("s1", "ben-laptop", Terms(expires_at=now + 90), Terms(expires_at=now + 50))
        self.order()
        self.assertEqual(self.as_("ben-laptop").begin(self.claim()).send_before, now + 50)


class Recovery(HubCase):
    def test_one_person_withdrawing_leaves_the_other_alone(self):
        """Two owners, two orders. Ben may have sent, then withdraws while disconnected."""
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        self.order("o1")
        self.order("o2")
        self.order("o3")
        bens, anas = self.begun(), self.begun("ana-desk", "o2", "s2")
        cursor = self.as_("ben-laptop").resume().cursor
        receipt = self.as_("ben").withdraw("s1")
        self.assertEqual(receipt.result["unresolved"], [bens])

        self.submit(anas, b"ana's", "ana-desk")
        self.as_("checker").review(anas, 1, sha256_hex(b"ana's"), "approved")
        self.assertEqual(self.as_("planner").result("o2", 1).content, b"ana's")

        self.restart()
        laptop = self.as_("ben-laptop")
        resumed = laptop.resume(cursor)
        self.assertEqual([e.kind for e in resumed.events], ["share.withdrawn"])
        self.assertEqual(
            [(a.attempt_id, a.state, a.blocked) for a in resumed.unresolved],
            [(bens, "started", "withdrawn")],
        )
        self.assertEqual(laptop.offers(), ())
        self.refuses(Denied, "already_begun", laptop.begin, bens)
        self.refuses(Denied, "withdrawn", self.claim, order_id="o3")
        self.refuses(Conflict, "already_claimed", self.claim, "ana-desk", "o1", "s2")

        laptop.report(bens, "uncertain", evidence={"why": "connection lost during send"})
        self.assertEqual(self.status("o1"), "uncertain")
        laptop.report(bens, "sent", evidence={"run": "r-1"})
        self.refuses(Denied, "withdrawn", self.submit, bens)
        digest = sha256_hex(b"answer")
        first = laptop.report(bens, "finished", units=7, digest=digest)
        again = laptop.report(bens, "finished", units=7, digest=digest)
        self.assertEqual(first, again)
        self.assertTrue(again.replayed)
        self.assertEqual(self.settled(), {anas: None, bens: 7})
        self.assertEqual(self.status("o1"), "withheld")
        self.assertEqual(self.as_("checker").review_queue(), ())

    def test_begin_is_granted_once_even_if_the_response_is_lost(self):
        self.share("s1", "ben-laptop")
        self.order()
        lost = self.begun()
        self.restart()
        laptop = self.as_("ben-laptop")
        self.refuses(Denied, "already_begun", laptop.begin, lost)
        laptop.report(lost, "unsent")            # the journal shows nothing was sent
        self.assertEqual(self.status(), "open")
        self.refuses(Denied, "released", laptop.begin, lost)
        self.refuses(Denied, "not_begun", self.submit, lost)
        self.begun()

    def test_withdrawal_releases_only_unbegun_claims(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        self.order("o1")
        self.order("o2")
        waiting, begun = self.claim(), self.begun(order_id="o2")
        self.as_("ana").withdraw("s1")
        self.assertEqual(self.attempt(waiting).state, "released")
        self.assertEqual(self.attempt(begun).state, "started")
        laptop = self.as_("ben-laptop")
        self.refuses(Denied, "released", laptop.begin, waiting)
        laptop.report(waiting, "unsent")         # harmless when the runner catches up
        laptop.report(begun, "uncertain")
        laptop.report(begun, "unsent")           # proven later, so the order reopens
        self.assertEqual(
            [o.order_id for o in self.as_("ana-desk").offers()], ["o1", "o2"]
        )
        self.assertEqual(self.settled(), {})

    def test_withdrawal_is_permanent(self):
        self.share("s1", "ben-laptop")
        self.as_("ben").withdraw("s1")
        self.refuses(Conflict, "different_request", self.as_("ana").offer_share, "s1",
                     "ben-laptop", Terms(max_open=2))
        self.assertTrue(self.as_("ana").offer_share("s1", "ben-laptop", Terms()).replayed)
        self.assertTrue(self.as_("ben").consent("s1", Terms()).replayed)
        self.as_("ana").withdraw("s1")
        self.assertEqual(self.as_("ana").shares()[0].withdrawn_by, "ben")
        self.order()
        self.refuses(Denied, "withdrawn", self.claim)

    def test_stranded_result_needs_both_sides_and_an_explicit_recovery(self):
        self.share("s1", "ben-laptop")
        self.order()
        self.order("o2")
        attempt_id = self.begun()
        laptop, ana = self.as_("ben-laptop"), self.as_("ana")
        self.as_("ben").withdraw("s1")
        laptop.report(attempt_id, "finished", units=7, digest=sha256_hex(b"answer"))
        ana.offer_share("s2", "ben-laptop", Terms(max_attempts=0))
        self.refuses(Denied, "not_consented", ana.recover, attempt_id, "s2")
        self.as_("ben").consent("s2", Terms())
        self.refuses(Denied, "withdrawn", self.submit, attempt_id)   # a new share is not enough
        self.refuses(Denied, "role_required", laptop.recover, attempt_id, "s2")
        ana.recover(attempt_id, "s2")
        self.refuses(Denied, "already_begun", laptop.begin, attempt_id)
        self.refuses(Denied, "attempt_limit", self.claim, order_id="o2", share_id="s2")
        self.refuses(Conflict, "different_result", self.submit, attempt_id, b"other")
        self.refuses(Conflict, "already_settled", self.submit, attempt_id, units=8)
        self.assertEqual(self.submit(attempt_id, units=7).result["settled_units"], 7)
        self.assertEqual(self.settled(), {attempt_id: 7})

    def test_recovery_needs_a_begun_attempt_and_a_share_of_the_same_worker(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ben-laptop")
        self.share("anas", "ana-desk")
        for order_id in ("begun", "claimed", "released", "submitted", "failed"):
            self.order(order_id)
        recover, laptop = self.as_("ana").recover, self.as_("ben-laptop")
        begun = self.begun(order_id="begun")
        others = {"claimed": self.claim(order_id="claimed")}
        for state in ("released", "submitted", "failed"):
            others[state] = self.begun(order_id=state)
        laptop.report(others["released"], "unsent")
        self.submit(others["submitted"])
        laptop.report(others["failed"], "failed")

        before = self.as_("ana").attempts()
        self.refuses(Conflict, "wrong_worker", recover, begun, "anas")
        for state, attempt_id in others.items():
            with self.subTest(state):
                self.assertEqual(self.attempt(attempt_id).state, state)
                self.refuses(Conflict, "wrong_state", recover, attempt_id, "s2")
        self.assertEqual(self.as_("ana").attempts(), before)
        self.as_("ana").withdraw("s1")
        self.refuses(Denied, "withdrawn", self.submit, begun)  # a refused recovery moved nothing
        recover(begun, "s2")
        self.submit(begun)

    def test_unbegun_gives_back_a_claim_and_nothing_else(self):
        self.share("s1", "ben-laptop")
        self.order()
        laptop, claimed = self.as_("ben-laptop"), self.claim()
        self.refuses(NotFound, "attempt", self.as_("ana-desk").report, claimed, "unbegun")
        self.assertEqual(laptop.report(claimed, "unbegun").result["state"], "released")
        self.assertTrue(laptop.report(claimed, "unbegun").replayed)
        self.assertEqual([o.order_id for o in laptop.offers()], ["o1"])
        self.refuses(Denied, "released", laptop.begin, claimed)
        begun = self.begun()
        for outcome, digest in ((None, None), ("uncertain", None), ("sent", None),
                                ("finished", sha256_hex(b"answer"))):
            if outcome:
                laptop.report(begun, outcome, digest=digest)
            state = self.attempt(begun).state
            self.refuses(Conflict, "wrong_state", laptop.report, begun, "unbegun")
            self.assertEqual(self.attempt(begun).state, state)
        self.submit(begun)
        self.refuses(Conflict, "wrong_state", laptop.report, begun, "unbegun")

    def test_failure_is_settled_and_not_offered_again(self):
        self.share("s1", "ben-laptop")
        self.order("o1", OrderSpec("citation", "x", units=10))
        attempt_id = self.begun()
        self.as_("ben-laptop").report(attempt_id, "failed", evidence={"error": "quota"})
        self.assertEqual(self.attempt(attempt_id).settled_units, 10)
        self.assertEqual(self.as_("ben-laptop").offers(), ())
        self.as_("planner").revise("o1", 1, OrderSpec("citation", "x", units=10))
        self.assertEqual([o.revision for o in self.as_("ben-laptop").offers()], [2])

    def test_reports_cannot_contradict_the_record(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id, laptop = self.claim(), self.as_("ben-laptop")
        for outcome in ("sent", "uncertain", "failed"):
            self.refuses(Conflict, "wrong_state", laptop.report, attempt_id, outcome)
        laptop.begin(attempt_id)
        laptop.report(attempt_id, "sent", evidence={"run": "r-1"})
        self.refuses(Conflict, "wrong_state", laptop.report, attempt_id, "unsent")
        self.refuses(Conflict, "different_request", laptop.report, attempt_id, "sent",
                     evidence={"run": "r-2"})
        self.refuses(Invalid, "bad_report", laptop.report, attempt_id, "finished")
        self.refuses(Invalid, "bad_report", laptop.report, attempt_id, "sent", units=1)
        self.submit(attempt_id)
        self.refuses(Conflict, "wrong_state", laptop.report, attempt_id, "failed")
        self.assertEqual(self.settled(), {attempt_id: None})


class ReviewAndReadback(HubCase):
    def setUp(self) -> None:
        super().setUp()
        self.share("s1", "ben-laptop")
        self.order()

    def test_exact_bytes_survive_the_whole_path(self):
        content = bytes(range(256)) + b"\r\n\n\x00 trailing "
        attempt_id = self.begun()
        self.submit(attempt_id, content)
        self.refuses(Conflict, "not_approved", self.as_("planner").result, "o1", 1)
        self.restart()
        packet = self.as_("checker").submission(attempt_id)
        self.assertEqual((packet.content, packet.spec), (content, SPEC))
        self.as_("checker").review(attempt_id, 1, sha256_hex(content), "approved", "ok")
        result = self.as_("planner").result("o1", 1)
        self.assertEqual((result.content, result.digest), (content, sha256_hex(content)))
        self.assertEqual(result.input_digest, SPEC.digest)
        self.assertEqual(result.review.reviewer, "checker")

    def test_repeated_result_returns_the_first_receipt(self):
        attempt_id = self.begun()
        first = self.submit(attempt_id, units=3)
        self.as_("ben").withdraw("s1")
        cursor = self.as_("ana").events().cursor
        self.restart()
        again = self.submit(attempt_id)
        self.assertEqual(first, again)
        self.assertTrue(again.replayed)
        self.refuses(Conflict, "different_request", self.submit, attempt_id, b"changed")
        self.refuses(Conflict, "digest_mismatch", self.as_("ben-laptop").submit, attempt_id,
                     b"changed", sha256_hex(b"answer"))
        self.assertEqual(self.settled(), {attempt_id: 3})
        self.assertEqual(self.as_("ana").events().cursor, cursor)

    def test_review_is_independent_and_bound_to_the_bytes(self):
        self.enroll("ana", "dual", "ana", "creator", "reviewer")
        self.enroll("ana", "peer", "ana", "worker", "reviewer")
        self.share("s3", "peer")
        for order_id, author in (("own", "dual"), ("o3", "planner")):
            self.as_(author).create_order(order_id, SPEC)
        digest = sha256_hex(b"answer")
        by_ben, by_peer = self.begun(order_id="own"), self.begun("peer", "o3", "s3")
        self.submit(by_ben)
        self.submit(by_peer, worker="peer")
        for reviewer, attempt_id in (("dual", by_ben), ("peer", by_peer)):
            self.assertNotIn(
                attempt_id, [s.attempt_id for s in self.as_(reviewer).review_queue()]
            )
            self.refuses(Denied, "not_independent", self.as_(reviewer).review, attempt_id, 1,
                         digest, "approved")
        self.refuses(Denied, "role_required", self.as_("planner").review, by_ben, 1, digest,
                     "approved")
        checker = self.as_("checker")
        self.refuses(Conflict, "digest_mismatch", checker.review, by_ben, 1, "0" * 64, "approved")
        self.refuses(Conflict, "digest_mismatch", checker.review, by_ben, 2, digest, "approved")
        checker.review(by_ben, 1, digest, "approved")
        self.refuses(Conflict, "different_request", checker.review, by_ben, 1, digest, "changes")
        self.refuses(Conflict, "already_reviewed", self.as_("peer").review, by_ben, 1, digest,
                     "changes")

    def test_owner_can_require_a_different_person(self):
        self.share("s2", "ana-desk")
        attempt_id = self.begun("ana-desk", "o1", "s2")
        self.submit(attempt_id, worker="ana-desk")
        self.as_("ana").set_policy(1, Policy(separate_principals=True))
        self.assertEqual(self.as_("checker").review_queue(), ())
        self.refuses(Denied, "same_principal", self.as_("checker").review, attempt_id, 1,
                     sha256_hex(b"answer"), "approved")

    def test_new_revision_invalidates_old_work_and_old_approval(self):
        digest, planner = sha256_hex(b"answer"), self.as_("planner")
        checker, laptop = self.as_("checker"), self.as_("ben-laptop")
        old = self.begun()
        self.submit(old)
        checker.review(old, 1, digest, "changes", "wrong page")
        self.refuses(Conflict, "not_approved", planner.result, "o1", 1)
        self.assertEqual(planner.order("o1").review.note, "wrong page")

        second = OrderSpec("citation", "Find the page.")
        receipt = planner.revise("o1", 1, second)
        self.assertEqual(receipt, planner.revise("o1", 1, second))
        self.refuses(Conflict, "different_request", planner.revise, "o1", 1, SPEC)
        approved = self.begun()
        self.submit(approved)
        checker.review(approved, 2, digest, "approved")
        self.assertEqual(planner.result("o1", 2).content, b"answer")

        planner.revise("o1", 2, SPEC)
        self.refuses(Stale, "superseded", planner.result, "o1", 2)
        self.refuses(Conflict, "not_approved", planner.result, "o1", 3)
        self.refuses(Stale, "superseded", planner.revise, "o1", 7, SPEC)

        running = self.begun()
        planner.revise("o1", 3, second)
        self.refuses(Stale, "superseded", self.submit, running)
        self.refuses(Stale, "superseded", laptop.brief, "o1", 3)
        laptop.report(running, "finished", digest=digest)
        waiting = self.claim()
        planner.revise("o1", 4, SPEC)
        self.refuses(Denied, "released", laptop.begin, waiting)

    def test_submission_pending_review_dies_with_its_revision(self):
        attempt_id = self.begun()
        self.submit(attempt_id)
        self.as_("planner").revise("o1", 1, SPEC)
        self.assertEqual(self.as_("checker").review_queue(), ())
        self.refuses(Stale, "superseded", self.as_("checker").review, attempt_id, 1,
                     sha256_hex(b"answer"), "approved")

    def test_cancel(self):
        attempt_id = self.begun()
        self.as_("ana").cancel("o1")
        self.refuses(Denied, "cancelled", self.submit, attempt_id)
        self.refuses(Denied, "cancelled", self.claim)
        self.refuses(Denied, "cancelled", self.as_("planner").revise, "o1", 1, SPEC)
        self.as_("ben-laptop").report(attempt_id, "failed")


class Events(HubCase):
    def test_paging_resumes_without_gaps_or_repeats(self):
        self.share("s1", "ben-laptop")
        for number in range(5):
            self.order(f"o{number}")
            self.submit(self.begun(order_id=f"o{number}"))
        for actor in ("ana", "ben", "ben-laptop", "planner", "checker"):
            whole, seen, cursor = self.as_(actor).events().events, [], 0
            while page := self.as_(actor).events(cursor, 3):
                seen += page.events
                cursor = page.cursor
                self.restart()
                if len(page.events) < 3:
                    break
            self.assertEqual([astuple(e) for e in seen], [astuple(e) for e in whole])
            self.assertEqual(self.as_(actor).events(cursor).events, ())
        self.assertEqual(
            {e.kind for e in self.as_("checker").events().events if "order_id" in e.data},
            {"submission.recorded"},
        )

    def test_each_actor_hears_exactly_their_part(self):
        self.enroll("ana", "cara", "cara", "creator")
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        start = self.as_("ana").events().cursor
        self.order()
        attempt_id, digest = self.begun(), sha256_hex(b"answer")
        self.submit(attempt_id)
        self.as_("checker").review(attempt_id, 1, digest, "approved")
        kinds = ["order.created", "attempt.claimed", "attempt.begun", "submission.recorded",
                 "review.approved"]
        for actor, heard in {
            "ana": kinds, "planner": kinds, "ben-laptop": kinds, "ben": kinds[1:],
            "ana-desk": kinds[:1], "checker": kinds[3:], "cara": [],
        }.items():
            with self.subTest(actor):
                events = self.as_(actor).events(start).events
                self.assertEqual([e.kind for e in events], heard)
        recorded = self.as_("checker").events(start).events[0]
        self.assertEqual((recorded.actor, recorded.data), ("ben-laptop", {
            "attempt_id": attempt_id, "order_id": "o1", "revision": 1, "digest": digest}))

    def test_worker_is_told_when_work_opens(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        cursor = self.as_("ana-desk").resume().cursor
        self.order()
        self.as_("ben-laptop").report(self.claim(), "unsent")
        kinds = [e.kind for e in self.as_("ana-desk").resume(cursor).events]
        self.assertEqual(kinds, ["order.created", "attempt.released"])

    def test_cursor_from_the_future_reveals_a_restored_backup(self):
        self.refuses(Conflict, "cursor_ahead", self.as_("ana").events, 10**6)
        self.refuses(Invalid, "bad_cursor", self.as_("ana").events, -1)

    def test_replays_and_refusals_add_no_events(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.begun()
        self.submit(attempt_id)
        before = self.as_("ana").events().cursor
        self.order()
        self.submit(attempt_id)
        self.refuses(Denied, "already_begun", self.as_("ben-laptop").begin, attempt_id)
        self.assertEqual(self.as_("ana").events().cursor, before)


if __name__ == "__main__":
    unittest.main()
