"""Two people's workers in one project, each with a different harness.

Ana owns the project and works through her own folder handoff. Ben is a separate
person who consented to share one narrow harness. Cara reviews.

REAL: the hub and its file, 127.0.0.1 sockets, both runners and journals, both
harnesses, the manifest itself, and Ben's process where a test says "process".
INJECTED: which answer is lost and when a process dies.
SIMULATED: the clock, the people, and the answer in Ana's thread.
No model runs anywhere, so nothing here shows cross-owner inference.
"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from swarm import (Conflict, Denied, Hub, NotFound, OrderSpec, Policy, Terms, new_id, new_token,
                   sha256_hex)
from swarm import dropbox_harness as dropbox
from swarm import local_consent as consent
from swarm.dropbox_harness import DropboxHarness
from swarm.journal import Journal
from swarm.loopback import AnswerLost, LoopbackClient, serve
from swarm.manifest_harness import ManifestHarness, manifest
from swarm.runner import Runner

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_000_000.0
MINUTE, HOUR = 60, 3600
PACKET = {"data/one.bin": b"BEN-PACKET\x00\xff", "two.txt": b"two\r\n"}
OWN_PACKET = {"notes.txt": b"ANA-PRIVATE-NOTES"}


class Log:
    """What really happened, across every process of one worker."""

    def __init__(self, path):
        self.path = Path(path)

    def add(self, what):
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(what + "\n")

    def counts(self):
        lines = self.path.read_text(encoding="utf-8").split("\n") if self.path.exists() else []
        return dict(Counter(line for line in lines if line))


class Client(LoopbackClient):
    """The real transport. `lose` INJECTS lost answers, after the hub has acted.
    `drop` INJECTS requests that never reach it, though the runner cannot tell."""

    def __init__(self, port, token, log):
        super().__init__(port, token)
        self.log, self.lose, self.drop = log, set(), set()

    def _call(self, name, args):
        self.log.add(f"report {args['outcome']}" if name == "report" else name)
        if name in self.drop:
            self.drop.remove(name)
            raise AnswerLost("injected")
        answer = super()._call(name, args)
        if name in self.lose:
            self.lose.remove(name)
            raise AnswerLost("injected")
        return answer


class Faulty(ManifestHarness):
    """The real harness. `after_effect` INJECTS what happens before `start` can answer."""

    def __init__(self, log, after_effect=None, **options):
        super().__init__(**options)
        self.log, self.after_effect = log, after_effect

    def start(self, job):
        self.log.add("start")
        refs = super().start(job)
        self.log.add("effect")
        if self.after_effect:
            self.after_effect()
        return refs


def ben_process():
    """One whole life of Ben's runner: open, reconnect, tick once, then exit or die."""
    setup = json.loads(sys.stdin.readline())
    log, clock = Log(setup["log"]), lambda: setup["now"]

    def die():
        print("in flight", flush=True)
        sys.stdin.readline()
        os._exit(9)

    with Journal(setup["journal"], runner_id="ben-laptop", owner="ben", clock=clock) as journal:
        tick = Runner(Client(setup["port"], setup["token"], log), journal, setup["consent"],
                      {"manifest": Faulty(log, die if setup["die"] else None)},
                      project="demo", clock=clock).tick()
        print(json.dumps({"held": tick.held, "skipped": tick.skipped, "hub": tick.hub,
                          "pid": os.getpid()}))


