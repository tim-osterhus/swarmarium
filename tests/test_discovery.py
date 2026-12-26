"""Which agents a creator may know, and what they can do now.

Ana owns the project. Ben contributes a laptop. Cleo is a third person with a creator only.
Everything here is the real hub on a real file. Only the clock is simulated.
"""

from __future__ import annotations

import sqlite3
import unittest
from dataclasses import replace

if __package__:
    from .hub_contract import SPEC, HubCase
else:
    from hub_contract import SPEC, HubCase

from swarm import Denied, Invalid, OrderSpec, Policy, Terms, new_token, sha256_hex
from swarm.protocol import AgentReport, AgentWork, Announcement

READ, WRITE = "project.read", "project.write"
BOTH = Terms(capabilities=(READ, WRITE))


class DiscoveryCase(HubCase):
    def setUp(self) -> None:
        super().setUp()
        self.enroll("ana", "cleo-plans", "cleo", "creator")
        self.steps = 0

    def says(self, worker: str, *work: AgentWork, valid_for: float = 60.0) -> Announcement:
        self.steps += 1
        return self.as_(worker).announce(self.steps, AgentReport(work, valid_for))

    def live(self, worker="ben-laptop", share_id="s1", own=False, **facts) -> Announcement:
        facts = {"ready": True, "capabilities": (READ, WRITE), **facts}
        return self.says(worker, AgentWork(share_id, own, **facts))

    def seen(self, by="planner", **asked):
        return {agent.agent_id: agent for agent in self.as_(by).agents(**asked)}

    def scope(self, by="planner", worker="ben-laptop", **asked):
        [scope] = self.seen(by, **asked)[worker].scopes
        return scope

    def sql(self, statement: str, *args):
        db = sqlite3.connect(self.project.path)
        try:
            with db:
                return db.execute(statement, args).fetchall()
        finally:
            db.close()


class WhoMaySee(DiscoveryCase):
    def test_a_contributor_is_shown_to_others_only_by_its_own_announcement(self):
        self.share("s1", "ben-laptop", BOTH, BOTH)
        self.assertEqual((self.seen(), self.seen("cleo-plans")), ({}, {}))
        [silent] = self.as_("ana").agents()  # the owner agreed that share, so knows of it
        self.assertEqual((silent.agent_id, silent.own, silent.presence, silent.seen_at),
                         ("ben-laptop", False, "unreported", None))
        self.assertEqual((silent.scopes[0].state, silent.scopes[0].machine), ("unreported", ""))
        self.live(machine="Ben's laptop", thread="Shared work")
        for name in ("planner", "cleo-plans"):
            scope = self.scope(name)
            self.assertEqual((scope.state, scope.machine, scope.thread),
                             ("available", "Ben's laptop", "Shared work"))
            self.assertIsNone(self.seen(name)["ben-laptop"].seen_at)
        self.assertEqual(self.seen("ana")["ben-laptop"].seen_at, self.clock.now)

    def test_only_owner_and_creators_ask_and_only_workers_announce(self):
        self.share("s1", "ben-laptop")
        for name in ("ben", "ben-laptop", "checker"):
            self.refuses(Denied, "role_required", self.as_(name).agents)
        for name in ("ana", "planner", "ben", "checker"):
            self.refuses(Denied, "role_required", self.as_(name).announce, 1, AgentReport())

    def test_what_is_said_to_oneself_is_not_told_to_others(self):
        self.share("mine", "ana-desk", BOTH, BOTH)
        self.says("ana-desk", AgentWork("mine", True, True, 3, None, (READ, WRITE),
                                        "PRIVATE-DESK", "PRIVATE-THREAD"),
                  AgentWork("mine", False, True, 1, None, (READ,), "Office", "Helper"))
        own, other = self.scope("planner", "ana-desk"), self.scope("cleo-plans", "ana-desk")
        self.assertEqual((own.machine, own.thread, own.free, own.capabilities),
                         ("PRIVATE-DESK", "PRIVATE-THREAD", 3, (READ, WRITE)))
        self.assertEqual((other.machine, other.thread, other.free, other.capabilities),
                         ("Office", "Helper", 1, (READ,)))
        self.assertNotIn("PRIVATE", str(self.seen("cleo-plans")))
        self.live("ana-desk", "mine", own=True, machine="PRIVATE-DESK")
        self.assertEqual(self.seen("cleo-plans"), {})  # it no longer works for others
        self.assertIn("ana-desk", self.seen())

    def test_owner_is_not_told_what_a_contributor_says_to_their_own_creators(self):
        self.share("s1", "ben-laptop", BOTH, BOTH)
        self.live(own=True, machine="PRIVATE")
        self.assertEqual(self.seen("ana"), {})

    def test_tools_outside_the_share_are_neither_shown_nor_stored(self):
        self.share("s1", "ben-laptop", BOTH, Terms(capabilities=(READ,)))
        self.live(capabilities=(READ, WRITE, "PRIVATE-tool"), machine="Ben's")
        self.assertEqual(self.scope("ana").capabilities, (READ,))
        self.assertNotIn("PRIVATE", str(self.sql("SELECT * FROM reports")))

    def test_shares_of_others_and_unagreed_ones_are_left_out(self):
        self.share("s1", "ben-laptop")
        self.share("mine", "ana-desk")
        self.as_("ana").offer_share("s2", "ben-laptop", Terms())
        self.says("ben-laptop", *(AgentWork(name, False, True, machine=f"M-{name}")
                                  for name in ("s1", "mine", "s2", "missing")))
        self.assertEqual([scope.machine for scope in self.seen()["ben-laptop"].scopes], ["M-s1"])
        stored = str(self.sql("SELECT * FROM reports"))
        for name in ("M-mine", "M-s2", "M-missing"):
            self.assertNotIn(name, stored)

    def test_no_share_or_principal_is_named_to_a_creator(self):
        self.share("secret-share", "ben-laptop", Terms(max_attempts=9), Terms())
        self.live(share_id="secret-share")
        shown = repr(self.as_("cleo-plans").agents())
        self.assertIn("ben-laptop", shown)
        self.assertNotIn("secret-share", shown)
        self.assertNotIn("principal", shown)


