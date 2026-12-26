"""Runner tests against the real hub and the real folder handoff.

SIMULATED, and labelled where used: lost hub answers (`FlakyPort`), harness
behaviour the folder cannot produce (`ScriptedHarness`), in-process crashes
(`Crash`) and the worker's answers. No provider is contacted anywhere. The
process-kill and lease tests use real operating system processes.
"""

import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from swarm import Denied, Hub, Invalid, OrderSpec, Policy, Terms, new_token, sha256_hex
from swarm import dropbox_harness as dropbox
from swarm import local_consent as consent
from swarm.dropbox_harness import DropboxHarness
from swarm.harness import (Capabilities, Check, Lookup, NotSent, Observation, Presence, Progress,
                           Readiness, EXCHANGE_CAPABILITIES)
from swarm.journal import Journal, JournalBusy, JournalMismatch, StaleTransition
from swarm.loopback import LoopbackClient, serve
from swarm.runner import OperatorRequired, Runner

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_000_000.0


class Crash(BaseException):
    """SIMULATED process death: not an Exception, so nothing may handle it."""


class FlakyPort:
    """SIMULATED transport. `lose[op]` drops that many answers AFTER the hub acted;
    `drop[op]` drops that many requests BEFORE the hub saw them."""

    def __init__(self, port):
        self.port, self.calls, self.lose, self.drop, self.before = port, [], {}, {}, {}

    def __getattr__(self, op):
        def call(*args, **kwargs):
            self.calls.append((op, args))
            if op in self.before:
                self.before.pop(op)()
            if self.drop.get(op, 0):
                self.drop[op] -= 1
                raise TimeoutError("request lost")
            answer = getattr(self.port, op)(*args, **kwargs)
            if self.lose.get(op, 0):
                self.lose[op] -= 1
                raise ConnectionResetError("answer lost")
            return answer
        return call

    def count(self, op):
        return sum(1 for name, _ in self.calls if name == op)


class ScriptedHarness:
    """SIMULATED harness with chosen evidence. Records every send."""

    capabilities = Capabilities(start=True, observe=True, recover=True)

    def __init__(self, *, confined=frozenset(), ready=True):
        self.sent, self.withdrawn, self.start_error = [], [], None
        self.presence, self.results, self.confined, self.ready = Presence.UNKNOWN, {}, confined, ready

    def probe(self):
        return Readiness((Check("scripted", self.ready),), EXCHANGE_CAPABILITIES, self.confined)

    def start(self, job):
        if isinstance(self.start_error, NotSent):
            raise self.start_error
        self.sent.append(job.attempt_id)
        if self.start_error:
            raise self.start_error
        return {"run": f"run-{job.attempt_id}"}

    def lookup(self, job):
        return Lookup(self.presence, {"run": f"run-{job.attempt_id}"})

    def observe(self, job):
        if job.spec.kind in self.results:
            return Observation(Progress.RESULT, self.results[job.spec.kind])
        return Observation(Progress.RUNNING)

    def withdraw(self, job):
        self.withdrawn.append(job.attempt_id)
        return "scripted"


class Base(unittest.TestCase):
    policy = Policy()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.now = NOW
        clock = lambda: self.now
        owner = new_token()
        self.hub = Hub.create(self.dir / "hub.db", "demo", "ana", "ana", owner,
                              policy=self.policy, clock=clock)
        self.addCleanup(self.hub.close)
        self.ana = self.hub.access(owner)
        self.planner = self.enroll(self.ana, "planner", "ana", "creator")
        self.checker = self.enroll(self.ana, "checker", "ana", "reviewer")
        self.laptop_port = FlakyPort(self.enroll(self.ana, "ana-laptop", "ana", "worker"))
        self.share("own", "ana-laptop")
        self.consent_path = self.dir / "consent.json"
        self.allow(consent.LocalShare("own", "demo", "handoff"))
        self.exchange = self.dir / "exchange"
        dropbox.create_exchange(self.exchange, thread_ref="thread-1", ready_until=NOW + 1000)
        self.clock = clock
        self.journal = None
        self.addCleanup(lambda: self.journal and self.journal.close())
        self.harness = DropboxHarness(self.exchange, clock=clock)
        self.runner = self.restart()

    def enroll(self, by, actor, principal, *roles):
        code, token = new_token(), new_token()
        by.enroll(actor, principal, roles, code)
        self.hub.join(code, token)
        return self.hub.access(token)

    def share(self, share_id, worker, consenter=None, **terms):
        self.ana.offer_share(share_id, worker, Terms(**terms))
        (consenter or self.ana).consent(share_id, Terms())

    def allow(self, *shares):
        consent.save(self.consent_path, consent.LocalConsent("ana", shares))

    def restart(self, harness=None):
        """A new process: only files survive."""
        if self.journal:
            self.journal.close()
        self.harness = harness or self.harness
        self.journal = Journal(self.dir / "runner.db", runner_id="ana-laptop", owner="ana",
                               clock=self.clock)
        self.runner = Runner(self.laptop_port, self.journal, self.consent_path,
                             {"handoff": self.harness}, project="demo", clock=self.clock)
        return self.runner

    def order(self, order_id="o1", kind="citation", inputs=None, **fields):
        spec = OrderSpec(kind, "Do it.", inputs=inputs or {"packet.txt": b"line 1\r\nline 2"},
                         **fields)
        self.planner.create_order(order_id, spec)
        return spec

    def only(self, state=None, order="o1"):
        found = [a for a in self.journal.attempts("demo") if a.order_id == order]
        self.assertEqual(len(found), 1, found)
        if state:
            self.assertEqual(found[0].state, state)
        return found[0]

    def answer(self, attempt_id, content):
        """SIMULATED worker."""
        pickup_id, _ = dropbox.pickup(self.exchange, attempt_id, worker="session-1")
        return dropbox.deliver(self.exchange, attempt_id, pickup_id=pickup_id, result=content)

    def hub_state(self, order="o1"):
        return self.planner.order(order).status

    def outbox(self):
        return sorted(p.name for p in (self.exchange / "outbox").iterdir())