class World(unittest.TestCase):
    policy = Policy(separate_principals=True)

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = NOW
        self.clock = lambda: self.now
        self.tokens = {"ana": new_token()}
        self.hub = Hub.create(self.dir / "hub.db", "demo", "ana", "ana", self.tokens["ana"],
                              policy=self.policy, clock=self.clock)
        self.connection = None
        self.connect()
        self.addCleanup(self.disconnect)
        self.enroll("ana", "planner", "ana", "creator")
        self.enroll("ana", "ana-laptop", "ana", "worker")
        self.enroll("ana", "cara", "cara", "reviewer")
        self.enroll("ana", "ben", "ben", "participant")
        self.enroll("ben", "ben-laptop", "ben", "worker")
        self.share("s-ana", "ana-laptop", "ana", "citation")
        self.share("s-ben", "ben-laptop", "ben", "manifest")
        self.allow("ana", consent.LocalShare("s-ana", "demo", "handoff", kinds=("citation",)))
        self.allow("ben", consent.LocalShare("s-ben", "demo", "manifest", kinds=("manifest",)))
        self.exchange = self.dir / "exchange"
        dropbox.create_exchange(self.exchange, thread_ref="ana-thread", ready_until=NOW + 24 * HOUR)
        self.logs = {who: Log(self.dir / f"{who}.log") for who in ("ana", "ben")}

    # The hub

    def connect(self):
        """Open the project file again and listen on a new port."""
        self.disconnect()
        self.hub = Hub(self.dir / "hub.db", clock=self.clock)
        self.connection = serve(self.hub.access)
        self.port = self.connection.__enter__()

    def disconnect(self):
        if self.connection:
            self.connection.__exit__(None, None, None)
            self.connection = None
        self.hub.close()

    def as_(self, actor):
        return self.hub.access(self.tokens[actor])

    def enroll(self, by, actor, principal, *roles):
        code, self.tokens[actor] = new_token(), new_token()
        self.as_(by).enroll(actor, principal, roles, code)
        self.hub.join(code, self.tokens[actor])

    def share(self, share_id, worker, consenter, kind, **terms):
        self.as_("ana").offer_share(share_id, worker, Terms(kinds=(kind,), **terms))
        self.as_(consenter).consent(share_id, Terms(kinds=(kind,)))

    def order(self, order_id, kind, inputs, **fields):
        spec = OrderSpec(kind, "Do it.", inputs=inputs, **fields)
        self.as_("planner").create_order(order_id, spec)
        return spec

    def two_orders(self):
        self.order("own", "citation", OWN_PACKET, units=3)
        return self.order("shared", "manifest", PACKET, units=5)

    def status(self, order_id):
        return self.as_("planner").order(order_id).status

    def rows(self, sql, *args):
        """Straight from the hub's file, past every interface."""
        uri = f"{(self.dir / 'hub.db').as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def recorded(self, order_id):
        """(attempts, settlements, submissions, reviews) the hub holds for one order."""
        count = lambda table: self.rows(
            f"SELECT COUNT(*) FROM {table} t JOIN attempts a ON a.id = t.attempt_id"
            " WHERE a.order_id = ?", order_id)[0][0]
        attempts = self.rows("SELECT COUNT(*) FROM attempts WHERE order_id = ?", order_id)[0][0]
        return (attempts, *map(count, ("settlements", "submissions", "reviews")))

    def receipts(self, actor):
        return dict(self.rows(
            "SELECT op, COUNT(*) FROM receipts WHERE actor = ? GROUP BY op", actor))

    def hub_events(self, attempt_id):
        return [kind for kind, data in self.rows("SELECT kind, data FROM events ORDER BY seq")
                if json.loads(data).get("attempt_id") == attempt_id]

    # The two machines

    def allow(self, who, *shares):
        consent.save(self.dir / f"{who}.json", consent.LocalConsent(who, shares))

    def machine(self, who, harnesses, lose=(), drop=()):
        """A new life of one runner in this process: only files survive the last one."""
        client = Client(self.port, self.tokens[f"{who}-laptop"], self.logs[who])
        client.lose, client.drop = set(lose), set(drop)
        journal = Journal(self.dir / f"{who}.db", runner_id=f"{who}-laptop", owner=who,
                          clock=self.clock)
        return journal, Runner(client, journal, self.dir / f"{who}.json", harnesses,
                               project="demo", clock=self.clock)

    def ana(self):
        journal, runner = self.machine(
            "ana", {"handoff": DropboxHarness(self.exchange, clock=self.clock)})
        with journal:
            return runner.tick()

    def ben(self, after_effect=None, harness=None, ticks=1, **options):
        harness = harness or Faulty(self.logs["ben"], after_effect)
        journal, runner = self.machine("ben", {"manifest": harness}, **options)
        with journal:
            for _ in range(ticks):
                tick = runner.tick()
            return tick

    def start_ben(self, die=False, port=None):
        """A REAL process."""
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", "import test_mixed_owners as t; t.ben_process()"],
            cwd=ROOT, env={**os.environ, "PYTHONPATH": os.pathsep.join(
                (str(ROOT), str(ROOT / "tests")))},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.reap, child)
        child.stdin.write(json.dumps({
            "log": str(self.logs["ben"].path), "journal": str(self.dir / "ben.db"),
            "consent": str(self.dir / "ben.json"), "now": self.now, "die": die,
            "port": port or self.port, "token": self.tokens["ben-laptop"]}) + "\n")
        child.stdin.flush()
        return child

    @staticmethod
    def reap(child):
        child.kill()
        child.wait()
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()

    def kill_ben_in_flight(self, meanwhile=lambda: None):
        """Die after the effect, before `start` can answer or anything is journaled."""
        child = self.start_ben(die=True)
        self.assertEqual(child.stdout.readline().strip(), "in flight")
        meanwhile()
        child.communicate("die\n", timeout=60)
        self.assertEqual(child.returncode, 9)

    def ben_life(self, **options):
        out, err = self.start_ben(**options).communicate(timeout=60)
        self.assertEqual(err, "")
        return json.loads(out)

    def journal(self, who):
        with Journal(self.dir / f"{who}.db", runner_id=f"{who}-laptop", owner=who) as journal:
            return journal.attempts("demo")

    def only(self, who, state):
        [attempt] = self.journal(who)
        self.assertEqual(attempt.state, state, attempt)
        return attempt

    def ana_thread_answers(self, content):
        """SIMULATED worker in Ana's existing thread."""
        [attempt_id] = dropbox.pending(self.exchange)
        pickup_id, _ = dropbox.pickup(self.exchange, attempt_id, worker="session-1")
        dropbox.deliver(self.exchange, attempt_id, pickup_id=pickup_id, result=content)
        return attempt_id

    def approve(self, attempt_id):
        found = self.as_("cara").submission(attempt_id).submission
        self.as_("cara").review(attempt_id, found.revision, found.digest, "approved")
        return found

    def refused(self, error, code, call, *args):
        with self.assertRaises(error) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)


