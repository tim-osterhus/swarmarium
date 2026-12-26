"""The service loop: its configuration, its files, its identity and how it stops.

Real files, sockets and, where named, processes. SIMULATED: the model. Most tests inject one.
The configured one, `owner_models:idle`, is never ready. The roles working together are in
`test_unattended.py`.
"""

import contextlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import (
    Hub, OrderSpec, Policy, Terms, local_consent, model_harness, new_token, service)
from swarm._native import NativeRunning
from swarm._t3 import T3Error, T3Running
from swarm.harness import EXCHANGE_CAPABILITIES, Check, NotSent, Readiness
from swarm.loopback import AnswerLost
from swarm.model_harness import LedgerError
from swarm.project_port import ProjectClient, serve_project

ROOT = Path(__file__).resolve().parents[1]
# Where this owner keeps trusted modules. The configs name them and never say where they are.
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "tests")}
WAIT = 30.0
READY = Readiness((Check("scripted", True),), EXCHANGE_CAPABILITIES, EXCHANGE_CAPABILITIES)
SECRET = "words from the order, the answer or the note"


class ScriptedModel:
    """SIMULATED. Runs until `go`, or raises when told to stop."""

    def __init__(self, answer=b"answer", *, held=False):
        self.answer, self.jobs, self.go, self.probes = answer, [], threading.Event(), 0
        if not held:
            self.go.set()

    def probe(self):
        self.probes += 1
        return READY

    def run(self, job, stop):
        self.jobs.append(job)
        while not self.go.wait(0.01):
            if stop.is_set():
                raise RuntimeError(SECRET)
        return self.answer


class RecoveringModel(ScriptedModel):
    """SIMULATED. `record` is the provider's own, by attempt. Given to the next one, it stands
    for a provider that outlives the process."""

    def __init__(self, record=None, **options):
        super().__init__(**options)
        self.record, self.asked = {} if record is None else record, []

    def recover(self, job):
        self.asked.append(job.attempt_id)
        return self.record.get(job.attempt_id)


class RefusingModel(ScriptedModel):
    """SIMULATED. Its probe is fine, but it cannot send the orders in `refused`, by their
    instructions, or any at all."""
    refused, prepared = None, 0

    def prepare(self, job):
        self.prepared += 1
        if self.refused is None or job.spec.instructions in self.refused:
            raise NotSent("route_down")