class EndToEnd(Base):
    def test_citation_answer_reaches_the_creator_unchanged(self):
        spec = self.order(acceptance="Exact quote.")
        self.runner.tick()
        attempt = self.only("running")
        self.assertEqual(self.hub_state(), "working")
        pickup_id, seen = dropbox.pickup(self.exchange, attempt.attempt_id, worker="session-1",
                                         workdir=self.dir / "work")
        self.assertEqual(seen, spec)
        self.assertEqual((self.dir / "work" / "packet.txt").read_bytes(), b"line 1\r\nline 2")
        content = b'{"answer":"\xc3\xa9"}\r\n'
        dropbox.deliver(self.exchange, attempt.attempt_id, pickup_id=pickup_id, result=content)
        self.runner.tick()
        settled = self.only("settled")
        self.assertEqual((settled.refs["pickup_id"], settled.refs["thread_ref"]),
                         (pickup_id, "thread-1"))
        found = self.checker.submission(attempt.attempt_id).submission
        self.checker.review(attempt.attempt_id, 1, found.digest, "approved")
        self.assertEqual(self.planner.result("o1", 1).content, content)
        self.runner.tick()
        self.assertEqual(self.laptop_port.count("submit"), 1)

    def test_project_change_returns_a_patch_that_git_applies(self):
        before = {"config/a.txt": b"one\ntwo\n", "b.txt": b"keep\n"}
        self.order(kind="change", inputs=before)
        self.runner.tick()
        attempt = self.only("running")
        work = self.dir / "work"
        pickup_id, _ = dropbox.pickup(self.exchange, attempt.attempt_id, worker="s", workdir=work)
        git = lambda cwd, *args: subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@invalid",
             *args], cwd=cwd, check=True, capture_output=True).stdout
        git(work, "init", "-q")
        git(work, "add", "-A")
        git(work, "commit", "-qm", "snapshot")
        (work / "config" / "a.txt").write_bytes(b"one\nTWO\n")  # SIMULATED worker edit
        patch = git(work, "diff", "--binary", "--no-ext-diff")
        dropbox.deliver(self.exchange, attempt.attempt_id, pickup_id=pickup_id, result=patch)
        self.runner.tick()
        self.only("settled")
        delivered = self.checker.submission(attempt.attempt_id).content
        self.assertEqual(delivered, patch)
        clean = self.dir / "clean"
        for name, content in before.items():
            (clean / name).parent.mkdir(parents=True, exist_ok=True)
            (clean / name).write_bytes(content)
        git(clean, "init", "-q")
        (self.dir / "change.patch").write_bytes(delivered)
        git(clean, "apply", str(self.dir / "change.patch"))
        self.assertEqual((clean / "config" / "a.txt").read_bytes(), b"one\nTWO\n")
        # The supplied snapshot itself was never writable through the exchange.
        self.assertEqual((self.exchange / "outbox" / attempt.attempt_id / "files/config/a.txt")
                         .read_bytes(), b"one\ntwo\n")


    def test_over_the_loopback_transport(self):
        """REAL sockets, with the hub stopped and started on another port."""
        code, token = new_token(), new_token()
        self.ana.enroll("ana-tower", "ana", ("worker",), code)
        self.hub.join(code, token)
        self.ana.withdraw("own")
        self.share("tower", "ana-tower")
        self.allow(consent.LocalShare("tower", "demo", "handoff"))
        self.order()
        with serve(self.hub.access) as port:
            self.laptop_port = LoopbackClient(port, token)
            self.restart().tick()
        attempt = self.only("running")
        self.answer(attempt.attempt_id, b"\x00answer\r\n")
        self.assertEqual(self.runner.tick().hub, "unreachable")
        self.only("captured")
        with serve(self.hub.access) as port:
            self.laptop_port = LoopbackClient(port, token)
            self.restart().tick()
        self.only("settled")
        self.assertEqual(self.checker.submission(attempt.attempt_id).content, b"\x00answer\r\n")


