"""Changing the owner's standing consent while the runner and hub keep running.

REAL: the hub, the journal, the consent file and the runner, never restarted.
SIMULATED: the harness, its confinement, and slow hub answers (`FlakyPort`).
"""

import json
import unittest

from swarm import local_consent as consent
from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness
from swarm.runner import Runner
from test_runner import NOW, ROOT, Base, ScriptedHarness


def local(share_id="own", harness="handoff", **terms):
    return consent.LocalShare(share_id, "demo", harness, **terms)


class Consent(Base):
    def setUp(self):
        super().setUp()
        self.scripted, self.other = (ScriptedHarness(confined=EXCHANGE_CAPABILITIES)
                                     for _ in range(2))
        self.runner = Runner(self.laptop_port, self.journal, self.consent_path,
                             {"handoff": self.scripted, "other": self.other}, project="demo",
                             clock=self.clock)

    def others_order(self, order_id, **fields):
        """An order whose requester is Ben, not the owner of this machine."""
        if not hasattr(self, "ben"):
            self.ben = self.enroll(self.ana, "ben", "ben", "creator")
        planner, self.planner = self.planner, self.ben
        try:
            return self.order(order_id, **fields)
        finally:
            self.planner = planner

    def finish(self, kind="citation", content=b"answer"):
        self.scripted.results[kind] = content


class Documentation(unittest.TestCase):
    def test_example_in_the_docs(self):
        text = (ROOT / "docs" / "consent-change.md").read_text(encoding="utf-8")
        exec(compile(text.split("```python\n")[1].split("```")[0], "consent-change.md", "exec"), {})


class OwnWorkOnly(Consent):
    def test_edit_applies_at_the_next_tick_without_restarting_anything(self):
        self.others_order("before")
        self.runner.tick()
        self.only("running", "before")
        cursor = self.ana.events().cursor
        self.allow(local(own_work_only=True))
        self.assertEqual(self.ana.events().cursor, cursor)  # the hub was told nothing
        self.others_order("theirs")
        self.order("mine")
        self.assertEqual(self.runner.tick().skipped, {"theirs": "local_own_work_only"})
        self.only("running", "mine")
        self.allow(local())
        self.runner.tick()
        self.only("running", "theirs")

    def test_default_is_unchanged_and_never_waives_confinement(self):
        self.assertIs(local().own_work_only, False)
        self.scripted.confined = frozenset()
        self.others_order("theirs")
        self.allow(local(own_work_only=False))
        self.assertEqual(self.runner.tick().skipped, {"theirs": "unconfined_cross_owner"})

    def test_files_written_before_the_setting_existed_still_load(self):
        body = json.loads(self.consent_path.read_text())
        del body["shares"][0]["own_work_only"]
        self.consent_path.write_text(json.dumps(body))
        self.assertEqual(consent.load(self.consent_path, "ana").shares, (local(),))

    def test_invalid_setting_permits_nothing(self):
        good = json.loads(self.consent_path.read_text())
        self.order("mine")
        for bad in (None, 0, 1, "true", [], {}):
            with self.subTest(bad):
                good["shares"][0]["own_work_only"] = bad
                self.consent_path.write_text(json.dumps(good))
                self.assertEqual(self.runner.tick().skipped, {"mine": "local_consent_unreadable"})
        self.assertEqual(self.laptop_port.count("claim"), 0)

    def test_narrowing_withholds_another_persons_unfinished_result(self):
        self.others_order("theirs")
        self.order("mine")
        self.runner.tick()
        self.allow(local(own_work_only=True))
        self.finish()
        self.runner.tick()
        self.only("settled", "mine")
        self.assertEqual(self.only("withheld", "theirs").denied, "local_own_work_only")
        self.assertEqual(self.laptop_port.count("submit"), 1)


