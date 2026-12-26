"""The unattended reviewer against the real hub.

SIMULATED, and labelled where used: the model and its record of runs (`RecordedHarness`), and
lost hub answers (`FlakyPort`). No provider, process or socket is used. The same reviewer over
the real ledger and transport is in `test_unattended.py`.
"""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from swarm import Denied, Hub, Invalid, OrderSpec, Policy, Terms, new_id, new_token, sha256_hex
from swarm import local_consent as consent
from swarm.harness import (EXCHANGE_CAPABILITIES, Capabilities, Check, Lookup, NotSent, Observation,
                           Presence, Progress, Readiness, check_input_names, decode_spec)
from swarm.reviewer import Reviewer, read_verdict, review_spec
from swarm.runner import Tick

NOW = 1_000_000.0
APPROVED = b'{"verdict": "approved", "note": "checked"}'
RESULT = b"\xef\xbb\xbfan answer\r\n\x00\xff"


class RecordedHarness:
    """SIMULATED model with a record that survives a new `Reviewer`, as a ledger would."""

    capabilities = Capabilities(start=True, observe=True, recover=True, autonomous=True)

    def __init__(self):
        self.jobs, self.answers, self.stopped = [], {}, []
        self.start_error = self.on_probe = None
        self.readiness = Readiness((Check("scripted", True),), EXCHANGE_CAPABILITIES,
                                   EXCHANGE_CAPABILITIES)

    def probe(self):
        if self.on_probe:
            self.on_probe()
        return self.readiness

    def usage(self):
        return len(self.jobs) - len(self.answers), len(self.jobs)

    def start(self, job):
        if any(known.attempt_id == job.attempt_id for known in self.jobs):
            raise RuntimeError("may have run")
        if isinstance(self.start_error, NotSent):
            raise self.start_error
        self.jobs.append(job)
        if self.start_error:
            raise self.start_error
        return {"run": "r"}

    def observe(self, job):
        known = next((j for j in self.jobs if j.attempt_id == job.attempt_id), None)
        if known is None or known.spec.digest != job.spec.digest or self.start_error:
            return Observation(Progress.UNKNOWN)
        if job.attempt_id in self.answers:
            return Observation(Progress.RESULT, self.answers[job.attempt_id])
        return Observation(Progress.RUNNING)

    def lookup(self, job):
        return Lookup(Presence.UNKNOWN)

    def withdraw(self, job):
        self.stopped.append(job.attempt_id)
        return "stop_requested"

    def answer(self, content=APPROVED):
        self.answers[self.jobs[-1].attempt_id] = content


class FlakyPort:
    """SIMULATED transport. `lose[op]` drops answers AFTER the hub acted, `drop[op]` drops
    requests BEFORE it saw them, `change[op]` alters an answer."""

    def __init__(self, port):
        self.port, self.calls, self.lose, self.drop, self.change = port, [], set(), set(), {}

    def __getattr__(self, op):
        def call(*args):
            self.calls.append(op)
            if op in self.drop:
                raise TimeoutError("request lost")
            answer = getattr(self.port, op)(*args)
            if op in self.lose:
                raise ConnectionResetError("answer lost")
            return self.change.get(op, lambda found: found)(answer)
        return call


