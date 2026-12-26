"""Worker requests and owner preferences never grant access or reserve work."""

from __future__ import annotations

import json
import sqlite3
import unittest
from dataclasses import asdict, replace

if __package__:
    from .hub_contract import SPEC, HubCase
else:
    from hub_contract import SPEC, HubCase

from swarm import (
    Conflict, Denied, Hub, Invalid, NotFound, OrderSpec, Policy, Stale, Terms, new_token,
    sha256_hex,
)
from swarm.project_port import NotThisProject, ProjectClient, serve_project

MODEL = "vendor/model-1[1m]"
NEWER = OrderSpec("citation", "Find the source again.")


class LaunchCase(HubCase):
    def setUp(self) -> None:
        super().setUp()
        self.order()
        self.planner, self.ana = self.as_("planner"), self.as_("ana")

    def ask(self, key="k1", order_id="o1", version=1, builder="ben-laptop", expires=None):
        return self.planner.request_worker(order_id, version, builder, MODEL, key, expires)

    def state(self, launch) -> str:
        return self.planner.launch_status(launch.launch_id).status

    def sql(self, statement: str, *args):
        db = sqlite3.connect(self.project.path)
        try:
            with db:
                return db.execute(statement, args).fetchall()
        finally:
            db.close()

    def launch_events(self, actor_id: str):
        return [event for event in self.as_(actor_id).events().events
                if event.kind.startswith("launch.")]


