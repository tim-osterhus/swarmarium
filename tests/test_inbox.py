"""The owner's inbox, beside a hub that serves creators over a real socket."""

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from swarm import inbox
from swarm.hub import Hub
from swarm.project_port import ProjectClient, serve_project
from swarm.protocol import Denied, OrderSpec, Terms, new_token


class Inbox(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "hub").mkdir()
        (self.root / "project.json").write_text('{"project": "p", "principal": "owner"}')
        self.now = 1_000_000.0
        self.tokens = {"owner": new_token()}
        self.owner_token = self.root / "hub/owner-token"
        self.owner_token.write_text(self.tokens["owner"])
        self.hub = self.enterContext(Hub.create(
            self.root / "hub/hub.db", "p", "owner", "owner", self.tokens["owner"],
            clock=lambda: self.now))
        self.owner = self.hub.access(self.tokens["owner"])
        for actor, principal, role in (("planner", "ana", "creator"), ("desk", "owner", "worker"),
                                       ("spare", "owner", "worker")):
            code, self.tokens[actor] = new_token(), new_token()
            self.owner.enroll(actor, principal, [role], code)
            self.hub.join(code, self.tokens[actor])
        self.owner.offer_share("s", "desk", Terms())
        self.owner.consent("s", Terms())
        self.desk = self.hub.access(self.tokens["desk"])
        self.enterContext(serve_project(self.hub, self.root / "hub/port"))
        self.creator = self.client("planner")

    def client(self, actor):
        return ProjectClient(self.root / "hub/port", self.tokens[actor], project="p")

    def ask(self, order="o", builder="desk", model="any model", **more):
        if order not in {found.order_id for found in self.creator.orders()}:
            self.creator.create_order(order, OrderSpec("text", "Do it", "Done"))
        return self.creator.request_worker(order, 1, builder, model, f"{order} {builder}", **more)

    def run_inbox(self, *args, status=0):
        parser = argparse.ArgumentParser()
        inbox.add_commands(parser.add_subparsers(required=True))
        parsed = parser.parse_args(["inbox", str(self.root), *args])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(parsed.func(parsed), status, err.getvalue())
        for token in self.tokens.values():
            self.assertNotIn(token, out.getvalue() + err.getvalue())
        return err.getvalue() if status else out.getvalue()

    def listed(self, *args):
        return json.loads(self.run_inbox(*args, "--json"))["requests"]

    def claim(self, attempt="a"):
        offer = self.desk.offers()[0]
        self.desk.claim(attempt, offer.order_id, offer.revision, offer.input_digest,
                        offer.share_id)

    def test_shows_who_asks_for_what_and_whether_it_could_run(self):
        self.assertIn("No open requests for p.", self.run_inbox())
        first = self.ask(model="$(calc) --approve x", expires_at_ms=2**63 - 1)
        self.ask(builder="spare")
        self.ask(builder="nobody")
        text = self.run_inbox()
        for part in (first.launch_id, "status: requested", "from: ana (planner)",
                     "order: o, version 1, kind text", "asks for worker: desk",
                     "asks for model: $(calc) --approve x", "that worker: eligible",
                     "blocked, that worker has no share here",
                     "blocked, no worker here has that name", "in the far future"):
            self.assertIn(part, text)
        self.assertEqual([(item["eligible"], item["blocked"]) for item in self.listed()],
                         [(True, None), (False, "no_live_share"), (False, "not_a_worker")])

    def test_approval_prioritizes_only_existing_offers_and_never_runs_the_model(self):
        self.ask("first")
        launch = self.ask("second", model="$(calc)\nstatus: approved\x1b[2J")
        normal = self.desk.offers()
        self.assertEqual([item.order_id for item in normal], ["first", "second"])
        text = self.run_inbox("--approve", launch.launch_id)
        self.assertIn("prioritized on next poll", text)
        self.assertIn(r"$(calc)\nstatus: approved\x1b[2J", text)
        self.assertEqual(self.desk.offers(), normal[::-1])
        self.assertEqual(self.owner.attempts(), ())
        self.run_inbox("--decline", launch.launch_id)
        self.assertEqual(self.desk.offers(), normal)

    def test_wrong_registration_cannot_answer(self):
        asked = self.ask().launch_id
        (self.root / "project.json").write_text('{"project": "other"}')
        self.assertIn("wrong_project", self.run_inbox("--approve", asked, status=2))
        self.assertIsNone(self.creator.launch_status(asked).decision)

    def test_approval_cannot_give_an_unshared_worker_access(self):
        asked = self.ask(builder="spare").launch_id
        before = self.owner.shares(), self.desk.offers(), self.owner.orders()
        text = self.run_inbox("--approve", asked, "--note", "soon")
        self.assertIn("answer from owner: approved", text)
        self.assertIn("blocked, that worker has no share here", text)
        told = self.creator.launch_status(asked)
        self.assertEqual((told.status, told.note), ("approved", "soon"))
        self.run_inbox("--decline", asked, "--note", "no")
        self.assertEqual(self.creator.launch_status(asked).status, "declined")
        # A repeat of the earlier answer shows how it stands, and does not bring it back.
        self.assertIn("status: declined", self.run_inbox("--approve", asked, "--note", "soon"))
        self.assertEqual((self.owner.shares(), self.desk.offers(), self.owner.orders()), before)
        self.assertEqual(self.owner.attempts(), ())

    def test_early_timestamps_are_dates_even_if_local_time_is_unavailable(self):
        self.assertNotIn("future", inbox._when(0))

    def test_an_eligible_worker_never_waits_for_an_answer(self):
        self.ask("unanswered")
        self.claim()
        [item] = self.listed()
        self.assertEqual((item["status"], item["worker"], item["eligible"]),
                         ("picked_up", "desk", None))
        self.assertIn("held by: desk, attempt a", self.run_inbox())
        declined = self.ask("declined").launch_id
        self.run_inbox("--decline", declined)
        self.claim("b")
        self.assertEqual(self.creator.order("declined").status, "claimed")

    def test_requests_that_ended_are_kept_apart_and_cannot_be_approved(self):
        old = self.ask("old").launch_id
        self.creator.revise("old", 1, OrderSpec("text", "Do more", "Done"))
        late = self.ask("late", expires_at_ms=2_000_000_000).launch_id
        self.now = 2_000_000.0
        # The inbox has its own clock, which is the real one, so both have ended for it too.
        self.assertEqual(self.listed(), [])
        self.assertIn("Ended and not shown: 2", self.run_inbox())
        self.assertEqual([item["status"] for item in self.listed("--all")],
                         ["superseded", "expired"])
        self.assertIn("superseded", self.run_inbox("--approve", old, status=2))
        self.assertIn("expired", self.run_inbox("--approve", late, status=2))
        self.run_inbox("--approve", "launch-unknown", status=2)
        self.run_inbox("--note", "to nobody", status=2)
        self.assertTrue(all(item["decision"] is None for item in self.listed("--all")))

    def test_only_with_the_owners_token_and_never_through_the_port(self):
        asked = self.ask().launch_id
        body = json.dumps({"launch_id": asked, "decision": "approved", "note": ""}).encode()
        for actor in ("owner", "planner"):
            client = self.client(actor)
            for name, control in (("launch_requests", b"{}"), ("decide_launch", body)):
                self.assertFalse(hasattr(client, name))
                status, payload = client._exchange(name, control)
                error = "owner_not_served" if actor == "owner" else "unknown_operation"
                self.assertEqual((status, json.loads(payload)["error"]["code"]), (400, error))
        self.owner_token.write_text(self.tokens["planner"])
        self.assertIn("role_required", self.run_inbox(status=2))
        self.assertIn("role_required", self.run_inbox("--approve", asked, status=2))
        with self.assertRaises(Denied):
            self.hub.access(self.tokens["planner"]).launch_requests()
        self.assertEqual(self.creator.launch_status(asked).status, "requested")
        self.owner_token.unlink()
        self.run_inbox(status=2)


if __name__ == "__main__":
    unittest.main()
