"""Orders meant for some agents only, races between agents, and older project files."""

from __future__ import annotations

import unittest
from collections import Counter
from dataclasses import replace

if __package__:
    from .hub_contract import SPEC
    from . import test_discovery as shared
else:
    from hub_contract import SPEC
    import test_discovery as shared

from swarm import Conflict, Denied, NotFound, Policy, Stale, new_id, sha256_hex
from swarm.protocol import AgentReport, AgentWork


class Routes(shared.DiscoveryCase):
    def setUp(self) -> None:
        super().setUp()
        self.share("s1", "ben-laptop")
        self.share("mine", "ana-desk")
        self.live()
        self.planner = self.as_("planner")

    def offered(self, worker: str) -> list[tuple[str, int]]:
        return [(offer.order_id, offer.revision) for offer in self.as_(worker).offers()]

    def test_only_the_chosen_agent_is_offered_it_and_may_claim(self):
        self.order("anyone")
        first = self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        again = self.planner.create_order_for("o1", SPEC, ["ben-laptop", "ben-laptop"])
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.refuses(Conflict, "different_request", self.planner.create_order_for, "o1", SPEC, ())
        self.refuses(Conflict, "id_taken", self.planner.create_order, "o1", SPEC)
        self.assertEqual(self.offered("ana-desk"), [("anyone", 1)])
        self.assertEqual(self.offered("ben-laptop"), [("anyone", 1), ("o1", 1)])
        self.refuses(Denied, "not_routed", self.claim, "ana-desk", "o1", "mine")
        self.claim()
        self.assertEqual(self.status(), "claimed")

    def test_others_are_not_woken_for_it_and_the_choice_is_not_told(self):
        cursor = self.as_("ana-desk").events().cursor
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        self.planner.route_order("o1", 1, ("ben-laptop",), "k")
        self.assertEqual(self.as_("ana-desk").events(cursor).events, ())
        found = self.as_("ben-laptop").events(cursor).events
        self.assertEqual([event.kind for event in found], ["order.created", "order.routed"])
        self.assertNotIn("ben-laptop", str([event.data for event in found]))

    def test_an_agent_the_creator_may_not_know_cannot_be_probed(self):
        cleo = self.as_("cleo-plans")
        for name in ("ana-desk", "nobody", "ben", "checker"):  # ana-desk told others nothing
            for chosen in ((name,), ("ben-laptop", name)):
                with self.assertRaises(NotFound) as caught:
                    cleo.create_order_for("c1", SPEC, chosen)
                self.assertEqual(caught.exception.code, "agent")
                self.assertNotIn(name, str(caught.exception))
        self.refuses(NotFound, "order", cleo.order, "c1")
        cleo.create_order_for("c1", SPEC, ("ben-laptop",))
        self.refuses(NotFound, "agent", cleo.route_order, "c1", 1, ("ana-desk",), "k")
        self.assertEqual(self.offered("ben-laptop"), [("c1", 1)])
        cleo.route_order("c1", 1, (), "k2")  # open again, and still naming nobody unknown
        self.assertEqual([a.agent_id for a in cleo.order_agents("c1").candidates], ["ben-laptop"])

    def test_choosing_an_agent_grants_it_nothing(self):
        wants = replace(SPEC, needs=(shared.READ,))
        self.refuses(NotFound, "agent", self.planner.create_order_for, "o1", wants,
                     ("ben-laptop",))
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        self.planner.revise("o1", 1, wants)
        self.assertEqual(self.offered("ben-laptop"), [])
        self.assertEqual(self.planner.order_agents("o1").candidates, ())
        self.refuses(Denied, "capability_not_shared", self.claim)

    def test_only_its_creator_routes_or_reads_the_route(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        for name in ("ana", "ben", "ben-laptop", "ana-desk", "checker"):
            self.refuses(Denied, "role_required", self.as_(name).route_order, "o1", 1, (), "k")
            self.refuses(NotFound, "order", self.as_(name).order_agents, "o1")
            self.refuses(Denied, "role_required", self.as_(name).create_order_for, "x", SPEC, ())
        self.refuses(NotFound, "order", self.as_("cleo-plans").route_order, "o1", 1, (), "k")
        self.refuses(NotFound, "order", self.as_("cleo-plans").order_agents, "o1")

    def test_a_follow_up_goes_to_the_same_agent_and_each_is_settled_once(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        first = self.begun()
        self.submit(first, units=2)
        self.as_("checker").review(first, 1, sha256_hex(b"answer"), "changes", "more")
        self.planner.revise("o1", 1, replace(SPEC, instructions="More."))
        self.assertEqual((self.offered("ben-laptop"), self.offered("ana-desk")), ([("o1", 2)], []))
        second = self.begun()
        for _ in range(2):
            self.submit(second, b"better", units=3)
        self.as_("checker").review(second, 2, sha256_hex(b"better"), "approved")
        self.assertEqual(self.planner.result("o1", 2).content, b"better")
        self.assertEqual(self.settled(), {first: 2, second: 3})

    def test_another_agent_can_be_chosen_before_the_follow_up_is_placed(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        attempt_id = self.begun()
        self.refuses(Conflict, "already_claimed", self.planner.route_order, "o1", 1, (), "early")
        self.submit(attempt_id)
        self.as_("checker").review(attempt_id, 1, sha256_hex(b"answer"), "changes")
        self.planner.route_order("o1", 1, ("ana-desk",), "k")
        self.planner.revise("o1", 1, replace(SPEC, instructions="More."))
        self.assertEqual((self.offered("ben-laptop"), self.offered("ana-desk")), ([], [("o1", 2)]))

    def test_rerouting_is_replayed_by_key_and_never_undone_by_a_repeat(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        first = self.planner.route_order("o1", 1, ("ana-desk",), "k1")
        self.planner.route_order("o1", 1, (), "k2")
        again = self.planner.route_order("o1", 1, ("ana-desk",), "k1")
        self.assertEqual((again, again.replayed), (first, True))
        self.assertEqual(self.planner.order_agents("o1").agents, ())
        self.assertEqual((self.offered("ben-laptop"), self.offered("ana-desk")), ([("o1", 1)],) * 2)
        self.refuses(Conflict, "different_request", self.planner.route_order, "o1", 1, (), "k1")
        self.planner.revise("o1", 1, SPEC)
        self.refuses(Stale, "superseded", self.planner.route_order, "o1", 1, (), "k3")
        self.planner.cancel("o1")
        self.refuses(Denied, "cancelled", self.planner.route_order, "o1", 2, (), "k4")

    def test_a_lapsed_claim_cannot_begin_after_the_order_goes_elsewhere(self):
        self.order()
        attempt_id = self.claim()
        self.as_("ana").set_policy(1, Policy(kinds=("other",)))  # the claim cannot begin now
        self.planner.route_order("o1", 1, (), "k")
        self.as_("ana").set_policy(2, Policy())
        self.planner.route_order("o1", 1, ("ana-desk",), "k2")
        self.refuses(Denied, "released", self.as_("ben-laptop").begin, attempt_id)
        self.claim("ana-desk", "o1", "mine")

    def test_the_creator_sees_who_could_take_it_now(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop", "ana-desk"))
        found = self.planner.order_agents("o1")
        self.assertEqual((found.order_id, found.revision, found.agents),
                         ("o1", 1, ("ana-desk", "ben-laptop")))
        self.assertEqual({a.agent_id: a.presence for a in found.candidates},
                         {"ben-laptop": "live", "ana-desk": "unreported"})
        attempt_id = self.claim()
        self.assertEqual(self.planner.order_agents("o1").candidates, ())
        self.as_("ben-laptop").report(attempt_id, "unbegun")
        self.as_("ben").withdraw("s1")
        self.assertEqual([a.agent_id for a in self.planner.order_agents("o1").candidates],
                         ["ana-desk"])
        self.planner.cancel("o1")
        self.assertEqual(self.planner.order_agents("o1").candidates, ())

    def test_owner_is_told_why_a_request_for_another_worker_cannot_help(self):
        self.planner.create_order_for("o1", SPEC, ("ben-laptop",))
        self.planner.request_worker("o1", 1, "ana-desk", "any", "k")
        [request] = self.as_("ana").launch_requests()
        self.assertEqual(request.blocked, "not_routed")
        self.as_("ana").decide_launch(request.launch.launch_id, "approved")
        self.assertEqual(self.offered("ana-desk"), [])

    def test_a_chosen_worker_still_cannot_review_itself(self):
        self.enroll("ana", "both", "ana", "worker", "reviewer")
        self.share("s3", "both")
        self.planner.create_order_for("o1", SPEC, ("both",))
        attempt_id = self.begun("both", "o1", "s3")
        self.submit(attempt_id, worker="both")
        self.assertEqual(self.as_("both").review_queue(), ())
        self.refuses(Denied, "not_independent", self.as_("both").review, attempt_id, 1,
                     sha256_hex(b"answer"), "approved")


class Together(shared.DiscoveryCase):
    def test_competing_agents_get_one_attempt_for_each_order(self):
        self.enroll("ben", "ben-tower", "ben", "worker")
        workers = {"ben-laptop": "s1", "ben-tower": "s2", "ana-desk": "mine"}
        for worker, share_id in workers.items():
            self.share(share_id, worker)
            self.live(worker, share_id)
        chosen = ("ben-laptop", "ben-tower")
        for number in range(5):
            order_id = f"o{number}"
            self.as_("planner").create_order_for(order_id, SPEC, chosen)
            results = self.race(*[
                (worker, lambda a, s=share_id: a.claim(new_id(), order_id, 1, SPEC.digest, s))
                for worker, share_id in workers.items()] * 3)
            self.assertEqual(Counter(results), {"ok": 1, "already_claimed": 5, "not_routed": 3})
            self.assertEqual({r for w, r in zip(list(workers) * 3, results) if w == "ana-desk"},
                             {"not_routed"})
        self.assertEqual(len(self.as_("ana").attempts()), 5)

    def test_the_newest_of_many_reports_stays(self):
        self.share("s1", "ben-laptop")
        results = self.race(*[("ben-laptop", lambda a, n=n: a.announce(n, AgentReport((
            AgentWork("s1", False, True, machine=f"m{n}"),)))) for n in (4, 9, 1, 7, 3, 8)])
        self.assertEqual(results, ["ok"] * 6)
        self.assertEqual(self.scope().machine, "m9")

    def test_report_against_withdrawal_leaves_nothing_behind(self):
        for number in range(8):
            share_id = f"r{number}"
            self.share(share_id, "ben-laptop")
            results = self.race(
                ("ben", lambda a: a.withdraw(share_id)),
                ("ben-laptop", lambda a: a.announce(number + 1, AgentReport((
                    AgentWork(share_id, False, True, machine="GONE"),)))))
            self.assertEqual(results, ["ok", "ok"])
            self.assertEqual(self.seen(), {})
            self.assertNotIn("GONE", str(self.sql("SELECT * FROM reports")))

    def test_claim_against_a_new_route_has_one_consistent_end(self):
        self.share("s1", "ben-laptop")
        self.share("mine", "ana-desk")
        for number in range(8):
            order_id = f"o{number}"
            self.order(order_id)
            found = self.race(
                ("ben-laptop", lambda a: a.claim(new_id(), order_id, 1, SPEC.digest, "s1")),
                ("planner", lambda a: a.route_order(order_id, 1, ("ana-desk",), order_id)))
            self.assertIn(tuple(found), {("ok", "already_claimed"), ("not_routed", "ok")})

    def test_same_routed_order_together_is_one_order(self):
        self.share("s1", "ben-laptop")
        self.live()
        results = self.race(*[("planner", lambda a: a.create_order_for(
            "o1", SPEC, ("ben-laptop",)))] * 6)
        self.assertEqual(results, ["ok"] * 6)
        self.assertEqual(len(self.as_("planner").orders()), 1)


class Files(shared.DiscoveryCase):
    def schema(self):
        return self.sql("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")

    def forget(self) -> None:
        """Leave the file as a hub from before discovery would have made it."""
        self.hub.close()
        for table in ("reports", "routes"):
            self.sql(f"DROP TABLE {table}")
        self.hub = self.project.open(clock=self.clock)

    def test_an_older_project_works_unchanged_until_first_use(self):
        full = self.schema()
        self.forget()
        old = self.schema()
        self.assertEqual({name for name, _ in full} - {name for name, _ in old},
                         {"reports", "routes"})
        self.share("s1", "ben-laptop")
        self.order()
        self.submit(self.begun())
        self.assertEqual((self.seen(), self.scope("ana").state), ({}, "unreported"))
        self.assertEqual(self.as_("planner").order_agents("o1").agents, ())
        self.share("gone", "ben-laptop")
        self.as_("ben").withdraw("gone")
        self.assertEqual(self.schema(), old)
        self.live()
        self.as_("planner").create_order_for("o2", SPEC, ("ben-laptop",))
        self.assertEqual([(name, sql.split()) for name, sql in self.schema()],
                         [(name, sql.split()) for name, sql in full])
        self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])

    def test_first_reports_together_on_an_older_project(self):
        self.share("s1", "ben-laptop")
        self.share("mine", "ana-desk")
        self.forget()
        calls = [(worker, lambda a, s=share_id, n=n: a.announce(n, AgentReport((
            AgentWork(s, False, True),)))) for n in (1, 2)
            for worker, share_id in (("ben-laptop", "s1"), ("ana-desk", "mine"))]
        self.assertEqual(self.race(*calls), ["ok"] * 4)
        self.assertEqual(self.sql("SELECT worker, sequence FROM reports ORDER BY worker"),
                         [("ana-desk", 2), ("ben-laptop", 2)])

    def test_everything_survives_a_restart(self):
        self.share("s1", "ben-laptop")
        self.live(machine="Ben's")
        receipt = self.as_("planner").create_order_for("o1", SPEC, ("ben-laptop",))
        before = (self.seen(), self.as_("planner").order_agents("o1"))
        self.restart()
        self.assertEqual((self.seen(), self.as_("planner").order_agents("o1")), before)
        again = self.as_("planner").create_order_for("o1", SPEC, ("ben-laptop",))
        self.assertEqual((again, again.replayed), (receipt, True))


if __name__ == "__main__":
    unittest.main()