class Deciding(World):
    def test_lost_start_disconnect_withdrawal_and_reconnects(self):
        """REAL process killed after the effect, before it could answer or journal."""
        shared = self.two_orders()
        ben, ana = self.logs["ben"], self.logs["ana"]
        running = {}

        def both_under_way():
            self.ana()
            running.update({a.order_id: a for a in self.as_("ana").attempts()})

        self.kill_ben_in_flight(both_under_way)
        self.assertEqual({o: (a.state, a.worker) for o, a in running.items()},
                         {"shared": ("started", "ben-laptop"), "own": ("running", "ana-laptop")})
        attempt_id = running["shared"].attempt_id
        self.assertEqual(ben.counts(), {"resume": 1, "offers": 1, "claim": 1, "brief": 1,
                                        "begin": 1, "start": 1, "effect": 1})
        self.only("ben", "sending")

        # Ben's machine comes back without a connection.
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))  # bound but not listening
            offline = self.ben_life(port=closed.getsockname()[1])
        self.assertTrue(offline["hub"])
        self.assertEqual(offline["held"], {attempt_id: "uncertain"})
        self.assertEqual(self.status("shared"), "working")  # the hub guesses nothing

        # Ben withdraws only his own share. Ana's work finishes and is read back.
        withdrawn = self.as_("ben").withdraw("s-ben")
        self.assertEqual(withdrawn.result["unresolved"], [attempt_id])
        answer = b'{"quote": "\xc3\xa9"}\r\n'
        own = self.ana_thread_answers(answer)
        self.ana()
        self.assertEqual(self.approve(own).worker, "ana-laptop")
        result = self.as_("planner").result("own", 1)
        self.assertEqual((result.content, result.attempt_id), (answer, own))

        # A later order must not reach Ben, however often he returns.
        self.order("later", "manifest", {"a": b"new"})
        lives = []
        for _ in range(4):
            self.connect()
            lives.append(self.ben_life())
            self.ana()
        self.assertEqual(len({life["pid"] for life in lives}), 4)
        for life in lives:
            self.assertEqual((life["held"], life["skipped"], life["hub"]),
                             ({attempt_id: "withdrawn"}, {}, None))

        # One persistent uncertain attempt, on both sides.
        kept = self.only("ben", "uncertain")
        self.assertEqual((kept.attempt_id, kept.denied, kept.withdrawal, kept.result),
                         (attempt_id, "withdrawn", "unknown_if_computed", None))
        with Journal(self.dir / "ben.db", runner_id="ben-laptop", owner="ben") as journal:
            self.assertEqual([event for event, _ in journal.events(attempt_id)],
                             ["claiming", "claimed", "beginning", "sending", "uncertain",
                              "denied", "withdrawal"])
        self.assertEqual(self.hub_events(attempt_id),
                         ["attempt.claimed", "attempt.begun", "attempt.uncertain"])
        [seen] = self.as_("ben").attempts()
        self.assertEqual((seen.attempt_id, seen.state, seen.settled, seen.blocked),
                         (attempt_id, "uncertain", False, "withdrawn"))
        self.assertEqual({o: self.status(o) for o in ("own", "shared", "later")},
                         {"own": "approved", "shared": "uncertain", "later": "open"})

        # Exact counts over Ben's six processes, Ana's six ticks and the hub's own file.
        self.assertEqual(ben.counts(), {
            "resume": 6, "offers": 5, "claim": 1, "brief": 1, "begin": 1, "start": 1, "effect": 1,
            "report uncertain": 1})
        self.assertEqual({k: v for k, v in ana.counts().items() if k not in ("resume", "offers")},
                         {"claim": 1, "brief": 1, "begin": 1, "report sent": 1, "submit": 1})
        self.assertEqual(self.receipts("ben-laptop"), {"claim": 1, "report": 1})
        self.assertEqual(self.receipts("ana-laptop"), {"claim": 1, "report": 1, "submit": 1})
        self.assertEqual(self.receipts("cara"), {"review": 1})
        self.assertEqual(self.recorded("shared"), (1, 0, 0, 0))
        self.assertEqual(self.recorded("own"), (1, 1, 1, 1))
        self.assertEqual(self.recorded("later"), (0, 0, 0, 0))
        self.assertEqual(sorted(os.listdir(self.exchange / "outbox")), [own])

        # Nobody can turn the doubt into a second send, a review or a result.
        laptop, cara = self.as_("ben-laptop"), self.as_("cara")
        self.refused(Denied, "already_begun", laptop.begin, attempt_id)
        self.refused(Denied, "withdrawn", laptop.claim, new_id(), "shared", 1, shared.digest,
                     "s-ben")
        self.share("s-ana-2", "ana-laptop", "ana", "manifest")
        self.refused(Conflict, "already_claimed", self.as_("ana-laptop").claim, new_id(), "shared",
                     1, shared.digest, "s-ana-2")
        self.refused(NotFound, "submission", cara.review, attempt_id, 1, result.digest, "approved")
        self.assertEqual(cara.review_queue(), ())
        self.refused(Conflict, "not_approved", self.as_("planner").result, "shared", 1)
        self.check_disclosure(own)

    def check_disclosure(self, own):
        """Each side saw its own packet and nothing of the other's."""
        ben, laptop = self.as_("ben"), self.as_("ben-laptop")
        self.assertEqual((ben.orders(), laptop.offers()), ((), ()))
        self.assertEqual([s.share_id for s in ben.shares()], ["s-ben"])
        for actor in (ben, laptop):
            self.refused(NotFound, "order", actor.order, "own")
            self.refused(NotFound, "order", actor.brief, "own", 1)
            self.refused(NotFound, "order", actor.result, "own", 1)
            self.refused(NotFound, "order", actor.brief, "later", 1)
            events = json.dumps([dict(e.data) for e in actor.events().events])
            for hidden in (own, '"own"', '"later"', "s-ana"):
                self.assertNotIn(hidden, events)
        self.refused(Denied, "withdrawn", laptop.brief, "shared", 1)
        self.refused(NotFound, "order", self.as_("ana-laptop").brief, "shared", 1)
        self.assertEqual({a.order_id for a in self.journal("ben")}, {"shared"})
        self.assertEqual({a.order_id for a in self.journal("ana")}, {"own"})
        ana_files = b"".join(p.read_bytes() for p in self.exchange.rglob("*") if p.is_file())
        self.assertIn(b"ANA-PRIVATE", ana_files)
        self.assertNotIn(b"BEN-PACKET", ana_files)

    def test_both_harnesses_start_at_the_same_moment(self):
        """Neither `start` can answer until the other has also taken effect."""
        shared = self.two_orders()
        meet, failures = threading.Barrier(2, timeout=30), []

        class Handoff(DropboxHarness):
            def start(self, job):
                refs = super().start(job)
                meet.wait()
                return refs

        def run(who, harnesses):
            try:
                journal, runner = self.machine(who, harnesses)
                with journal:
                    runner.tick()
            except BaseException as error:
                failures.append(error)
                meet.abort()

        threads = [threading.Thread(target=run, args=args) for args in (
            ("ana", {"handoff": Handoff(self.exchange, clock=self.clock)}),
            ("ben", {"manifest": Faulty(self.logs["ben"], meet.wait)}))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((failures, meet.broken), ([], False))
        self.ana_thread_answers(b"answer")
        self.ana()
        for who, order, content in (("ana", "own", b"answer"),
                                    ("ben", "shared", manifest(shared))):
            attempt = self.only(who, "settled")
            self.approve(attempt.attempt_id)
            self.assertEqual(self.as_("planner").result(order, 1).content, content)
            self.assertEqual(self.recorded(order), (1, 1, 1, 1))
        self.assertEqual({a.order_id: a.settled_units for a in self.as_("ana").attempts()},
                         {"own": 3, "shared": 5})


def lost():
    raise ConnectionResetError("INJECTED: the start answer was lost")


class Recovery(World):
    def test_lost_start_answer_is_found_while_the_process_lives(self):
        shared = self.two_orders()
        self.ben(lost)
        attempt = self.only("ben", "settled")
        self.assertEqual(attempt.result, manifest(shared))
        self.assertTrue(attempt.refs["run"] and attempt.receipt_id)
        log = self.logs["ben"].counts()
        self.assertEqual((log["start"], log["effect"], log["begin"], log["submit"]), (1, 1, 1, 1))
        self.assertNotIn("report uncertain", log)
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))

    def test_lost_submit_answer_is_settled_by_one_receipt_read(self):
        """A new process asks for the receipt. The result is not sent again."""
        shared = self.two_orders()
        [held] = self.ben(lose={"submit"}).held.values()
        self.assertEqual(held.split(":")[0], "hub_unreachable")
        self.only("ben", "submitting")
        self.assertEqual(self.status("shared"), "in_review")
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))
        self.assertNotIn("submission_receipt", self.logs["ben"].counts())
        for _ in range(3):
            self.assertEqual(self.ben_life()["held"], {})
        attempt = self.only("ben", "settled")
        log = self.logs["ben"].counts()
        self.assertEqual({k: v for k, v in log.items() if k not in ("resume", "offers")},
                         {"claim": 1, "brief": 1, "begin": 1, "start": 1, "effect": 1,
                          "report sent": 1, "submit": 1, "submission_receipt": 1})
        self.assertEqual(self.receipts("ben-laptop"), {"claim": 1, "report": 1, "submit": 1})
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))
        # It is the original receipt, and only the worker that submitted can read it.
        original = self.as_("ben-laptop").submission_receipt(attempt.attempt_id)
        self.assertEqual((original.op, original.subject, original.result["digest"]),
                         ("submit", attempt.attempt_id, sha256_hex(manifest(shared))))
        self.assertEqual(attempt.receipt_id, str(original.receipt_id))
        for actor in ("ana-laptop", "ana", "ben", "cara"):
            self.refused(NotFound, "receipt", self.as_(actor).submission_receipt,
                         attempt.attempt_id)
        self.approve(attempt.attempt_id)
        self.assertEqual(self.as_("planner").result("shared", 1).content, manifest(shared))

    def test_submit_that_never_arrived_is_still_delivered_once(self):
        """The same lost answer to the runner, but the hub has no receipt to give."""
        shared = self.two_orders()
        self.ben(drop={"submit"})
        attempt = self.only("ben", "submitting")
        self.assertEqual(self.recorded("shared"), (1, 0, 0, 0))
        self.refused(NotFound, "receipt", self.as_("ben-laptop").submission_receipt,
                     attempt.attempt_id)
        for _ in range(3):
            self.ben_life()
        self.only("ben", "settled")
        log = self.logs["ben"].counts()
        self.assertEqual((log["begin"], log["effect"], log["submit"]), (1, 1, 2))
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))
        self.approve(attempt.attempt_id)
        self.assertEqual(self.as_("planner").result("shared", 1).content, manifest(shared))

    def test_withdrawal_after_a_lost_submit_answer_sends_nothing_again(self):
        self.two_orders()
        self.ben(lose={"submit"})
        self.as_("ben").withdraw("s-ben")
        for _ in range(3):
            self.ben_life()
        log = self.logs["ben"].counts()
        self.assertEqual((log["begin"], log["effect"], log["submit"]), (1, 1, 1))
        self.assertEqual(self.receipts("ben-laptop"), {"claim": 1, "report": 1, "submit": 1})
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))

    def test_known_result_outlives_withdrawal_but_leaves_only_by_recovery(self):
        shared = self.two_orders()
        self.ben(lambda: self.as_("ben").withdraw("s-ben"))
        held = self.only("ben", "withheld")
        self.assertEqual((held.result, held.denied), (manifest(shared), "withdrawn"))
        self.assertEqual(self.status("shared"), "withheld")
        self.assertEqual(self.recorded("shared"), (1, 1, 0, 0))
        self.share("s-late", "ben-laptop", "ben", "manifest", max_attempts=0)
        self.as_("ana").recover(held.attempt_id, "s-late")
        self.ben_life()
        self.only("ben", "withheld")  # Ben's own machine has not agreed yet
        self.assertNotIn("submit", self.logs["ben"].counts())
        self.allow("ben", consent.LocalShare("s-late", "demo", "manifest", max_total=0))
        self.ben_life()
        self.only("ben", "settled")
        log = self.logs["ben"].counts()
        self.assertEqual((log["effect"], log["begin"], log["submit"]), (1, 1, 1))
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 0))

    def test_recovery_share_never_repeats_an_uncertain_send(self):
        """After a 45 minute sleep, and again on day two."""
        self.two_orders()
        self.kill_ben_in_flight()
        self.ben_life()
        attempt = self.only("ben", "uncertain")
        self.as_("ben").withdraw("s-ben")
        self.share("s-new", "ben-laptop", "ben", "manifest")
        self.allow("ben", consent.LocalShare("s-new", "demo", "manifest"))
        self.as_("ana").recover(attempt.attempt_id, "s-new")
        for elapsed in (45 * MINUTE, 25 * HOUR):
            self.now = NOW + elapsed
            self.connect()
            self.assertEqual(self.ben_life()["held"], {attempt.attempt_id: "uncertain"})
            self.assertEqual(self.only("ben", "uncertain").share_id, "s-new")
        log = self.logs["ben"].counts()
        self.assertEqual((log["claim"], log["begin"], log["start"], log["effect"]), (1, 1, 1, 1))
        self.assertEqual(self.recorded("shared"), (1, 0, 0, 0))
        self.assertEqual(self.status("shared"), "uncertain")

    def test_process_death_after_the_journaled_start_loses_the_result_not_the_attempt(self):
        """INJECTED in the one gap where the start is recorded and the result is not.
        Unlike an unknown send, the hub was told `sent`, and that stays true."""
        self.two_orders()

        class Dies(Faulty):
            def observe(self, job):
                raise SystemExit("INJECTED")

        with self.assertRaises(SystemExit):
            self.ben(harness=Dies(self.logs["ben"]))
        attempt = self.only("ben", "running")
        lives = [self.ben_life() for _ in range(3)]
        after = self.only("ben", "running")
        self.assertEqual((after.attempt_id, after.refs, after.result, after.denied),
                         (attempt.attempt_id, attempt.refs, None, None))
        # Nothing is repeated, and the hub neither guesses an outcome nor frees the order.
        log = self.logs["ben"].counts()
        self.assertEqual({k: v for k, v in log.items() if k not in ("resume", "offers")},
                         {"claim": 1, "brief": 1, "begin": 1, "start": 1, "effect": 1,
                          "report sent": 1})
        self.assertEqual(self.receipts("ben-laptop"), {"claim": 1, "report": 1})
        self.assertEqual(self.recorded("shared"), (1, 0, 0, 0))
        self.assertEqual(self.hub_events(attempt.attempt_id),
                         ["attempt.claimed", "attempt.begun", "attempt.running"])
        [seen] = self.as_("ben").attempts()
        self.assertEqual((seen.state, seen.settled, seen.blocked), ("running", False, None))
        self.assertEqual(self.status("shared"), "working")
        # Every new life tells its owner which attempt to look at.
        for life in lives:
            self.assertEqual(list(life["held"]), [attempt.attempt_id])
            self.assertTrue(life["held"][attempt.attempt_id])


