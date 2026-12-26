"""No session reviews what it made itself, however the roles are configured by then.

REAL: registration, the hub and its transport, both services, `swarm.agents`, the provider
modules, their processes and every record. Each `serve` below is a restart.
SIMULATED: Codex, Claude Code and T3. One small script plays them, and notes each session that
was asked. No model is used and nothing is signed in to.
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import Hub, OrderSpec, _native, _t3, service
from swarm.harness import EXCHANGE_CAPABILITIES, Check, Job, Progress, Readiness
from swarm.model_harness import ModelHarness, create_ledger
from swarm.project_port import serve_project
from swarm.protocol import session_mark
from swarm.registration import register
from swarm.reviewer import Reviewer

STANDIN = r'''
import json, sqlite3, sys, uuid
from pathlib import Path
here, provider, args = Path(__file__).parent, sys.argv[1], sys.argv[2:]
db = sqlite3.connect(here / "userdata" / "statev2.sqlite")
say = lambda body: sys.stdout.write(json.dumps(body) + "\n")
thread = title = None
if provider == "codex":
    thread = args[-2].lower() if args[1] == "resume" else None
elif provider == "claude":
    thread = args[args.index("--resume") + 1].lower() if "--resume" in args else None
else:
    verb = args[1]
    if verb == "list":
        say([{"threadId": name, "title": t} for name, t in db.execute(
            "SELECT session, title FROM history")])
        sys.exit()
    if verb == "show":
        saved = db.execute("SELECT messages, run FROM history WHERE session=?",
                           (args[-1],)).fetchone()
        messages, run = saved or ("[]", None)
        row = db.execute("SELECT provider_instance_id FROM orchestration_v2_projection_threads "
                         "WHERE thread_id = ?", (args[-1],)).fetchone()
        say({"messages": json.loads(messages), "thread": {
            "threadId": args[-1], "status": "completed", "latestRunId": run,
            "projectId": "demo", "providerInstanceId": row[0] if row else "custom",
            "activeRunId": None, "pendingRequestCount": 0, "archived": False}})
        sys.exit()
    thread = args[-2] if verb == "send" else None
    title = args[args.index("--title") + 1] if verb == "start" else "chosen"
prompt = sys.stdin.buffer.read().decode("utf-8")
reviewing = "You are the independent reviewer" in prompt
session = thread or ("thread:" if provider == "t3" else "") + str(uuid.uuid4())
# Separate provider processes can start together. Preserve each invocation.
with db:
    db.execute("INSERT INTO asked VALUES (?, ?)", ("reviewer" if reviewing else "worker", session))
answer = '{"verdict": "approved"}' if reviewing else "The work."
if provider == "codex":
    Path(args[args.index("--output-last-message") + 1]).write_text(answer)
    say({"type": "thread.started", "thread_id": session})
    say({"type": "turn.started"})
    say({"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
    say({"type": "turn.completed", "usage": {}})
elif provider == "claude":
    say({"type": "system", "subtype": "init", "session_id": session, "model": "claude-x-1"})
    say({"type": "result", "subtype": "success", "session_id": session, "result": answer})
else:
    run = "run:" + str(uuid.uuid4())
    if verb == "start":
        ref = {"driver": "codex", "strength": "strong", "nativeId": session.split(":")[-1]}
        db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'demo', 'x', ?)",
                   (session, session))
        db.execute("INSERT INTO orchestration_v2_projection_provider_threads "
                   "VALUES (?, ?, 'x', 'codex', NULL, ?)",
                   (session, session, json.dumps({"nativeThreadRef": ref})))
    db.execute("INSERT INTO orchestration_v2_projection_runs "
               "SELECT ?, thread_id, provider_instance_id, active_provider_thread_id, 'completed' "
               "FROM orchestration_v2_projection_threads WHERE thread_id=?", (run, session))
    prior = db.execute("SELECT title, messages FROM history WHERE session=?", (session,)).fetchone()
    title, previous = prior or (title, "[]")
    messages = json.loads(previous) + [{"role": "user", "runId": run, "text": prompt},
                                       {"role": "assistant", "runId": run, "text": answer}]
    db.execute("INSERT OR REPLACE INTO history VALUES (?, ?, ?, ?)",
               (session, title, json.dumps(messages), run))
    db.commit()
    db.close()
    say({"threadId": session, "runId": run, "status": "completed", "reply": answer})
'''
PROVIDERS = ("codex", "claude", "t3")
A, B, C = (f"{letter * 8}-0000-4000-a111-{letter * 12}" for letter in "abc")


class Case(unittest.TestCase):
    def setUp(self):
        self.outer = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(_native, "_program", lambda executable: [
            sys.executable, "-B", str(self.standin), self.provider]))
        self.enterContext(mock.patch.object(_t3, "_command_line", lambda executable, arguments: (
            None, [sys.executable, "-B", str(self.standin), "t3", "thread", *arguments])))

    def register(self, provider, worker=None, reviewer=None):
        """One owner's project with these threads. None is a new session for each job."""
        self.provider = provider
        self.folder = Path(tempfile.mkdtemp(dir=self.outer))
        self.root, cwd, self.standin = (
            self.folder / name for name in ("root", "work", "standin.py"))
        cwd.mkdir()
        self.standin.write_text(STANDIN)
        self.enterContext(mock.patch.dict(os.environ, T3CODE_HOME=str(self.folder)))
        self.database = self.folder / "userdata" / "statev2.sqlite"
        self.database.parent.mkdir()
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE asked (role, session);
                CREATE TABLE history (session PRIMARY KEY, title, messages, run);
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY, project_id, provider_instance_id,
                    active_provider_thread_id);
                CREATE TABLE orchestration_v2_projection_provider_threads (
                    provider_thread_id TEXT PRIMARY KEY, thread_id, provider_instance_id,
                    driver, owner_node_id, payload_json);
                CREATE TABLE orchestration_v2_projection_runs (
                    run_id TEXT PRIMARY KEY, thread_id, provider_instance_id,
                    provider_thread_id, status);
            """)
        self.log = ""
        register(self.root, "demo", cwd, {role: {
            "provider": provider, "executable": sys.executable,
            **({"thread": self.id(thread)} if thread else {})}
            for role, thread in (("worker", worker), ("reviewer", reviewer))})
        self.use("worker", worker)
        self.use("reviewer", reviewer)

    def id(self, thread):
        return f"thread:{thread}" if self.provider == "t3" and ":" not in thread else thread

    def use(self, role, thread):
        path = self.root / role / "service.json"
        config = json.loads(path.read_bytes())
        config["interval"] = 0.05
        config["model"]["options"]["provider"] = self.provider
        config["model"]["options"].pop("thread", None)
        if thread:
            config["model"]["options"]["thread"] = self.id(thread)
            if self.provider == "t3":
                self.bind(thread, thread.removeprefix("thread:"), replace=False)
        path.write_text(json.dumps(config))

    def bind(self, thread, native, driver="codex", *, replace=True, strength="strong"):
        """T3 v0.1.17 projection, isolated from any installed T3 data. Instance names
        are deliberately unrelated to driver or session."""
        wrapper = thread if ":" in thread else f"thread:{thread}"
        instance = "profile-" + wrapper + str(native)
        target = "provider-thread-" + wrapper + str(native)
        ref = {"driver": driver, "strength": strength, "nativeId": native} if native else None
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            if not replace and db.execute(
                    "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id=?",
                    (wrapper,)).fetchone():
                return
            db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_threads "
                       "VALUES (?, 'demo', ?, ?)", (wrapper, instance, target))
            db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_provider_threads "
                       "VALUES (?, ?, ?, ?, NULL, ?)",
                       (target, wrapper, instance, driver, json.dumps({"nativeThreadRef": ref})))

    @contextlib.contextmanager
    def hub(self):
        with Hub(self.root / "hub/hub.db") as hub:
            yield hub

    def order(self, name="one"):
        with self.hub() as hub:
            hub.access((self.root / "creator/token").read_text()).create_order(
                name, OrderSpec("text", f"Do {name}."))

    def once(self, role, model=None):
        """Start the role anew, have it finish what it can, and return its exit status."""
        out = io.StringIO()
        with self.hub() as hub, serve_project(hub, self.root / "hub/port"), \
                contextlib.redirect_stdout(out):
            status = service.serve(self.root / role / "service.json", threading.Event(), once=True,
                                   model=model)
        self.said = [json.loads(line) for line in out.getvalue().splitlines()]
        self.log += out.getvalue()
        return status

    def status(self, name="one"):
        with self.hub() as hub:
            return hub.access((self.root / "creator/token").read_text()).order(name).status

    def asked(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT role, session FROM asked ORDER BY rowid").fetchall()

    def waiting(self):
        with self.hub() as hub:
            return hub.access((self.root / "reviewer/token").read_text()).review_queue()

    def assertRefused(self, reason="same_session"):
        """The reviewer was started again, did not ask its session, and tells its owner why."""
        before = self.asked()
        for _ in range(2):
            self.assertEqual(self.once("reviewer"), service.INCOMPLETE)
            [found] = self.waiting()
            self.assertEqual(self.said[-2]["held"], {found.attempt_id: reason})
            self.assertTrue(self.said[-2]["advice"][found.attempt_id]["needs_person"])
        self.assertEqual((self.asked(), self.status()), (before, "in_review"))

    def assertApprovedBy(self, session):
        self.assertEqual(self.once("reviewer"), service.DONE)
        self.assertEqual((self.status(), self.asked()[-1]), ("approved", ("reviewer", session)))


class Configured(Case):
    def test_roles_that_change_places_before_the_review(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider, A, B)
                self.order()
                self.assertEqual(self.once("worker"), service.DONE)
                self.assertEqual(self.asked(), [("worker", self.id(A))])
                self.use("worker", B)
                for spelling in (A,) if provider == "t3" else (A, A.upper()):
                    self.use("reviewer", spelling)
                    self.assertRefused()
                self.use("reviewer", C)
                self.assertApprovedBy(self.id(C))

    def test_two_roles_set_to_one_session(self):
        self.register("codex", A, B)
        self.use("reviewer", A.upper())
        self.order()
        self.once("worker")
        self.assertRefused()
        self.use("reviewer", None)
        self.assertEqual(self.once("reviewer"), service.DONE)
        self.assertEqual((self.status(), len(set(self.asked()))), ("approved", 2))

    def test_ids_are_compared_within_one_provider_only(self):
        self.register("codex", A, B)
        self.order()
        self.once("worker")
        self.provider = "claude"
        path = self.root / "reviewer/service.json"
        path.write_text(path.read_text().replace('"codex"', '"claude"'))
        self.use("reviewer", A)
        self.assertApprovedBy(A)

    def test_t3_tells_the_case_of_an_id_apart(self):
        self.register("t3", "thread:X", "thread:x")
        # Case-sensitive T3 wrappers and genuinely independent native sessions.
        self.bind("thread:X", A)
        self.bind("thread:x", B)
        self.order()
        self.once("worker")
        self.assertApprovedBy("thread:x")

    def test_roles_may_change_places_between_two_orders(self):
        self.register("codex", A, B)
        self.order()
        self.once("worker")
        self.once("reviewer")
        self.use("worker", B)
        self.use("reviewer", A)
        self.order("two")
        self.once("worker")
        self.once("reviewer")
        self.assertEqual((self.status(), self.status("two")), ("approved", "approved"))
        self.assertEqual([session for _, session in self.asked()], [A, B, B, A])


class NewSessions(Case):
    def test_ordinary_new_sessions_of_one_owner(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider)
                self.order()
                self.order("two")
                self.assertEqual((self.once("worker"), self.once("reviewer")), (0, 0))
                self.assertEqual((self.status(), self.status("two")), ("approved", "approved"))
                self.assertEqual(len({session for _, session in self.asked()}), 4)

    def test_the_session_that_was_reported_is_the_one_that_counts(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider)
                self.order()
                self.once("worker")
                [(_, made)] = self.asked()
                self.use("reviewer", made)
                self.assertRefused()
                self.use("reviewer", None)
                self.assertEqual(self.once("reviewer"), service.DONE)
                self.assertEqual(self.status(), "approved")
                self.assertNotEqual(self.asked()[-1][1], made)

    def test_a_recovered_answer_keeps_its_session(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider)
                self.order()
                module = _t3 if provider == "t3" else _native
                real, end = module.invoke, _t3.OUTPUT if provider == "t3" else _native.EVIDENCE

                def cut_short(options, prompt, job_dir, stop):
                    real(options, prompt, job_dir, stop)
                    (job_dir / end).unlink()
                    raise RuntimeError("SIMULATED: this process ended first")

                with mock.patch.object(module, "invoke", cut_short):
                    self.once("worker")
                self.once("worker")
                self.assertEqual(self.status(), "in_review")
                [(_, made)] = self.asked()  # once
                self.use("reviewer", made)
                self.assertRefused()
                self.use("reviewer", B)
                self.assertApprovedBy(self.id(B))


class AfterTheRun(Case):
    """SIMULATED: a review that was already made by the session that did the work."""

    def test_its_verdict_is_not_accepted_and_another_session_can_still_review(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider, A, B)
                self.order()
                self.once("worker")
                self.use("reviewer", A)
                with mock.patch.object(Reviewer, "_require_independence", return_value=None):
                    self.assertEqual(self.once("reviewer"), service.INCOMPLETE)
                self.assertEqual(self.asked()[-1], ("reviewer", self.id(A)))
                self.assertEqual(self.status(), "in_review")
                self.assertIn("same_session", self.said[-2]["held"].values())
                self.assertRefused()
                self.use("reviewer", C)
                self.assertApprovedBy(self.id(C))
                self.assertEqual(len(self.asked()), 3)


class EffectiveIdentity(Case):
    def test_two_wrappers_and_two_profiles_bound_to_one_codex_session(self):
        self.register("t3", A, B)
        self.bind(B, A.upper())
        self.order()
        self.once("worker")
        self.assertRefused()
        self.bind(B, C)
        self.assertApprovedBy(self.id(B))

    def test_native_worker_wrapped_reviewer_and_distinct_opaque_driver(self):
        for provider, driver in (("codex", "codex"), ("claude", "claudeAgent")):
            with self.subTest(provider):
                self.register(provider, A, B)
                self.order()
                self.once("worker")
                self.provider = "t3"
                self.use("reviewer", B)
                self.bind(B, A.upper(), driver)
                self.assertRefused()
                self.bind(B, None, "antigravity")
                self.assertApprovedBy(self.id(B))

    def test_wrapped_worker_native_reviewer(self):
        for provider, driver in (("codex", "codex"), ("claude", "claudeAgent")):
            with self.subTest(provider):
                self.register("t3", B, C)
                self.bind(B, A.upper(), driver)
                self.order()
                self.once("worker")
                self.bind(B, C, driver)
                self.provider = provider
                self.use("reviewer", A)
                self.assertRefused()
                self.use("reviewer", B)
                self.assertApprovedBy(B)

    def test_opaque_worker_needs_another_driver_or_a_new_session(self):
        self.register("t3", A, B)
        self.bind(A, C, strength="weak")
        self.order()
        self.once("worker")
        self.assertRefused("session_unverified")
        self.provider = "codex"
        self.use("reviewer", C)
        self.assertRefused("session_unverified")
        self.use("reviewer", None)
        self.assertEqual(self.once("reviewer"), service.DONE)
        self.assertEqual((len(self.asked()), self.status()), (2, "approved"))

    def test_unreadable_store_does_not_turn_wrapper_or_instance_into_evidence(self):
        self.register("t3", A, B)
        self.order()
        self.once("worker")
        missing = self.folder / "missing"
        with mock.patch.dict(os.environ, T3CODE_HOME=str(missing)):
            self.assertRefused("session_unverified")
            self.assertFalse(missing.exists())
            self.use("reviewer", None)
            self.assertEqual(self.once("reviewer"), service.DONE)
        self.assertEqual((len(self.asked()), self.status()), (2, "approved"))

    def test_preflight_mapping_changed_before_send(self):
        self.register("t3", A, B)
        self.order()
        self.once("worker")
        self.bind(B, A)
        with mock.patch.object(_t3, "current_session", return_value=("codex", B)):
            self.assertEqual(self.once("reviewer"), service.INCOMPLETE)
        self.assertRefused()
        self.assertEqual(self.asked(), [("worker", self.id(A))])

    def lose_reply(self, role):
        """SIMULATED: after a send, neither the waiting command's output nor the
        local binding made it to disk. Only the original T3 history survives."""
        real = _t3.invoke

        def interrupted(options, prompt, job_dir, stop):
            real(options, prompt, job_dir, stop)
            (job_dir / _t3.OUTPUT).unlink()
            (job_dir / _t3.IDENTITY).unlink()
            raise RuntimeError("interrupted")

        with mock.patch.object(_t3, "invoke", interrupted), \
                mock.patch.object(_t3, "recover", return_value=None):
            self.assertEqual(self.once(role), service.INCOMPLETE)

    def test_lost_worker_reply_recovered_after_thread_and_config_change(self):
        self.register("t3", A, B)
        self.bind(B, A)
        self.order()
        self.lose_reply("worker")
        self.bind(A, C)
        self.use("worker", C)
        self.once("worker")
        self.assertRefused()
        self.assertEqual(self.asked(), [("worker", self.id(A))])

    def test_new_t3_options_do_not_affect_looking_up_an_old_reply(self):
        target = {"provider_instance": "codex-1", "model": "example"}
        for thread, original in ((A, {}), (None, {}), (None, {**target, "effort": "high"})):
            with self.subTest(thread=thread, original=original):
                self.register("t3", thread, B)
                path = self.root / "worker/service.json"
                config = json.loads(path.read_bytes())
                options = config["model"]["options"]
                options.update(original)
                path.write_text(json.dumps(config))
                self.order()
                self.lose_reply("worker")
                before = self.asked()
                options.pop("thread", None)
                options.pop("effort", None)
                options.update(target, t3_options={"reasoningEffort": "low"})
                path.write_text(json.dumps(config))
                self.assertEqual(self.once("worker"), service.DONE)
                self.assertEqual((self.status(), self.asked()), ("in_review", before))

    def test_reused_binding_does_not_relabel_a_lost_worker_reply(self):
        self.register("t3", A, B)
        self.order()
        self.lose_reply("worker")
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE orchestration_v2_projection_provider_threads SET payload_json = "
                       "json_set(payload_json, '$.nativeThreadRef.nativeId', ?) WHERE thread_id=?",
                       (C, self.id(A)))
        self.once("worker")
        self.assertRefused("session_unverified")
        self.assertEqual(self.asked(), [("worker", self.id(A))])

    def test_recovered_verdict_uses_original_run_after_reconfiguration(self):
        self.register("codex", A, B)
        self.order()
        self.once("worker")
        self.provider = "t3"
        self.use("reviewer", B)
        self.bind(B, A)
        # Simulate an older sender with no preflight independence check.
        with mock.patch.object(Reviewer, "_require_independence", return_value=None):
            self.lose_reply("reviewer")
        self.bind(B, C)
        self.use("reviewer", C)
        consent = self.root / "reviewer/consent.json"
        limits = json.loads(consent.read_bytes())
        limits["shares"][0]["max_total"] = 0
        consent.write_text(json.dumps(limits))
        for _ in range(2):
            self.once("reviewer")
            self.assertEqual(self.status(), "in_review")
            self.assertEqual(self.asked(), [("worker", A), ("reviewer", self.id(B))])
        [record] = list((self.root / "reviewer").rglob(_t3.IDENTITY))
        self.assertEqual(json.loads(record.read_bytes())["native"], A)


class WhatIsTold(Case):
    def test_the_hub_and_the_log_never_get_the_session(self):
        for provider in PROVIDERS:
            with self.subTest(provider):
                self.register(provider, A, A.replace("a", "d"))
                for name in ("one", "two"):
                    self.order(name)
                    self.once("worker")  # one thread takes one job at a time
                marks = {found.producer for found in self.waiting()}
                for found in self.waiting():
                    self.assertIn(session_mark(found.attempt_id, f"{provider}:{self.id(A)}"),
                                  found.producer)
                self.assertEqual(len(marks), 2)  # so the orders cannot be linked by them
                self.once("reviewer")
                held = b"".join(p.read_bytes() for p in (self.root / "hub").iterdir())
                self.assertNotIn(A.encode(), held)
                self.assertNotIn(A, self.log)


class Custom:
    """SIMULATED. An owner's own model, as they were before a session could be told."""

    def __init__(self, answer):
        self.answer, self.jobs = answer, []

    def probe(self):
        return Readiness((Check("scripted", True),), EXCHANGE_CAPABILITIES)

    def run(self, job, stop):
        self.jobs.append(job)
        return self.answer