class ConnectorIdentity(DiscoveryCase):
    """A creator that several people use must not count as anybody with workers of their own."""

    def check(self, name):
        return self.as_(name).connector_identity()

    def beside(self, actor_id, principal):
        """A creator put straight into the file, since the hub lets nobody join a principal
        that is not theirs."""
        self.tokens[actor_id] = new_token()
        self.sql("INSERT INTO actors (id, principal, roles, token_hash) VALUES (?, ?, ?, ?)",
                 actor_id, principal, '["creator"]', sha256_hex(self.tokens[actor_id].encode()))

    def unsafe(self, name):
        self.refuses(Denied, "personal_identity", self.check, name)

    def test_creators_only_is_the_same_answer_as_me(self):
        self.enroll("ana", "tool", "tool", "creator")
        self.assertEqual(self.check("tool"), self.as_("tool").me())

    def test_caller_must_be_a_creator_and_nothing_else(self):
        self.enroll("ana", "mixed", "mixed", "creator", "reviewer")
        for name in ("ana", "ben", "ben-laptop", "checker", "mixed"):
            self.refuses(Denied, "role_required", self.check, name)
            self.as_(name).me()

    def test_the_owners_own_creator_is_refused_and_otherwise_works_as_before(self):
        with self.assertRaises(Denied) as caught:
            self.check("planner")
        self.assertEqual(caught.exception.code, "personal_identity")
        for name in ("ana", "checker", "desk"):  # it does not say whose
            self.assertNotIn(name, str(caught.exception))
        self.share("mine", "ana-desk")
        self.live("ana-desk", "mine", own=True, machine="Desk")
        self.assertEqual(self.as_("planner").me().principal, "ana")
        self.assertEqual(self.scope("planner", "ana-desk").machine, "Desk")
        self.order()
        self.assertEqual(self.as_("ana-desk").offers()[0].requester_principal, "ana")

    def test_every_other_role_of_the_person_counts_from_enrollment_to_retirement(self):
        for role in ("participant", "worker", "reviewer", "owner"):
            person, more, code = f"p-{role}", f"{role}-actor", new_token()
            self.as_("ana").enroll(more, person, [role], code)
            self.beside(f"c-{role}", person)
            self.unsafe(f"c-{role}")  # enrolled, not joined yet
            self.hub.join(code, new_token())
            self.unsafe(f"c-{role}")
            self.as_("ana").retire(more)
            self.assertEqual(self.check(f"c-{role}").principal, person)

    def test_a_safe_one_stays_safe(self):
        self.enroll("ana", "tool", "tool", "creator")
        self.enroll("ana", "zed", "zed", "owner")
        for by in ("ana", "zed", "ben"):
            for role in ("owner", "participant", "worker", "reviewer", "creator"):
                with self.assertRaises(Denied):
                    self.as_(by).enroll(f"late-{role}", "tool", [role], new_token())
        self.assertEqual(self.check("tool").actor_id, "tool")
        self.as_("ana").retire("tool")
        self.refuses(Denied, "unauthenticated", self.as_, "tool")

    def test_its_work_is_never_a_workers_own(self):
        self.check("cleo-plans")
        self.share("s1", "ben-laptop")
        self.share("mine", "ana-desk")
        self.live(own=True, machine="PRIVATE")
        self.live("ana-desk", "mine", own=True, machine="PRIVATE")
        self.assertEqual(self.seen("cleo-plans"), {})
        self.as_("cleo-plans").create_order("c1", SPEC)
        for worker in ("ben-laptop", "ana-desk"):
            [offer] = self.as_(worker).offers()
            self.assertNotEqual(offer.requester_principal, offer.worker_principal)

    def test_sibling_creators_are_fine(self):
        self.beside("cleo-two", "cleo")
        self.assertEqual(self.check("cleo-two").actor_id, "cleo-two")
        self.assertEqual(self.check("cleo-plans").actor_id, "cleo-plans")


