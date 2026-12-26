"""Reviewer notices, on real disposable projects. Every person and order here is synthetic."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from swarm import (
    Conflict, Denied, Hub, OrderSpec, Policy, Stale, SwarmError, Terms, new_id, new_token,
    sha256_hex,
)
from swarm.notifications import review_notices

SPEC = OrderSpec("note", "Write one line.")
CONTENT = b"one line"


class Notices(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "project.db"
        self.tokens = {"owner": new_token()}
        self.hub = Hub.create(self.path, "synthetic", "owner", "person-a", self.tokens["owner"])
        self.addCleanup(lambda: self.hub.close())
        self.enroll("planner", "person-a", "creator")
        self.enroll("worker", "person-a", "worker")
        self.enroll("checker", "person-b", "reviewer")
        self.as_("owner").offer_share("s1", "worker", Terms())
        self.as_("owner").consent("s1", Terms())

    def enroll(self, actor_id: str, principal: str, *roles: str) -> None:
        code, self.tokens[actor_id] = new_token(), new_token()
        self.as_("owner").enroll(actor_id, principal, roles, code)
        self.hub.join(code, self.tokens[actor_id])

    def as_(self, actor_id: str):
        return self.hub.access(self.tokens[actor_id])

    def submit(self, order_id: str, *, creator: str = "planner", worker: str = "worker") -> str:
        """Take a new or revised order through to a recorded submission."""
        if order_id not in [order.order_id for order in self.as_("owner").orders()]:
            self.as_(creator).create_order(order_id, SPEC)
        order, attempt_id = self.as_("owner").order(order_id), new_id()
        share_id = "s1" if worker == "worker" else f"{worker}-share"
        access = self.as_(worker)
        access.claim(attempt_id, order_id, order.revision, order.input_digest, share_id)
        access.begin(attempt_id)
        access.submit(attempt_id, CONTENT, sha256_hex(CONTENT))
        return attempt_id

    def review(self, attempt_id: str, verdict: str = "approved", by: str = "checker") -> None:
        self.as_(by).review(attempt_id, 1, sha256_hex(CONTENT), verdict)

    def read(self, actor_id: str = "checker", after: int = 0, limit: int = 500):
        """Read to the end. Returns the attempts announced, the cursor and the page count."""
        found, pages = [], 0
        while True:
            page = review_notices(self.as_(actor_id), after, limit)
            pages += 1
            found += [notice.submission.attempt_id for notice in page.notices]
            if page.cursor == after:
                return found, after, pages
            self.assertGreater(page.cursor, after)
            after = page.cursor

    def refuses(self, error: type[SwarmError], code: str, call, *args) -> None:
        with self.assertRaises(error) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)

    def test_documented_example_runs(self):
        text = (Path(__file__).parents[1] / "docs" / "notifications.md").read_text("utf-8")
        examples = re.findall(r"```python\n(.*?)```", text, re.S)
        self.assertEqual(len(examples), 1)
        exec(compile(examples[0], "notifications.md", "exec"), {})

    def test_a_saved_cursor_survives_a_restart(self):
        first = self.submit("o1")
        found, cursor, _ = self.read()
        self.assertEqual(found, [first])
        second = self.submit("o2")                       # recorded while the reviewer is away
        self.hub.close()
        self.hub = Hub(self.path)
        found, cursor, _ = self.read(after=cursor)
        self.assertEqual(found, [second])
        self.assertEqual(self.read(after=cursor), ([], cursor, 1))

    def test_a_lost_cursor_repeats_the_same_notices(self):
        self.submit("o1")
        self.submit("o2")
        before = review_notices(self.as_("checker"))
        self.hub.close()
        self.hub = Hub(self.path)
        again = review_notices(self.as_("checker"))
        self.assertEqual(again, before)
        self.assertEqual(
            [n.notice_id for n in again.notices], [n.notice_id for n in before.notices]
        )
        self.assertEqual(len({n.notice_id for n in again.notices}), 2)

    def test_backlog_pages_without_gaps_or_repeats(self):
        submitted = [self.submit(f"o{number}") for number in range(7)]
        for done in submitted[:3]:
            self.review(done)                            # leaves whole pages with no notice
        first = review_notices(self.as_("checker"), 0, 1)
        self.assertEqual(first.notices, ())
        self.assertGreater(first.cursor, 0)
        for limit in (1, 2, 3, 500):
            found, cursor, pages = self.read(limit=limit)
            self.assertEqual(found, submitted[3:])
            self.assertEqual(cursor, self.as_("checker").events().cursor)
        self.assertEqual(pages, 2)

    def test_work_that_no_longer_needs_a_decision_is_left_out(self):
        self.review(self.submit("approved"))
        self.review(self.submit("changes"), "changes")
        self.submit("cancelled")
        self.as_("planner").cancel("cancelled")
        self.submit("revised")
        self.as_("planner").revise("revised", 1, OrderSpec("note", "Write two lines."))
        found, cursor, _ = self.read()
        self.assertEqual(found, [])
        fresh = self.submit("revised")
        notice, = review_notices(self.as_("checker"), cursor).notices
        self.assertEqual((notice.submission.attempt_id, notice.submission.revision), (fresh, 2))

    def test_a_submission_during_the_read_waits_for_the_next_page(self):
        first, late, checker = self.submit("o1"), [], self.as_("checker")

        class Interrupted:
            events = staticmethod(checker.events)

            @staticmethod
            def review_queue():
                late.append(self.submit("o2"))
                return checker.review_queue()

        page = review_notices(Interrupted())
        self.assertEqual([n.submission.attempt_id for n in page.notices], [first])
        self.assertEqual(self.read(after=page.cursor)[0], late)

    def test_only_eligible_reviewers_are_told(self):
        self.submit("o1")
        for actor_id in ("owner", "planner", "worker"):
            self.refuses(Denied, "role_required", review_notices, self.as_(actor_id))
        checker = self.as_("checker")
        self.as_("owner").retire("checker")
        self.refuses(Denied, "unauthenticated", review_notices, checker)

    def test_nobody_is_told_about_work_they_made_or_ordered(self):
        self.enroll("both-worker", "person-a", "worker", "reviewer")
        self.enroll("both-creator", "person-a", "creator", "reviewer")
        self.as_("owner").offer_share("both-worker-share", "both-worker", Terms())
        self.as_("owner").consent("both-worker-share", Terms())
        made = self.submit("made", worker="both-worker")
        ordered = self.submit("ordered", creator="both-creator")
        self.assertEqual(self.read("both-worker")[0], [ordered])
        self.assertEqual(self.read("both-creator")[0], [made])
        self.assertEqual(self.read("checker")[0], [made, ordered])

    def test_a_reviewer_who_sees_more_events_is_still_told_once(self):
        self.enroll("lead", "person-a", "owner", "reviewer")
        attempt_id = self.submit("o1")
        self.assertEqual(self.read("lead")[0], [attempt_id])

    def test_eligibility_follows_the_policy_at_the_time_of_the_read(self):
        self.enroll("colleague", "person-a", "reviewer")
        attempt_id = self.submit("o1")
        self.assertEqual(self.read("colleague")[0], [attempt_id])
        self.as_("owner").set_policy(1, Policy(separate_principals=True))
        found, cursor, _ = self.read("colleague")
        self.assertEqual(found, [])
        self.assertEqual(self.read("checker")[0], [attempt_id])
        # Documented limit: relaxing the policy again needs a read from the beginning.
        self.as_("owner").set_policy(2, Policy())
        self.assertEqual(self.read("colleague", cursor)[0], [])
        self.assertEqual(self.read("colleague")[0], [attempt_id])

    def test_a_notice_reserves_nothing_and_permits_nothing(self):
        self.enroll("colleague", "person-a", "reviewer")
        decided, revised = self.submit("o1"), self.submit("o2")
        stored = self.as_("owner").events().cursor
        self.assertEqual(self.read()[0], [decided, revised])
        self.assertEqual(self.read("colleague")[0], [decided, revised])
        self.assertEqual(self.as_("owner").events().cursor, stored)
        self.assertEqual(self.as_("owner").order("o1").status, "in_review")
        self.review(decided)
        self.refuses(Conflict, "already_reviewed", self.review, decided, "changes", "colleague")
        self.as_("planner").revise("o2", 1, OrderSpec("note", "Write two lines."))
        self.refuses(Stale, "superseded", self.review, revised)

    def test_a_cursor_from_a_newer_copy_is_refused(self):
        self.refuses(Conflict, "cursor_ahead", review_notices, self.as_("checker"), 10_000)


if __name__ == "__main__":
    unittest.main()