class CustomModels(Case):
    def test_a_model_that_tells_no_session_works_as_before(self):
        self.register("codex", A, B)
        for worker, reviewer in ((Custom(b"x"), Custom(b'{"verdict": "approved"}')),
                                 (Custom(b"x"), None), (None, Custom(b'{"verdict": "approved"}'))):
            name = f"o{bool(worker)}{bool(reviewer)}"
            with self.subTest(name):
                self.order(name)
                self.once("worker", worker)
                self.assertEqual([bool(f.producer) for f in self.waiting()], [worker is None])
                self.assertEqual(self.once("reviewer", reviewer), service.DONE)
                self.assertEqual(self.status(name), "approved")

    def test_one_that_never_says_beforehand_is_asked_once_for_each_start(self):
        self.register("codex", A, B)
        self.order()
        self.once("worker")

        model = Custom(b'{"verdict": "approved"}')
        model.session_of = lambda attempt_id: (
            f"codex:{A}" if attempt_id in [job.attempt_id for job in model.jobs] else None)
        for runs in (1, 2):
            self.assertEqual(self.once("reviewer", model), service.INCOMPLETE)
            self.assertEqual((len(model.jobs), self.status()), (runs, "in_review"))
        self.assertEqual(len({job.attempt_id for job in model.jobs}), 2)

    def test_a_result_waits_until_its_session_can_be_told(self):
        create_ledger(self.outer / "runs.db")
        model, job = Custom(b"x"), Job("a1", OrderSpec("text", "Do it."))
        model.session_of = mock.Mock(side_effect=OSError("in use"))
        harness = ModelHarness(model, self.outer / "runs.db")
        self.addCleanup(harness.close)
        harness.start(job)
        deadline = time.monotonic() + 30
        while harness.running:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        seen = harness.observe(job)
        self.assertEqual((seen.progress, seen.result), (Progress.UNKNOWN, None))
        self.assertEqual(seen.detail, "session unknown: OSError")
        model.session_of = lambda attempt_id: "mine:1"
        seen = harness.observe(job)
        self.assertEqual((seen.progress, seen.result, seen.refs["session"], len(model.jobs)),
                         (Progress.RESULT, b"x", "mine:1", 1))


if __name__ == "__main__":
    unittest.main()