class Documentation(unittest.TestCase):
    def test_example_in_the_docs(self):
        text = (ROOT / "docs" / "runner.md").read_text(encoding="utf-8")
        exec(compile(text.split("```python\n")[1].split("```")[0], "runner.md", "exec"), {})


class LostAnswers(Base):
    def test_claim_answer_lost(self):
        self.order()
        self.laptop_port.lose = {"claim": 1}
        self.assertEqual(list(self.runner.tick().held.values()), ["hub_unreachable:ConnectionResetError"])
        self.only("claiming")
        self.restart().tick()
        self.only("running")
        self.assertEqual(len(self.ana.attempts()), 1)

    def test_begin_answer_lost_sends_nothing_and_uses_a_new_attempt(self):
        self.order()
        self.laptop_port.lose = {"begin": 1}
        self.runner.tick()
        first = self.only("released")
        self.assertEqual(self.outbox(), [])
        self.restart().tick()
        states = {a.attempt_id: a.state for a in self.journal.attempts("demo")}
        self.assertEqual(sorted(states.values()), ["released", "running"])
        self.assertNotIn(first.attempt_id, self.outbox())
        self.assertEqual(len(self.outbox()), 1)

    def test_begin_refused_as_already_begun_is_not_reported_unsent(self):
        self.order()
        # SIMULATED second holder of the same attempt id, for example a copied journal.
        self.laptop_port.before["begin"] = lambda: self.laptop_port.port.begin(
            self.only().attempt_id)
        self.runner.tick()
        attempt = self.only("conflict")
        self.assertEqual(attempt.reason, "already_begun")
        # It stays visible for as long as the hub has it open, and nothing is taken instead.
        self.assertEqual(self.restart().tick().held, {attempt.attempt_id: "already_begun"})
        self.only("conflict")
        self.assertEqual(self.laptop_port.count("report"), 0)
        self.assertEqual(self.outbox(), [])

    def test_submit_answer_lost_settles_once(self):
        self.order(units=5)
        self.runner.tick()
        self.answer(self.only().attempt_id, b"answer")
        self.laptop_port.lose = {"submit": 1}
        self.runner.tick()
        self.only("submitting")
        self.ana.withdraw("own")  # the hub already has it, so withdrawal changes nothing
        self.restart().tick()
        self.assertTrue(self.only("settled").receipt_id)
        [seen] = self.ana.attempts()
        self.assertEqual((seen.state, seen.settled_units), ("submitted", 5))
        self.assertEqual(self.laptop_port.count("submit"), 1)

    def test_submit_request_lost_then_withdrawn_is_not_exported(self):
        self.order()
        self.runner.tick()
        self.answer(self.only().attempt_id, b"answer")
        self.laptop_port.drop = {"submit": 1}
        self.runner.tick()
        self.only("submitting")
        self.ana.withdraw("own")
        self.restart().tick()
        self.assertEqual(self.only("withheld").reason, "withdrawn")
        self.assertEqual(self.laptop_port.count("submit"), 1)
        self.assertEqual(self.hub_state(), "withheld")

    def test_receipt_for_other_bytes_is_not_a_settlement(self):
        self.order()
        self.runner.tick()
        self.answer(self.only().attempt_id, b"answer")
        submit = self.laptop_port.port.submit  # SIMULATED faulty hub answer
        self.laptop_port.submit = lambda *a, **k: replace(
            submit(*a, **k), result={"digest": sha256_hex(b"other")})
        self.runner.tick()
        self.assertEqual(self.only("conflict").reason, "receipt_mismatch")

    def test_broken_connection_on_submit_strands_nothing(self):
        self.order()
        self.runner.tick()
        self.answer(self.only().attempt_id, b"answer")
        self.laptop_port.submit = lambda *a, **k: (_ for _ in ()).throw(
            Invalid("bad_request", "SIMULATED truncated body"))
        self.runner.tick()
        self.assertIsNone(self.only("submitting").denied)
        del self.laptop_port.submit
        self.runner.tick()
        self.only("settled")

    def test_report_answer_lost_is_replayed_once(self):
        self.order()
        self.laptop_port.lose = {"report": 1}
        self.runner.tick()
        self.restart().tick()
        self.assertEqual(self.laptop_port.count("report"), 2)
        self.runner.tick()
        self.assertEqual(self.laptop_port.count("report"), 2)
        self.assertEqual(self.ana.attempts()[0].state, "running")


