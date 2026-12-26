"""The services together, unattended: a real authority process, real sockets and files, real
workers and a reviewer. Only the models are scripted. See `Unattended` for who is who."""

import base64
import contextlib
import io
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path

from swarm import local_consent
from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness, decode_spec, encode_spec
from swarm.hub import Hub
from swarm.local_consent import LocalConsent, LocalShare
from swarm.loopback import AnswerLost, NotDelivered
from swarm.project_port import ProjectClient
from swarm.protocol import Conflict, OrderSpec, Policy, Terms, new_token, sha256_hex
from swarm.service import DONE, ServiceError, serve

ROOT = Path(__file__).resolve().parents[1]
WAIT = 30.0  # seconds before a condition counts as never happening
READY = Readiness((Check("scripted", True),), EXCHANGE_CAPABILITIES, EXCHANGE_CAPABILITIES)
APPROVED = b'{"verdict": "approved", "note": "read in full"}'
NOTES = "﻿naïve ☃\r\n  trailing  \n\n".encode()  # bytes that careless text handling changes
TOTALS = b'{"total": 42}\n'
KINDS = {"ben": ("notes", "extra"), "bea": ("totals",)}


def order(kind, **changes):
    return OrderSpec(kind, f"Do the {kind}.", "Exact.", {"source.txt": f"{kind}\r\n".encode()},
                     **changes)


class ScriptedModel:
    """Answers with fixed bytes, or by kind. While `held` it stays in flight."""

    def __init__(self, answer=b"", *, readiness=READY, held=False, heeds_stop=True):
        self.answer, self.readiness, self.heeds_stop = answer, readiness, heeds_stop
        self.jobs, self.finished, self.go = [], [], threading.Event()
        if not held:
            self.go.set()

    def probe(self):
        return self.readiness

    def run(self, job, stop):
        self.jobs.append(job)
        while not self.go.wait(0.01):
            if self.heeds_stop and stop.is_set():
                raise RuntimeError("stopped with no clear result")
        answer = self.answer(job) if callable(self.answer) else self.answer
        self.finished.append(job.attempt_id)
        return answer

    def kinds(self):
        return sorted(job.spec.kind for job in self.jobs)


class Service:
    """`serve` in a thread, with a trusted model injected."""

    def __init__(self, config, model, *, once=False):
        self.error, self.status, self._stop = None, None, threading.Event()

        def run():
            try:
                self.status = serve(config, self._stop, model=model, once=once)
            except BaseException as error:
                self.error = error
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def join(self):
        self._thread.join(WAIT)
        if self._thread.is_alive():
            raise AssertionError("the service did not end")
        if self.error is not None:
            raise self.error

    def stop(self):
        self._stop.set()
        self.join()