class Base(unittest.TestCase):
    """Ana owns the project and creates orders, Ben owns the worker, Cy reviews."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"ana": new_token()}
        self.hub = self.make_hub("hub.db", self.tokens["ana"])
        for by, actor_id, principal, role in (
                ("ana", "planner", "ana", "creator"), ("ana", "ben", "ben", "participant"),
                ("ben", "ben-worker", "ben", "worker"), ("ana", "cy-reviewer", "cy", "reviewer"),
                ("ana", "ana-reviewer", "ana", "reviewer")):
            self.tokens[actor_id] = new_token()
            self.enroll(self.hub, self.tokens[by], actor_id, principal, role, self.tokens[actor_id])
        self.access("ana").offer_share("s", "ben-worker", Terms())
        self.access("ben").consent("s", Terms())
        self.write("hub.json", {"role": "authority", "db": "hub.db", "endpoint": "port"})
        self.worker = self.role("ben", "worker", "s")
        self.reviewer = self.role("cy", "reviewer", "review")

    def make_hub(self, name, token):
        hub = Hub.create(self.dir / name, "demo", "ana", "ana", token,
                         policy=Policy(separate_principals=True))
        self.addCleanup(hub.close)
        return hub

    @staticmethod
    def enroll(hub, by, actor_id, principal, role, token):
        code = new_token()
        hub.access(by).enroll(actor_id, principal, [role], code)
        hub.join(code, token)

    def access(self, actor_id):
        return self.hub.access(self.tokens[actor_id])

    def write(self, name, body):
        path = self.dir / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
        return path

    def role(self, person, role, share):
        actor = f"{person}-{role}"
        body = {"role": role, "endpoint": "../port", "token_file": "token", "project": "demo",
                "owner": person, "actor": actor, "consent": "consent.json", "ledger": "runs.db",
                "interval": 0.02, "model": {"factory": "owner_models:idle", "options": {}}}
        if role == "worker":
            body["journal"] = "journal.db"
        path = self.write(f"{person}/service.json", body)
        self.write(f"{person}/token", self.tokens[actor] + "\n")
        local_consent.save(self.dir / person / "consent.json", local_consent.LocalConsent(
            person, (local_consent.LocalShare(share, "demo", "model"),)))
        return path

    def change(self, path, **changes):
        body = json.loads(path.read_text())
        path.write_text(json.dumps({**body, **changes}))
        return path

    def order(self, order_id="o1", text=SECRET):
        self.access("planner").create_order(order_id, OrderSpec("notes", text))

    def status(self, order_id="o1"):
        return self.access("planner").order(order_id).status

    @contextlib.contextmanager
    def authority(self, hub=None):
        with serve_project(hub or self.hub, self.dir / "port"):
            yield

    def until(self, condition, what):
        deadline = time.monotonic() + WAIT
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.01)

    # Running `serve` here, with its output kept

    def once(self, path, model=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = service.serve(path, threading.Event(), model=model or ScriptedModel(), once=True)
        self.lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertNotIn(SECRET, output.getvalue())
        return code

    def initialize(self, *paths):
        with contextlib.redirect_stdout(io.StringIO()):
            for path in paths:
                service.initialize(path)

    def refuses(self, code, call, *args, detail=None, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(service.ServiceError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if detail is not None:
            self.assertEqual(caught.exception.detail, detail)

    def background(self, path, model):
        """`serve` in a thread. Returns its output, a stop function and any error."""
        output, stop, ended = io.StringIO(), threading.Event(), []

        def say(config, state, **facts):
            output.write(json.dumps({"state": state, **facts}) + "\n")

        def run():
            try:
                ended.append(service.serve(path, stop, model=model))
            except BaseException as error:
                ended.append(error)
        patch = mock.patch.object(service, "_say", say)
        patch.start()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def finish():
            stop.set()
            thread.join(WAIT)
            patch.stop()
            self.assertFalse(thread.is_alive())
            return ended[0]
        self.addCleanup(lambda: thread.is_alive() and finish())
        return output, finish, ended


class Configuration(Base):
    def test_only_the_exact_fields(self):
        good = json.loads(self.worker.read_text())
        cases = [("not one JSON object", text) for text in (
            "", "{", '{"role": "worker", "role": "worker"}', '{"role": NaN}')]
        cases += [("role", body) for body in ([], {}, {"role": "owner"}, {"role": ["worker"]})]
        cases += [
            ("journal is missing", {k: v for k, v in good.items() if k != "journal"}),
            ("the file has an unknown field", good | {"harness": "shell"}),
            ("the file has an unknown field", good | {"role": "reviewer"}),
            ("token_file", good | {"token_file": ""}), ("ledger", good | {"ledger": 1}),
            ("every file needs a path of its own", good | {"journal": "./runs.db"}),
            ("every file needs a path of its own", good | {"consent": "bad.json"}),
            ("owner", good | {"owner": "two words"}), ("actor", good | {"actor": 1}),
            ("interval", good | {"interval": 0}), ("interval", good | {"interval": True}),
            ("interval", json.dumps(good).replace("0.02", "1e999")),
            ("model", good | {"model": "owner_models:idle"}),
            ("model is missing", {k: v for k, v in good.items() if k != "model"}),
            ("model.factory is missing", good | {"model": {"options": {}}}),
            ("model.options is missing", good | {"model": {"factory": "owner_models:idle"}}),
        ]
        for detail, change in (
            ("model.has an unknown field", {"timeout": 60}),
            *(("model.options", {"options": options}) for options in (None, [], "{}")),
            *(("model.factory must be module:name", {"factory": factory}) for factory in (
                None, 1, "", ":", "module", "module:", ":name", ".module:name", "a..b:name",
                "../module:name", "module.py:a.b", "module:a:b", "C:/module.py:name", "a b:name")),
        ):
            cases.append((detail, good | {"model": good["model"] | change}))
        for detail, body in cases:
            with self.subTest(detail=detail):
                path = self.write("ben/bad.json", body)
                self.refuses("bad_config", service.initialize, path, detail=detail)
                self.refuses("bad_config", service.serve, path, threading.Event())
        self.refuses("config_unreadable", service.read_config, self.dir / "none.json")
        self.assertFalse((self.dir / "ben/runs.db").exists())

    def test_defaults_and_paths(self):
        body = json.loads(self.worker.read_text())
        del body["interval"]
        found = service.read_config(self.write("ben/service.json", body))
        self.assertEqual(found.interval, 1.0)
        self.assertEqual(found.files["endpoint"], (self.dir / "port").resolve())
        self.assertEqual(found.files["token_file"], (self.dir / "ben/token").resolve())


class Factory(Base):
    """The model comes from the owner's trusted Python path and from nowhere else."""

    def setUp(self):
        super().setUp()
        self.order()
        self.initialize(self.worker)
        trusted = self.dir / "trusted"
        trusted.mkdir()
        self.enterContext(mock.patch.object(sys, "path", [str(trusted), *sys.path]))
        self.enterContext(mock.patch.dict(sys.modules))  # forgets these modules afterwards

    def serve(self, factory, options=None, **serving):
        self.change(self.worker, model={"factory": factory, "options": options or {}})
        output = io.StringIO()
        with self.authority(), contextlib.redirect_stdout(output):
            return service.serve(self.worker, threading.Event(), once=True, **serving)

    def test_it_gets_exactly_its_options_and_makes_the_model(self):
        self.write("trusted/owner_made.py", "calls, model = [], None\n"
                   "def make(*args, **named):\n    calls.append((args, named))\n    return model\n")
        import owner_made
        owner_made.model = ScriptedModel(b"\x00\xff\r\n")
        options = {"path": "../as it is", "nested": {"list": [1, None, True, 0.5]}}
        self.assertEqual(self.serve("owner_made:make", options), service.DONE)
        self.assertEqual(owner_made.calls, [((options,), {})])
        self.assertEqual((len(owner_made.model.jobs), self.status()), (1, "in_review"))

    def test_an_injected_model_leaves_the_factory_alone(self):
        model = ScriptedModel()
        self.assertEqual(self.serve("no_such_module:make", model=model), service.DONE)
        self.assertEqual(len(model.jobs), 1)

    def test_without_a_working_factory_nothing_runs(self):
        self.write("trusted/owner_bad.py", f"""
import sys
NOT_CALLABLE = 1
def raises(options): raise ValueError({SECRET!r})
def exits(options): sys.exit({SECRET!r})
def nothing(options): pass
def half(options): return type("Half", (), {{"probe": lambda self: None}})()
def full(**more): return type("Full", (), dict(probe=print, run=print, **more))()
def capacity(options): return full(capacity="many")
def prepare(options): return full(prepare=1)
def recover(options): return full(recover="no")
""")
        self.write("trusted/owner_broken.py", f"raise RuntimeError({SECRET!r})")
        self.write("trusted/owner_syntax.py", "def")
        self.write("ben/beside_config.py", "from owner_models import idle as make")
        for factory, detail in (
            ("no_such_module:make", "model.factory: ModuleNotFoundError"),
            ("beside_config:make", "model.factory: ModuleNotFoundError"),
            ("owner_broken:make", "model.factory: RuntimeError"),
            ("owner_syntax:make", "model.factory: SyntaxError"),
            ("owner_bad:missing", "model.factory: AttributeError"),
            ("owner_bad:NOT_CALLABLE", "model.factory is not callable"),
            ("owner_bad:raises", "model.options: ValueError"),
            ("owner_bad:exits", "model.options: SystemExit"),
            ("owner_bad:nothing", "model.factory made no model"),
            ("owner_bad:half", "model.factory made no model"),
            ("owner_bad:capacity", "model.capacity"),
            ("owner_bad:prepare", "model.prepare is not callable"),
            ("owner_bad:recover", "model.recover is not callable"),
        ):
            with self.subTest(factory):
                self.refuses("bad_model", self.serve, factory, detail=detail)
        self.assertEqual(self.status(), "open")