class Asking(LaunchCase):
    def test_request_is_durable_typed_and_plain(self):
        launch = self.ask(expires=2_000_000_000)
        self.assertEqual(asdict(launch), {
            "launch_id": launch.launch_id, "status": "requested", "work_order_id": "o1",
            "version": 1, "builder_id": "ben-laptop", "model": MODEL, "requested_by": "planner",
            "requested_at": self.clock.now, "expires_at_ms": 2_000_000_000, "decision": None,
            "decided_by": None, "decided_at": None, "note": "", "attempt_id": None,
            "worker": None, "replayed": False,
        })
        json.dumps(asdict(launch))
        self.restart()
        self.assertEqual(self.as_("planner").launch_status(launch.launch_id), launch)
        self.assertEqual(self.as_("ana").launch_status(launch.launch_id), launch)

    def test_same_key_is_one_request_and_a_changed_one_is_refused(self):
        first, again = self.ask(), self.ask()
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.order("o2")
        for changed in (dict(builder="ana-desk"), dict(expires=2_000_000_000),
                        dict(order_id="o2"), dict(version=2)):
            self.refuses(Conflict, "different_request", self.ask, **changed)
        self.refuses(Conflict, "different_request", self.planner.request_worker,
                     "o1", 1, "ben-laptop", "other", "k1")
        self.assertEqual(len(self.ana.launch_requests()), 1)
        self.assertNotEqual(self.ask("k2").launch_id, first.launch_id)

    def test_replay_reports_the_status_now_and_revives_nothing(self):
        launch = self.ask()
        self.planner.revise("o1", 1, NEWER)
        again = self.ask()
        self.assertEqual((again.launch_id, again.status, again.replayed),
                         (launch.launch_id, "superseded", True))
        self.assertEqual(len(self.launch_events("ana")), 1)

    def test_only_the_creator_of_the_order_may_ask(self):
        self.enroll("ana", "other", "other", "creator")
        args = ("o1", 1, "ben-laptop", MODEL, "k1")
        self.refuses(NotFound, "order", self.as_("other").request_worker, *args)
        for actor_id in ("ana", "ben", "ben-laptop", "checker"):
            self.refuses(Denied, "role_required", self.as_(actor_id).request_worker, *args)
        launch = self.ask()
        for actor_id in ("other", "ben", "ben-laptop", "checker"):
            someone = self.as_(actor_id)
            self.refuses(NotFound, "launch", someone.launch_status, launch.launch_id)
            self.refuses(NotFound, "launch", someone.cancel_launch, launch.launch_id, "c")
            self.refuses(Denied, "role_required", someone.launch_requests)
            self.refuses(Denied, "role_required", someone.decide_launch, launch.launch_id,
                         "approved")
        self.refuses(NotFound, "launch", self.ana.cancel_launch, launch.launch_id, "c")
        self.refuses(Denied, "role_required", self.planner.decide_launch, launch.launch_id,
                     "approved")
        self.assertEqual(self.state(launch), "requested")

    def test_two_creators_may_use_the_same_key(self):
        self.enroll("ana", "other", "other", "creator")
        other = self.as_("other")
        other.create_order("o2", SPEC)
        launch = other.request_worker("o2", 1, "ben-laptop", MODEL, "k1")
        self.assertNotEqual(launch.launch_id, self.ask().launch_id)

    def test_version_order_state_and_expiry_are_checked(self):
        self.refuses(Stale, "superseded", self.ask, version=2)
        self.planner.revise("o1", 1, NEWER)
        self.refuses(Stale, "superseded", self.ask)
        self.refuses(NotFound, "order", self.ask, order_id="none")
        now = int(self.clock.now * 1000)
        self.refuses(Denied, "expired", self.ask, version=2, expires=now)
        self.assertEqual(self.ask(version=2, expires=now + 1).status, "requested")
        self.planner.cancel("o1")
        self.refuses(Denied, "cancelled", self.ask, "k2", version=2)

    def test_an_order_that_is_taken_or_settled_needs_no_worker(self):
        self.share("s1", "ben-laptop")
        attempt_id = self.claim()
        self.refuses(Conflict, "already_claimed", self.ask)
        self.as_("ben-laptop").begin(attempt_id)
        self.submit(attempt_id)
        self.as_("checker").review(attempt_id, 1, sha256_hex(b"answer"), "changes")
        self.refuses(Conflict, "already_claimed", self.ask)
        self.planner.revise("o1", 1, NEWER)
        self.assertEqual(self.ask(version=2).status, "requested")

    def test_malformed_arguments(self):
        good = ("o1", 1, "ben-laptop", MODEL, "k1", None)
        for index, value, code in (
            (0, "a b", "bad_id"), (1, 0, "bad_revision"), (1, True, "bad_revision"),
            (1, "1", "bad_revision"), (2, "", "bad_id"), (3, "", "bad_text"),
            (3, "\ud800", "bad_text"),
            (3, None, "bad_text"), (4, "", "bad_text"), (4, 7, "bad_text"),
            (5, -1, "bad_count"), (5, 1.5, "bad_count"), (5, True, "bad_count"),
        ):
            args = [*good]
            args[index] = value
            with self.subTest(args=args):
                self.refuses(Invalid, code, self.planner.request_worker, *args)
        launch = self.ask("any\n☃ \ud800 key" * 100)
        self.refuses(Invalid, "bad_decision", self.ana.decide_launch, launch.launch_id, "yes")
        for note in ("\ud800", None):
            self.refuses(Invalid, "bad_text", self.ana.decide_launch, launch.launch_id,
                         "approved", note)