class Time(World):
    policy = Policy(separate_principals=True, begin_within=30 * MINUTE)

    def test_45_minute_sleep_before_begin_uses_a_new_attempt(self):
        self.two_orders()
        self.ben(lose={"claim"})
        slept = self.only("ben", "claiming")
        self.now += 45 * MINUTE
        self.ben_life()
        attempts = self.journal("ben")
        self.assertEqual([(a.state, a.reason) for a in attempts],
                         [("released", "begin_late"), ("settled", None)])
        self.assertEqual(attempts[0].attempt_id, slept.attempt_id)
        log = self.logs["ben"].counts()
        self.assertEqual((log["start"], log["effect"], log["submit"]), (1, 1, 1))

    def test_45_minute_sleep_with_ana_mid_task(self):
        self.two_orders()
        self.ana()
        self.now += 45 * MINUTE
        self.connect()
        own = self.ana_thread_answers(b"after the sleep")
        self.ana()
        self.assertEqual(self.recorded("own"), (1, 1, 1, 0))
        self.approve(own)
        self.assertEqual(self.as_("planner").result("own", 1).content, b"after the sleep")

    def test_review_at_hour_25_after_every_permission_expired(self):
        for who, kind in (("ana", "citation"), ("ben", "manifest")):
            self.as_(who).withdraw(f"s-{who}")
            self.share(f"day-{who}", f"{who}-laptop", who, kind, expires_at=NOW + 24 * HOUR)
        self.allow("ana", consent.LocalShare("day-ana", "demo", "handoff"))
        self.allow("ben", consent.LocalShare("day-ben", "demo", "manifest"))
        shared = self.two_orders()
        self.ana()
        self.ana_thread_answers(b"answer")
        self.ana()
        self.ben()
        before = {who: self.logs[who].counts() for who in ("ana", "ben")}
        self.now += 25 * HOUR
        self.connect()
        self.order("late", "manifest", {"a": b""})
        for submission in self.as_("cara").review_queue():
            self.approve(submission.attempt_id)
        planner = self.as_("planner")
        self.assertEqual((planner.result("own", 1).content, planner.result("shared", 1).content),
                         (b"answer", manifest(shared)))
        self.ana()
        self.ben_life()
        for who, old in before.items():
            new = self.logs[who].counts()
            self.assertEqual({k for k in new if new[k] != old.get(k)}, {"resume", "offers"})
        self.assertEqual(self.status("late"), "open")