class Base(unittest.TestCase):
    """Ana's project, Ben's worker, and Cy's reviewer. No two are the same person."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now, owner = NOW, new_token()
        self.hub = Hub.create(self.dir / "hub.db", "demo", "ana", "ana", owner, clock=self.clock,
                              policy=Policy(separate_principals=True))
        self.addCleanup(self.hub.close)
        self.ana = self.hub.access(owner)
        self.planner = self.enroll("planner", "ana", "creator")
        ben = self.enroll("ben", "ben", "participant")
        self.worker = self.enroll("ben-worker", "ben", "worker", by=ben)
        self.cy = self.enroll("cy-reviewer", "cy", "reviewer")
        self.ana.offer_share("s", "ben-worker", Terms())
        ben.consent("s", Terms())
        self.port, self.harness = FlakyPort(self.cy), RecordedHarness()
        self.consent_path = self.dir / "consent.json"
        self.share = consent.LocalShare("review", "demo", "model", ("notes",))
        self.allow(self.share)
        self.reviewer = self.restart()

    def clock(self):
        return self.now

    def enroll(self, actor_id, principal, role, by=None):
        code, token = new_token(), new_token()
        (by or self.ana).enroll(actor_id, principal, [role], code)
        self.hub.join(code, token)
        return self.hub.access(token)

    def allow(self, *shares):
        consent.save(self.consent_path, consent.LocalConsent("cy", shares))

    def restart(self):
        """A new process: only files, the hub and the record of runs survive."""
        self.reviewer = Reviewer(self.port, self.consent_path, self.harness, owner="cy",
                                 project="demo", clock=self.clock)
        return self.reviewer

    def tick(self):
        return self.reviewer.tick()

    def submit(self, order_id="o1", kind="notes", content=RESULT):
        """An order that Ben's worker has done. Returns its attempt."""
        self.planner.create_order(order_id, OrderSpec(kind, "Do it.", "Exact.", {"a.txt": b"\r\n"}))
        offer = next(o for o in self.worker.offers() if o.order_id == order_id)
        attempt_id = new_id()
        self.worker.claim(attempt_id, order_id, 1, offer.input_digest, "s")
        self.worker.begin(attempt_id)
        self.worker.submit(attempt_id, content, sha256_hex(content))
        self.now += 1
        return attempt_id

    def status(self, order_id="o1"):
        return self.planner.order(order_id).status

    def assert_no_review(self, order_id="o1"):
        self.assertEqual(self.status(order_id), "in_review")
        self.assertNotIn("review", self.port.calls)


class Reviewing(Base):
    def test_oversized_packet_does_not_block_other_reviews(self):
        from swarm.loopback import AnswerLost

        large, other = self.submit(), self.submit("o2")

        def fetch(attempt_id):
            if attempt_id == large:
                raise AnswerLost("answer_too_large")
            return self.cy.submission(attempt_id)

        self.port.submission = fetch
        self.assertEqual(self.tick().held, {large: "packet_too_large"})
        self.assertEqual([j.attempt_id for j in self.harness.jobs], [f"review-{other}"])
        self.harness.answer()
        self.tick()
        self.assertEqual(self.status("o2"), "approved")
        self.assertEqual(self.status(), "in_review")

    def test_the_exact_submission_is_judged_once(self):
        attempt_id = self.submit()
        self.assertEqual(self.tick(), type(self.tick())())  # started, then still running
        job, = self.harness.jobs
        packet = self.cy.submission(attempt_id)
        self.assertIn("tools your operator has authorized", job.spec.instructions)
        self.assertNotIn("from these files", job.spec.instructions)
        self.assertEqual((job.attempt_id, job.spec, dict(job.refs)),
                         (f"review-{attempt_id}", review_spec(packet), {}))
        self.assert_no_review()
        self.harness.answer()
        self.tick()
        review = self.planner.order("o1").review
        self.assertEqual((review.verdict, review.note, review.digest, review.reviewer),
                         ("approved", "checked", sha256_hex(RESULT), "cy-reviewer"))
        self.assertEqual(self.planner.result("o1", 1).content, RESULT)
        self.tick()
        self.assertEqual((len(self.harness.jobs), self.port.calls.count("review")), (1, 1))

    def test_what_the_model_is_given(self):
        attempt_id = self.submit()
        packet = self.cy.submission(attempt_id)
        spec = review_spec(packet)
        self.assertEqual((spec.kind, spec.needs, spec.units), ("review", (), None))
        self.assertEqual(set(spec.inputs), {"order.json", "submission", "references.json"})
        self.assertEqual(decode_spec(spec.inputs["order.json"]), packet.spec)
        self.assertEqual(spec.inputs["submission"], RESULT)
        self.assertEqual(json.loads(spec.inputs["references.json"]), {
            "attempt_id": attempt_id, "revision": 1, "digest": sha256_hex(RESULT),
            "order_id": "o1", "input_digest": packet.spec.digest})
        check_input_names(list(spec.inputs))
        self.assertEqual(review_spec(self.cy.submission(attempt_id)).digest, spec.digest)

    def test_changes_are_recorded_too(self):
        self.submit()
        self.tick()
        self.harness.answer(b'{"verdict":"changes"}')
        self.tick()
        self.assertEqual((self.status(), self.planner.order("o1").review.note), ("changes", ""))

    def test_reviews_run_side_by_side_and_end_separately(self):
        first, second, third = (self.submit(name) for name in ("o1", "o2", "o3"))
        self.assertEqual(self.tick(), Tick())
        self.assertEqual([job.attempt_id for job in self.harness.jobs],
                         [f"review-{found}" for found in (first, second, third)])
        self.harness.answer(b'{"verdict": "changes"}')  # to the last
        self.planner.cancel("o1")
        self.assertEqual(self.tick().held, {first: "no_longer_waiting"})
        self.assertEqual(self.harness.stopped, [f"review-{first}"])
        self.assertEqual((self.status("o2"), self.status("o3")), ("in_review", "changes"))
        self.harness.answers[f"review-{second}"] = APPROVED
        self.tick()
        self.assertEqual((self.status("o2"), len(self.harness.jobs)), ("approved", 3))

    def test_the_owners_own_limit_still_holds(self):
        self.allow(replace(self.share, max_open=1))
        first, second = self.submit("o1"), self.submit("o2")
        probes = []
        self.harness.on_probe = lambda: probes.append(1)
        for _ in range(3):
            self.assertEqual(self.tick().skipped, {"o2": "local_busy"})
        # Known to be new, so its content is not asked for again until it can start.
        self.assertEqual((self.port.calls.count("submission"), len(probes)), (2, 1))
        self.harness.answer()
        self.port.drop = {"review_queue"}
        self.assertEqual(self.tick().hub, "TimeoutError")  # the run is seen to end while offline
        self.port.drop = set()
        self.port.change["review_queue"] = lambda found: found[::-1]
        self.tick()
        self.assertEqual((self.status("o1"), self.status("o2")), ("approved", "in_review"))
        self.assertEqual([j.attempt_id for j in self.harness.jobs],
                         [f"review-{first}", f"review-{second}"])