class LocalFiles(Base):
    def test_init_is_offline_and_happens_once(self):
        (self.dir / "ben/token").unlink()
        self.initialize(self.worker, self.reviewer)
        self.assertTrue((self.dir / "ben/journal.db").is_file())
        self.assertFalse((self.dir / "cy/journal.db").exists())
        before = (self.dir / "ben/runs.db").read_bytes()
        self.refuses("already_initialized", service.initialize, self.worker)
        for gone, left in (("runs.db", "journal"), ("journal.db", "ledger")):
            aside = (self.dir / "ben" / gone).rename(self.dir / "aside")
            self.refuses("already_initialized", service.initialize, self.worker, detail=left)
            self.assertFalse((self.dir / "ben" / gone).exists())
            aside.rename(self.dir / "ben" / gone)
        self.assertEqual((self.dir / "ben/runs.db").read_bytes(), before)

    def test_init_refuses_what_it_cannot_do(self):
        self.refuses("nothing_to_initialize", service.initialize, self.dir / "hub.json")
        self.change(self.worker, journal="none/journal.db")
        self.refuses("folder_missing", service.initialize, self.worker)
        self.assertFalse((self.dir / "ben/runs.db").exists())

    def test_serving_never_makes_or_repairs_state(self):
        self.order()
        model = ScriptedModel()
        with self.authority():
            self.refuses("state_missing", self.once, self.worker, model, detail="ledger")
            self.initialize(self.worker, self.reviewer)
            for path, name, detail in ((self.worker, "ben/runs.db", "ledger"),
                                       (self.worker, "ben/journal.db", "journal"),
                                       (self.reviewer, "cy/runs.db", "ledger")):
                file = self.dir / name
                aside = file.rename(self.dir / "aside")
                with self.subTest(name):
                    self.refuses("state_missing", self.once, path, model, detail=detail)
                    self.assertFalse(file.exists())
                    for content in (b"", b"not a database, but long enough to be looked at" * 20):
                        file.write_bytes(content)
                        self.refuses("bad_state", self.once, path, model, detail=detail)
                        self.assertEqual(file.read_bytes(), content)
                file.unlink()
                aside.rename(file)
        self.change(self.dir / "hub.json", db="none.db")
        self.refuses("state_missing", self.once, self.dir / "hub.json", detail="db")
        self.change(self.dir / "hub.json", db="ben/runs.db")
        self.refuses("bad_state", self.once, self.dir / "hub.json", detail="db")
        self.assertEqual((model.jobs, self.status()), ([], "open"))

    def test_one_service_for_each_state_file(self):
        self.initialize(self.reviewer)
        model = ScriptedModel()
        output, finish, _ = self.background(self.reviewer, model)
        self.until(lambda: "started" in output.getvalue(), "started")
        self.refuses("already_running", service.serve, self.reviewer, threading.Event(),
                     model=ScriptedModel(), once=True)
        self.assertEqual(finish(), 0)

    def test_the_authority_ends_if_its_endpoint_is_taken_away(self):
        output, finish, ended = self.background(self.dir / "hub.json", ScriptedModel())
        self.until((self.dir / "port").exists, "published")
        self.until(lambda: "serving" in output.getvalue(), "serving")
        (self.dir / "port").write_bytes(b"1")
        self.until(lambda: ended, "the authority ended")
        self.assertEqual(finish().code, "endpoint_lost")
        self.assertEqual((self.dir / "port").read_bytes(), b"1")


class Identity(Base):
    def setUp(self):
        super().setUp()
        self.order()
        self.model = ScriptedModel()

    def test_the_token_must_be_the_configured_actor(self):
        self.initialize(self.worker, self.reviewer)
        for path, token, changes, code in (
            (self.reviewer, "cy-reviewer", {"project": "somewhere-else"}, "wrong_project"),
            (self.reviewer, "ben-worker", {}, "wrong_actor"),
            (self.reviewer, "ana-reviewer", {"actor": "ana-reviewer"}, "wrong_owner"),
            (self.reviewer, "ben-worker", {"actor": "ben-worker", "owner": "ben"}, "wrong_role"),
            (self.reviewer, "ana", {"actor": "ana", "owner": "ana"}, "owner_not_served"),
        ):
            with self.subTest(code), self.authority():
                before = path.read_text()
                self.change(path, **changes)
                (path.parent / "token").write_text(self.tokens[token])
                self.refuses(code, self.once, path, self.model)
                path.write_text(before)
        self.assertEqual((self.model.jobs, self.status()), ([], "open"))

    def test_a_token_that_can_authorize_is_refused(self):
        both = new_token()
        code = new_token()
        self.access("ana").enroll("dee", "dee", ["reviewer", "participant"], code)
        self.hub.join(code, both)
        self.change(self.reviewer, actor="dee", owner="dee")
        (self.dir / "cy/token").write_text(both)
        self.initialize(self.reviewer)
        with self.authority():
            self.refuses("token_can_authorize", self.once, self.reviewer, self.model)

    def test_the_journal_is_bound_to_its_actor_and_owner(self):
        self.initialize(self.worker)
        for changes in ({"actor": "other"}, {"owner": "other"}):
            before = self.worker.read_text()
            self.change(self.worker, **changes)
            self.refuses("wrong_owner_or_actor", self.once, self.worker, self.model)
            self.worker.write_text(before)

    def test_bad_token_files(self):
        self.initialize(self.worker)
        for content in (b"", b"short", b"\xff" * 40, None):
            path = self.dir / "ben/token"
            path.unlink() if content is None else path.write_bytes(content)
            self.refuses("bad_token_file", self.once, self.worker, self.model)

    def test_identity_is_confirmed_again_after_a_reconnection(self):
        """Another hub that knows the same token as somebody else takes the endpoint over."""
        other_owner = new_token()
        other = self.make_hub("other.db", other_owner)
        self.enroll(other, other_owner, "someone", "ben", "worker", self.tokens["ben-worker"])
        self.initialize(self.worker)
        local_consent.save(self.dir / "ben/consent.json", local_consent.LocalConsent("ben"))
        output, finish, ended = self.background(self.worker, self.model)
        with self.authority():
            self.until(lambda: "local_share_missing" in output.getvalue(), "connected")
        with self.authority(other):
            self.until(lambda: ended, "the service ended")
        self.assertEqual(finish().code, "wrong_actor")
        self.assertEqual(self.model.jobs, [])