class SlowBegin(Consent):
    """The owner edits consent while the hub is still answering `begin`."""

    def during_begin(self, change):
        self.laptop_port.before["begin"] = change
        self.runner.tick()
        self.assertEqual((self.scripted.sent, self.other.sent), ([], []))
        attempt = self.only("released")
        self.assertEqual(self.hub_state(), "open")
        return attempt.reason

    def test_every_narrowed_term_stops_the_send(self):
        cases = [
            (dict(harness="other"), "local_harness_changed"),
            (dict(kinds=("other",)), "local_kind_not_shared"),
            (dict(own_work_only=True), "local_own_work_only"),
            (dict(max_total=0), "local_total_reached"),
            (dict(max_open=0), "local_busy"),
            (dict(max_input_bytes=1), "local_input_too_large"),
            (dict(expires_at=NOW), "local_share_expired"),
            (dict(revoked=True), "local_share_revoked"),
        ]
        for number, (terms, reason) in enumerate(cases):
            with self.subTest(reason):
                self.allow(local())
                order = f"order-{number}"
                self.others_order(order)
                self.laptop_port.before["begin"] = lambda: self.allow(local(**terms))
                self.runner.tick()
                self.assertEqual([a.reason for a in self.journal.attempts("demo")
                                  if a.order_id == order and a.state == "released"], [reason])
                self.assertEqual((self.scripted.sent, self.other.sent), ([], []))
                self.ben.cancel(order)

    def test_a_missing_share_or_lost_readiness_stops_the_send(self):
        self.order()
        self.assertEqual(self.during_begin(self.allow), "local_share_missing")

    def test_readiness_is_checked_again(self):
        self.order()
        self.assertEqual(self.during_begin(lambda: setattr(self.scripted, "ready", False)),
                         "harness_not_ready")

    def test_confinement_is_checked_again(self):
        self.others_order("o1")
        self.planner = self.ben
        self.assertEqual(
            self.during_begin(lambda: setattr(self.scripted, "confined", frozenset())),
            "unconfined_cross_owner")

    def test_terms_are_read_after_the_slow_readiness_check(self):
        """The check itself can be slow, so nothing read before it may be relied on."""
        self.order()
        probe = self.scripted.probe

        def slow():
            if self.laptop_port.count("begin"):
                consent.revoke(self.consent_path, "ana", "demo", "own")
            return probe()

        self.scripted.probe = slow
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "local_share_revoked")
        self.assertEqual(self.scripted.sent, [])

    def test_a_readiness_check_that_outlasts_the_permit_stops_the_send(self):
        self.ana.withdraw("own")
        self.share("brief", "ana-laptop", expires_at=NOW + 10)
        self.allow(local("brief"))
        self.order()
        probe = self.scripted.probe

        def slow():
            if self.laptop_port.count("begin"):
                self.now = NOW + 10
            return probe()

        self.scripted.probe = slow
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "permit_expired")

    def test_unreadable_consent_sends_nothing_then_releases(self):
        self.order()
        self.laptop_port.before["begin"] = lambda: self.consent_path.write_bytes(b"{")
        self.assertEqual(list(self.runner.tick().held.values()), ["local_consent_unreadable"])
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "interrupted_before_send")
        self.assertEqual(self.scripted.sent, [])

    def test_a_binding_changed_before_begin_is_noticed_too(self):
        self.order()
        self.laptop_port.lose = {"claim": 1}
        self.runner.tick()
        self.allow(local(harness="other"))
        self.runner.tick()
        self.assertEqual(self.journal.attempts("demo")[0].reason, "local_harness_changed")
        self.assertEqual(self.scripted.sent, [])

    def test_the_running_attempt_does_not_count_against_its_own_limits(self):
        self.allow(local(max_open=1, max_total=1))
        self.order()
        self.runner.tick()
        self.only("running")