class NeverTwice(Base):
    def test_a_new_process_uses_the_recorded_answer(self):
        self.submit()
        self.tick()
        self.harness.answer()
        self.restart().tick()
        self.assertEqual((self.status(), len(self.harness.jobs)), ("approved", 1))

    def test_a_lost_review_answer(self):
        for lost in ("lose", "drop"):
            with self.subTest(lost):
                order_id = f"o-{lost}"
                self.submit(order_id)
                self.tick()
                self.harness.answer()
                runs = len(self.harness.jobs)
                setattr(self.port, lost, {"review"})
                self.assertIsNotNone(self.tick().hub)
                self.assertEqual(self.status(order_id),
                                 "approved" if lost == "lose" else "in_review")
                setattr(self.port, lost, set())
                self.assertEqual(self.restart().tick(), type(self.tick())())
                self.assertEqual((self.status(order_id), len(self.harness.jobs)),
                                 ("approved", runs))

    def test_a_run_that_may_have_happened_is_never_repeated(self):
        attempt_id = self.submit()
        self.harness.start_error = OSError("no answer")
        self.assertEqual(self.tick().held, {attempt_id: "uncertain"})
        self.assertEqual(self.tick().held, {attempt_id: "uncertain"})
        self.assertEqual(self.restart().tick().held, {attempt_id: "uncertain"})
        self.assertEqual(len(self.harness.jobs), 1)
        self.assert_no_review()

    def test_a_run_lost_with_its_process_is_never_repeated(self):
        attempt_id = self.submit()
        self.tick()
        self.harness.observe = lambda job: Observation(Progress.UNKNOWN)
        self.assertEqual(self.tick().held, {attempt_id: "uncertain"})
        self.assertEqual(self.restart().tick().held, {attempt_id: "uncertain"})
        self.assertEqual(len(self.harness.jobs), 1)
        self.assert_no_review()

    def test_proof_that_nothing_was_sent_allows_another_try(self):
        self.submit()
        self.harness.start_error = NotSent("busy")
        self.assertEqual(self.tick().skipped, {"o1": "harness_not_sent"})
        self.harness.start_error = None
        self.tick()
        self.assertEqual(len(self.harness.jobs), 1)

    def test_any_number_of_proven_failures_to_send(self):
        self.submit()
        self.harness.start_error = NotSent("busy")
        for _ in range(6):
            self.assertEqual(self.tick().skipped, {"o1": "harness_not_sent"})
        self.harness.start_error = None
        self.tick()
        self.harness.answer()
        self.tick()
        self.assertEqual((self.status(), len(self.harness.jobs)), ("approved", 1))

    def test_an_uncertain_run_is_settled_by_a_later_answer_without_a_restart(self):
        attempt_id = self.submit()
        self.harness.start_error = OSError("no answer")
        fetched = []
        for _ in range(3):
            self.assertEqual(self.tick().held, {attempt_id: "uncertain"})
            fetched.append(self.port.calls.count("submission"))
        self.assertEqual(fetched, [1, 1, 1])
        self.harness.start_error = None  # its record can be read again
        self.tick()
        self.harness.answer()
        self.tick()
        self.assertEqual((self.status(), len(self.harness.jobs)), ("approved", 1))

    def test_a_run_that_proves_itself_unsent_is_made_again_without_a_restart(self):
        self.submit()
        for _ in range(5):
            self.tick()
            self.harness.jobs.clear()  # it took the run back
            self.harness.lookup = lambda job: Lookup(Presence.ABSENT)
        self.assertEqual(self.tick(), Tick())
        self.harness.answer()
        self.tick()
        self.assertEqual(self.status(), "approved")

    def test_a_run_on_record_without_an_end_is_uncertain_and_not_a_limit(self):
        attempt_id = self.submit()
        self.tick()
        self.harness.observe = lambda job: Observation(Progress.UNKNOWN, refs={"run": "r"})
        self.allow(replace(self.share, max_total=1))
        for _ in range(2):
            self.assertEqual(self.restart().tick(), Tick(held={attempt_id: "uncertain"}))

    def test_one_stuck_submission_does_not_stop_the_next(self):
        attempt_id = self.submit("o1")
        self.tick()
        self.harness.answer(b"looks good to me")
        self.submit("o2")
        self.assertEqual(self.tick().held, {attempt_id: "bad_verdict"})
        self.harness.answer()
        self.assertEqual(self.tick().held, {attempt_id: "bad_verdict"})
        self.assertEqual((self.status("o1"), self.status("o2")), ("in_review", "approved"))
        self.assertEqual(len(self.harness.jobs), 2)