class Gates(World):
    """Nothing about the narrow harness loosens what protects either person."""

    def test_the_same_consent_on_an_unconfined_harness_is_still_refused(self):
        self.two_orders()
        handoff = DropboxHarness(self.exchange, clock=self.clock)
        self.assertEqual(self.ben(harness=handoff).skipped, {"shared": "unconfined_cross_owner"})
        self.assertEqual(self.journal("ben"), [])
        self.assertEqual(self.recorded("shared"), (0, 0, 0, 0))

    def test_drift_before_the_claim_and_between_check_and_start(self):
        self.two_orders()
        self.assertEqual(self.ben(harness=Faulty(self.logs["ben"], pin="0" * 64)).skipped,
                         {"shared": "harness_not_ready"})
        self.assertNotIn("claim", self.logs["ben"].counts())

        class Drifts(Faulty):
            def start(self, job):
                self._pin = "0" * 64  # INJECTED after the runner's last check
                return super().start(job)

        self.ben(harness=Drifts(self.logs["ben"]))
        attempts = self.journal("ben")
        self.assertEqual({a.reason for a in attempts}, {"harness_not_sent"})
        self.assertNotIn("effect", self.logs["ben"].counts())
        self.assertEqual(self.status("shared"), "open")
        self.ben_life()  # restored: the proven unsent order runs once
        self.assertEqual(self.journal("ben")[-1].state, "settled")
        self.assertEqual(self.logs["ben"].counts()["effect"], 1)

    def test_tools_and_delegation_are_unavailable_even_when_both_sides_grant_them(self):
        tools = ("shell", "delegate", "context.prior")
        self.as_("ben").withdraw("s-ben")
        self.as_("ana").offer_share("tools", "ben-laptop", Terms(capabilities=tools))
        self.as_("ben").consent("tools", Terms(capabilities=tools))
        self.allow("ben", consent.LocalShare("tools", "demo", "manifest"))
        for tool in tools:
            self.order(tool, "manifest", {"a": b""}, needs=(tool,))
        self.assertEqual(self.ben().skipped, dict.fromkeys(tools, "capability_unavailable"))
        self.assertNotIn("claim", self.logs["ben"].counts())

    def test_manifest_treats_path_like_labels_as_supplied_data(self):
        tricks = ("../../ben.json", "C:\\Windows\\win.ini", "/etc/passwd", "a/../../b", "nul",
                  "x:stream")
        for number, name in enumerate(tricks):
            self.order(f"trick-{number}", "manifest", {name: b"x"})
        self.ben_life()
        attempts = self.journal("ben")
        self.assertEqual(len(attempts), len(tricks))
        for attempt in attempts:
            self.assertEqual(attempt.state, "settled")
            index = int(attempt.order_id.removeprefix("trick-"))
            self.assertEqual(json.loads(attempt.result)["inputs"], [
                {"name": tricks[index], "bytes": 1, "sha256": sha256_hex(b"x")}])
        # A harmless name that does exist where Ben's runner works is still only a label.
        spec = self.order("label", "manifest", {"pyproject.toml": b"supplied"})
        self.ben_life()
        [label] = [a for a in self.journal("ben") if a.order_id == "label"]
        self.assertEqual(json.loads(label.result), {
            "format": "swarm-manifest/1", "input_digest": spec.digest, "inputs": [
                {"name": "pyproject.toml", "bytes": 8, "sha256": sha256_hex(b"supplied")}]})

    def any_kind(self):
        """Both sides grant every kind, and an order the harness cannot do is waiting."""
        self.as_("ben").withdraw("s-ben")
        self.as_("ana").offer_share("any", "ben-laptop", Terms())
        self.as_("ben").consent("any", Terms())
        self.order("essay", "essay", {"a": b""})
        self.allow("ben", consent.LocalShare("any", "demo", "manifest"))

    def test_a_grant_of_every_kind_does_not_widen_what_the_harness_takes(self):
        self.any_kind()
        self.assertEqual(self.ben(ticks=5).skipped, {"essay": "unsupported_kind"})
        self.assertEqual(self.ben_life()["skipped"], {"essay": "unsupported_kind"})
        self.assertEqual(set(self.logs["ben"].counts()), {"resume", "offers"})
        self.assertEqual((self.journal("ben"), self.receipts("ben-laptop")), ([], {}))
        self.assertEqual(self.recorded("essay"), (0, 0, 0, 0))

        # The same grant and the same runner files then complete a supported order.
        shared = self.order("shared", "manifest", PACKET)
        self.assertEqual(self.ben_life()["skipped"], {"essay": "unsupported_kind"})
        attempt = self.only("ben", "settled")
        self.approve(attempt.attempt_id)
        self.assertEqual(self.as_("planner").result("shared", 1).content, manifest(shared))
        log = self.logs["ben"].counts()
        self.assertEqual((log["claim"], log["start"], log["effect"], log["submit"]), (1, 1, 1, 1))
        self.assertEqual(self.recorded("shared"), (1, 1, 1, 1))
        self.assertEqual((self.status("essay"), self.recorded("essay")), ("open", (0, 0, 0, 0)))

    def test_a_local_kind_limit_still_comes_first(self):
        self.any_kind()
        self.allow("ben", consent.LocalShare("any", "demo", "manifest", kinds=("manifest",)))
        self.assertEqual(self.ben().skipped, {"essay": "local_kind_not_shared"})
        self.assertNotIn("claim", self.logs["ben"].counts())

    def test_repeated_proven_refusals_never_count_as_a_send(self):
        """The route can still identify the unsupported kind after a restart."""
        self.any_kind()

        class Silent(Faulty):
            def probe(self):
                return replace(super().probe(), kinds=None)

        self.ben(harness=Silent(self.logs["ben"]), ticks=5)
        log = self.logs["ben"].counts()
        self.assertEqual((log["claim"], log["start"], log.get("effect", 0)), (5, 5, 0))
        self.assertEqual({a.reason for a in self.journal("ben")}, {"harness_not_sent"})
        self.assertEqual(self.ben_life()["skipped"], {"essay": "unsupported_kind"})
        self.assertEqual(self.status("essay"), "open")


if __name__ == "__main__":
    unittest.main()