class Unattended(unittest.TestCase):
    """Ana owns the project and her planner creates orders. Ben and Bea each share one worker,
    for different kinds. Cy, a fourth person, reviews."""

    kinds, capabilities = KINDS, ("web.search",)
    models_by_person = {}  # the configured ones. Without one, the test injects its own

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.models, self.services, self.authority = [], [], None
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.addCleanup(self.shut_down)
        self.tokens = {"ana": new_token()}
        (self.folder / "hub").mkdir()
        with Hub.create(self.folder / "hub/hub.db", "demo", "ana", "ana", self.tokens["ana"],
                        policy=Policy(separate_principals=True)) as hub:
            for by, actor_id, principal, role in (
                ("ana", "planner", "ana", "creator"), ("ana", "cy-reviewer", "cy", "reviewer"),
                ("ana", "ben", "ben", "participant"), ("ben", "ben-worker", "ben", "worker"),
                ("ana", "bea", "bea", "participant"), ("bea", "bea-worker", "bea", "worker"),
            ):
                code, self.tokens[actor_id] = new_token(), new_token()
                hub.access(self.tokens[by]).enroll(actor_id, principal, [role], code)
                hub.join(code, self.tokens[actor_id])
            for person, kinds in self.kinds.items():
                for kind in kinds:
                    hub.access(self.tokens["ana"]).offer_share(
                        f"{person}-{kind}", f"{person}-worker", self.terms(kind))
        self.write_json("hub", {"role": "authority", "db": "hub.db", "endpoint": "port"})
        for person, kinds in self.kinds.items():
            self.set_up_role(person, "worker", [
                LocalShare(f"{person}-{kind}", "demo", "model", (kind,)) for kind in kinds])
        self.set_up_role("cy", "reviewer", [
            LocalShare("review", "demo", "model", sum(self.kinds.values(), ()))])
        self.start_authority()
        self.planner = self.client("planner")

    # --- setting up ---

    def terms(self, kind):
        return Terms((kind,), self.capabilities)

    def write_json(self, name, body):
        (self.folder / name).mkdir(exist_ok=True)
        (self.folder / name / "config.json").write_text(json.dumps(body), encoding="utf-8")

    def set_up_role(self, person, role, shares):
        """One person's private folder, and the explicit one-time `--init`."""
        home = self.folder / person
        config = {
            "role": role, "endpoint": "../hub/port", "token_file": "token", "project": "demo",
            "owner": person, "actor": f"{person}-{role}", "consent": "consent.json",
            "ledger": "runs.db", "interval": 0.05,
            "model": self.models_by_person.get(
                person, {"factory": "never_imported:injected_instead", "options": {}})}
        if role == "worker":
            config["journal"] = "journal.db"
        self.write_json(person, config)
        (home / "token").write_text(self.tokens[config["actor"]], encoding="ascii")
        self.agree(person, *shares)
        done = subprocess.run(
            [sys.executable, "-B", "-m", "swarm.service", str(home / "config.json"), "--init"],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def agree(self, person, *shares):
        """Replace what this person's own machine allows."""
        local_consent.save(self.folder / person / "consent.json", LocalConsent(person, shares))

    def consent(self, *people):
        for person in people:
            for kind in self.kinds[person]:
                self.client(person).consent(f"{person}-{kind}", self.terms(kind))

    # --- running ---

    def client(self, actor_id):
        return ProjectClient(self.folder / "hub/port", self.tokens[actor_id])

    def start_authority(self):
        with open(self.folder / "authority.log", "ab") as log:
            self.authority = subprocess.Popen(
                [sys.executable, "-B", "-m", "swarm.service",
                 str(self.folder / "hub/config.json")],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log)

        def answers():
            if self.authority.poll() is not None:
                self.fail((self.folder / "authority.log").read_text(errors="replace"))
            try:
                return self.client("planner").me()
            except (NotDelivered, AnswerLost):
                return None
        self.until(answers, "the authority answers")

    def kill_authority(self):
        """No warning and no cleanup, so its endpoint file stays behind."""
        self.authority.kill()
        self.authority.wait(WAIT)

    def start(self, person, model):
        self.models.append(model)
        service = Service(self.folder / person / "config.json", model)
        self.services.append(service)
        return service

    def once(self, person, model):
        self.models.append(model)
        service = Service(self.folder / person / "config.json", model, once=True)
        service.join()
        self.assertEqual(service.status, DONE)  # it did reach the hub and look

    def shut_down(self):
        for model in self.models:
            model.go.set()
        try:
            for service in self.services:
                service.stop()
        finally:
            if self.authority is not None:
                self.kill_authority()

    def until(self, condition, what):
        deadline = time.monotonic() + WAIT
        while not (found := condition()):
            for service in self.services:
                if service.error is not None:
                    raise AssertionError(f"a service ended before: {what}") from service.error
            if time.monotonic() >= deadline:
                self.fail(f"never happened: {what}")
            time.sleep(0.02)
        return found

    def until_status(self, order_id, status):
        self.until(lambda: self.planner.order(order_id).status == status,
                   f"{order_id} is {status}")

    def local_states(self, person):
        """Where this person's worker has got to, read beside the running service."""
        uri = (self.folder / person / "journal.db").as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            return dict(db.execute("SELECT order_id, state FROM attempts"))

    def assert_undelivered(self, order_id):
        self.assertNotIn(self.planner.order(order_id).status, ("in_review", "approved", "changes"))
        with self.assertRaises(Conflict) as caught:
            self.planner.result(order_id, 1)
        self.assertEqual(caught.exception.code, "not_approved")

    def attempts(self):
        """Everything ever attempted, as the owner sees it once the authority is gone."""
        self.kill_authority()
        with Hub(self.folder / "hub/hub.db") as hub:
            return hub.access(self.tokens["ana"]).attempts()


class Flow(Unattended):
    def test_orders_complete_across_restarts_with_one_run_each(self):
        ben, bea = ScriptedModel(NOTES, held=True), ScriptedModel(TOTALS, held=True)
        cy, unneeded = ScriptedModel(APPROVED), ScriptedModel(b"a second run")
        self.consent("ben", "bea")
        for person, model in (("ben", ben), ("bea", bea), ("cy", cy)):
            self.once(person, model)  # nothing to do, so no model is run
        self.assertEqual((ben.jobs, bea.jobs, cy.jobs), ([], [], []))

        ben_service = self.start("ben", ben)
        self.start("bea", bea)
        self.start("cy", cy)
        specs = {"o-notes": order("notes"), "o-totals": order("totals")}
        for order_id, spec in specs.items():
            self.planner.create_order(order_id, spec)
        self.until(lambda: ben.jobs and bea.jobs, "both models are in flight")

        self.kill_authority()
        ben.go.set()
        bea.go.set()
        for person, order_id in (("ben", "o-notes"), ("bea", "o-totals")):
            self.until(lambda: self.local_states(person)[order_id] == "captured",
                       f"{person} keeps the result while there is no authority")
        ben_service.stop()
        self.start("ben", unneeded)  # Bea's and Cy's services live through all of this
        self.start_authority()

        for order_id, content, worker in (
                ("o-notes", NOTES, ben), ("o-totals", TOTALS, bea)):
            self.until_status(order_id, "approved")
            result = self.planner.result(order_id, 1)
            self.assertEqual((result.content, result.digest), (content, sha256_hex(content)))
            self.assertEqual((result.review.reviewer, result.review.digest),
                             ("cy-reviewer", result.digest))
            self.assertEqual([job.attempt_id for job in worker.jobs], [result.attempt_id])
            self.assertEqual(worker.jobs[0].spec, specs[order_id])
            self.check_review_job(cy, result, specs[order_id])
        self.assertEqual((len(cy.jobs), unneeded.jobs), (2, []))
        for job in ben.jobs + bea.jobs + cy.jobs:
            seen = b"\n".join([encode_spec(job.spec), *job.spec.inputs.values()])
            for token in self.tokens.values():
                self.assertNotIn(token.encode(), seen)
        for private in (*self.tokens.values(), "source.txt", "read in full"):
            self.assertNotIn(private, self.log.getvalue())
        self.assertEqual([a.state for a in self.attempts()], ["submitted", "submitted"])

    def check_review_job(self, model, result, spec):
        """The reviewing model was given the exact order, the exact bytes and their identity."""
        job, = [job for job in model.jobs if job.attempt_id == f"review-{result.attempt_id}"]
        self.assertEqual(job.spec.kind, "review")
        self.assertEqual(set(job.spec.inputs), {"order.json", "submission", "references.json"})
        self.assertEqual(decode_spec(job.spec.inputs["order.json"]), spec)
        self.assertEqual(job.spec.inputs["submission"], result.content)
        self.assertEqual(json.loads(job.spec.inputs["references.json"]), {
            "attempt_id": result.attempt_id, "revision": 1, "digest": result.digest,
            "order_id": result.order_id, "input_digest": spec.digest})

    def test_a_worker_stopped_in_flight_never_runs_that_order_again(self):
        interrupted, after = ScriptedModel(NOTES, held=True), ScriptedModel(b"later")
        self.consent("ben")
        self.planner.create_order("o1", order("notes"))
        service = self.start("ben", interrupted)
        self.until(lambda: interrupted.jobs, "the model is in flight")
        service.stop()
        self.start("ben", after)
        self.planner.create_order("o2", order("extra"))
        self.until_status("o2", "in_review")  # so the new service has looked at `o1` as well
        self.assertEqual((len(interrupted.jobs), after.kinds()), (1, ["extra"]))
        self.assertIn(self.planner.order("o1").status, ("working", "uncertain", "failed"))
        self.assert_undelivered("o1")
        self.assertEqual(len(self.attempts()), 2)

    def test_lost_local_records_stop_the_service(self):
        """An empty ledger or journal could not show that a model had already been run."""
        self.consent("ben")
        self.planner.create_order("o", order("notes"))
        for name in ("runs.db", "journal.db"):
            path = self.folder / "ben" / name
            aside = path.with_suffix(".aside")
            path.rename(aside)
            model = ScriptedModel(NOTES)
            with self.subTest(missing=name):
                with self.assertRaises(ServiceError) as caught:
                    self.once("ben", model)
                self.assertEqual(caught.exception.code, "state_missing")
                self.assertEqual((path.exists(), model.jobs), (False, []))
            path.unlink(missing_ok=True)
            aside.rename(path)
        self.assertEqual(self.planner.order("o").status, "open")


class Configured(Unattended):
    """Both roles as an owner starts them: real processes, and models that only their configs
    name. SIMULATED: the two models, in `owner_models.py`. Ben's starts an agent program that
    may read his project. Cy's checks the result on its own."""

    kinds, capabilities = {"ben": ("archive",)}, ("project.read",)

    def setUp(self):
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.transcript = self.project.parent / f"{self.project.name}.events"
        self.addCleanup(self.transcript.unlink, missing_ok=True)
        self.models_by_person = {
            "ben": {"factory": "owner_models:project_agent", "options": {
                "project": str(self.project), "transcript": str(self.transcript)}},
            "cy": {"factory": "owner_models:archive_reviewer", "options": {}}}
        super().setUp()

    def start_process(self, person):
        home = self.folder / person
        # The same name beside the config must not be what is loaded.
        (home / "owner_models.py").write_text("raise SystemExit('not a trusted place')")
        with open(home / "log", "wb") as log:
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "swarm.service", str(home / "config.json")],
                cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "tests")},
                stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.addCleanup(process.wait, WAIT)
        self.addCleanup(process.kill)

        def waiting():
            self.assertIsNone(process.poll(), (home / "log").read_text(errors="replace"))
            return b'"waiting"' in (home / "log").read_bytes()
        self.until(waiting, f"{person}'s service waits for work")

    def test_a_file_of_the_project_becomes_a_reviewed_artifact(self):
        self.consent("ben")
        for person in ("ben", "cy"):
            self.start_process(person)
        north, south = secrets.randbelow(10**9), secrets.randbelow(10**9)  # nobody knew these
        readings = f"site,count\r\nnorth,{north}\r\nsouth,{south}\r\nnorth,1\r\n".encode()
        (self.project / "readings.csv").write_bytes(readings)
        spec = OrderSpec("archive", "Zip the named project file with its totals for each site.",
                         inputs={"file.txt": b"readings.csv"}, needs=("project.read",))
        self.planner.create_order("o", spec)
        self.until_status("o", "approved")

        result = self.planner.result("o", 1)
        events = [json.loads(line) for line in self.transcript.read_text("utf-8").splitlines()]
        self.assertEqual([event["type"] for event in events], ["started", "tool_use", "result"])
        self.assertEqual((events[1]["name"], events[1]["path"]), ("read_file", "readings.csv"))
        self.assertEqual(result.content, base64.b64decode(events[2]["artifact"]))
        self.assertEqual(result.digest, sha256_hex(result.content))
        self.assertEqual((result.review.reviewer, result.review.digest),
                         ("cy-reviewer", result.digest))
        with self.assertRaises(UnicodeDecodeError):
            result.content.decode()  # so nothing on the way can have treated it as text
        with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
            self.assertEqual(archive.read("readings.csv"), readings)
            self.assertEqual(json.loads(archive.read("totals.json")),
                             {"north": north + 1, "south": south})
        for person in ("ben", "cy"):
            log = (self.folder / person / "log").read_text("utf-8")
            runs = [json.loads(line).get("runs", {}).get("total") for line in log.splitlines()]
            self.assertEqual(max(filter(None, runs)), 1)
            for private in (*self.tokens.values(), self.project.name, "readings", str(north)):
                self.assertNotIn(private, log)
        self.assertEqual([a.state for a in self.attempts()], ["submitted"])


