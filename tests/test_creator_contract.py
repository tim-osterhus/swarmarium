"""Synthetic creator calls over a private temporary hub. No MCP package or sockets."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from dataclasses import replace
from unittest import mock

from swarm import Hub, OrderSpec, Terms, creator_queues, new_token, project_port, sha256_hex
from swarm import _loopback_codec as codec
from swarm.loopback import LoopbackClient

if __package__:
    from .test_creator_queues import CreatorCase
else:
    from test_creator_queues import CreatorCase


class Contract(CreatorCase):
    def request(self, order, **changes):
        return self.call("request_worker", work_order_id=order, **{
            "expected_version": 1, "builder_id": "worker", "model": "vendor/model",
            "idempotency_key": "first", **changes})

    def read(self, order, method="get_briefing", **options):
        return self.call(method, work_order_id=order, **options)

    def claim(self, order):
        current = self.status(order)
        self.as_("worker").claim("attempt", order, current["version"], current["input_digest"], "s")
        return self.as_("worker")

    def test_connector_calls_through_typed_port_without_network(self):
        # Exercise the same ProjectClient path, arguments, return types and codec. Only
        # the byte transport is replaced. The real hub authenticates every operation.
        def exchange(client, path, control, parts, arrived):
            operation = project_port._OneProject(self.hub.project_id()).get(path)
            args = codec.decode_message(operation.params, codec.loads(control), parts)
            result = operation.call(self.hub.access(client._token), args)
            outgoing = codec.Outgoing()
            answer = codec.encode(operation.returns, result, outgoing)
            arrived.extend(outgoing.parts)
            return 200, codec.dumps({"result": answer})

        with mock.patch.dict(sys.modules, {"swarm.project_port": project_port}), \
                mock.patch.object(LoopbackClient, "_exchange", exchange):
            self.assertEqual([p for p in self.queues.names() if self.queues.call(p, "me", {})],
                             ["demo"])
            order = self.create(title="Any ordinary order")
            request = self.request(order)
            launch_id = request["launch_id"]
            self.assertEqual(self.call("launch_status", launch_id=launch_id), request)
            cancelled = self.call("cancel_launch", launch_id=launch_id, idempotency_key="cancel")
            self.assertEqual(cancelled["status"], "cancelled")
            snapshot = self.read(order, "project_snapshot")
            self.assertEqual(snapshot["revision"], self.status(order)["version"])
            self.assertFalse(snapshot["pickup"]["picked_up"])
            self.assertEqual(snapshot["launch_id"], launch_id)
            self.assertEqual(snapshot["cutoff"], self.read(order, "list_activity")["cursor"])
            [item] = self.read(order, "list_attention")["items"]
            self.assertEqual(item["recommendation"], self.read(order)["next_action"])
            self.assertEqual(self.read(order, "get_attention", reference=snapshot["attention"]), item)
            content = b"\xff\x00" * 40_000
            self.decide(order, content)
            briefing = self.read(order)
            self.assertEqual(briefing["status"], "approved")
            self.assertIsNone(briefing["attention"])
            found = self.read(order, "get_evidence", reference=briefing["evidence_ref"])
            self.assertEqual(found, self.status(order)["evidence"])
            self.assertEqual(base64.b64decode(found["base64"]), content)

    def test_preference_only_after_owner_decides_and_no_hold_or_permission(self):
        first, second = self.create(), self.create("k2")
        blocked = self.create("k3", payload={"required_capabilities": ["camera"]})

        def offers():
            return [offer.order_id for offer in self.as_("worker").offers()]

        self.assertEqual(offers(), [first, second])
        requested = self.request(second)
        self.assertEqual(requested["status"], "requested")
        self.assertEqual(requested["expires_at_ms"], self.config["expires_at_ms"])
        self.assertEqual(offers(), [first, second])
        owner = self.as_("owner")
        owner.decide_launch(requested["launch_id"], "approved", "Prioritize this")
        owner.decide_launch(self.request(blocked, idempotency_key="b")["launch_id"], "approved")
        self.assertEqual(offers(), [second, first])
        self.assertFalse(self.queues.pickup("demo", second)["picked_up"])
        self.assertEqual(self.request(second)["note"], "Prioritize this")
        self.call("cancel_launch", launch_id=requested["launch_id"], idempotency_key="c")
        self.assertEqual(offers(), [first, second])
        other = self.request(second, builder_id="absent", idempotency_key="other")
        self.claim(second)
        held = self.call("launch_status", launch_id=other["launch_id"])
        self.assertEqual((held["status"], held["worker"]), ("picked_up", "worker"))
        self.assertTrue(self.read(second)["pickup"]["picked_up"])
        self.refuses("already_claimed", self.request, second, idempotency_key="new")
        self.refuses("unavailable", self.request, first, expires_at_ms=None)

    def test_lost_replies_recover_after_reopening_without_duplicates(self):
        order = self.create()

        def lose(name, value):
            if name in ("request_worker", "cancel_launch"):
                raise ConnectionError("answer lost")
            return value

        def restart():
            self.hub.close()
            self.hub = Hub(self.root / "hub.db")
            self.addCleanup(self.hub.close)
            self.hubs[self.root / "port"] = self.hub
            self.answer = lambda name, value: value

        self.answer = lose
        self.refuses("unavailable", self.request, order)
        restart()
        asked = self.request(order)
        self.assertTrue(asked["replayed"])
        self.assertEqual(len(self.as_("owner").launch_requests()), 1)
        self.refuses("different_request", self.request, order, model="other")
        cancel = {"launch_id": asked["launch_id"], "idempotency_key": "stop"}
        self.answer = lose
        self.refuses("unavailable", self.call, "cancel_launch", **cancel)
        restart()
        ended = self.call("cancel_launch", **cancel)
        self.assertEqual((ended["replayed"], ended["status"]), (True, "cancelled"))
        self.assertEqual([e["kind"] for e in self.read(order)["changes"]],
                         ["order.created", "launch.requested", "launch.cancelled"])
        self.assertEqual(self.status(order)["status"], "open")

    def test_actor_expiry_revocation_and_foreign_orders(self):
        order = self.create()
        launch = self.request(order)
        foreign = self.as_("other")
        foreign.create_order("theirs", OrderSpec("text", "Separate creator"))
        theirs = foreign.request_worker("theirs", 1, "worker", "other", "first")
        for method in ("work_status", "project_snapshot", "list_attention", "list_activity",
                       "get_briefing", "pickup"):
            self.refuses("order", self.read, "theirs", method)
        for method in ("get_attention", "get_evidence"):
            self.refuses("order", self.read, "theirs", method, reference={})
        self.refuses("order", self.request, "theirs", idempotency_key="new")
        self.refuses("launch", self.call, "launch_status", launch_id=theirs.launch_id)
        self.refuses("launch", self.call, "cancel_launch", launch_id=theirs.launch_id,
                     idempotency_key="new")
        self.configure(expires_at_ms=1)
        self.refuses("expired", self.read, order)
        self.refuses("expired", self.call, "launch_status", launch_id=launch["launch_id"])
        self.configure()
        self.as_("owner").retire("client")
        for method in self.queues.ACTIONS:
            self.refuses("unauthenticated", self.call, method)

    def test_identical_native_order_and_attempt_ids_are_still_project_scoped(self):
        # Native orders need neither a connector ID prefix nor the default kind.
        site = "second-site"
        owner = new_token()
        second = Hub.create(self.root / "second.db", site, "owner", "ana", owner)
        self.addCleanup(second.close)
        self.hubs[self.root / "second-port"] = second
        authority = second.access(owner)
        actors = {}
        for actor, principal, role in (("client", "app", "creator"), ("worker", "ana", "worker"),
                                       ("checker", "ana", "reviewer")):
            code, token = new_token(), new_token()
            authority.enroll(actor, principal, [role], code)
            second.join(code, token)
            actors[actor] = second.access(token)
            if actor == "client":
                (self.root / "second-token").write_text(token, "ascii")
        authority.offer_share("s", "worker", Terms())
        authority.consent("s", Terms())
        self.write({"projects": [self.config, {**self.config, "project": site,
                    "token_file": "second-token", "endpoint": "second-port"}]})
        spec = OrderSpec("ordinary", "Identical work")
        common = {"work_order_id": "native"}
        for creator in (self.as_("client"), actors["client"]):
            creator.create_order("native", spec)
        first = self.call("get_briefing", **common)
        self.refuses("wrong_reference", self.queues.call, site, "get_attention",
                     {**common, "reference": first["attention"]})
        self.refuses("bad_cursor", self.queues.call, site, "list_activity",
                     {**common, "since": first["cursor"]})
        digest = sha256_hex(b"same")
        for worker, checker in ((self.as_("worker"), self.as_("checker")),
                                (actors["worker"], actors["checker"])):
            worker.claim("a", "native", 1, spec.digest, "s")
            worker.begin("a")
            worker.submit("a", b"same", digest)
            checker.review("a", 1, digest, "approved")
        reference = self.status("native")["evidence"]["ref"]
        self.refuses("wrong_reference", self.queues.call, site, "get_evidence",
                     {**common, "reference": reference})
        self.as_("owner").retire("client")
        self.assertEqual(self.queues.call(site, "work_status", common)["evidence"]["text"], "same")

    def test_expiry_during_a_read_withholds_the_answer(self):
        order = self.create()
        self.decide(order, b"result")

        def expire(name, value):
            if name == "result":
                self.an_hour_passes()
            return value

        self.answer = expire
        self.refuses("expired", self.status, order)

    def test_activity_is_order_local_and_changed_history_is_refused(self):
        order = self.create()
        initial = self.read(order)
        other = self.create("other")
        private = self.request(other, idempotency_key="private")["launch_id"]
        self.assertEqual(self.read(order), initial)
        own = self.request(order)["launch_id"]
        self.as_("owner").decide_launch(own, "declined")
        self.claim(order).begin("attempt")
        self.as_("worker").report("attempt", "sent", evidence={"report": "private-report"})
        size = mock.patch.object(creator_queues, "PAGE_SIZE", 2)
        size.start()
        self.addCleanup(size.stop)
        page = self.read(order, "list_activity", since=initial["cursor"])
        self.assertEqual([e["seq"] for e in page["events"]], [2, 3])
        self.assertTrue(page["more"])
        more = self.read(order, since=page["cursor"])
        self.assertEqual([e["seq"] for e in more["changes"]], [4, 5])
        last = self.read(order, "list_activity", since=more["cursor"])
        self.assertEqual([e["seq"] for e in last["events"]], [6])
        self.assertEqual(page["cutoff"], last["cursor"])
        self.assertFalse(last["more"])
        self.assertEqual(self.read(order, since=last["cursor"])["changes"], [])
        for secret in (private, other, "private-report", self.tokens["client"]):
            self.assertNotIn(secret, json.dumps([page, more, last]))
        valid = initial["cursor"]
        for changed in ({}, {**valid, "seq": True}, {**valid, "seq": 2},
                        {**valid, "extra": 1}, {**valid, "prefix": "0" * 64},
                        self.read(other)["cursor"]):
            for method in ("list_activity", "get_briefing"):
                self.refuses("bad_cursor", self.read, order, method, since=changed)

    def test_attention_and_approved_evidence_are_current_and_exact(self):
        order = self.create()
        start = self.read(order)
        ref = start["attention"]
        self.refuses("wrong_reference", self.read, order, "get_attention",
                     reference={**ref, "extra": 1})
        self.refuses("wrong_reference", self.read, self.create("other"), "get_attention",
                     reference=ref)
        self.decide(order, b"draft", "changes", "Make it shorter")
        changes = self.read(order, since=start["cursor"])
        self.assertEqual(changes["review"]["note"], "Make it shorter")
        self.assertNotIn("draft", json.dumps(changes))
        self.assertIsNone(changes["evidence_ref"])
        self.refuses("wrong_reference", self.read, order, "get_attention", reference=ref)
        detail = self.read(order, "get_attention", reference=changes["attention"])
        self.assertEqual(detail["reason"], "changes_requested")
        self.as_("client").revise(order, 1, OrderSpec("text", "Changed"))
        self.refuses("superseded", self.request, order)
        self.request(order, expected_version=2)
        attempt = self.submit(order, b"short")
        self.as_("checker").review(attempt, 2, sha256_hex(b"short"), "approved")
        done = self.read(order, since=changes["cursor"])
        self.assertEqual(done["changes"][0]["kind"], "order.revised")
        self.assertEqual(self.read(order, "list_attention")["items"], [])
        self.refuses("wrong_reference", self.read, order, "get_attention",
                     reference=changes["attention"])
        evidence = done["evidence_ref"]
        self.assertEqual(self.read(order, "get_evidence", reference=evidence)["text"], "short")
        for change in ({"creator": "other"}, {"project_id": "not-here"}, {"revision": 2.0}):
            self.refuses("wrong_reference", self.read, order, "get_evidence",
                         reference={**evidence, **change})
        self.as_("client").revise(order, 2, OrderSpec("text", "Again"))
        self.refuses("not_approved", self.read, order, "get_evidence", reference=evidence)

    def test_withdrawn_delivery_recovered_on_same_attempt(self):
        order = self.create()
        owner, worker = self.as_("owner"), self.claim(order)
        worker.begin("attempt")
        worker.report("attempt", "uncertain")
        uncertain = self.read(order)
        self.assertEqual(uncertain["blocker"], "outcome_unknown")
        owner.withdraw("s")
        content = b"already done"
        worker.report("attempt", "finished", digest=sha256_hex(content))
        withheld = self.read(order)
        item = self.read(order, "get_attention", reference=withheld["attention"])
        self.assertIn("recover", item["recommendation"])
        self.assertEqual(item["attempt_id"], "attempt")
        self.assertIsNone(withheld["evidence_ref"])
        owner.offer_share("renewed", "worker", Terms())
        owner.consent("renewed", Terms())
        owner.recover("attempt", "renewed")
        self.refuses("wrong_reference", self.read, order, "get_attention",
                     reference=withheld["attention"])
        worker.submit("attempt", content, sha256_hex(content))
        self.as_("checker").review("attempt", 1, sha256_hex(content), "approved")
        after = self.read(order, since=withheld["cursor"])
        self.assertEqual([e["kind"] for e in after["changes"]],
                         ["attempt.recovered", "submission.recorded", "review.approved"])
        self.assertEqual(after["attempt_id"], "attempt")
        self.assertEqual(self.status(order)["evidence"]["text"], "already done")

    def test_misdirected_and_corrupted_replies_fail_closed(self):
        order = self.create()
        launch = self.request(order)
        self.answer = lambda name, v: replace(v, requested_by="other") if name == "launch_status" else v
        self.refuses("launch", self.call, "launch_status", launch_id=launch["launch_id"])
        self.decide(order, b"done")
        for field in ({"reviewer": "client"}, {"note": "swapped"}, {"verdict": "changes"}):
            self.answer = lambda name, v: (replace(v, review=replace(v.review, **field))
                                           if name == "result" else v)
            self.refuses("evidence_mismatch", self.status, order)


if __name__ == "__main__":
    unittest.main()
