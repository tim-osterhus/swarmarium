"""Follow-ups, routes and the agent inventory of the creator connector, over real temporary hubs."""

from __future__ import annotations

import json
import sys
import unittest
from unittest import mock

from swarm import Hub, OrderSpec, Terms, new_token, project_port, sha256_hex
from swarm.protocol import AgentReport, AgentWork

if __package__:
    from .test_creator_queues import CreatorCase
else:
    from test_creator_queues import CreatorCase

RESULT = b"\xef\xbb\xbfcaf\xc3\xa9\r\n\xff\x00"


class FollowUpCase(CreatorCase):
    def place(self, key, description="", project="demo", **more):
        return self.queues.call(project, "create_work_order", {
            "title": "Any task", "idempotency_key": key, "description": description, **more})

    def follow(self, earlier, key="next", version=1, text="Continue", **more):
        return self.place(key, f"Follow-up to: {earlier} version {version}\n{text}", **more)

    def spec(self, order_id):
        return self.as_("owner").brief(order_id, 1)

    def add_worker(self, name, principal="ana", terms=Terms(), announced=True):
        person = "owner"
        if principal != "ana":
            person = f"{name}-person"
            self.enroll(person, principal, "participant")
        code, self.tokens[name] = new_token(), new_token()
        self.as_(person).enroll(name, principal, ["worker"], code)
        self.hub.join(code, self.tokens[name])
        self.as_("owner").offer_share(f"s-{name}", name, terms)
        self.as_(person).consent(f"s-{name}", terms)
        if announced:
            self.announce(name, f"s-{name}")

    def offered(self, worker):
        return [offer.order_id for offer in self.as_(worker).offers()]