class Deciding(LaunchCase):
    def test_retries_after_restarts_read_the_current_state_once(self):
        model, note = "m" * 500, "an owner's note\n" * 1000
        args = ("o1", 1, "ben-laptop", model, "request")
        launch = self.planner.request_worker(*args)
        self.restart()
        owner = self.as_("ana")
        owner.decide_launch(launch.launch_id, "approved", note)
        again = self.as_("planner").request_worker(*args)
        self.assertTrue(again.replayed)
        self.assertEqual((again.launch_id, again.status, again.note, again.model),
                         (launch.launch_id, "approved", note, model))
        self.as_("planner").cancel_launch(launch.launch_id, "cancel")
        self.restart()
        repeated = self.as_("ana").decide_launch(launch.launch_id, "approved", note)
        cancelled = self.as_("planner").cancel_launch(launch.launch_id, "cancel")
        self.assertTrue(repeated.replayed and cancelled.replayed)
        self.assertEqual((repeated.status, cancelled.status), ("cancelled", "cancelled"))
        self.assertEqual(len(self.launch_events("ana")), 3)

    def test_owner_sees_requests_and_whether_the_builder_could_take_them(self):
        launch, unknown = self.ask(), self.ask("k2", builder="nobody")
        self.ask("k3", builder="ben")

        def blocked():
            return [item.blocked for item in self.ana.launch_requests()]
        found = self.ana.launch_requests()
        self.assertEqual([item.launch for item in found][:2], [launch, unknown])
        self.assertEqual((found[0].requester_principal, found[0].kind), ("ana", "citation"))
        self.assertEqual(blocked(), ["no_live_share", "not_a_worker", "not_a_worker"])
        self.ana.offer_share("pending", "ben-laptop", Terms())
        self.assertEqual(blocked()[0], "not_consented")
        self.as_("ben").withdraw("pending")
        self.share("s1", "ben-laptop", Terms(kinds=("other",)))
        self.assertEqual(blocked()[0], "kind_not_shared")
        self.share("s2", "ben-laptop", Terms(max_attempts=0))
        self.assertEqual(blocked()[0], "kind_not_shared")
        self.share("s3", "ben-laptop")
        self.assertIsNone(blocked()[0])
        self.ana.set_policy(1, Policy(kinds=("other",)))
        self.assertEqual(blocked()[0], "kind_not_in_policy")
        self.ana.retire("ben-laptop")
        self.assertEqual(blocked()[0], "retired")

    def test_decision_is_recorded_once_and_read_by_the_requester(self):
        launch = self.ask()
        self.clock.now += 5
        first = self.ana.decide_launch(launch.launch_id, "approved", "Go ☃\nahead")
        again = self.ana.decide_launch(launch.launch_id, "approved", "Go ☃\nahead")
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.assertEqual(self.planner.launch_status(launch.launch_id), replace(
            launch, status="approved", decision="approved", decided_by="ana",
            decided_at=self.clock.now, note="Go ☃\nahead"))
        self.refuses(Conflict, "different_request", self.ana.decide_launch,
                     launch.launch_id, "approved", "other")

    def test_approval_can_be_taken_back_but_not_a_refusal(self):
        launch = self.ask()
        self.ana.decide_launch(launch.launch_id, "approved")
        self.ana.decide_launch(launch.launch_id, "declined", "Changed my mind")
        self.assertEqual(self.state(launch), "declined")
        # A late repeat of the approval answers with the state now and does not restore it.
        late = self.ana.decide_launch(launch.launch_id, "approved")
        self.assertEqual((late.status, late.replayed), ("declined", True))
        other = self.ask("k2")
        self.ana.decide_launch(other.launch_id, "declined")
        self.refuses(Conflict, "wrong_state", self.ana.decide_launch, other.launch_id, "approved")

    def test_requests_that_no_longer_apply_cannot_be_approved(self):
        self.enroll("ana", "other", "other", "creator")
        other = self.as_("other")
        other.create_order("theirs", SPEC)
        gone = other.request_worker("theirs", 1, "ben-laptop", MODEL, "k")
        for name in ("revised", "dropped", "late", "taken"):
            self.order(name)
        made = {name: self.ask(name, name) for name in ("revised", "dropped", "taken")}
        made["late"] = self.ask("late", "late", expires=int(self.clock.now * 1000) + 1000)
        self.assertEqual(self.ana.decide_launch(gone.launch_id, "approved").status, "approved")
        self.share("s1", "ben-laptop")
        self.planner.revise("revised", 1, NEWER)
        self.planner.cancel("dropped")
        self.claim(order_id="taken")
        self.ana.retire("other")
        self.clock.now += 1
        self.assertEqual({name: self.state(launch) for name, launch in made.items()}, {
            "revised": "superseded", "dropped": "order_cancelled", "late": "expired",
            "taken": "picked_up"})
        ended = self.ana.launch_status(gone.launch_id)  # an earlier approval ends as well
        self.assertEqual((ended.status, ended.decision), ("requester_retired", "approved"))
        for name, error, code in (
            ("revised", Stale, "superseded"), ("dropped", Conflict, "wrong_state"),
            ("late", Conflict, "wrong_state"), ("taken", Conflict, "wrong_state"),
        ):
            self.refuses(error, code, self.ana.decide_launch, made[name].launch_id, "approved")
        self.refuses(Denied, "unauthenticated", other.launch_status, gone.launch_id)
        self.refuses(Denied, "unauthenticated", other.request_worker, "theirs", 1,
                     "ben-laptop", MODEL, "k")

    def test_only_one_of_two_opposite_decisions_or_a_cancellation_wins(self):
        for key in "abcdef":
            launch_id = self.ask(key).launch_id
            results = self.race(
                ("ana", lambda a: a.decide_launch(launch_id, "approved")),
                ("planner", lambda a: a.cancel_launch(launch_id, f"cancel-{launch_id}")),
                ("planner", lambda a: a.cancel_launch(launch_id, f"cancel-{launch_id}")),
            )
            self.assertEqual(results[1:], ["ok", "ok"])
            self.assertIn(results[0], ("ok", "wrong_state"))
            self.assertEqual(self.planner.launch_status(launch_id).status, "cancelled")

    def test_same_request_together_is_one_row(self):
        call = ("planner", lambda a: a.request_worker("o1", 1, "ben-laptop", MODEL, "k1"))
        self.assertEqual(self.race(*[call] * 6), ["ok"] * 6)
        self.assertEqual(len(self.ana.launch_requests()), 1)
        self.assertEqual(len(self.launch_events("ana")), 1)


