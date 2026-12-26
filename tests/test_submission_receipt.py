"""Asking the hub whether a submission was recorded. See `hub_contract.py`."""

from __future__ import annotations

import unittest

if __package__:
    from .hub_contract import HubCase
else:
    from hub_contract import HubCase

from swarm import Denied, Invalid, NotFound, OrderSpec, Terms, new_id, sha256_hex


class SubmissionReceipt(HubCase):
    def setUp(self) -> None:
        super().setUp()
        self.share("s1", "ben-laptop", Terms(expires_at=self.clock.now + 100))
        self.order()

    def submitted(self):
        attempt_id = self.begun()
        return attempt_id, self.submit(attempt_id, units=3)

    def same(self, attempt_id, original) -> None:
        found = self.as_("ben-laptop").submission_receipt(attempt_id)
        self.assertEqual(found, original)
        self.assertTrue(found.replayed)

    def cannot_submit_anew(self, code) -> None:
        self.refuses(Denied, code, self.submit, self.second)

    def test_original_receipt_survives_withdrawal_and_restart(self):
        attempt_id, original = self.submitted()
        self.order("o2")
        self.second = self.begun("ben-laptop", "o2")
        self.same(attempt_id, original)
        self.as_("ben").withdraw("s1")
        self.cannot_submit_anew("withdrawn")
        self.restart()
        self.same(attempt_id, original)

    def test_original_receipt_survives_expiry(self):
        attempt_id, original = self.submitted()
        self.order("o2")
        self.second = self.begun("ben-laptop", "o2")
        self.clock.now += 101
        self.cannot_submit_anew("expired")
        self.same(attempt_id, original)

    def test_original_receipt_survives_revision_and_review(self):
        attempt_id, original = self.submitted()
        self.as_("checker").review(attempt_id, 1, original.result["digest"], "changes")
        self.same(attempt_id, original)
        self.as_("planner").revise("o1", 1, OrderSpec("citation", "Again."))
        self.same(attempt_id, original)

    def test_everyone_else_sees_what_a_missing_receipt_looks_like(self):
        attempt_id, _ = self.submitted()
        self.enroll("ben", "ben-phone", "ben", "worker")
        callers = ("ana", "planner", "checker", "ana-desk", "ben", "ben-phone")
        errors = set()
        for actor, wanted in [(name, attempt_id) for name in callers] + [("ben-laptop", new_id())]:
            with self.subTest(actor=actor), self.assertRaises(NotFound) as caught:
                self.as_(actor).submission_receipt(wanted)
            errors.add((caught.exception.code, str(caught.exception)))
        self.assertEqual(errors, {("receipt", "receipt")})

    def test_only_a_recorded_submit_counts(self):
        laptop, attempt_id = self.as_("ben-laptop"), self.claim()
        self.refuses(NotFound, "receipt", laptop.submission_receipt, attempt_id)
        laptop.begin(attempt_id)
        laptop.report(attempt_id, "finished", digest=sha256_hex(b"answer"))
        self.refuses(NotFound, "receipt", laptop.submission_receipt, attempt_id)
        self.as_("ben").withdraw("s1")
        self.refuses(Denied, "withdrawn", self.submit, attempt_id)
        self.refuses(NotFound, "receipt", laptop.submission_receipt, attempt_id)

    def test_malformed_id(self):
        for value in ("", "a/b", None, 5):
            self.refuses(Invalid, "bad_id", self.as_("ben-laptop").submission_receipt, value)

    def test_retired_worker_is_refused_on_an_access_it_already_holds(self):
        attempt_id, _ = self.submitted()
        laptop = self.as_("ben-laptop")
        self.as_("ben").retire("ben-laptop")
        self.refuses(Denied, "unauthenticated", laptop.submission_receipt, attempt_id)
        self.refuses(Denied, "unauthenticated", laptop.submission_receipt, new_id())

    def test_nothing_is_written(self):
        attempt_id, _ = self.submitted()
        laptop, other = self.as_("ben-laptop"), self.as_("ana-desk")

        def seen():
            ana = self.as_("ana")
            return (ana.events(), ana.attempts(), ana.orders(), ana.shares(),
                    self.as_("checker").review_queue())
        before = seen()
        laptop.submission_receipt(attempt_id)
        self.refuses(NotFound, "receipt", other.submission_receipt, attempt_id)
        self.assertEqual(seen(), before)


if __name__ == "__main__":
    unittest.main()