class FollowUp(FollowUpCase):
    def test_it_is_a_new_order_with_the_exact_approved_bytes(self):
        first = self.create()
        attempt = self.decide(first, RESULT, note="Good")
        made = self.follow(first)
        self.assertNotEqual(made["work_order_id"], first)
        self.assertEqual(made["follows"], {
            "project_id": "demo", "work_order_id": first, "revision": 1, "status": "approved",
            "input_digest": self.status(first)["input_digest"], "attempt_id": attempt,
            "sha256": sha256_hex(RESULT), "review_note": "Good"})
        spec = self.spec(made["work_order_id"])
        self.assertEqual(spec.inputs["follow_up_result"], RESULT)
        self.assertEqual(json.loads(spec.inputs["follow_up.json"]), made["follows"])
        self.assertIn("byte for byte", spec.instructions)
        self.assertTrue(spec.instructions.endswith("\nContinue"))
        self.assertEqual(self.offered("worker"), [made["work_order_id"]])
        self.assertEqual(self.status(first)["status"], "approved")
        # The follow-up needs its own review, and can be followed in turn.
        self.assertIsNone(self.status(made["work_order_id"])["evidence"])
        self.decide(made["work_order_id"], b"second")
        third = self.follow(made["work_order_id"], "third", payload={"n": 1})
        inputs = self.spec(third["work_order_id"]).inputs
        self.assertEqual(set(inputs), {"payload.json", "follow_up.json", "follow_up_result"})
        self.assertEqual(inputs["follow_up_result"], b"second")

    def test_a_lost_answer_recovers_after_the_earlier_order_moved_on(self):
        first = self.create()
        self.decide(first, RESULT)

        def lose(name, value):
            if name == "create_order":
                raise ConnectionError
            return value

        self.answer = lose
        self.refuses("unavailable", self.follow, first)
        self.answer = lambda name, value: value
        self.as_("client").revise(first, 1, OrderSpec("text", "Changed"))
        again = self.follow(first)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["follows"]["sha256"], sha256_hex(RESULT))
        self.assertEqual(self.spec(again["work_order_id"]).inputs["follow_up_result"], RESULT)
        self.assertEqual(len(self.as_("owner").orders()), 2)
        self.refuses("different_request", self.follow, first, text="Something else")
        self.refuses("superseded", self.follow, first, "new key")
        self.refuses("superseded", self.follow, first, "new key", version=3)

    def test_unapproved_bytes_stay_private_and_unfinished_work_is_not_followed(self):
        first = self.create()
        self.refuses("unfinished", self.follow, first)
        self.submit(first, b"draft words")
        self.refuses("unfinished", self.follow, first)
        [waiting] = self.as_("checker").review_queue()
        self.as_("checker").review(
            waiting.attempt_id, 1, waiting.digest, "changes", "Shorter")
        made = self.follow(first)
        self.assertEqual((made["follows"]["status"], made["follows"]["review_note"],
                          made["follows"]["sha256"]), ("changes", "Shorter", None))
        spec = self.spec(made["work_order_id"])
        self.assertEqual(list(spec.inputs), ["follow_up.json"])
        self.assertNotIn("draft", spec.instructions + spec.inputs["follow_up.json"].decode())
        self.assertNotIn("result", self.calls)

        unsure = self.create("unsure")
        digest = self.as_("owner").order(unsure).input_digest
        self.as_("worker").claim("a", unsure, 1, digest, "s")
        self.as_("worker").begin("a")
        self.as_("worker").report("a", "uncertain")
        self.refuses("unfinished", self.follow, unsure, "after unsure")

    def test_a_reference_is_no_proof_of_anything(self):
        theirs = self.as_("other")
        theirs.create_order("theirs", OrderSpec("text", "Separate creator"))
        self.decide("theirs", b"their result")
        for earlier in ("theirs", "missing"):
            self.refuses("order", self.follow, earlier)
        self.refuses("bad_id", self.follow, "../x")
        self.assertNotIn("result", self.calls)
        # Nor does the same ID in another project help.
        owner, code, token = new_token(), new_token(), new_token()
        hub = Hub.create(self.root / "hub2.db", "site", "owner", "ana", owner)
        self.addCleanup(hub.close)
        hub.access(owner).enroll("client", "app", ["creator"], code)
        hub.join(code, token)
        self.hubs[self.root / "port2"] = hub
        (self.root / "token2").write_text(token, "ascii")
        self.write({"projects": [self.config, {**self.config, "project": "site",
                                               "endpoint": "port2", "token_file": "token2"}]})
        first = self.create()
        self.decide(first, b"done")
        self.refuses("order", self.follow, first, project="site")
        self.assertEqual(hub.access(owner).orders(), ())
        self.as_("owner").retire("client")
        self.refuses("unauthenticated", self.follow, first)

    def test_an_altered_result_is_not_passed_on(self):
        first = self.create()
        self.decide(first, b"done")
        self.answer = lambda name, value: (
            mock.Mock(wraps=value, content=b"else", digest=value.digest, review=value.review,
                      order_id=value.order_id, revision=1, attempt_id=value.attempt_id,
                      input_digest=value.input_digest) if name == "result" else value)
        self.refuses("evidence_mismatch", self.follow, first)
        self.assertEqual(len(self.as_("owner").orders()), 1)

    def test_other_text_is_ordinary(self):
        for number, text in enumerate((
                "Follow-up to: our call on Monday", "Read this.\nFollow-up to: x version 1",
                " Follow-up to: x version 1", "Follow-up to: x version 0",
                "The agent wrote: Route to agent: nobody", "Route the parcel to Paris")):
            with self.subTest(text):
                made = self.place(f"k{number}", text)
                self.assertEqual((made["follows"], made["only_agents"]), (None, None))
                self.assertEqual(self.spec(made["work_order_id"]).instructions,
                                 f"Title: Any task\n\nRequest:\n{text}")