class CrashAndUncertainty(Base):
    def test_uncertain_send_is_reported_once_and_never_repeated(self):
        harness = ScriptedHarness()
        harness.start_error = TimeoutError("SIMULATED lost provider answer")
        self.order()
        self.restart(harness).tick()
        for _ in range(3):
            tick = self.restart(harness).tick()
        attempt = self.only("uncertain")
        self.assertEqual(tick.held, {attempt.attempt_id: "uncertain"})
        self.assertEqual(harness.sent, [attempt.attempt_id])
        self.assertEqual(self.laptop_port.count("report"), 1)
        self.assertEqual([e for e, _ in self.journal.events(attempt.attempt_id)].count("uncertain"),
                         1)
        self.assertEqual(self.hub_state(), "uncertain")
        # Later evidence reconciles the same attempt.
        harness.presence, harness.results = Presence.FOUND, {"citation": b"late answer"}
        self.runner.tick()
        self.only("settled")
        self.assertEqual(harness.sent, [attempt.attempt_id])

    def test_crash_before_the_harness_ran(self):
        self.order()
        self.harness.start = lambda job: (_ for _ in ()).throw(Crash())
        with self.assertRaises(Crash):
            self.runner.tick()
        self.restart(DropboxHarness(self.exchange, clock=self.clock)).tick()
        self.only("uncertain")  # no trace is not proof
        self.assertEqual(self.outbox(), [])

    def test_crash_while_staging_is_proven_unsent_and_offered_again(self):
        self.order()
        original, dropbox._publish = dropbox._publish, lambda staged, final: (
            original(staged, final) if "outbox" not in str(final) else (_ for _ in ()).throw(Crash()))
        self.addCleanup(setattr, dropbox, "_publish", original)
        with self.assertRaises(Crash):
            self.runner.tick()
        dropbox._publish = original
        self.restart().tick()
        self.assertEqual([a.state for a in self.journal.attempts("demo")], ["released", "running"])
        self.assertEqual(len(self.outbox()), 1)

    def test_killed_process_after_publishing(self):
        """REAL process killed between the effect and its journal record."""
        self.order()
        token = new_token()
        code = new_token()
        self.ana.enroll("ana-tower", "ana", ("worker",), code)
        self.hub.join(code, token)
        self.share("tower", "ana-tower")
        self.allow(consent.LocalShare("tower", "demo", "handoff"))
        script = f"""
import os, sys
sys.path.insert(0, {str(ROOT)!r})
from swarm import Hub
from swarm.dropbox_harness import DropboxHarness
from swarm.journal import Journal
from swarm.runner import Runner
clock = lambda: {NOW}
class Killed(DropboxHarness):
    def start(self, job):
        super().start(job)
        os._exit(9)
Runner(Hub({str(self.dir / 'hub.db')!r}, clock=clock).access({token!r}),
       Journal({str(self.dir / 'tower.db')!r}, runner_id="ana-tower", owner="ana", clock=clock),
       {str(self.consent_path)!r}, {{"handoff": Killed({str(self.exchange)!r}, clock=clock)}},
       project="demo", clock=clock).tick()
"""
        done = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 9, done.stderr)
        published = self.outbox()
        self.assertEqual(len(published), 1)
        with Journal(self.dir / "tower.db", runner_id="ana-tower", owner="ana") as journal:
            [attempt] = journal.attempts("demo")
            self.assertEqual(attempt.state, "sending")
            runner = Runner(self.hub.access(token), journal, self.consent_path,
                            {"handoff": self.harness}, project="demo", clock=self.clock)
            runner.tick()
            self.assertEqual(journal.get(attempt.attempt_id).state, "running")
            self.answer(attempt.attempt_id, b"answer")
            runner.tick()
            self.assertEqual(journal.get(attempt.attempt_id).state, "settled")
        self.assertEqual(self.outbox(), published)

    def test_every_crash_point_ends_with_one_send_and_one_settlement(self):
        """Crash after each journal step in turn, restart, and finish the order."""
        steps = ["claiming", "claimed", "beginning", "sending", "running", "captured",
                 "submitting", "settled"]
        for number, step in enumerate(steps):
            with self.subTest(step=step):
                order = f"crash-{number}"
                harness = ScriptedHarness()
                harness.results = {"citation": b"answer"}
                self.restart(harness)
                self.order(order)
                armed = [True]

                def crash_after(write):
                    def wrapped(*args, **kwargs):
                        attempt = write(*args, **kwargs)
                        if armed and attempt.state == step:
                            armed.clear()
                            raise Crash()
                        return attempt
                    return wrapped

                self.journal.intend = crash_after(self.journal.intend)
                self.journal.move = crash_after(self.journal.move)
                with self.assertRaises(Crash):
                    self.runner.tick()
                self.assertFalse(armed)
                if step == "sending":  # evidence says the send never happened
                    harness.presence = Presence.ABSENT
                self.restart(harness).tick()
                self.runner.tick()
                states = [a.state for a in self.journal.attempts("demo") if a.order_id == order]
                self.assertEqual(states.count("settled"), 1, states)
                self.assertEqual(len(harness.sent), 1)
                self.assertEqual(self.hub_state(order), "in_review")