class Running(Base):
    @staticmethod
    def answers_after_the_first_look(model):
        """The service pauses once it has started what it can."""
        return mock.patch.object(service, "_pause", lambda *_: model.go.set())

    def test_once_waits_for_a_run_and_delivers_it(self):
        self.initialize(self.worker, self.reviewer)
        self.order()
        model = ScriptedModel(SECRET.encode(), held=True)
        with self.authority(), self.answers_after_the_first_look(model):
            self.assertEqual(self.once(self.worker, model), service.DONE)
            self.assertEqual((len(model.jobs), self.status()), (1, "in_review"))
            self.assertEqual([line["state"] for line in self.lines],
                             ["started", "working", "waiting", "stopped"])
            verdict = ScriptedModel(json.dumps({"verdict": "approved", "note": SECRET}).encode())
            self.assertEqual(self.once(self.reviewer, verdict), service.DONE)
        self.assertEqual((len(verdict.jobs), self.status()), (1, "approved"))

    def test_once_starts_all_there_is_room_for(self):
        self.initialize(self.worker)
        orders = [f"o{n}" for n in range(5)]
        for order_id in orders:
            self.order(order_id)
        model = ScriptedModel(held=True)
        with self.authority(), self.answers_after_the_first_look(model):
            self.assertEqual(self.once(self.worker, model), service.DONE)
        self.assertEqual((len(model.jobs), {self.status(o) for o in orders}), (5, {"in_review"}))
        self.assertEqual(self.lines[1]["runs"], {"running": 5, "lost": 0, "total": 5})

    def test_once_starts_nothing_after_its_first_look(self):
        self.initialize(self.worker)
        self.order("o1")
        self.order("o2")
        model = ScriptedModel(held=True)
        model.capacity = 1
        with self.authority(), self.answers_after_the_first_look(model):
            self.assertEqual(self.once(self.worker, model), service.DONE)
        self.assertEqual((len(model.jobs), self.status("o1"), self.status("o2")),
                         (1, "in_review", "open"))

    def test_once_without_a_hub_is_incomplete(self):
        self.initialize(self.worker)
        self.assertEqual(self.once(self.worker), service.INCOMPLETE)
        self.assertEqual((self.lines[1]["state"], self.lines[1]["hub"]), ("offline", "no_endpoint"))

    def test_once_is_incomplete_if_the_hubs_answer_was_lost(self):
        """The hub did it, and only its answer goes missing. The next look settles it."""
        self.initialize(self.worker)
        self.order()
        model = ScriptedModel()
        for name, runs, after in (("claim", 0, "claimed"), ("submit", 1, "in_review")):
            real = getattr(ProjectClient, name)

            def lost(port, *args, **kwargs):
                real(port, *args, **kwargs)
                raise AnswerLost("no_answer")
            with self.subTest(name), self.authority():
                with mock.patch.object(ProjectClient, name, lost):
                    self.assertEqual(self.once(self.worker, model), service.INCOMPLETE)
                self.assertEqual((len(model.jobs), self.status()), (runs, after))
        with self.authority():
            self.assertEqual(self.once(self.worker, model), service.DONE)
        self.assertEqual((len(model.jobs), self.lines[1]["held"]), (1, {}))

    def test_once_is_incomplete_only_when_its_own_run_raised(self):
        self.initialize(self.worker, self.reviewer)
        # With its one run used up, the reviewer reports a limit and not an uncertain run.
        local_consent.save(self.dir / "cy/consent.json", local_consent.LocalConsent(
            "cy", (local_consent.LocalShare("review", "demo", "model", max_total=1),)))
        for path, order_id, status in ((self.worker, "o1", "working"),
                                       (self.reviewer, "o2", "in_review")):
            self.order(order_id)
            with self.subTest(path.parent.name), self.authority():
                if path == self.reviewer:
                    self.assertEqual(self.once(self.worker), service.DONE)
                model = ScriptedModel()
                with mock.patch.object(model, "run", side_effect=RuntimeError(SECRET)) as run:
                    self.assertEqual(self.once(path, model), service.INCOMPLETE)
                run.assert_called_once()
                self.assertEqual(self.lines[-2]["runs"], {"running": 0, "lost": 0, "total": 1})
                self.assertEqual(self.once(path, model), service.DONE)
                self.assertEqual((model.jobs, self.status(order_id)), ([], status))

    def test_once_is_incomplete_while_a_result_cannot_be_reviewed(self):
        self.initialize(self.worker, self.reviewer)
        self.order()
        model = ScriptedModel(b"not a verdict")
        too_large = mock.patch.object(ProjectClient, "submission",
                                      side_effect=AnswerLost("answer_too_large"))
        with self.authority():
            self.assertEqual(self.once(self.worker), service.DONE)
            for code, runs, how in (("packet_too_large", 0, too_large),
                                    ("bad_verdict", 1, contextlib.nullcontext()),
                                    ("bad_verdict", 1, contextlib.nullcontext())):
                with self.subTest(code), how:
                    self.assertEqual(self.once(self.reviewer, model), service.INCOMPLETE)
                self.assertEqual(list(self.lines[-2]["held"].values()), [code])
                self.assertEqual((len(model.jobs), self.status()), (runs, "in_review"))

    def test_once_reports_unverified_independence_and_how_to_resume(self):
        self.initialize(self.reviewer)
        held = service.Tick(held={"a1": "session_unverified"})
        with mock.patch.object(service.Reviewer, "tick", return_value=held):
            self.assertEqual(self.once(self.reviewer), service.INCOMPLETE)
        advice = self.lines[-2]["advice"]["a1"]
        self.assertTrue(advice["needs_person"])
        self.assertIn("independent reviewer", advice["next"])
        self.assertIn("restart", advice["next"])

    def test_running_review_holds_its_slot_on_restart_even_if_new_work_is_first(self):
        self.initialize(self.worker, self.reviewer)
        consent = self.dir / "cy/consent.json"

        def limit(total):
            share = local_consent.LocalShare("review", "demo", "model", max_open=1,
                                             max_total=total)
            local_consent.save(consent, local_consent.LocalConsent("cy", (share,)))

        def submit(order_id):
            self.order(order_id)
            with mock.patch.object(service, "ProjectClient", return_value=self.access("ben-worker")):
                self.assertEqual(self.once(self.worker), service.DONE)

        limit(2)
        submit("first")
        reviewer = self.access("cy-reviewer")
        answer = b'{"verdict":"approved"}'
        model = RecoveringModel(answer=answer)
        with mock.patch.object(service, "ProjectClient", return_value=reviewer):
            with mock.patch.object(model, "run", side_effect=T3Error) as sent:
                self.assertEqual(self.once(self.reviewer, model), service.INCOMPLETE)
            sent.assert_called_once()
            lost = sent.call_args.args[0].attempt_id
            submit("second")
            queue = sorted(reviewer.review_queue(), key=lambda s: s.order_id, reverse=True)
            for running in (T3Running(), NativeRunning("events_open")):
                with self.subTest(running), \
                        mock.patch.object(reviewer, "review_queue", return_value=tuple(queue)), \
                        mock.patch.object(model, "recover", side_effect=running) as check:
                    self.assertEqual(self.once(self.reviewer, model), service.DONE)
                check.assert_called_once()
                self.assertEqual(check.call_args.args[0].attempt_id, lost)
                self.assertEqual(self.lines[-2]["skipped"], {"second": "local_busy"})
                advice = self.lines[-2]["advice"][lost.removeprefix("review-")]
                self.assertEqual((advice["why"], advice["needs_person"]),
                                 (type(running).__name__, False))
                self.assertEqual((model.jobs, self.status("second")), ([], "in_review"))

            limit(0)
            model.record[lost] = answer
            self.assertEqual(self.once(self.reviewer, model), service.DONE)
            self.assertEqual((self.status("first"), model.jobs), ("approved", []))
            limit(2)
            self.assertEqual(self.once(self.reviewer, model), service.DONE)
            self.assertEqual((self.status("second"), len(model.jobs)), ("approved", 1))

    def test_the_owners_own_limit_holds_for_a_model_without_one(self):
        self.initialize(self.worker)
        local_consent.save(self.dir / "ben/consent.json", local_consent.LocalConsent(
            "ben", (local_consent.LocalShare("s", "demo", "model", max_open=2),)))
        for n in range(4):
            self.order(f"o{n}")
        model = ScriptedModel(held=True)
        with self.authority():
            output, finish, _ = self.background(self.worker, model)
            self.until(lambda: '"working"' in output.getvalue(), "it works")
            time.sleep(0.3)
            self.assertEqual(len(model.jobs), 2)
            model.go.set()
            self.until(lambda: len(model.jobs) == 4, "the others follow")
            self.until(lambda: all(self.status(f"o{n}") == "in_review" for n in range(4)), "done")
            finish()
        said = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(said[1]["skipped"], {"o2": "local_busy", "o3": "local_busy"})

    def test_the_operator_is_told_why_and_what_happens_next(self):
        self.initialize(self.worker)
        for order_id in ("o1", "o2"):
            self.order(order_id)
        model = ScriptedModel(held=True)
        model.capacity = 1
        with self.authority():
            output, finish, _ = self.background(self.worker, model)
            self.until(lambda: '"working"' in output.getvalue(), "it works")
            finish()
            line = json.loads(output.getvalue().splitlines()[1])
            self.assertEqual(line["skipped"], {"o2": "harness_not_ready"})
            advice = line["advice"]["o2"]
            self.assertEqual((advice["why"], advice["needs_person"]), ("capacity", False))

            unready = ScriptedModel()
            unready.probe = lambda: Readiness((Check("installed", True), Check("sign_in", False)))
            self.once(self.worker, unready)
            self.assertEqual(self.lines[1]["advice"]["o2"]["why"], "model,sign_in")
            [lost] = self.lines[1]["held"]
            advice = self.lines[1]["advice"][lost]  # this model cannot recover
            self.assertEqual((advice["why"], advice["needs_person"]), ("RuntimeError", True))
            self.assertIn("cannot look", advice["next"])

    def test_a_lost_answer_is_found_at_the_provider_after_a_restart(self):
        for path, answer, after in ((self.worker, SECRET.encode(), "in_review"),
                                    (self.reviewer, b'{"verdict": "approved"}', "approved")):
            self.initialize(path)
            with self.subTest(path.parent.name), self.authority():
                if path == self.worker:
                    self.order()
                before = RecoveringModel(held=True)
                output, finish, _ = self.background(path, before)
                self.until(lambda: before.jobs, "it was sent")
                finish()
                [sent] = before.jobs

                nothing = RecoveringModel()  # no evidence yet: it stays as it is, and is told
                self.assertEqual(self.once(path, nothing), service.DONE)
                self.assertEqual(nothing.asked, [sent.attempt_id])
                [held] = self.lines[-2]["held"]
                advice = self.lines[-2]["advice"][held]
                self.assertEqual(advice["needs_person"], True)
                self.assertIn("found no answer so far", advice["next"])

                found = RecoveringModel({sent.attempt_id: answer})
                self.assertEqual(self.once(path, found), service.DONE)
                self.assertEqual((self.status(), self.lines[-2]["held"]), (after, {}))
                self.assertEqual(self.lines[-2]["runs"], {"running": 0, "lost": 0, "total": 1})
                for _ in range(2):
                    self.once(path, RecoveringModel({sent.attempt_id: b"another"}))
                self.assertEqual((nothing.jobs, found.jobs, self.status()), ([], [], after))

    def test_a_running_service_finds_a_lost_answer_later(self):
        self.initialize(self.worker)
        self.order()
        model = RecoveringModel()
        with self.authority(), mock.patch.object(model, "run", side_effect=TimeoutError) as run:
            output, finish, _ = self.background(self.worker, model)
            self.until(lambda: len(model.asked) > 2, "it asks again")
            self.assertEqual(self.status(), "working")
            model.record[model.asked[0]] = b"it had finished after all"
            self.until(lambda: self.status() == "in_review", "delivered")
            finish()
        run.assert_called_once()

    def test_once_waits_for_a_search_but_makes_only_one(self):
        self.initialize(self.worker)
        for n in range(3):
            self.order(f"o{n}")
        model = RecoveringModel(held=True)
        with self.authority():
            _, finish, _ = self.background(self.worker, model)
            self.until(lambda: len(model.jobs) == 3, "sent")
            finish()
            slow = RecoveringModel({model.jobs[0].attempt_id: b"answer"})
            slow.capacity = 1
            look = slow.recover
            slow.recover = lambda job: time.sleep(0.1) or look(job)
            self.assertEqual(self.once(self.worker, slow), service.DONE)
        self.assertEqual(sorted(slow.asked), sorted(j.attempt_id for j in model.jobs))
        self.assertEqual(sorted(self.status(f"o{n}") for n in range(3)),
                         ["in_review", "working", "working"])

    def test_a_refused_order_waits_for_its_route_and_delays_no_other(self):
        self.initialize(self.worker)
        self.order("o1", "refused")
        model = RefusingModel()
        with self.authority():
            self.assertEqual(self.once(self.worker, model), service.INCOMPLETE)
            self.assertEqual((self.status("o1"), self.lines[1]["skipped"]),
                             ("open", {"o1": "harness_not_sent"}))
            self.assertEqual(self.lines[1]["advice"]["o1"]["why"], "route_down")
            self.assertFalse(self.lines[1]["advice"]["o1"]["needs_person"])

            model.refused = ("refused",)
            output, finish, _ = self.background(self.worker, model)
            for n in range(2, 6):
                self.order(f"o{n}", f"fine {n}")
                self.until(lambda: self.status(f"o{n}") == "in_review", "not held up")
            self.until(lambda: model.prepared > 4 + 5, "tried again")
            self.assertEqual(len(model.jobs), 4)
            model.refused = ()
            self.until(lambda: self.status("o1") == "in_review", "done once the route is back")
            self.assertEqual(finish(), service.DONE)
        self.assertEqual(len(model.jobs), 5)

    def test_an_order_that_is_refused_again_and_again_costs_few_claims(self):
        self.initialize(self.worker)
        self.order()
        model, now, stop, waits = RefusingModel(), [1000.0], threading.Event(), set()

        def pause(stop, seconds):  # SIMULATED time
            waits.add(seconds)
            now[0] += 1
            if now[0] == 1600:
                stop.set()
        # Exercise the real hub directly. Compressing ten minutes into a tight loop
        # over TCP also measures transient connection failures and their log entries.
        worker = self.access("ben-worker")
        with mock.patch.object(service, "ProjectClient", return_value=worker), \
                mock.patch.object(service, "_pause", pause), \
                mock.patch.object(model_harness, "_now", lambda: now[0]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            service.serve(self.worker, stop, model=model)
        self.assertEqual(model.prepared, 11)  # at 0, 1, 2, 4, 8 and so on, in 600 ticks
        self.assertEqual(len(self.access("ana").attempts()), 11)  # and no claim besides
        self.assertEqual(waits, {0.02})  # other orders are looked for as often as ever
        self.assertEqual(self.status(), "open")
        self.assertLessEqual(len(output.getvalue().splitlines()), 4)  # and it says so once

    def test_a_run_that_proves_itself_unsent(self):
        """That comes after `start`, and is tried again by the worker and by the reviewer."""
        self.initialize(self.worker, self.reviewer)
        self.order("o1")
        with self.authority():
            refuses = ScriptedModel()
            with mock.patch.object(refuses, "run", side_effect=NotSent("no_session")):
                self.assertEqual(self.once(self.worker, refuses), service.INCOMPLETE)
            self.assertEqual((self.status("o1"), self.lines[-2]["runs"]["total"]), ("open", 0))
            self.assertEqual(self.once(self.worker), service.DONE)
            model = ScriptedModel(b'{"verdict": "approved"}')
            real, tries = model.run, []

            def run(job, stop):
                tries.append(job.attempt_id)
                if len(tries) < 4:
                    raise NotSent("no_session")
                return real(job, stop)
            model.run = run
            _, finish, _ = self.background(self.reviewer, model)
            self.until(lambda: self.status("o1") == "approved", "reviewed without a restart")
            finish()
        self.assertEqual((len(tries), len(set(tries)), len(model.jobs)), (4, 1, 1))

    def test_stopping_cuts_every_run_short(self):
        self.initialize(self.worker)
        for n in range(4):
            self.order(f"o{n}")
        model = ScriptedModel(held=True)
        with self.authority():
            output, finish, _ = self.background(self.worker, model)
            self.until(lambda: len(model.jobs) == 4, "all are in progress")
            began = time.monotonic()
            self.assertEqual(finish(), service.DONE)
            self.assertLess(time.monotonic() - began, 5)
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["cut_short"], 4)
            again = ScriptedModel()
            self.assertEqual(self.once(self.worker, again), service.DONE)
            self.assertEqual((again.jobs, len(self.lines[1]["held"])), ([], 4))

    def test_a_run_whose_end_cannot_be_recorded_is_lost_and_not_in_progress(self):
        """Neither mode waits for it, nothing repeats it, and it holds up no other review."""
        real = model_harness._open

        def full_disk(path):
            if threading.current_thread().name == "model-run":
                raise LedgerError("full")
            return real(path)
        self.initialize(self.worker, self.reviewer)
        local_consent.save(self.dir / "cy/consent.json", local_consent.LocalConsent(
            "cy", (local_consent.LocalShare("review", "demo", "model", max_open=1, max_total=2),)))
        self.order("o1")
        verdict = ScriptedModel(b'{"verdict": "approved"}')
        with self.authority():
            self.assertEqual(self.once(self.worker), service.DONE)
            stop = threading.Event()
            timer = threading.Timer(WAIT, stop.set)
            timer.start()
            with mock.patch.object(model_harness, "_open", full_disk), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(service.serve(self.reviewer, stop, model=verdict, once=True),
                                 service.INCOMPLETE)
            timer.cancel()
            self.assertFalse(stop.is_set(), "it ended by itself")

            for order_id, status, runs in (("o2", "approved", 2), ("o3", "in_review", 2)):
                self.order(order_id)
                self.assertEqual(self.once(self.worker), service.DONE)
                self.assertEqual(self.once(self.reviewer, verdict), service.DONE)
                self.assertEqual((self.status("o1"), self.status(order_id), len(verdict.jobs)),
                                 ("in_review", status, runs))
                self.assertEqual(self.lines[-2]["runs"], {"running": 0, "lost": 1, "total": 2})
            self.assertIn("local_total_reached", self.lines[-2]["skipped"].values())

            self.order("o4")
            with mock.patch.object(model_harness, "_open", full_disk):
                output, finish, _ = self.background(self.worker, ScriptedModel())
                self.until(lambda: '"lost": 1' in output.getvalue(), "it is known to be lost")
                self.assertEqual(finish(), service.DONE)
        last, stopped = map(json.loads, output.getvalue().splitlines()[-2:])
        self.assertEqual((last["state"], last["runs"]["running"], stopped["cut_short"]),
                         ("waiting", 0, 0))

    def test_stopping_cuts_a_run_short_and_it_is_never_repeated(self):
        for path, order_status in ((self.worker, "working"), (self.reviewer, "in_review")):
            self.initialize(path)
            with self.subTest(path.parent.name), self.authority():
                if path == self.worker:
                    self.order()
                else:  # a result to review, made by a worker with a new order
                    self.order("o2")
                    self.assertEqual(self.once(self.worker), service.DONE)
                model = ScriptedModel(held=True)
                output, finish, _ = self.background(path, model)
                self.until(lambda: model.jobs, "the run is in progress")
                began = time.monotonic()
                self.assertEqual(finish(), service.DONE)
                self.assertLess(time.monotonic() - began, 5)
                self.assertNotIn(SECRET, output.getvalue())
                again = ScriptedModel()
                self.assertEqual(self.once(path, again), service.DONE)
                self.assertEqual((again.jobs, self.lines[1]["runs"]["running"]), ([], 0))
                self.assertEqual(len(self.lines[1]["held"]), 1)
            self.assertEqual(self.status("o1" if path == self.worker else "o2"), order_status)

    def test_idle_and_offline_services_ask_no_model(self):
        self.initialize(self.worker)
        model = ScriptedModel()
        output, finish, _ = self.background(self.worker, model)
        self.until(lambda: '"offline"' in output.getvalue(), "waiting for a hub")
        with self.authority():
            self.until(lambda: '"waiting"' in output.getvalue(), "connected")
            time.sleep(0.3)
        self.until(lambda: output.getvalue().count('"offline"') == 2, "noticed")
        self.assertEqual(finish(), service.DONE)
        self.assertEqual((model.jobs, model.probes), ([], 1))
        states = [json.loads(line)["state"] for line in output.getvalue().splitlines()]
        self.assertEqual(states, ["started", "offline", "waiting", "offline", "stopped"])

    def test_waits_grow_only_while_something_stays_wrong(self):
        self.initialize(self.worker)
        waits, stop = [], threading.Event()

        def pause(stop, seconds):
            waits.append(seconds)
            if len(waits) == 14:
                stop.set()
        with mock.patch.object(service, "_pause", pause), \
                contextlib.redirect_stdout(io.StringIO()):
            service.serve(self.worker, stop, model=ScriptedModel())
        self.assertEqual(waits[:4], [0.02, 0.04, 0.08, 0.16])
        self.assertEqual(waits[-1], service.MAX_WAIT)
        waits.clear()
        stop.clear()
        with self.authority(), mock.patch.object(service, "_pause", pause), \
                contextlib.redirect_stdout(io.StringIO()):
            service.serve(self.worker, stop, model=ScriptedModel())
        self.assertEqual(set(waits), {0.02})