class Cancelling(LaunchCase):
    def test_cancel_is_final_and_repeatable(self):
        launch = self.ask()
        first = self.planner.cancel_launch(launch.launch_id, "c1")
        again = self.planner.cancel_launch(launch.launch_id, "c1")
        self.assertEqual((first.status, first, again.replayed), ("cancelled", again, True))
        self.assertEqual(self.planner.cancel_launch(launch.launch_id, "c2").status, "cancelled")
        self.assertEqual(len(self.launch_events("planner")), 2)
        self.assertEqual(self.ask().status, "cancelled")
        self.refuses(Conflict, "wrong_state", self.ana.decide_launch, launch.launch_id, "approved")
        self.refuses(Conflict, "different_request", self.planner.cancel_launch,
                     self.ask("k2").launch_id, "c1")
        self.refuses(NotFound, "launch", self.planner.cancel_launch, "launch-none", "c3")

    def test_cancel_after_the_decision(self):
        approved, declined = self.ask(), self.ask("k2")
        self.ana.decide_launch(approved.launch_id, "approved")
        self.ana.decide_launch(declined.launch_id, "declined")
        done = self.planner.cancel_launch(approved.launch_id, "c1")
        self.assertEqual((done.status, done.decision), ("cancelled", "approved"))
        self.assertEqual(self.planner.cancel_launch(declined.launch_id, "c2").status, "declined")

    def test_cancelling_a_picked_up_request_leaves_the_work_and_lasts(self):
        launch = self.ask()
        self.share("s1", "ben-laptop")
        attempt_id = self.claim()
        done = self.planner.cancel_launch(launch.launch_id, "c1")
        self.assertEqual((done.status, done.attempt_id, done.worker),
                         ("cancelled", attempt_id, "ben-laptop"))
        self.assertEqual(self.attempt(attempt_id).state, "claimed")
        self.as_("ben-laptop").report(attempt_id, "unbegun")
        self.assertEqual(self.state(launch), "cancelled")