class Verdicts(unittest.TestCase):
    def test_one_clear_verdict_counts(self):
        good = {
            b'{"verdict":"approved"}': ("approved", ""),
            b' {"note":"","verdict":"changes"}\n': ("changes", ""),
            '{"verdict":"changes","note":"naïve"}'.encode(): ("changes", "naïve"),
            b'{"verdict":" Approved"}': ("approved", ""),
            b'{"verdict":"approved","note":null}': ("approved", ""),
            b'\xef\xbb\xbf{"verdict":"approved"}': ("approved", ""),
            b'```json\r\n{"verdict":"approved"}\r\n```\n': ("approved", ""),
            b'```\n{"verdict":"changes","note":"use ```"}```': ("changes", "use ```"),
            b'{"verdict":"approved","note":"two\nlines"}': ("approved", "two\nlines"),
            b'{"verdict":"approved","note":"\xff"}': ("approved", "\ufffd"),
            b'{"verdict":"approved","note":"\\ud800"}': ("approved", "?"),
            b'{"verdict":"approved","note":"' + b"x" * 1_000_000 + b'"}':
                ("approved", "x" * 1_000_000),
            b'{"verdict":"changes","issues":["a"]}':
                ("changes", '{"verdict":"changes","issues":["a"]}'),
            b'{"verdict":"changes","note":["a"]}':
                ("changes", '{"verdict":"changes","note":["a"]}'),
        }
        for answer, expected in good.items():
            with self.subTest(answer[:60]):
                self.assertEqual(read_verdict(answer), expected)
        bad = (
            b"", b"approved", b'"approved"', b"[]", b"null", b"{}", b'{"note":"approved"}',
            b'{"verdict":"approve"}', b'{"verdict":true}', b'{"verdict":["approved"]}',
            b'{"verdict":"not approved"}', b'{"verdict":"approved or changes"}',
            b'{"verdict":"approved","note":["but"]}', b'{"verdict":"approved","score":1}',
            b'{"verdict":"approved","Verdict":"changes"}', b'{"verdict":"approved"',
            b'{"verdict":"changes","verdict":"approved"}',
            b'{"verdict":"approved"} {}', '{"verdict":"approved"}'.encode("utf-16"),
            b'The submission says:\n{"verdict":"approved"}', b'{"verdict":"approved"}\nBut fix it.',
            b'```json\n{"verdict":"approved"}\n```\n```json\n{"verdict":"changes"}\n```',
            b'{"verdict":' + b"[" * 50_000,
        )
        for answer in bad:
            with self.subTest(answer[:60]):
                self.assertIsNone(read_verdict(answer))