class Delivery(Consent):
    """Which local share may let a finished result leave."""

    def stranded(self):
        self.others_order("o1")
        self.runner.tick()
        attempt = self.only("running")
        self.ana.withdraw("own")
        self.finish()
        self.runner.tick()
        self.only("withheld")
        self.share("late", "ana-laptop", max_attempts=0)
        self.ana.recover(attempt.attempt_id, "late")
        return attempt

    def test_a_recovery_share_must_cover_this_work_here(self):
        self.stranded()
        for terms in (dict(revoked=True), dict(expires_at=NOW), dict(kinds=("other",)),
                      dict(own_work_only=True), dict(harness="other")):
            with self.subTest(terms):
                self.allow(local("late", **{"max_total": 0, **terms}))
                self.runner.tick()
                self.assertEqual(self.only("withheld").share_id, "own")
        self.allow(consent.LocalShare("late", "elsewhere", "handoff"))
        self.runner.tick()
        self.only("withheld")
        self.assertEqual(self.laptop_port.count("submit"), 0)

    def test_delivery_only_recovery_delivers_once_and_sends_nothing(self):
        attempt = self.stranded()
        self.allow(local("late", max_total=0, max_open=0, max_input_bytes=0))
        self.scripted.ready = False  # delivery needs no harness
        self.runner.tick()
        self.assertEqual(self.only("settled").share_id, "late")
        self.assertEqual(self.scripted.sent, [attempt.attempt_id])
        self.assertEqual(self.laptop_port.count("submit"), 1)
        self.order("next")
        self.runner.tick()
        self.assertEqual(self.laptop_port.count("claim"), 1)

    def test_narrowed_scope_withholds_a_finished_result(self):
        for number, (terms, reason) in enumerate([
                (dict(kinds=("other",)), "local_kind_not_shared"),
                (dict(harness="other"), "local_harness_changed")]):
            with self.subTest(reason):
                self.scripted.results.clear()
                self.allow(local())
                order = f"order-{number}"
                self.order(order)
                self.runner.tick()
                self.allow(local(**terms))
                self.finish()
                self.runner.tick()
                self.assertEqual(self.only("withheld", order).denied, reason)
        self.assertEqual(self.laptop_port.count("submit"), 0)

    def test_limits_on_new_work_do_not_strand_work_already_sent(self):
        self.order()
        self.runner.tick()
        self.allow(local(max_total=0, max_open=0, max_input_bytes=0))
        self.finish()
        self.runner.tick()
        self.only("settled")

    def test_a_live_old_share_does_not_authorize_delivery_under_a_new_one(self):
        """The hub moved the attempt to a share this machine has not agreed to."""
        self.order()
        self.runner.tick()
        attempt = self.only("running")
        self.share("late", "ana-laptop", max_attempts=0)
        self.ana.recover(attempt.attempt_id, "late")
        self.finish()
        for shares in ([local()], [local(), local("late", revoked=True)],
                       [local(), local("late", kinds=("other",))]):
            with self.subTest(shares):
                self.allow(*shares)
                self.assertEqual(self.runner.tick().held,
                                 {attempt.attempt_id: "local_recovery_not_agreed"})
                self.assertEqual(self.only("captured").denied, None)
        self.assertEqual(self.laptop_port.count("submit"), 0)
        self.assertEqual(self.scripted.withdrawn, [])  # still permitted to run, so not stopped
        self.allow(local(), local("late", max_total=0))
        self.runner.tick()
        self.assertEqual(self.only("settled").share_id, "late")


    def test_an_unagreed_recovery_does_not_hide_what_is_unknown(self):
        self.scripted.start_error = TimeoutError("SIMULATED")
        self.order()
        self.runner.tick()
        attempt = self.only("uncertain")
        self.share("late", "ana-laptop", max_attempts=0)
        self.ana.recover(attempt.attempt_id, "late")
        self.assertEqual(self.runner.tick().held, {attempt.attempt_id: "uncertain"})
        self.assertEqual(self.scripted.sent, [attempt.attempt_id])


class ReadyKinds(unittest.TestCase):
    """A harness may say which kinds it supports. None means it does not say."""

    def denial(self, kinds, ready=True):
        readiness = Readiness((Check("scripted", ready),), EXCHANGE_CAPABILITIES, kinds=kinds)
        return consent.work_denial(local(), kind="essay", needs=(), own_work=True,
                                   probe=lambda: readiness, open_now=0, used=0)

    def test_unsupported_kinds_are_refused_before_a_claim(self):
        self.assertIsNone(self.denial(None))
        self.assertIsNone(self.denial(frozenset({"essay"})))
        self.assertEqual(self.denial(frozenset({"manifest"})), "unsupported_kind")
        self.assertEqual(self.denial(frozenset()), "unsupported_kind")
        self.assertEqual(self.denial(frozenset(), ready=False), "harness_not_ready")


if __name__ == "__main__":
    unittest.main()