class WhatItCanDo(DiscoveryCase):
    def test_effective_is_what_everybody_allows(self):
        self.as_("ana").set_policy(1, Policy(kinds=("a", "b", "c")))
        self.share("s1", "ben-laptop", Terms(("a", "b", "d"), (READ, WRITE)),
                   Terms(None, (READ, "x")))
        self.live(kinds=("b", "c", "d"), capabilities=(READ, WRITE, "x"))
        scope = self.scope()
        self.assertEqual((scope.kinds, scope.capabilities), (("b",), (READ,)))
        self.assertEqual(self.scope(kind="b", needs=(READ,)), scope)
        for asked in ({"kind": "a"}, {"kind": "c"}, {"needs": (WRITE,)},
                      {"kind": "b", "needs": ("x",)}):
            self.assertEqual(self.seen(**asked), {}, asked)
        self.as_("ana").set_policy(2, Policy(kinds=("a",)))
        self.assertEqual(self.seen(), {})

    def test_a_need_the_agent_does_not_report_is_not_covered_by_its_share(self):
        self.share("s1", "ben-laptop", BOTH, BOTH)
        self.live(capabilities=(READ,))
        self.assertEqual(self.scope(kind="a", needs=(READ,)).capabilities, (READ,))
        self.assertEqual(self.seen(kind="a", needs=(WRITE,)), {})

    def test_shares_are_not_added_up(self):
        self.share("s1", "ben-laptop", Terms(("a",), (READ,)), BOTH)
        self.share("s2", "ben-laptop", Terms(("b",), (WRITE,)), BOTH)
        self.says("ben-laptop", *(AgentWork(name, False, True, capabilities=(READ, WRITE))
                                  for name in ("s1", "s2")))
        self.assertEqual([(s.kinds, s.capabilities) for s in self.seen()["ben-laptop"].scopes],
                         [(("a",), (READ,)), (("b",), (WRITE,))])
        self.assertEqual(self.seen(kind="a", needs=(WRITE,)), {})
        self.assertEqual(self.seen(needs=(READ, WRITE)), {})
        self.assertEqual(self.scope(kind="b", needs=(WRITE,)).kinds, ("b",))

    def test_live_ends_by_itself_and_a_stop_ends_it_at_once(self):
        self.share("s1", "ben-laptop")
        self.assertEqual(self.live().valid_until, self.clock.now + 60)
        self.clock.now += 59
        self.assertEqual(self.seen()["ben-laptop"].presence, "live")
        self.clock.now += 1
        agent = self.seen()["ben-laptop"]
        self.assertEqual((agent.presence, agent.scopes[0].state), ("offline", "offline"))
        self.live()
        self.assertEqual(self.scope().state, "available")
        self.says("ben-laptop", AgentWork("s1", False, True), valid_for=0)
        self.assertEqual(self.scope().state, "offline")

    def test_room_is_the_tightest_of_report_and_limits(self):
        self.share("s1", "ben-laptop", Terms(max_attempts=3), Terms(max_open=2))
        self.live(free=5)
        self.assertEqual((self.scope().state, self.scope().free), ("available", 2))
        begun = []
        for number in range(2):
            self.order(f"o{number}")
            begun.append(self.begun(order_id=f"o{number}"))
        self.assertEqual((self.scope().state, self.scope().free), ("busy", 0))
        for attempt_id in begun:
            self.submit(attempt_id)
        self.assertEqual((self.scope().state, self.scope().free), ("available", 1))
        self.live(free=0)
        self.assertEqual(self.scope().state, "busy")
        self.live(ready=False, free=1)
        self.assertEqual(self.scope().state, "not_ready")
        self.order("last")
        self.submit(self.begun(order_id="last"))
        self.live(free=5)
        self.assertEqual((self.scope().state, self.scope().free), ("at_limit", 0))

    def test_no_limit_is_said_as_none(self):
        self.share("s1", "ben-laptop")
        self.live()
        self.assertEqual((self.scope().free, self.scope().units_left, self.scope().kinds),
                         (None, None, None))

    def test_units_must_fit_and_be_stated(self):
        self.share("s1", "ben-laptop", Terms(max_units=10), Terms(max_units=20))
        self.live()
        self.assertEqual(self.scope().units_left, 10)
        self.assertEqual(self.seen(kind="citation"), {})  # such an order is never offered to it
        self.assertEqual(self.seen(kind="citation", units=11), {})
        self.assertEqual(self.scope(kind="citation", units=10).state, "available")
        self.order(spec=replace(SPEC, units=10))
        self.claim()
        self.assertEqual((self.scope().state, self.scope().units_left), ("at_limit", 0))

    def test_matching_agrees_with_what_is_offered(self):
        shares = (Terms(), Terms(("a",)), Terms(None, (READ,)), Terms(("a",), BOTH.capabilities),
                  Terms(max_attempts=0), Terms(max_open=0), Terms(max_units=5))
        for number, terms in enumerate(shares):
            self.enroll("ben", f"ben-{number}", "ben", "worker")
            self.share(f"s{number}", f"ben-{number}", terms, BOTH)
            self.live(f"ben-{number}", f"s{number}")
        asked = [(kind, needs, units) for kind in ("a", "b")
                 for needs in ((), (READ,), (READ, WRITE)) for units in (None, 0, 5, 6)]
        for number, (kind, needs, units) in enumerate(asked):
            self.order(f"o{number}", OrderSpec(kind, "x", needs=needs, units=units))
        offers = {f"ben-{n}": {offer.order_id for offer in self.as_(f"ben-{n}").offers()}
                  for n in range(len(shares))}
        self.assertTrue(any(offers.values()))
        for number, (kind, needs, units) in enumerate(asked):
            offered = {worker for worker, found in offers.items() if f"o{number}" in found}
            shown = {name for name, agent
                     in self.seen(kind=kind, needs=needs, units=units).items()
                     if agent.scopes[0].state == "available"}
            self.assertEqual(shown, offered, (kind, needs, units))

    def test_bad_questions_and_reports_are_refused(self):
        planner = self.as_("planner")
        for asked in ({"kind": "not a name"}, {"needs": READ}, {"units": -1}):
            with self.assertRaises(Invalid):
                planner.agents(**asked)
        for wrong in ({"ready": 1}, {"free": -1}, {"machine": None}, {"capabilities": READ}):
            with self.assertRaises(Invalid):
                AgentWork(**{"share_id": "s", "own_work": True, "ready": True, **wrong})
        for seconds in (-1, 7201, None, float("nan")):
            with self.assertRaises(Invalid):
                AgentReport((), seconds)
        with self.assertRaises(Invalid):
            AgentReport((AgentWork("s", True, True), AgentWork("s", True, False)))
        for sequence in (None, -1, True, 2**63):
            self.refuses(Invalid, "bad_count", self.as_("ben-laptop").announce, sequence, None)