class Pickup(LaunchCase):
    policy = Policy(begin_within=60)

    def test_only_the_named_worker_sees_priority_and_all_shares_stay_in_order(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ben-laptop")
        self.share("s3", "ana-desk")
        self.order("o2")
        self.order("o3")
        laptop, desk = self.as_("ben-laptop"), self.as_("ana-desk")
        normal, other = laptop.offers(), desk.offers()
        last = self.ask("last", "o3")
        middle = self.ask("middle", "o2")
        self.assertEqual(laptop.offers(), normal)
        self.ana.decide_launch(last.launch_id, "approved")
        self.assertEqual(laptop.offers(), normal[4:] + normal[:4])
        self.ana.decide_launch(middle.launch_id, "approved")
        self.assertEqual(laptop.offers(), normal[2:] + normal[:2])
        self.assertEqual(desk.offers(), other)
        self.ana.decide_launch(last.launch_id, "declined")
        self.assertEqual(laptop.offers(), normal[2:4] + normal[:2] + normal[4:])
        self.planner.cancel_launch(middle.launch_id, "c")
        self.assertEqual(laptop.offers(), normal)

    def test_preferences_recheck_expiry_revision_retirement_and_permissions(self):
        self.share("s1", "ben-laptop")
        self.order("o2")
        self.enroll("ana", "other", "other", "creator")
        other = self.as_("other")
        other.create_order("o3", SPEC)

        def offered():
            return [offer.order_id for offer in self.as_("ben-laptop").offers()]

        expiring = self.ask("soon", "o2", expires=int(self.clock.now * 1000) + 1)
        self.ana.decide_launch(expiring.launch_id, "approved")
        self.restart()
        self.ana, self.planner = self.as_("ana"), self.as_("planner")
        self.assertEqual(offered(), ["o2", "o1", "o3"])
        self.clock.now += 1
        self.assertEqual(offered(), ["o1", "o2", "o3"])
        second = self.ask("revised", "o2")
        self.ana.decide_launch(second.launch_id, "approved")
        self.planner.revise("o2", 1, NEWER)
        self.assertEqual(offered(), ["o1", "o2", "o3"])
        third = self.as_("other").request_worker("o3", 1, "ben-laptop", MODEL, "k")
        self.ana.decide_launch(third.launch_id, "approved")
        self.assertEqual(offered(), ["o3", "o1", "o2"])
        self.as_("ben").withdraw("s1")
        self.assertEqual(offered(), [])
        self.assertEqual(self.ana.launch_requests()[-1].blocked, "no_live_share")
        self.share("s2", "ben-laptop")
        self.ana.retire("other")
        self.assertEqual(offered(), ["o1", "o2", "o3"])

    def test_review_changes_require_a_new_version_and_a_new_request(self):
        self.share("s1", "ben-laptop")
        self.order("o2")
        launch = self.ask("old", "o2")
        self.ana.decide_launch(launch.launch_id, "approved")
        attempt = self.claim(order_id="o2")
        self.as_("ben-laptop").begin(attempt)
        self.submit(attempt)
        self.as_("checker").review(attempt, 1, sha256_hex(b"answer"), "changes")
        self.assertEqual(self.state(launch), "closed")
        self.refuses(Conflict, "already_claimed", self.ask, "new", "o2")
        self.planner.revise("o2", 1, NEWER)
        self.assertEqual(self.ask("old", "o2").status, "superseded")
        self.assertEqual(self.ask("new", "o2", version=2).status, "requested")
        self.assertEqual(self.as_("ben-laptop").offers()[0].order_id, "o1")

    def test_approval_grants_and_starts_nothing(self):
        launch = self.ask()
        before = self.ana.shares(), self.ana.attempts(), self.ana.orders(), self.ana.policy()
        self.ana.decide_launch(launch.launch_id, "approved")
        self.assertEqual(
            (self.ana.shares(), self.ana.attempts(), self.ana.orders(), self.ana.policy()), before)
        laptop = self.as_("ben-laptop")
        self.assertEqual(laptop.offers(), ())
        self.refuses(NotFound, "order", laptop.brief, "o1", 1)

    def test_every_eligible_worker_still_picks_up_whatever_the_request_says(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        offers = [self.as_(name).offers() for name in ("ben-laptop", "ana-desk")]
        launches = [self.ask(str(n)) for n in range(3)]
        self.ana.decide_launch(launches[0].launch_id, "approved")
        self.ana.decide_launch(launches[1].launch_id, "declined")
        self.planner.cancel_launch(launches[2].launch_id, "c")
        self.assertEqual([self.as_(name).offers() for name in ("ben-laptop", "ana-desk")], offers)
        attempt_id = self.claim("ana-desk", share_id="s2")  # not the one that was asked for
        found = self.planner.launch_status(launches[0].launch_id)
        self.assertEqual((found.status, found.builder_id, found.worker, found.attempt_id),
                         ("picked_up", "ben-laptop", "ana-desk", attempt_id))

    def test_a_claim_that_is_given_back_or_lapses_reopens_the_request(self):
        launch = self.ask()
        self.share("s1", "ben-laptop")
        attempt_id = self.claim()
        self.assertEqual(self.state(launch), "picked_up")
        self.as_("ben-laptop").report(attempt_id, "unbegun")
        self.assertEqual(self.state(launch), "requested")
        self.claim()
        self.clock.now += 60
        found = self.planner.launch_status(launch.launch_id)
        self.assertEqual((found.status, found.attempt_id), ("requested", None))

    def test_a_closed_request_stays_closed_past_its_deadline(self):
        launch = self.ask(expires=int(self.clock.now * 1000) + 1000)
        self.share("s1", "ben-laptop")
        self.submit(self.begun())
        self.assertEqual(self.state(launch), "closed")
        self.clock.now += 2
        self.assertEqual(self.state(launch), "closed")

    def test_an_expired_request_does_not_stop_pickup(self):
        launch = self.ask(expires=int(self.clock.now * 1000) + 1)
        self.share("s1", "ben-laptop")
        self.clock.now += 1
        self.assertEqual(self.state(launch), "expired")
        self.submit(self.begun())
        self.assertEqual(self.status(), "in_review")
        self.assertEqual(self.state(launch), "expired")

    def test_events_carry_ids_only_and_reach_the_owner_and_requester(self):
        self.share("s1", "ben-laptop")
        launch = self.planner.request_worker("o1", 1, "PRIVATE-builder", "PRIVATE", "PRIVATE-key")
        self.ana.decide_launch(launch.launch_id, "approved", "PRIVATE note")
        self.planner.cancel_launch(launch.launch_id, "PRIVATE-cancel")
        facts = {"launch_id": launch.launch_id, "order_id": "o1", "revision": 1}
        for actor_id in ("ana", "planner"):
            found = self.launch_events(actor_id)
            self.assertEqual([(event.kind, event.actor, event.data) for event in found], [
                ("launch.requested", "planner", facts), ("launch.approved", "ana", facts),
                ("launch.cancelled", "planner", facts)])
        for actor_id in ("ben", "ben-laptop", "checker", "ana-desk"):
            self.assertEqual(self.launch_events(actor_id), [])
        kept = self.sql("SELECT data FROM events") + self.sql("SELECT result FROM receipts")
        self.assertNotIn("PRIVATE", str(kept))
        self.assertNotIn("-key", str(self.sql("SELECT * FROM launches, receipts")))


class Storage(LaunchCase):
    def forget_launches(self) -> None:
        """Leave the file as a hub from before launch requests would have made it."""
        self.hub.close()
        self.sql("DROP TABLE launches")
        self.hub = self.project.open(clock=self.clock)
        self.planner, self.ana = self.as_("planner"), self.as_("ana")

    def schema(self):
        return self.sql("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")

    def test_an_older_project_is_unchanged_until_its_first_request(self):
        full = self.schema()
        self.forget_launches()
        old = self.schema()
        self.assertEqual(len(full) - len(old), 3)
        self.assertEqual(self.ana.launch_requests(), ())
        self.refuses(NotFound, "launch", self.planner.launch_status, "launch-x")
        self.refuses(Stale, "superseded", self.ask, version=2)
        self.assertEqual(self.schema(), old)
        self.share("s1", "ben-laptop")
        self.order("o2")
        normal = self.as_("ben-laptop").offers()
        self.assertEqual([offer.order_id for offer in normal], ["o1", "o2"])
        self.assertEqual(self.schema(), old)
        launch = self.ask()
        self.assertEqual([(name, sql.split()) for name, sql in self.schema()],
                         [(name, sql.split()) for name, sql in full])
        self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
        self.restart()
        self.assertEqual(self.as_("planner").launch_status(launch.launch_id), launch)
        self.assertEqual(self.as_("ben-laptop").offers(), normal)

    def test_first_requests_together_on_an_older_project(self):
        self.forget_launches()
        calls = [("planner", lambda a, key=key: a.request_worker(
            "o1", 1, "ben-laptop", MODEL, key)) for key in "abcd"]
        self.assertEqual(self.race(*calls), ["ok"] * 4)
        self.assertEqual(len(self.ana.launch_requests()), 4)

    def test_what_was_asked_cannot_be_rewritten(self):
        self.ask()
        for statement in ("UPDATE launches SET builder = 'x'", "UPDATE launches SET revision = 2",
                          "UPDATE launches SET expires_at_ms = 9", "DELETE FROM launches"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.sql(statement)


class OverTheProjectPort(LaunchCase):
    def setUp(self) -> None:
        super().setUp()
        self.endpoint = self.project.path.with_name("port")
        self.enterContext(serve_project(self.hub, self.endpoint))

    def client(self, actor_id="planner", project="demo") -> ProjectClient:
        return ProjectClient(self.endpoint, self.tokens[actor_id], project=project)

    def test_request_follow_and_cancel(self):
        client = self.client()
        first = client.request_worker("o1", 1, "ben-laptop", MODEL, "k1", 2_000_000_000)
        again = client.request_worker("o1", 1, "ben-laptop", MODEL, "k1", 2_000_000_000)
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.ana.decide_launch(first.launch_id, "approved", "ok ☃")
        found = client.launch_status(first.launch_id)
        self.assertEqual(found, self.planner.launch_status(first.launch_id))
        self.assertEqual((found.status, found.note), ("approved", "ok ☃"))
        self.assertEqual(client.cancel_launch(first.launch_id, "c1").status, "cancelled")
        self.assertIsNone(client.request_worker("o1", 1, "ben-laptop", MODEL, "k2").expires_at_ms)

    def test_refusals_and_the_wrong_project(self):
        client = self.client()
        launch = client.request_worker("o1", 1, "ben-laptop", MODEL, "k1")
        self.refuses(Stale, "superseded", client.request_worker, "o1", 9, "b", MODEL, "k2")
        self.refuses(NotFound, "launch", self.client("ben").launch_status, launch.launch_id)
        other = self.client(project="other")
        for call, args in ((other.request_worker, ("o1", 1, "b", MODEL, "k3")),
                           (other.launch_status, (launch.launch_id,)),
                           (other.cancel_launch, (launch.launch_id, "c"))):
            with self.assertRaises(NotThisProject):
                call(*args)
        self.assertEqual(len(self.ana.launch_requests()), 1)
        self.ana.retire("planner")
        self.refuses(Denied, "unauthenticated", client.launch_status, launch.launch_id)

    def test_owner_operations_are_not_served(self):
        for name in ("launch_requests", "decide_launch"):
            self.assertFalse(hasattr(ProjectClient, name))
            status, payload = self.client()._exchange(name, b"{}")
            self.assertEqual((status, json.loads(payload)["error"]["code"]),
                             (400, "unknown_operation"))

    def test_another_project_gives_the_same_request_another_id(self):
        path = self.project.path.with_name("second.db")
        owner, code, token = new_token(), new_token(), new_token()
        with Hub.create(path, "second", "ana", "ana", owner, clock=self.clock) as hub:
            hub.access(owner).enroll("planner", "ana", ["creator"], code)
            hub.join(code, token)
            planner = hub.access(token)
            planner.create_order("o1", SPEC)
            launch = planner.request_worker("o1", 1, "ben-laptop", MODEL, "k1")
        self.assertNotEqual(launch.launch_id, self.ask().launch_id)
        self.refuses(NotFound, "launch", self.planner.launch_status, launch.launch_id)


if __name__ == "__main__":
    unittest.main()