class Permission(Base):
    def ready_result(self):
        self.order()
        self.runner.tick()
        attempt = self.only("running")
        self.answer(attempt.attempt_id, b"late")
        return attempt

    def test_withdrawn_share_strands_the_result_until_explicit_recovery(self):
        attempt = self.ready_result()
        self.ana.withdraw("own")
        self.runner.tick()
        held = self.only("withheld")
        self.assertEqual((held.result, held.denied), (b"late", "withdrawn"))
        self.assertEqual(self.laptop_port.count("submit"), 0)
        self.assertEqual(self.hub_state(), "withheld")
        self.restart().tick()
        self.only("withheld")
        self.share("again", "ana-laptop", max_attempts=0)
        self.ana.recover(attempt.attempt_id, "again")
        self.runner.tick()
        self.only("withheld")  # the hub's recovery alone is not this machine's consent
        self.allow(consent.LocalShare("own", "demo", "handoff"),
                   consent.LocalShare("again", "demo", "handoff", max_total=0))
        self.runner.tick()
        self.only("settled")
        self.assertEqual(self.outbox(), [attempt.attempt_id])

    def withdrawn_while_observing(self, ticks):
        """The hub would refuse the submit as well, but by then it would have the bytes."""
        harness = ScriptedHarness()
        self.order()
        self.restart(harness)
        for _ in range(ticks - 1):
            self.runner.tick()
        harness.results = {"citation": b"late"}
        observe = harness.observe

        def slow(job):
            self.ana.withdraw("own")  # after this tick asked the hub what is still allowed
            return observe(job)

        harness.observe = slow
        self.runner.tick()
        self.assertEqual(self.only("withheld").denied, "withdrawn")
        self.assertEqual(self.laptop_port.count("submit"), 0)
        self.assertEqual(self.hub_state(), "withheld")

    def test_withdrawal_late_in_the_first_tick_keeps_the_bytes_here(self):
        self.withdrawn_while_observing(ticks=1)

    def test_withdrawal_late_in_a_later_tick_keeps_the_bytes_here(self):
        self.withdrawn_while_observing(ticks=2)

    def test_each_result_is_checked_just_before_it_leaves(self):
        harness = ScriptedHarness()
        self.order("o1")
        self.order("o2")
        self.restart(harness).tick()
        harness.results = {"citation": b"answer"}
        submit = self.laptop_port.submit

        def then_withdraw(*args, **kwargs):
            receipt = submit(*args, **kwargs)
            self.ana.withdraw("own")
            return receipt

        self.laptop_port.submit = then_withdraw
        self.runner.tick()
        self.only("settled", "o1")
        self.assertEqual(self.only("withheld", "o2").denied, "withdrawn")
        self.assertEqual(self.laptop_port.count("submit"), 1)

    def test_expiry_at_the_hub_strands_the_result(self):
        self.ana.withdraw("own")
        self.share("brief", "ana-laptop", expires_at=NOW + 10)
        self.allow(consent.LocalShare("brief", "demo", "handoff"))
        self.ready_result()
        self.now += 10
        self.runner.tick()
        self.assertEqual(self.only("withheld").denied, "expired")
        self.assertEqual(self.laptop_port.count("submit"), 0)

    def test_local_revocation_is_permanent_for_the_attempt(self):
        self.ready_result()
        consent.revoke(self.consent_path, "ana", "demo", "own")
        self.runner.tick()
        self.assertEqual(self.only("withheld").denied, "local_share_revoked")
        self.allow(consent.LocalShare("own", "demo", "handoff"))
        self.runner.tick()
        self.only("withheld")
        self.assertEqual(self.laptop_port.count("submit"), 0)

    def test_local_expiry_strands_the_result(self):
        self.allow(consent.LocalShare("own", "demo", "handoff", expires_at=NOW + 5))
        self.ready_result()
        self.now += 5
        self.runner.tick()
        self.assertEqual(self.only("withheld").denied, "local_share_expired")

    def test_local_revocation_after_an_unanswered_submission_resends_nothing(self):
        self.ready_result()
        self.laptop_port.lose = {"submit": 1}
        self.runner.tick()
        consent.revoke(self.consent_path, "ana", "demo", "own")
        self.runner.tick()
        self.assertTrue(self.only("settled").receipt_id)
        self.assertEqual(self.laptop_port.count("submit"), 1)
        self.assertEqual(self.laptop_port.count("submission_receipt"), 1)
        self.assertEqual(self.hub_state(), "in_review")

    def test_withdrawal_before_pickup_stops_pickup(self):
        self.order()
        self.runner.tick()
        attempt = self.only("running")
        self.ana.withdraw("own")
        self.runner.tick()
        self.assertEqual(self.only("running").withdrawal, "withdrawn_before_pickup")
        self.assertEqual(dropbox.pending(self.exchange), [])
        with self.assertRaisesRegex(dropbox.ExchangeError, "withdrawn"):
            dropbox.pickup(self.exchange, attempt.attempt_id, worker="session-1")

    def test_consent_withdrawn_while_begin_was_in_flight(self):
        self.order()
        self.laptop_port.before["begin"] = lambda: consent.revoke(
            self.consent_path, "ana", "demo", "own")
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "local_share_revoked")
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.hub_state(), "open")

    def test_permit_that_expired_on_the_way_back_is_not_used(self):
        self.ana.withdraw("own")
        self.share("brief", "ana-laptop", expires_at=NOW + 10)
        self.allow(consent.LocalShare("brief", "demo", "handoff"))
        self.order()
        begin = self.laptop_port.port.begin

        def slow(attempt_id):
            permit = begin(attempt_id)
            self.now += 10
            return permit

        self.laptop_port.begin = slow
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "permit_expired")
        self.assertEqual(self.outbox(), [])

    def test_unreadable_consent_pauses_without_deciding(self):
        self.ready_result()
        good = self.consent_path.read_bytes()
        self.consent_path.write_bytes(b"{")
        self.assertEqual(list(self.runner.tick().held.values()), ["local_consent_unreadable"])
        self.assertIsNone(self.only("captured").denied)
        self.consent_path.write_bytes(good)
        self.runner.tick()
        self.only("settled")

    def test_no_consent_file_means_no_work(self):
        self.consent_path.unlink()
        self.order()
        self.assertEqual(self.runner.tick().skipped, {"o1": "local_share_missing"})
        self.assertEqual(self.journal.attempts("demo"), [])

    def test_optional_local_limits(self):
        for limits, code in [({"kinds": ("other",)}, "local_kind_not_shared"),
                             ({"max_total": 0}, "local_total_reached"),
                             ({"max_open": 0}, "local_busy"),
                             ({"expires_at": NOW}, "local_share_expired")]:
            with self.subTest(code):
                self.allow(consent.LocalShare("own", "demo", "handoff", **limits))
                self.order(code)
                self.assertEqual(self.runner.tick().skipped[code], code)
        self.assertEqual(self.outbox(), [])

    def test_input_names_are_only_data_to_the_runner(self):
        """What a name may do to a file system is for the harness that writes files."""
        names = {"../../a": b"x", "nul": b"y", "C:\\b": b"z"}
        spec = self.order(inputs=names)
        harness = ScriptedHarness()
        harness.results = {"citation": b"answer"}
        started, start = [], harness.start
        harness.start = lambda job: started.append(job.spec) or start(job)
        self.restart(harness).tick()
        self.only("settled")
        self.assertEqual(started, [spec])

    def test_two_orders_do_not_block_each_other(self):
        self.order("o1", kind="first")
        self.order("o2", kind="second")
        harness = ScriptedHarness()
        harness.results = {"second": b"fine"}
        self.restart(harness).tick()
        self.only("running", "o1")
        self.only("settled", "o2")