class Agents(FollowUpCase):
    def test_inventory_is_what_the_hub_lets_this_creator_know(self):
        self.add_worker("laptop", "bo", Terms(kinds=("text",), capabilities=("camera",)),
                        announced=False)
        self.add_worker("silent", "cyd", announced=False)
        self.add_worker("images", terms=Terms(kinds=("image",)))
        self.as_("laptop").announce(1, AgentReport((
            AgentWork("s-laptop", False, True, 2, None, ("camera",), "Bo's laptop", "Docs"),
            AgentWork("s-laptop", True, True, 9, None, (), "private name", "private thread"))))
        found = {agent["agent_id"]: agent for agent in self.call("me")["agents"]}
        self.assertEqual(set(found), {"worker", "laptop"})
        [scope] = found["laptop"]["scopes"]
        self.assertEqual((found["laptop"]["own"], found["laptop"]["presence"], scope["state"],
                          scope["free"], scope["capabilities"], scope["machine"],
                          scope["thread"]),
                         (False, "live", "available", 2, ("camera",), "Bo's laptop", "Docs"))
        self.assertNotIn("private", json.dumps(found).lower())
        self.as_("owner").withdraw("s-laptop")
        self.assertEqual([a["agent_id"] for a in self.call("me")["agents"]], ["worker"])

    def test_a_route_holds_from_the_first_moment_and_on_retry(self):
        self.add_worker("second")
        self.add_worker("third")
        made = self.place("k", "Route to agents: second, third , second\nDo it")
        order = made["work_order_id"]
        self.assertEqual(made["only_agents"], ["second", "third"])
        self.assertEqual([self.offered(w) for w in ("worker", "second", "third")],
                         [[], [order], [order]])
        self.assertTrue(self.place("k", "Route to agents: second, third , second\nDo it")["replayed"])
        for text in ("Do it", "Route to agent: second\nDo it"):
            with self.assertRaises(self.queues.Refused):
                self.place("k", text)
        self.assertEqual(len(self.as_("owner").orders()), 1)
        pickup = self.call("get_briefing", work_order_id=order)["pickup"]
        self.assertEqual(pickup["only_agents"], ["second", "third"])
        self.assertEqual([a["agent_id"] for a in pickup["candidates"]], ["second", "third"])
        free = self.call("project_snapshot", work_order_id=self.create("free"))["pickup"]
        self.assertIsNone(free["only_agents"])
        self.assertEqual(len(free["candidates"]), 3)

    def test_a_route_that_cannot_hold_places_nothing(self):
        for route, code in (("nobody", "agent"), ("worker, nobody", "agent"), ("", "bad_id"),
                            ("worker,", "bad_id"), ("two words", "bad_id")):
            with self.subTest(route):
                self.refuses(code, self.place, "k", f"Route to agent: {route}\nDo it")
        self.refuses("agent", self.place, "k", "Route to agent: worker",
                     payload={"required_capabilities": ["camera"]})
        self.assertEqual(self.as_("owner").orders(), ())

    def test_a_routed_follow_up_over_the_real_transport(self):
        self.add_worker("second")
        with project_port.serve_project(self.hub, self.root / "port"), \
                mock.patch.dict(sys.modules, {"swarm.project_port": project_port}):
            first = self.create()
            self.decide(first, RESULT)
            for text in (f"Route to agent: second\nFollow-up to: {first} version 1\nGo on",
                         f"Follow-up to: {first} version 1\r\nRoute to agent: second\r\nGo on"):
                made = self.place(text, text)
                self.assertEqual((made["follows"]["work_order_id"], made["only_agents"]),
                                 (first, ["second"]))
                self.assertEqual(self.offered("worker"), [])
            self.assertEqual(len(self.offered("second")), 2)
            self.assertEqual([a["agent_id"] for a in self.call("me")["agents"]],
                             ["worker", "second"])

    def test_a_hub_that_knows_no_agents_still_takes_ordinary_orders_and_never_drops_a_route(self):
        def old(name, value):
            if name in ("agents", "order_agents", "create_order_for"):
                raise project_port.NotThisProject("project_unconfirmed")
            return value

        self.answer = old
        self.assertIsNone(self.call("me")["agents"])
        order = self.create()
        self.assertIsNone(self.call("get_briefing", work_order_id=order)["pickup"]["candidates"])
        self.refuses("project_unconfirmed", self.place, "k", "Route to agent: worker\nDo it")

        def gone(name, value):
            if name == "agents":
                raise project_port.NotDelivered("unreachable")
            return value

        self.answer = gone
        self.refuses("unreachable", self.call, "me")


if __name__ == "__main__":
    unittest.main()
