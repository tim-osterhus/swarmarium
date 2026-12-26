"""Races between independent handles on one project. See `hub_contract.py`."""

from __future__ import annotations

import unittest
from collections import Counter

if __package__:
    from .hub_contract import SPEC, HubCase
else:
    from hub_contract import SPEC, HubCase

from swarm import Denied, OrderSpec, SwarmError, Terms, new_id, sha256_hex


class Races(HubCase):
    def test_handles_are_independent_and_see_the_same_project(self):
        with self.project.open(clock=self.clock) as other:
            self.assertIsNot(other, self.hub)
            self.order()
            planner = other.access(self.tokens["planner"])
            self.assertEqual(planner.order("o1").status, "open")
            self.hub.close()
            planner.cancel("o1")
        self.restart()
        self.assertEqual(self.status(), "cancelled")

    def test_one_worker_wins_each_order(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        for round_ in range(5):
            order_id = f"o{round_}"
            self.order(order_id)
            results = self.race(*[
                (worker, lambda a, s=share_id: a.claim(new_id(), order_id, 1, SPEC.digest, s))
                for worker, share_id in (("ben-laptop", "s1"), ("ana-desk", "s2")) * 4
            ])
            self.assertEqual(Counter(results), {"ok": 1, "already_claimed": 7})

    def test_different_orders_do_not_block_each_other(self):
        self.share("s1", "ben-laptop")
        self.share("s2", "ana-desk")
        calls = []
        for number in range(8):
            self.order(f"o{number}")
            worker, share_id = (("ben-laptop", "s1"), ("ana-desk", "s2"))[number % 2]
            calls.append((worker, lambda a, n=number, s=share_id: a.claim(
                f"attempt-{n}", f"o{n}", 1, SPEC.digest, s)))
        self.assertEqual(self.race(*calls), ["ok"] * 8)

    def test_limit_holds_under_contention(self):
        self.share("s1", "ben-laptop", Terms(max_units=30))
        spec = OrderSpec("citation", "x", units=10)
        for number in range(8):
            self.order(f"o{number}", spec)
        results = self.race(*[
            ("ben-laptop", lambda a, n=n: a.claim(new_id(), f"o{n}", 1, spec.digest, "s1"))
            for n in range(8)
        ])
        self.assertEqual(Counter(results), {"ok": 3, "unit_limit": 5})

    def test_only_one_begin_is_ever_granted(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.claim()
        results = self.race(*[("ben-laptop", lambda a: a.begin(attempt_id))] * 8)
        self.assertEqual(Counter(results), {"ok": 1, "already_begun": 7})

    def test_giving_back_a_claim_never_ends_a_begin(self):
        self.share("s1", "ben-laptop")
        for round_ in range(8):
            self.order(f"o{round_}")
            attempt_id = self.claim(order_id=f"o{round_}")
            results = self.race(
                ("ben-laptop", lambda a: a.begin(attempt_id)),
                ("ben-laptop", lambda a: a.report(attempt_id, "unbegun")),
            )
            self.assertIn((*results, self.attempt(attempt_id).state), (
                ("ok", "wrong_state", "started"), ("released", "ok", "released"),
            ))

    def test_same_request_together_makes_one_change(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = new_id()
        claims = self.race(*[
            ("ben-laptop", lambda a: a.claim(attempt_id, "o1", 1, SPEC.digest, "s1"))
        ] * 6)
        self.assertEqual(claims, ["ok"] * 6)
        self.as_("ben-laptop").begin(attempt_id)
        digest = sha256_hex(b"answer")
        submits = self.race(*[
            ("ben-laptop", lambda a: a.submit(attempt_id, b"answer", digest))
        ] * 6)
        self.assertEqual(submits, ["ok"] * 6)
        self.assertEqual(self.settled(), {attempt_id: None})
        [attempt] = self.as_("ana").attempts()
        self.assertEqual((attempt.attempt_id, attempt.state), (attempt_id, "submitted"))
        kinds = Counter(e.kind for e in self.as_("ana").events().events)
        self.assertEqual((kinds["attempt.claimed"], kinds["submission.recorded"]), (1, 1))

    def test_withdraw_against_begin_and_submit_has_one_clear_order(self):
        for round_ in range(12):
            order_id, share_id = f"o{round_}", f"s{round_}"
            self.share(share_id, "ben-laptop")
            self.order(order_id)
            attempt_id = self.claim(order_id=order_id, share_id=share_id)
            submitting = round_ % 2 == 1
            if submitting:
                self.as_("ben-laptop").begin(attempt_id)
                digest = sha256_hex(b"answer")
                call = lambda a: a.submit(attempt_id, b"answer", digest)  # noqa: E731
            else:
                call = lambda a: a.begin(attempt_id)  # noqa: E731
            result, withdrawn = self.race(
                ("ben-laptop", call), ("ben", lambda a: a.withdraw(share_id))
            )
            self.assertEqual(withdrawn, "ok")
            state = self.attempt(attempt_id).state
            if submitting:
                self.assertIn((result, state), [("ok", "submitted"), ("withdrawn", "started")])
                # The answer was lost, so the same bytes arrive once more after the withdrawal.
                if result == "ok":
                    self.assertTrue(self.submit(attempt_id).replayed)
                else:
                    self.refuses(Denied, "withdrawn", self.submit, attempt_id)
                self.assertEqual(self.attempt(attempt_id).state, state)
                self.assertEqual(attempt_id in self.settled(), result == "ok")
            else:
                self.assertIn((result, state), [("ok", "started"), ("released", "released")])
            # The withdrawal saw the other change completely or not at all.
            unresolved = self.as_("ben").withdraw(share_id).result["unresolved"]
            self.assertEqual(unresolved, [attempt_id] if state == "started" else [])

    def test_revise_against_review_never_serves_old_bytes(self):
        self.share("s1", "ben-laptop")
        digest = sha256_hex(b"answer")
        for round_ in range(8):
            order_id = f"o{round_}"
            self.order(order_id)
            attempt_id = self.begun(order_id=order_id)
            self.submit(attempt_id)
            reviewed, revised = self.race(
                ("checker", lambda a: a.review(attempt_id, 1, digest, "approved")),
                ("planner", lambda a: a.revise(order_id, 1, SPEC)),
            )
            self.assertEqual(revised, "ok")
            self.assertIn(reviewed, ("ok", "superseded"))
            for revision in (1, 2):
                with self.assertRaises(SwarmError):
                    self.as_("planner").result(order_id, revision)


if __name__ == "__main__":
    unittest.main()