class SharedWork(Base):
    """Another person's order offered to this owner's machine."""

    def setUp(self):
        super().setUp()
        self.ben = self.enroll(self.ana, "ben", "ben", "participant")
        self.ben_port = FlakyPort(self.enroll(self.ben, "ben-laptop", "ben", "worker"))
        self.share("s-ben", "ben-laptop", self.ben)
        self.ben_consent = self.dir / "ben.json"
        consent.save(self.ben_consent, consent.LocalConsent("ben", (
            consent.LocalShare("s-ben", "demo", "handoff"),)))
        self.ben_journal = Journal(self.dir / "ben.db", runner_id="ben-laptop", owner="ben",
                                   clock=self.clock)
        self.addCleanup(self.ben_journal.close)

    def ben_runner(self, harness, port=None):
        return Runner(port or self.ben_port, self.ben_journal, self.ben_consent,
                      {"handoff": harness}, project="demo", clock=self.clock)

    def test_a_folder_handoff_never_takes_another_persons_work(self):
        self.order()
        tick = self.ben_runner(self.harness).tick()
        self.assertEqual(tick.skipped, {"o1": "unconfined_cross_owner"})
        self.assertEqual(self.ben_port.count("claim"), 0)

    def test_no_local_setting_waives_confinement(self):
        body = self.ben_consent.read_text().replace(
            '"revoked": false', '"revoked": false, "allow_unconfined_exchange": true')
        self.ben_consent.write_text(body)
        with self.assertRaises(consent.ConsentUnreadable):
            consent.load(self.ben_consent, "ben")

    def test_missing_or_foreign_identity_fails_closed(self):
        self.order()
        [offer] = self.ben_port.port.offers()
        confined = ScriptedHarness(confined=EXCHANGE_CAPABILITIES)
        fields = {n: getattr(offer, n) for n in offer.__slots__}
        for change, code in [({"project_id": "other"}, "wrong_project"),
                             ({"worker_principal": "ana"}, "wrong_worker_principal"),
                             ({"requester_principal": ""}, "offer_identity_missing"),
                             ({"requester_principal": None}, "offer_identity_missing")]:
            with self.subTest(code):
                port = FlakyPort(self.ben_port.port)
                port.offers = lambda: (SimpleNamespace(**{**fields, **change}),)
                self.assertEqual(self.ben_runner(confined, port).tick().skipped, {"o1": code})
        port.offers = lambda: (SimpleNamespace(
            **{k: v for k, v in fields.items() if k != "requester_principal"}),)
        self.assertEqual(self.ben_runner(confined, port).tick().skipped,
                         {"o1": "offer_identity_missing"})

    def test_deciding_scenario(self):
        """Two owners, two orders. Ben's send becomes uncertain, only Ben's permission
        ends, Ana's order finishes, and Ben reconnects to one unresolved attempt.
        SIMULATED: Ben's harness claims enforced confinement."""
        self.order("for-ana", kind="first")
        self.runner.tick()
        self.order("for-ben", kind="second")
        ben = ScriptedHarness(confined=EXCHANGE_CAPABILITIES)
        ben.start_error = ConnectionResetError("SIMULATED")
        self.ben_port.drop = {"report": 99}  # disconnected right after the possible send
        self.ben_runner(ben).tick()
        self.ana.withdraw("s-ben")
        self.answer(self.only("running", "for-ana").attempt_id, b"ana's answer")
        self.runner.tick()
        self.only("settled", "for-ana")
        self.order("later", kind="third")
        self.ben_port.drop = {}
        ben.presence, ben.results = Presence.FOUND, {"second": b"ben's late answer"}
        for _ in range(2):
            self.ben_runner(ben).tick()
        [attempt] = self.ben_journal.attempts("demo")
        self.assertEqual((attempt.state, attempt.result), ("withheld", b"ben's late answer"))
        self.assertEqual(ben.sent, [attempt.attempt_id])
        self.assertEqual(self.ben_port.count("submit"), 0)
        self.assertEqual(self.hub_state("for-ben"), "withheld")
        self.assertEqual(self.hub_state("later"), "open")
        self.assertEqual(self.hub_state("for-ana"), "in_review")