class Permission(Unattended):
    def test_withdrawing_at_the_hub_while_in_flight(self):
        self.revoked_in_flight(lambda: self.client("ben").withdraw("ben-notes"))

    def test_revoking_locally_while_in_flight(self):
        self.revoked_in_flight(lambda: local_consent.revoke(
            self.folder / "ben/consent.json", "ben", "demo", "ben-notes"))

    def revoked_in_flight(self, revoke):
        """The model finishes regardless, which is when a result could leak."""
        secret = b"written under a share that has since ended"
        ben = ScriptedModel(lambda job: secret if job.spec.kind == "notes" else b"extra",
                            held=True, heeds_stop=False)
        bea, cy = ScriptedModel(TOTALS), ScriptedModel(APPROVED)
        self.consent("ben", "bea")
        for person, model in (("ben", ben), ("bea", bea), ("cy", cy)):
            self.start(person, model)
        self.planner.create_order("revoked", order("notes"))
        self.until(lambda: ben.jobs, "the model is in flight")
        revoke()

        self.planner.create_order("unrelated", order("totals"))
        self.until_status("unrelated", "approved")
        self.assertEqual(self.planner.result("unrelated", 1).content, TOTALS)
        self.assertEqual(ben.finished, [])

        ben.go.set()
        self.until(lambda: ben.finished, "the model finishes anyway")
        # Ben's other share still stands. Using it takes his worker past the revoked result.
        self.planner.create_order("other-share", order("extra"))
        self.until_status("other-share", "approved")
        self.assert_undelivered("revoked")
        self.assertEqual((ben.kinds(), len(cy.jobs)), (["extra", "notes"], 2))
        for service in self.services:
            service.stop()
        self.assertEqual(len(self.attempts()), 3)
        for path in (self.folder / "hub").iterdir():
            self.assertNotIn(secret, path.read_bytes(), path.name)

    def test_no_run_until_the_hub_and_this_machine_both_agree(self):
        model = ScriptedModel(NOTES)
        share = LocalShare("ben-notes", "demo", "model", ("notes",))
        self.planner.create_order("o", order("notes"))
        self.once("ben", model)
        self.assertEqual((model.jobs, self.planner.order("o").status), ([], "open"))
        self.consent("ben")
        for shares in ((), (replace(share, kinds=("totals",)),), (replace(share, revoked=True),),
                       (replace(share, own_work_only=True),), (replace(share, max_total=0),)):
            self.agree("ben", *shares)
            with self.subTest(shares=shares):
                self.once("ben", model)
                self.assertEqual((model.jobs, self.planner.order("o").status), ([], "open"))
        self.start("ben", model)
        self.agree("ben", share)  # noticed without a restart
        self.until_status("o", "in_review")
        self.assertEqual(len(model.jobs), 1)

    def test_needs_beyond_the_exchange_must_be_ready_and_confined(self):
        """Both sides share `web.search`. That does not make this model able to do it."""
        wider = EXCHANGE_CAPABILITIES | {"web.search"}
        able = replace(READY, capabilities=wider, confined=wider)
        self.consent("ben")
        self.planner.create_order("o", order("notes", needs=("web.search",)))
        for reason, readiness in (
            ("not able", READY),
            ("able but not confined", replace(able, confined=EXCHANGE_CAPABILITIES)),
            ("not ready", replace(able, checks=(Check("scripted", False),))),
        ):
            model = ScriptedModel(NOTES, readiness=readiness)
            with self.subTest(reason):
                self.once("ben", model)
                self.assertEqual((model.jobs, self.planner.order("o").status), ([], "open"))
        model = ScriptedModel(NOTES, readiness=able)
        self.start("ben", model)
        self.until_status("o", "in_review")
        self.assertEqual(len(model.jobs), 1)