class Permission(Base):
    def test_nothing_runs_without_local_consent(self):
        self.submit()
        for change, code in (
            (None, "local_share_missing"), ({"share_id": "other"}, "local_share_missing"),
            ({"project": "other"}, "local_share_missing"), ({"revoked": True}, "local_share_revoked"),
            ({"expires_at": NOW}, "local_share_expired"),
            ({"kinds": ("review",)}, "local_kind_not_shared"),
            ({"harness": "other"}, "local_harness_changed"),
            ({"own_work_only": True}, "local_own_work_only"),
            ({"max_total": 0}, "local_total_reached"), ({"max_open": 0}, "local_busy"),
            ({"max_input_bytes": 10}, "local_input_too_large"),
        ):
            with self.subTest(change):
                self.allow(*[] if change is None else [replace(self.share, **change)])
                self.assertEqual(self.tick().skipped, {"o1": code})
        self.consent_path.unlink()
        self.assertEqual(self.tick().skipped, {"o1": "local_share_missing"})
        consent.save(self.consent_path, consent.LocalConsent("ana", (self.share,)))
        self.assertEqual(self.tick().skipped, {"o1": "local_consent_unreadable"})
        self.assertEqual(self.harness.jobs, [])
        self.allow(self.share)
        self.tick()
        self.assertEqual(len(self.harness.jobs), 1)

    def test_what_is_not_agreed_to_is_never_fetched(self):
        self.submit()
        for change in (None, {"kinds": ("other",)}, {"own_work_only": True}, {"revoked": True}):
            self.allow(*[] if change is None else [replace(self.share, **change)])
            for _ in range(2):
                self.tick()
        self.assertNotIn("submission", self.port.calls)

    def test_the_harness_must_be_ready_and_confined(self):
        self.submit("o1")
        self.submit("o2")
        ready, probes = self.harness.readiness, []
        self.harness.on_probe = lambda: probes.append(1)
        for change, code, asked in (
            ({"confined": frozenset()}, "unconfined_cross_owner", 2),
            ({"confined": frozenset({"packet.read"})}, "unconfined_cross_owner", 2),
            ({"kinds": frozenset({"notes"})}, "unsupported_kind", 2),
            ({"checks": (Check("scripted", False),)}, "harness_not_ready", 1),
        ):
            with self.subTest(change):
                self.harness.readiness = replace(ready, **change)
                probes.clear()
                self.assertEqual(self.tick().skipped, {"o1": code, "o2": code})
                self.assertEqual(len(probes), asked)
        self.assertEqual(self.harness.jobs, [])

    def test_an_answer_is_delivered_while_the_harness_is_not_ready(self):
        self.submit("o1")
        self.tick()
        self.harness.answer()
        self.submit("o2")
        self.harness.readiness = Readiness((Check("scripted", False),))
        self.port.change["review_queue"] = lambda found: found[::-1]
        self.assertEqual(self.restart().tick().skipped, {"o2": "harness_not_ready"})
        self.assertEqual(self.status("o1"), "approved")

    def test_permission_that_ends_while_the_harness_is_checked(self):
        for name, change in (
            ("local_share_revoked", lambda: self.allow(replace(self.share, revoked=True))),
            ("no_longer_waiting", lambda: self.planner.cancel("no_longer_waiting")),
        ):
            with self.subTest(name):
                self.allow(self.share)
                self.submit(name)
                self.harness.on_probe = change
                self.assertEqual(self.tick().skipped, {name: name})
                self.planner.cancel(name)
        self.assertEqual(self.harness.jobs, [])

    def test_revoking_stops_the_run_and_keeps_its_answer_here(self):
        attempt_id = self.submit()
        self.tick()
        self.allow(replace(self.share, revoked=True))
        self.port.drop = {"review_queue"}  # not even a hub is needed to stop it
        self.assertEqual(self.tick().held, {attempt_id: "local_share_revoked"})
        self.port.drop = set()
        self.assertEqual(self.harness.stopped, [f"review-{attempt_id}"])
        self.harness.answer()  # it finished all the same
        for _ in range(2):
            self.assertEqual(self.tick().held, {attempt_id: "local_share_revoked"})
        self.assert_no_review()
        self.allow(self.share)
        self.tick()
        self.assertEqual((self.status(), len(self.harness.jobs)), ("approved", 1))

    def test_unreadable_consent_pauses_and_stops_nothing(self):
        attempt_id = self.submit()
        self.tick()
        self.consent_path.write_text("{")
        self.assertEqual(self.tick().held, {attempt_id: "local_consent_unreadable"})
        self.assertEqual(self.harness.stopped, [])

    def test_being_offline_stops_nothing(self):
        self.submit()
        self.tick()
        self.port.drop = {"review_queue"}
        self.assertEqual((self.tick().hub, self.harness.stopped), ("TimeoutError", []))

    def test_the_hub_ending_this_reviewers_role_stops_the_run(self):
        attempt_id = self.submit()
        self.tick()

        def refuse(_):
            raise Denied("role_required")
        self.port.change["review_queue"] = refuse
        self.assertEqual(self.tick().hub, "role_required")
        self.assertEqual(self.harness.stopped, [f"review-{attempt_id}"])