class Ending(DiscoveryCase):
    def setUp(self) -> None:
        super().setUp()
        self.share("s1", "ben-laptop", BOTH, BOTH)
        self.live(machine="LABEL")

    def test_withdrawal_or_retirement_ends_it_and_forgets_the_labels(self):
        self.share("s2", "ben-laptop")
        self.says("ben-laptop", AgentWork("s1", False, True, machine="LABEL"),
                  AgentWork("s2", False, True, machine="KEPT"))
        self.as_("ben").withdraw("s1")
        self.assertEqual(self.scope().machine, "KEPT")
        self.assertNotIn("LABEL", str(self.sql("SELECT * FROM reports")))
        self.live(machine="LABEL")  # still running with an old local file
        self.assertEqual(self.seen(), {})
        self.assertNotIn("LABEL", str(self.sql("SELECT * FROM reports")))
        self.live(share_id="s2", machine="KEPT")
        self.assertEqual(self.scope().machine, "KEPT")
        self.as_("ana").retire("ben-laptop")
        self.assertEqual((self.seen(), self.seen("ana")), ({}, {}))
        self.assertNotIn("KEPT", str(self.sql("SELECT * FROM reports")))

    def test_the_owner_can_withdraw_it_too(self):
        self.as_("ana").withdraw("s1")
        self.assertEqual((self.seen(), self.seen("ana")), ({}, {}))
        self.assertNotIn("LABEL", str(self.sql("SELECT * FROM reports")))

    def test_expiry_ends_it(self):
        self.share("s2", "ben-laptop", Terms(expires_at=self.clock.now + 10))
        self.live(share_id="s2")
        self.assertIn("ben-laptop", self.seen())
        self.clock.now += 10
        self.assertEqual((self.seen(), self.seen("ana")), ({}, {}))

    def test_taking_the_report_back_hides_the_agent_and_changes_no_work(self):
        self.order()
        attempt_id = self.begun()
        self.steps += 1
        self.assertEqual(self.as_("ben-laptop").announce(self.steps, None),
                         Announcement(self.steps, True, None))
        self.assertEqual(self.seen(), {})
        self.assertEqual(self.scope("ana").state, "unreported")
        self.assertNotIn("LABEL", str(self.sql("SELECT * FROM reports")))
        self.submit(attempt_id)
        self.assertEqual(self.status(), "in_review")

    def test_an_old_report_never_replaces_a_newer_one(self):
        ben = self.as_("ben-laptop")
        old = AgentReport((AgentWork("s1", False, True, machine="OLD"),))
        ben.announce(100, AgentReport((AgentWork("s1", False, True, machine="NEW"),), 0))
        until = self.clock.now
        self.clock.now += 5
        for sequence in (1, 99, 100):
            self.assertEqual(ben.announce(sequence, old), Announcement(100, False, until))
        self.assertEqual((self.scope().machine, self.scope().state), ("NEW", "offline"))
        self.restart()
        ben = self.as_("ben-laptop")
        self.assertEqual(ben.announce(100, old), Announcement(100, False, until))
        self.assertEqual(self.scope().machine, "NEW")
        self.assertTrue(ben.announce(101, old).recorded)
        self.assertEqual((self.scope().machine, self.scope().state), ("OLD", "available"))

    def test_a_report_gives_no_permission_and_leaves_no_history(self):
        count = "SELECT (SELECT COUNT(*) FROM events), (SELECT COUNT(*) FROM receipts)"
        before = self.sql(count)
        self.live(capabilities=(READ, WRITE, "more"), free=99)
        self.assertEqual(self.sql(count), before)
        self.order(spec=replace(SPEC, needs=("more",)))
        self.assertEqual(self.as_("ben-laptop").offers(), ())
        self.refuses(Denied, "capability_not_shared", self.claim)

    def test_a_report_takes_no_permission_away(self):
        self.says("ben-laptop", AgentWork("s1", False, False, 0, ("other",)), valid_for=0)
        self.order(spec=replace(SPEC, needs=(READ,)))
        self.assertEqual(self.seen(kind=SPEC.kind), {})
        self.submit(self.begun())
        self.assertEqual(self.status(), "in_review")


if __name__ == "__main__":
    unittest.main()