class Readiness_(Base):
    def test_a_permit_missing_a_required_capability_cannot_start_work(self):
        terms = Terms(capabilities=("web",))
        self.ana.offer_share("tools", "ana-laptop", terms)
        self.ana.consent("tools", terms)
        self.allow(consent.LocalShare("tools", "demo", "handoff"))
        self.order(needs=("web",))
        self.restart(DropboxHarness(self.exchange, extra_capabilities=["web"], clock=self.clock))
        begin = self.laptop_port.begin
        self.laptop_port.begin = lambda attempt: replace(begin(attempt), capabilities=frozenset())
        self.runner.tick()
        self.assertEqual(self.only("released").reason, "permit_mismatch")
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.hub_state(), "open")

    def test_present_but_not_ready_takes_no_work(self):
        self.order()
        self.now = NOW + 1000  # the process is alive; the owner's thread attestation lapsed
        self.assertEqual(self.runner.tick().skipped, {"o1": "harness_not_ready"})
        dropbox.renew(self.exchange, ready_until=self.now + 10)
        self.runner.tick()
        self.only("running")

    def test_unavailable_capability(self):
        self.ana.withdraw("own")
        self.share("web", "ana-laptop")
        self.ana.withdraw("web")
        self.ana.offer_share("tools", "ana-laptop", Terms(capabilities=("web",)))
        self.ana.consent("tools", Terms(capabilities=("web",)))
        self.allow(consent.LocalShare("tools", "demo", "handoff"))
        self.order(needs=("web",))
        self.assertEqual(self.runner.tick().skipped, {"o1": "capability_unavailable"})
        self.restart(DropboxHarness(self.exchange, extra_capabilities=["web"], clock=self.clock))
        self.runner.tick()
        self.only("running")

    def test_adapter_missing_after_restart_holds_the_attempt(self):
        self.order()
        self.runner.tick()
        attempt = self.only("running")
        runner = Runner(self.laptop_port, self.journal, self.consent_path, {}, project="demo",
                        clock=self.clock)
        self.assertEqual(runner.tick().held, {attempt.attempt_id: "harness_not_configured"})
        self.only("running")