class ExactRevision(Base):
    def test_a_superseded_submission_is_stopped_and_never_reviewed(self):
        attempt_id = self.submit()
        self.tick()
        self.planner.revise("o1", 1, OrderSpec("notes", "Do it differently."))
        self.assertEqual(self.tick().held, {attempt_id: "no_longer_waiting"})
        self.assertEqual(self.harness.stopped, [f"review-{attempt_id}"])
        self.harness.answer()
        self.tick()
        self.assertEqual(self.status(), "open")
        self.assertNotIn("review", self.port.calls)

    def test_superseded_between_the_queue_and_the_review(self):
        self.submit()
        self.tick()
        self.harness.answer()

        def supersede(found):
            self.planner.revise("o1", 1, OrderSpec("notes", "Do it differently."))
            return found
        self.port.change["submission"] = supersede
        self.assertEqual(self.tick().skipped, {"o1": "superseded"})
        self.assertEqual(self.status(), "open")

    def test_a_packet_that_is_not_the_queued_submission(self):
        self.submit()
        for change in (
            lambda p: replace(p, content=b"other"),
            lambda p: replace(p, spec=OrderSpec("notes", "Something else.")),
            lambda p: replace(p, submission=replace(p.submission, revision=2)),
        ):
            self.port.change["submission"] = change
            self.assertEqual(self.tick().skipped, {"o1": "packet_mismatch"})
        self.assertEqual(self.harness.jobs, [])
        del self.port.change["submission"]
        self.tick()
        self.harness.answer()
        self.port.change["submission"] = lambda p: replace(p, content=b"other")
        self.assertEqual(self.tick().skipped, {"o1": "packet_mismatch"})
        self.assert_no_review()

    def test_changes_lead_to_a_new_revision_with_a_review_of_its_own(self):
        self.submit()
        self.tick()
        self.harness.answer(b'{"verdict":"changes","note":"add b"}')
        self.tick()
        self.assertEqual(self.planner.order("o1").review.note, "add b")
        self.planner.revise("o1", 1, OrderSpec("notes", "Do it with b."))
        offer, = self.worker.offers()
        again = new_id()
        self.worker.claim(again, "o1", 2, offer.input_digest, "s")
        self.worker.begin(again)
        self.worker.submit(again, b"ab", sha256_hex(b"ab"))
        self.assertEqual(self.tick(), Tick())
        self.harness.answer()
        self.tick()
        self.assertEqual(self.planner.result("o1", 2).content, b"ab")
        self.assertEqual(len(self.harness.jobs), 2)

    def test_another_reviewer_was_first(self):
        attempt_id = self.submit()
        self.tick()
        other = self.enroll("dee-reviewer", "dee", "reviewer")
        other.review(attempt_id, 1, sha256_hex(RESULT), "changes")
        self.assertEqual(self.tick().held, {attempt_id: "no_longer_waiting"})
        self.harness.answer()
        self.tick()
        self.assertEqual(self.planner.order("o1").review.reviewer, "dee-reviewer")

    def test_a_receipt_for_something_else_is_reported(self):
        attempt_id = self.submit()
        self.tick()
        self.harness.answer()
        self.port.change["review"] = lambda receipt: replace(
            receipt, result={**receipt.result, "digest": "0" * 64})
        self.assertEqual(self.tick().held, {attempt_id: "receipt_mismatch"})

    def test_a_note_too_large_to_send_holds_up_only_itself(self):
        def too_large(_):
            raise Invalid("too_large")
        first = self.submit("o1")
        self.tick()
        self.harness.answer()
        self.port.review = lambda *args: too_large(args)
        self.assertEqual(self.tick().held, {first: "verdict_too_large"})
        del self.port.review
        self.submit("o2")
        self.tick()
        self.harness.answer()
        self.assertEqual(self.tick().held, {first: "verdict_too_large"})
        self.assertEqual((self.status("o1"), self.status("o2")), ("in_review", "approved"))


if __name__ == "__main__":
    unittest.main()