class Reviewing(Unattended):
    def setUp(self):
        super().setUp()
        self.consent("ben", "bea")
        self.start("ben", ScriptedModel(NOTES))
        self.start("bea", ScriptedModel(TOTALS))
        self.planner.create_order("o1", order("notes"))
        self.until_status("o1", "in_review")
        self.share = LocalShare("review", "demo", "model", ("notes", "totals"))

    def assert_only_the_second_is_approved(self, model):
        self.until_status("o2", "approved")
        self.assertEqual(self.planner.result("o2", 1).content, TOTALS)
        self.assertEqual(self.planner.order("o1").status, "in_review")
        self.assert_no_result("o1")
        self.assertEqual(len(model.jobs), 2)

    def assert_no_result(self, order_id):
        with self.assertRaises(Conflict) as caught:
            self.planner.result(order_id, 1)
        self.assertEqual(caught.exception.code, "not_approved")

    def test_no_review_without_local_agreement_and_confinement(self):
        model = ScriptedModel(APPROVED)
        for shares in ((), (replace(self.share, kinds=("totals",)),),
                       (replace(self.share, revoked=True),)):
            self.agree("cy", *shares)
            with self.subTest(shares=shares):
                self.once("cy", model)
                self.assertEqual(model.jobs, [])
        self.agree("cy", self.share)
        unconfined = ScriptedModel(APPROVED, readiness=replace(READY, confined=frozenset()))
        self.once("cy", unconfined)
        self.assertEqual((unconfined.jobs, self.planner.order("o1").status), ([], "in_review"))
        self.start("cy", model)
        self.until_status("o1", "approved")
        self.assertEqual(len(model.jobs), 1)

    def test_scope_narrowed_during_a_review_records_no_verdict(self):
        model = ScriptedModel(APPROVED, held=True, heeds_stop=False)
        self.start("cy", model)
        self.until(lambda: model.jobs, "the review is in flight")
        self.agree("cy", replace(self.share, kinds=("totals",)))
        model.go.set()
        self.until(lambda: model.finished, "the model finishes anyway")
        self.planner.create_order("o2", order("totals"))
        self.assert_only_the_second_is_approved(model)

    def test_an_answer_that_is_not_exactly_a_verdict_approves_nothing(self):
        def answer(job):
            if job.spec.inputs["submission"] == NOTES:
                return b'{"verdict": "approved", "confidence": 1}'
            return APPROVED
        model = ScriptedModel(answer)
        self.start("cy", model)
        self.until(lambda: model.finished, "the malformed answer")
        self.planner.create_order("o2", order("totals"))
        self.assert_only_the_second_is_approved(model)


if __name__ == "__main__":
    unittest.main()