class HubPosition(Base):
    def test_restored_hub_stops_everything_until_cleared(self):
        self.order()
        self.runner.tick()
        self.runner.tick()
        self.assertGreater(self.journal.cursor("demo"), 0)
        self.journal.save_cursor("demo", 10_000)  # SIMULATED: the hub went back in time
        with self.assertRaises(OperatorRequired):
            self.runner.tick()
        calls = len(self.laptop_port.calls)
        with self.assertRaises(OperatorRequired):
            self.restart().tick()
        self.assertEqual(len(self.laptop_port.calls), calls)
        self.journal.clear_halt("demo", cursor=0)
        self.runner.tick()

    def test_unrecognised_login_decides_nothing(self):
        self.order()
        self.runner.tick()
        self.answer(self.only().attempt_id, b"answer")
        port, self.laptop_port.port = self.laptop_port.port, SimpleNamespace(
            resume=lambda *a: (_ for _ in ()).throw(Denied("unauthenticated")))
        self.assertEqual(self.runner.tick().hub, "unauthenticated")
        self.assertIsNone(self.only("captured").denied)
        self.laptop_port.port = port
        self.runner.tick()
        self.only("settled")

    def test_attempt_unknown_to_this_journal_is_only_surfaced(self):
        spec = self.order()
        self.laptop_port.port.claim("lost-journal", "o1", 1, spec.digest, "own")
        self.assertEqual(self.runner.tick().unknown, ["lost-journal"])
        self.assertEqual(self.ana.attempts()[0].state, "claimed")


class JournalRules(Base):
    def test_second_process_cannot_open_a_live_journal(self):
        script = (f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
                  "from swarm.journal import Journal, JournalBusy\n"
                  "try: Journal(sys.argv[1], runner_id='ana-laptop', owner='ana')\n"
                  "except JournalBusy: sys.exit(7)")
        run = lambda: subprocess.run([sys.executable, "-c", script, str(self.dir / "runner.db")],
                                     timeout=60).returncode
        self.assertEqual(run(), 7)
        with self.assertRaises(JournalBusy):
            Journal(self.dir / "runner.db", runner_id="ana-laptop", owner="ana")
        self.journal.close()
        self.assertEqual(run(), 0)

    def test_two_journals_for_one_worker_cannot_both_send(self):
        self.order()
        with Journal(self.dir / "copy.db", runner_id="ana-laptop", owner="ana") as other:
            harness = ScriptedHarness()
            first = Runner(self.laptop_port, other, self.consent_path, {"handoff": harness},
                           project="demo", clock=self.clock)
            stale = self.laptop_port.port.offers()
            first.tick()
            self.laptop_port.offers = lambda: stale
            self.restart(harness).tick()
            self.assertEqual(self.only("refused").reason, "already_claimed")
            self.assertEqual(len(harness.sent), 1)

    def test_wrong_owner_or_step(self):
        self.order()
        self.runner.tick()
        attempt = self.only("running")
        self.journal.move(attempt, "failed")
        with self.assertRaises(StaleTransition):
            self.journal.move(attempt, "captured", result=b"")
        with self.assertRaises(StaleTransition):
            self.journal.move(replace(attempt, state="failed"), "sending")
        self.journal.close()
        with self.assertRaises(JournalMismatch):
            Journal(self.dir / "runner.db", runner_id="ana-laptop", owner="ben")

    def test_consent_file_is_strict(self):
        good = self.consent_path.read_text()
        for bad in (good.replace('"ana"', '"ben"'), good.replace('null', '"soon"', 1),
                    good.replace('"revoked": false', '"revoked": 0'),
                    good.replace('"harness": "handoff"', '"harness": ""'), "[]", ""):
            self.consent_path.write_text(bad)
            with self.subTest(bad), self.assertRaises(consent.ConsentUnreadable):
                consent.load(self.consent_path, "ana")


if __name__ == "__main__":
    unittest.main()