class Processes(Base):
    """REAL processes, with the configured factory. Its model is never ready, so none runs."""

    def command(self, path, *flags):
        return [sys.executable, "-B", "-m", "swarm.service", str(path), *flags]

    def run_command(self, path, *flags):
        done = subprocess.run(self.command(path, *flags), cwd=ROOT, env=ENV,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stderr, "")
        return done.returncode, [json.loads(line) for line in done.stdout.splitlines()]

    def start(self, path):
        log = open(path.with_suffix(".log"), "wb")
        self.addCleanup(log.close)
        group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        process = subprocess.Popen(self.command(path), cwd=ROOT, env=ENV,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   creationflags=group)
        self.addCleanup(process.wait, WAIT)
        self.addCleanup(process.kill)
        return process, path.with_suffix(".log")

    def test_exit_statuses_and_messages(self):
        self.assertEqual(self.run_command(self.worker), (2, [mock.ANY]))
        code, (line,) = self.run_command(self.worker)
        self.assertEqual((code, line["state"], line["error"], line["detail"]),
                         (2, "refused", "state_missing", "ledger"))
        self.assertEqual(self.run_command(self.worker, "--init")[0], 0)
        self.assertEqual(self.run_command(self.worker, "--init")[0], 2)
        self.assertEqual(self.run_command(self.worker, "--once")[0], 3)
        self.assertEqual(self.run_command(self.dir / "hub.json", "--once")[0], 0)
        self.assertFalse((self.dir / "port").exists())
        with sqlite3.connect(self.dir / "ben/journal.db") as db:
            db.execute("INSERT INTO meta VALUES ('halted:demo', 'hub_restored_from_older_copy')")
        db.close()
        code, lines = self.run_command(self.worker, "--once")
        self.assertEqual((code, lines[-1]["error"], lines[-1]["detail"]),
                         (2, "operator_required", "hub_restored_from_older_copy"))

    def test_no_model_route_comes_along(self):
        """A service loads what its config names. The package's own providers are not special."""
        self.initialize(self.worker)
        code = ("import sys; from swarm import service; service.main([sys.argv[1], '--once'])\n"
                "print([name for name in sys.modules if name in ('owner_models', 'swarm._native',"
                " 'swarm._shared_codex', 'swarm._t3')])")
        done = subprocess.run([sys.executable, "-B", "-c", code, str(self.worker)], cwd=ROOT,
                              env=ENV, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stderr, done.stdout.splitlines()[-1]), ("", "['owner_models']"))
        source = Path(service.__file__).read_text("utf-8").casefold()
        for word in ("claude", "anthropic", "openai", "codex", "gemini", "effort", "prompt"):
            self.assertNotIn(word, source)

    def test_cold_start_in_any_order_a_restart_and_an_interrupt(self):
        self.initialize(self.worker)
        self.order()
        worker, log = self.start(self.worker)
        self.until(lambda: b'"offline"' in log.read_bytes(), "the worker waits for a hub")
        authority, _ = self.start(self.dir / "hub.json")
        self.until(lambda: b"harness_not_ready" in log.read_bytes(), "the worker found it")
        authority.kill()
        authority.wait(WAIT)
        self.until(lambda: log.read_bytes().count(b'"offline"') == 2, "it noticed the crash")
        authority, _ = self.start(self.dir / "hub.json")
        self.until(lambda: log.read_bytes().count(b"harness_not_ready") == 2, "it reconnected")

        for process in (worker, authority):
            self.assertIsNone(process.poll())
            process.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
            self.assertEqual(process.wait(WAIT), 0)
        self.assertFalse((self.dir / "port").exists())
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(lines[0]["model"]["ready"], False)
        self.assertEqual(lines[-1]["state"], "stopped")
        said = log.read_text()
        for hidden in (*self.tokens.values(), SECRET, str(self.dir), self.dir.name):
            self.assertNotIn(hidden, said)
        self.assertEqual(self.status(), "open")

    def test_a_killed_process_never_leads_to_a_second_run(self):
        """REAL process kill in the middle of a SIMULATED model run."""
        script = ("import sys, threading, pathlib; sys.path.insert(0, 'tests')\n"
                  "from test_service import ScriptedModel; from swarm.service import serve\n"
                  "serve(pathlib.Path(sys.argv[1]), threading.Event(),"
                  " model=ScriptedModel(held=True))")
        for path, order_id in ((self.worker, "o1"), (self.reviewer, "o2")):
            self.initialize(path)
            self.order(order_id)
            with self.subTest(path.parent.name), self.authority():
                if path == self.reviewer:
                    self.assertEqual(self.once(self.worker), service.DONE)
                process = subprocess.Popen([sys.executable, "-B", "-c", script, str(path)],
                                           cwd=ROOT, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE)
                with process:
                    while b'"working"' not in process.stdout.readline():
                        self.assertIsNone(process.poll())
                    process.kill()
                model = ScriptedModel()
                for _ in range(2):
                    self.assertEqual(self.once(path, model), service.DONE)
                    self.assertEqual(self.lines[1]["runs"], {"running": 0, "lost": 1, "total": 1})
                    self.assertEqual(len(self.lines[1]["held"]), 1)
                self.assertEqual(model.jobs, [])

    def test_help(self):
        done = subprocess.run([sys.executable, "-B", "-m", "swarm.service", "--help"], cwd=ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0)
        for word in ("--init", "--once", "token_file", "Ctrl+C", "Exit status"):
            self.assertIn(word, done.stdout)


if __name__ == "__main__":
    unittest.main()
