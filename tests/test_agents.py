"""The adapter for an owner's own agent: files placed, one send recorded, exact results.

REAL: the files, links, receipts, the lookup of a program on PATH, and the model harness with
its ledger.
SIMULATED: every provider module and the sharing boundary. No agent is started anywhere. One
test has the real module try to start an empty file, which no system runs.
"""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from swarm import OrderSpec, _native, agents, model_harness, sharing
from swarm.agents import JOBS, OutputError, make_model
from swarm.harness import EXCHANGE_CAPABILITIES, Job, NotSent, Presence, Progress
from swarm.model_harness import ModelHarness, create_ledger
from swarm.protocol import ReviewPacket, Submission
from swarm.reviewer import RULES, review_spec

ANSWER = b' {"answer":"\xc3\xa9"}\r\n'
WINDOWS = os.name == "nt"


class FakeProvider:
    """SIMULATED. `work` gets the job's folder and does what an agent would do in it."""

    def __init__(self, answer=ANSWER, work=None):
        self.answer, self.work = answer, work or (lambda folder: None)
        self.recovered, self.is_ready = None, True
        self.sent, self.asked = [], []

    def invoke(self, options, prompt, job_dir, stop):
        self.sent.append((options, prompt, job_dir))
        sent = json.loads((job_dir.parent / "sent.json").read_bytes())  # recorded before
        assert job_dir.is_dir() and not list(job_dir.iterdir())
        self.work(Path(sent["folder"]))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def recover(self, options, job_dir, *, report_running=False):
        self.asked.append((options, job_dir))
        return self.recovered

    def session(self, job_dir):
        return "S-1"

    def recorded_session(self, job_dir):
        return "T-1", "codex", self.session(job_dir)

    def ready(self, options):
        if isinstance(self.is_ready, Exception):
            raise self.is_ready
        return self.is_ready


def job(attempt="a1", inputs=None, **fields):
    return Job(attempt, OrderSpec("text", fields.pop("instructions", "Do it."),
                                  inputs=inputs or {}, **fields))


def leave(content):
    return lambda folder: (folder / "output" / "result").write_bytes(content)


def link_folder(link, target):
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class Case(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.root = Path(made.name).resolve()
        self.cwd, self.state = self.root / "project", self.root / "private" / "runs"
        self.cwd.mkdir()
        self.program = self.root / ("tool.exe" if WINDOWS else "tool")
        self.program.write_bytes(b"")
        self.program.chmod(0o700)
        self.provider = FakeProvider()
        self.sharing = types.ModuleType("swarm.sharing")
        self.sharing.for_others = sharing.for_others
        self.sharing.scope = lambda options: EXCHANGE_CAPABILITIES
        patch = mock.patch.dict(sys.modules, {
            "swarm._native": self.provider, "swarm._t3": self.provider,
            "swarm.sharing": self.sharing})
        patch.start()
        self.addCleanup(patch.stop)

    def model(self, **options):
        return make_model({"provider": "codex", "cwd": str(self.cwd), "state": str(self.state),
                           "executable": str(self.program), **options})

    def run_job(self, given=None, model=None):
        return (model or self.model()).run(given or job(), threading.Event())

    def folders(self):
        jobs = self.cwd / JOBS
        return [p for p in jobs.iterdir() if p.is_dir()] if jobs.is_dir() else []

    def prepared(self, given, model=None):
        (model or self.model()).prepare(given)
        [folder] = self.folders()
        return folder, json.loads((folder / "job.json").read_bytes())


class Options(Case):
    def test_making_a_model_touches_nothing(self):
        model = self.model(executable="no-such-program")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         sorted(["project", self.program.name]))
        self.assertFalse(model.probe().ready)

    def test_refused_forms(self):
        for change in ({"provider": "other"}, {"provider": None}, {"cwd": "here"},
                       {"state": None}, {"modle": "x"}, {"model": 5}, {"model": ""},
                       {"capacity": 0}, {"capacity": True}, {"capabilities": "web"},
                       {"capabilities": ["not a name"]}, {"t3_options": []},
                       {"share": str(self.root)}, {"share": "project"}):
            with self.subTest(change), self.assertRaises(ValueError):
                self.model(**change)

    def test_capacity(self):
        self.assertIsNone(self.model().capacity)
        self.assertEqual(self.model(capacity=7).capacity, 7)
        self.assertEqual(self.model(thread="t", capacity=7).capacity, 1)

    def test_share_provider_only_selects_the_separate_confined_agent(self):
        shared = {"share": str(self.root), "share_executable": str(self.program)}
        for options in ({}, {"share_executable": str(self.program)}):
            personal = self.model(share_provider="codex", **options)
            self.assertEqual(personal._options, self.model()._options)
            self.assertIsNone(personal.own)
        with self.assertRaisesRegex(ValueError, "share_provider"):
            self.model(share_provider="codex", share=str(self.cwd))
        with self.assertRaisesRegex(ValueError, "share_provider"):
            self.model(share_provider="t3", **shared)
        for choice in (None, "codex", "claude"):
            with self.subTest(choice):
                model = self.model(provider="t3", thread="own", share_provider=choice, **shared)
                self.assertEqual(model._options["provider"], choice or "claude")
                self.assertNotIn("thread", model._options)
                self.assertEqual(model.own._options["provider"], "t3")
                self.assertEqual(model.own._options["thread"], "own")
                self.assertNotIn("share_provider", model.own._options)
                self.assertNotIn("share", model.own._options)

    def test_options_reach_the_provider_as_given(self):
        given = {"model": "some-model", "effort": "any", "thread": "t", "project": "p",
                 "provider_instance": "i", "t3_options": {"x": [1]}}
        for provider in ("codex", "claude", "t3"):
            with self.subTest(provider):
                self.run_job(job(provider), self.model(provider=provider, **given))
                options = self.provider.sent[-1][0]
                self.assertEqual(options, {
                    **given, "provider": provider, "cwd": str(self.cwd),
                    "state": str(self.state), "executable": str(self.program)})

    def test_absent_and_null_options_are_left_out(self):
        self.run_job(model=self.model(model=None))
        self.assertNotIn("model", self.provider.sent[0][0])

    def test_program_comes_from_the_path(self):
        first, second = self.root / "one", self.root / "two"
        for folder, name in ((first, "codex.cmd" if WINDOWS else "codex"), (second, "codex.exe")):
            folder.mkdir()
            (folder / name).write_bytes(b"")
            (folder / name).chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, (first, second)))}):
            self.run_job(model=self.model(executable=None))
        found = Path(self.provider.sent[0][0]["executable"])
        self.assertEqual(found, second / "codex.exe" if WINDOWS else first / "codex")


class Probe(Case):
    def test_claims_no_confinement(self):
        found = self.model(capabilities=["web.search"]).probe()
        self.assertTrue(found.ready)
        self.assertEqual(found.capabilities, EXCHANGE_CAPABILITIES | {"web.search"})
        self.assertEqual((found.confined, found.kinds), (frozenset(), None))
        self.assertFalse(self.state.exists())

    def test_what_is_missing(self):
        for name, change in (("project_folder", {"cwd": str(self.root / "gone")}),
                             ("private_state", {"state": str(self.program)}),
                             ("program", {"executable": str(self.root / "gone")})):
            with self.subTest(name):
                found = self.model(**change).probe()
                self.assertEqual([c.name for c in found.checks if not c.ok], [name])

    def test_t3_answers_for_itself(self):
        for answer, ready in ((True, True), (False, False), (OSError("x"), False)):
            with self.subTest(answer):
                self.provider.is_ready = answer
                self.assertIs(self.model(provider="t3").probe().ready, ready)

    def test_sharing_is_asked_each_time_and_only_if_chosen(self):
        asked = []
        scope = EXCHANGE_CAPABILITIES | {"project.read"}
        self.sharing.scope = lambda options: asked.append(options["share"]) or scope
        self.model().probe()
        self.assertEqual(asked, [])
        model = self.model(share=str(self.cwd), capabilities=["web.search"])
        for _ in range(2):
            found = model.probe()
        self.assertEqual(asked, [str(self.cwd)] * 2)
        self.assertTrue(found.ready)
        self.assertEqual(found.confined, scope)
        self.assertEqual(found.capabilities, scope | {"web.search"})

    def test_sharing_fails_closed(self):
        self.sharing.scope = mock.Mock(side_effect=RuntimeError("no"))
        model = self.model(share=str(self.cwd))
        found = model.probe()
        self.assertEqual((found.ready, found.confined), (False, frozenset()))
        with self.assertRaises(NotSent):
            model.prepare(job())
        self.assertEqual(self.folders(), [])

    def test_a_scope_that_holds_to_nothing_is_no_sharing(self):
        self.sharing.scope = lambda options: frozenset()
        model = self.model(share=str(self.cwd))
        found = model.probe()
        self.assertEqual([c.name for c in found.checks if not c.ok], ["sharing"])
        self.assertEqual((found.ready, found.confined), (False, frozenset()))
        with self.assertRaisesRegex(NotSent, "^sharing_unavailable$"):
            model.prepare(job())
        self.assertEqual(self.folders(), [])
        self.assertTrue(self.model().probe().ready)  # the owner's own work is not affected

    def test_what_cannot_be_shared(self):
        """Private records in the shared folder, and T3, which nothing holds to a folder."""
        for change in ({"state": str(self.cwd / "runs")}, {"provider": "t3"}):
            with self.subTest(change):
                model = self.model(share=str(self.cwd), **change)
                found = model.probe()
                self.assertEqual((found.ready, found.confined), (False, frozenset()))
                with self.assertRaises(NotSent):
                    model.prepare(job())


class Prepare(Case):
    def test_inputs_keep_their_full_names(self):
        inputs = {"a.txt": b"\r\n\xff", "src/deep/b.py": b"", "job.json": b"theirs"}
        folder, listed = self.prepared(job(inputs=inputs, acceptance="Good."))
        for name, content in inputs.items():
            self.assertEqual((folder / "inputs" / name).read_bytes(), content)
        self.assertEqual({i["name"]: i["path"] for i in listed["inputs"]},
                         {name: f"inputs/{name}" for name in inputs})
        self.assertEqual((listed["instructions"], listed["acceptance"]), ("Do it.", "Good."))
        self.assertEqual((self.cwd / JOBS / ".gitignore").read_bytes(), b"*\n")
        self.assertFalse(self.state.exists())

    def test_every_other_name_gets_a_path_too(self):
        names = ["../../escape.txt", "/etc/passwd", "a", "a/b", "x/../y.png", "n" * 300 + ".csv",
                 "nul\0l", "\ud800.txt", "C:\\x.txt" if WINDOWS else "./z"]
        inputs = {name: str(i).encode() for i, name in enumerate(names)}
        folder, listed = self.prepared(job(inputs=inputs))
        self.assertEqual([i["name"] for i in listed["inputs"]], names)
        for entry in listed["inputs"]:
            path = (folder / entry["path"]).resolve()
            self.assertTrue(path.is_relative_to(folder))
            self.assertEqual(path.read_bytes(), inputs[entry["name"]])
        paths = {i["name"]: i["path"] for i in listed["inputs"]}
        self.assertEqual(paths["../../escape.txt"], "renamed/0001.txt")
        self.assertEqual(paths["a"], "inputs/a")
        self.assertEqual(paths["a/b"], "renamed/0004")

    def test_names_that_differ_only_in_case(self):
        folder, listed = self.prepared(job(inputs={"A.txt": b"1", "a.txt": b"2"}))
        self.assertEqual([(folder / i["path"]).read_bytes() for i in listed["inputs"]],
                         [b"1", b"2"])

    def test_refusals_prove_nothing_was_sent_and_leave_nothing(self):
        for given, change in ((job(needs=("camera",)), {}),
                              (job(instructions="\ud800"), {}),
                              (job(), {"cwd": str(self.root / "gone")}),
                              (job(), {"executable": str(self.root / "gone")})):
            with self.subTest(change), self.assertRaises(NotSent):
                self.model(**change).prepare(given)
        self.assertEqual(self.folders(), [])
        self.model(capabilities=["camera"]).prepare(job(needs=("camera",)))

    def test_a_full_disk_leaves_nothing(self):
        real = agents._write_new

        def write(path, content):
            if path.name != ".gitignore":
                raise OSError("SIMULATED: disk full")
            real(path, content)

        with mock.patch.object(agents, "_write_new", write), self.assertRaises(NotSent):
            self.model().prepare(job(inputs={"a": b"1"}))
        self.assertEqual(self.folders(), [])

    def test_a_linked_jobs_folder_is_refused(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        link_folder(self.cwd / JOBS, elsewhere)
        with self.assertRaises(NotSent):
            self.model().prepare(job())
        self.assertEqual(list(elsewhere.iterdir()), [])


class Run(Case):
    def test_exact_final_text(self):
        model, given = self.model(), job(inputs={"a.txt": b"1"}, acceptance="Be right.")
        model.prepare(given)
        self.assertEqual(self.run_job(given, model), ANSWER)
        [folder] = self.folders()  # what was prepared is what was used
        [(_, prompt, job_dir)] = self.provider.sent
        for part in ("Do it.", "Be right.", str(folder / "inputs"), str(folder / "job.json"),
                     str(folder / "output" / "result")):
            self.assertIn(part, prompt)
        self.assertTrue(job_dir.is_relative_to(self.state))
        self.assertNotIn(str(self.state), prompt)

    def test_output_file_wins_and_is_exact(self):
        for content in (b"\x89PNG\r\n\x1a\n\0", b""):
            with self.subTest(content):
                self.provider.work = leave(content)
                self.assertEqual(self.run_job(job(f"a{len(content)}")), content)

    def test_private_state_never_holds_the_order_or_result(self):
        self.provider.work = leave(b"RESULT-BYTES")
        self.run_job(job(instructions="ORDER-TEXT", inputs={"a": b"INPUT-BYTES"}),
                     self.model(share=str(self.cwd), t3_options={"key": "SECRET"}))
        held = b"".join(p.read_bytes() for p in self.state.rglob("*") if p.is_file())
        for text in (b"RESULT-BYTES", b"ORDER-TEXT", b"INPUT-BYTES", b"SECRET"):
            self.assertNotIn(text, held)

    def test_a_linked_output_is_not_read(self):
        secret = self.root / "secret"
        secret.mkdir()
        (secret / "result").write_bytes(b"secret")

        def swap(folder):
            (folder / "output").rmdir()
            link_folder(folder / "output", secret)

        self.provider.work = swap
        with self.assertRaises(OutputError):
            self.run_job()

    def test_an_output_that_is_a_folder_or_file_link(self):
        self.provider.work = lambda folder: (folder / "output" / "result").mkdir()
        with self.assertRaises(OutputError):
            self.run_job()

        def link(folder):
            try:
                os.symlink(self.program, folder / "output" / "result")
            except OSError:
                self.skipTest("this account may not make symbolic links")

        self.provider.work = link
        with self.assertRaises(OutputError):
            self.run_job(job("a2"))

    def test_only_tags_that_lead_elsewhere_are_links(self):
        for tag, link in ((0xA0000003, True), (0xA000000C, True), (0x9000001A, False), (0, False)):
            info = types.SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=tag)
            self.assertIs(agents._is_link(info), link)

    def test_never_sends_twice(self):
        self.run_job()
        for given in (job(), job(instructions="Something else.")):
            with self.assertRaises(RuntimeError) as caught:
                self.run_job(given)
            self.assertNotIsInstance(caught.exception, NotSent)
        self.assertEqual((len(self.provider.sent), len(self.folders())), (1, 1))

    def test_two_models_race_for_one_attempt(self):
        models = [self.model(), self.model()]
        for model in models:
            model.prepare(job())
        self.run_job(model=models[0])
        with self.assertRaises(RuntimeError):
            self.run_job(model=models[1])
        self.assertEqual((len(self.provider.sent), len(self.folders())), (1, 1))

    def test_stopped_before_sending(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(NotSent):
            self.model().run(job(), stop)
        self.assertEqual((self.provider.sent, self.folders()), ([], []))

    def test_only_the_provider_can_prove_that_nothing_was_sent(self):
        class T3NotSent(RuntimeError):
            pass

        self.provider.T3NotSent = T3NotSent
        self.provider.answer = T3NotSent("busy")
        with self.assertRaises(NotSent):
            self.run_job(model=self.model(provider="t3"))
        self.assertEqual(self.folders(), [])
        self.provider.answer = RuntimeError("unclear")
        with self.assertRaises(RuntimeError) as caught:
            self.run_job(job("a2"))
        self.assertNotIsInstance(caught.exception, NotSent)
        self.assertEqual(len(self.folders()), 1)

    def test_an_order_too_long_for_one_message_goes_in_a_file(self):
        self.provider.MAX_PROMPT = 5000
        long = "Do it. " * 1000
        self.run_job(job(instructions=long, acceptance="Be right."))
        [(_, prompt, _)], [folder] = self.provider.sent, self.folders()
        self.assertLess(len(prompt), 5000)
        self.assertIn(str(folder / "order.txt"), prompt)
        text = (folder / "order.txt").read_text("utf-8")
        self.assertTrue(long in text and "Be right." in text)

    def test_nothing_that_others_wrote_is_in_the_prompt_of_a_shared_agent(self):
        given = job("a-@id", {"@in/secret.md": b"1", "../@up.txt": b"2"}, acceptance="@/etc/b",
                    instructions="Read @~/.ssh/id and /run @agent-x")
        self.run_job(given, self.model(share=str(self.cwd)))
        [(_, prompt, _)], [folder] = self.provider.sent, self.folders()
        self.assertNotIn("@", prompt.replace(str(folder), ""))
        self.assertNotIn("/run", prompt)
        self.assertIn(str(folder / "order.txt"), prompt)
        self.assertIn(str(folder / "job.json"), prompt)
        text = (folder / "order.txt").read_text("utf-8")
        self.assertIn(given.spec.instructions, text)
        self.assertIn(given.spec.acceptance, text)
        # The same prompt whatever the order says, but for its folder.
        self.run_job(job("a2", {"x": b"", "y": b""}), self.model(share=str(self.cwd)))
        [other] = [f for f in self.folders() if f != folder]
        self.assertEqual(self.provider.sent[1][1].replace(str(other), ""),
                         prompt.replace(str(folder), ""))

    def test_the_owners_own_order_is_given_as_it_is(self):
        self.run_job(job(instructions="Read @notes.md"))
        [(_, prompt, _)], [folder] = self.provider.sent, self.folders()
        self.assertIn("Read @notes.md", prompt)
        self.assertFalse((folder / "order.txt").exists())

    def test_a_reviewer_gets_its_own_instructions_and_the_whole_packet(self):
        spec = OrderSpec("text", "ORDERED @x", "Good.", {"order.txt": b"theirs"})
        found = Submission("w1", "o1", 1, spec.digest, "text", True, "0" * 64, 0.0)
        review = review_spec(ReviewPacket(found, spec, b"SUBMITTED"))
        for change in ({}, {"share": str(self.cwd)}):
            with self.subTest(change):
                given = Job(f"review-{len(change)}", review)
                self.run_job(given, self.model(**change))
                _, prompt, job_dir = self.provider.sent[-1]
                folder = Path(json.loads((job_dir.parent / "sent.json").read_bytes())["folder"])
                told = (folder / "order.txt").read_text("utf-8") if change else prompt
                self.assertIn(RULES, told)
                self.assertEqual(RULES in prompt, not change)
                self.assertNotIn("ORDERED", told + prompt)
                for name, content in review.inputs.items():
                    self.assertEqual((folder / "inputs" / name).read_bytes(), content)

    def test_jobs_at_the_same_time_stay_apart(self):
        model, meet = self.model(), threading.Barrier(4)

        def work(folder):
            meet.wait(20)
            (folder / "output" / "result").write_bytes((folder / "inputs" / "in").read_bytes())

        self.provider.work, found = work, {}

        def one(n):
            found[n] = self.run_job(job(f"a{n}", {"in": str(n).encode()}), model)

        threads = [threading.Thread(target=one, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(found, {n: str(n).encode() for n in range(4)})


class Unsent(Case):
    """An attempt that provably was not sent can be made again under the same id, as a review
    is. SIMULATED: `T3NotSent`, the provider's files and a disk that fails."""

    MANY = 5

    class T3NotSent(RuntimeError):
        pass

    def setUp(self):
        super().setUp()
        self.ledger, self.now = self.root / "runs.db", 1000.0
        create_ledger(self.ledger)
        self.enterContext(mock.patch.object(model_harness, "_now", lambda: self.now))
        self.provider.T3NotSent = self.T3NotSent
        self.provider.work = self.leave_record

    def leave_record(self, folder):
        (self.provider.sent[-1][2] / "request.json").write_bytes(b"{}")

    def harness(self, **options):
        harness = ModelHarness(self.model(**options), self.ledger)
        self.addCleanup(harness.close)
        return harness

    def attempt(self, harness):
        """Start `a1` as a reviewer does, without identifiers, and see how it ends."""
        self.now += 1000  # past any pause between two tries
        harness.start(job())
        end = time.monotonic() + 30
        while harness.active:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.002)
        return harness.observe(job())

    def records(self):
        return sorted(p.name for p in self.state.iterdir())

    def assertUnsent(self, harness):
        self.attempt(harness)
        self.assertIs(harness.lookup(job()).presence, Presence.ABSENT)
        self.assertEqual((self.records(), self.folders(), harness.usage()), ([], [], (0, 0)))

    def assertAnsweredOnce(self, harness):
        before = len(self.provider.sent)
        self.provider.answer = ANSWER
        seen = self.attempt(harness)
        self.assertEqual((seen.progress, seen.result), (Progress.RESULT, ANSWER))
        for again in (harness, self.harness()):
            self.assertEqual(self.attempt(again).result, ANSWER)
        self.assertEqual(len(self.provider.sent), before + 1)
        self.assertEqual((len(self.records()), harness.usage()), (1, (0, 1)))

    def many(self, provider, error):
        self.provider.answer = error
        harness = self.harness(provider=provider)
        for _ in range(self.MANY):
            self.assertUnsent(harness)
        for _ in range(self.MANY):
            harness = self.harness(provider=provider)
            self.assertUnsent(harness)
        self.assertEqual(len(self.provider.sent), 2 * self.MANY)
        self.assertAnsweredOnce(harness)

    def test_any_number_of_times_and_across_restarts(self):
        self.many("codex", NotSent("not_started"))

    def test_any_number_of_times_in_a_busy_thread(self):
        self.many("t3", self.T3NotSent("the thread is busy"))

    def test_a_program_that_really_does_not_start(self):
        """REAL: the native module. The program is an empty file."""
        # Reuse the original module so the package and later tests keep the same reference.
        with mock.patch.dict(sys.modules, {"swarm._native": _native}):
            with mock.patch.object(_native, "invoke", wraps=_native.invoke) as invoke:
                for _ in range(self.MANY):
                    harness = self.harness()
                    self.assertUnsent(harness)
                    self.assertEqual(harness.refusal(job().spec.digest), "not_started")
                self.assertEqual(invoke.call_count, self.MANY)
        self.assertAnsweredOnce(self.harness())

    def test_an_unclear_end_after_them_is_the_last(self):
        self.provider.answer = NotSent("busy")
        for _ in range(self.MANY):
            self.assertUnsent(self.harness())
        self.provider.answer = RuntimeError("unclear")
        self.attempt(self.harness())
        [kept] = self.state.glob("*/provider/request.json")
        self.provider.answer = NotSent("busy")
        for _ in range(2):
            harness = self.harness()
            with self.assertRaises(RuntimeError):
                harness.start(job())
            self.assertIs(harness.lookup(job()).presence, Presence.UNKNOWN)
            with self.assertRaises(RuntimeError):  # the record alone is enough to refuse
                self.run_job()
        self.assertEqual(len(self.provider.sent), self.MANY + 1)
        self.assertTrue(kept.exists())

    def test_a_record_that_could_only_be_made_in_part(self):
        write, mkdir = agents._write_new, Path.mkdir

        def no_file(path, content):
            if path.name == "sent.json":
                path.write_bytes(content[:5])
                raise OSError("SIMULATED: disk full")
            write(path, content)

        def no_folder(path, *args, **kwargs):
            if path.name == "provider":
                raise OSError("SIMULATED: disk full")
            mkdir(path, *args, **kwargs)

        for patch in (mock.patch.object(agents, "_write_new", no_file),
                      mock.patch.object(Path, "mkdir", no_folder)):
            with patch:
                for _ in range(self.MANY):
                    self.assertUnsent(self.harness())
        self.assertEqual(self.provider.sent, [])
        self.assertAnsweredOnce(self.harness())

    def test_a_loser_leaves_the_record_of_the_winner(self):
        loser, seen = self.model(), []
        loser.prepare(job())

        def work(folder):
            before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
            for model in (loser, self.model()):  # one is past `prepare`, and one is not
                with self.assertRaises(RuntimeError) as caught:
                    self.run_job(model=model)
                self.assertNotIsInstance(caught.exception, NotSent)
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            self.assertTrue(folder.is_dir())
            seen.append(len(before))

        self.provider.work, self.provider.answer = work, NotSent("busy")
        with self.assertRaises(NotSent):
            self.run_job()
        self.assertEqual((seen, self.records(), len(self.provider.sent)), ([1], [], 1))

    def test_a_claim_made_during_a_release_is_not_touched(self):
        rename, second = os.rename, []

        def then_another_sender(source, target):
            rename(source, target)
            if not second:
                second.append(target)
                self.provider.answer = ANSWER
                second.append(self.run_job())

        self.provider.answer = NotSent("busy")
        with mock.patch("os.rename", then_another_sender), self.assertRaises(NotSent):
            self.run_job()
        self.assertEqual(second[1], ANSWER)
        [record] = self.state.iterdir()
        self.assertEqual(sorted(p.name for p in record.iterdir()),
                         ["done.json", "provider", "sent.json"])
        self.provider.recovered = ANSWER
        self.assertEqual(self.model().recover(job()), ANSWER)
        with self.assertRaises(RuntimeError):
            self.run_job()

    def test_many_senders_at_once_send_once(self):
        lock, inside, answered, wrong = threading.Lock(), [], [], []

        def invoke(options, prompt, job_dir, stop):
            if not lock.acquire(blocking=False):
                wrong.append("two at once")
                raise RuntimeError
            try:
                inside.append(job_dir)
                (job_dir / "request.json").write_bytes(b"{}")
                if len(inside) <= 20:
                    raise NotSent("busy")
                answered.append(job_dir)
                return ANSWER
            finally:
                lock.release()

        def send():
            end = time.monotonic() + 60
            while not answered and time.monotonic() < end:
                try:
                    self.run_job()
                except (NotSent, RuntimeError):
                    pass
                except BaseException as exc:
                    wrong.append(exc)

        self.provider.invoke = invoke
        threads = [threading.Thread(target=send) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        self.assertEqual((wrong, len(inside), len(answered)), ([], 21, 1))
        [done] = self.state.glob("*/done.json")
        self.assertEqual(done.parent, answered[0].parent)

    def test_a_record_that_is_in_use(self):
        rename, tries = os.rename, []

        def busy(source, target):
            tries.append(source)
            if len(tries) <= 2:
                raise PermissionError("SIMULATED: in use")
            rename(source, target)

        self.provider.answer = NotSent("busy")
        with mock.patch("os.rename", busy):
            self.assertUnsent(self.harness())
        self.assertEqual(len(tries), 3)

    def test_a_record_that_cannot_be_released_still_forbids_a_send(self):
        self.provider.answer = NotSent("busy")
        for number, error in enumerate((PermissionError(), OSError())):
            with self.subTest(error), mock.patch("os.rename", side_effect=error), \
                    mock.patch.object(agents, "RELEASE_SECONDS", 0):
                with self.assertRaisesRegex(NotSent, "^busy$"):
                    self.run_job(job(f"b{number}"))
                with self.assertRaises(RuntimeError) as caught:
                    self.model().prepare(job(f"b{number}"))
                self.assertNotIsInstance(caught.exception, NotSent)
        self.assertEqual(len(list(self.state.glob("*/provider/request.json"))), 2)


class RealModules(unittest.TestCase):
    """REAL: the provider modules, imported only. The fakes above must not hide a new name."""

    def test_what_the_adapter_relies_on(self):
        from swarm import _native, _t3
        for module in (_native, _t3):
            self.assertTrue(callable(module.invoke) and callable(module.recover))
            self.assertTrue(callable(module.session))
        self.assertTrue(callable(_t3.ready) and issubclass(_t3.T3NotSent, Exception))
        self.assertGreater(_t3.MAX_PROMPT, 5000)


class Recover(Case):
    def cut_short(self, work=None, **options):
        """The agent finished, and this process ended before it heard so."""
        self.provider.work = work or self.provider.work
        self.provider.answer = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_job(model=self.model(**options))

    def test_needs_proof_of_completion(self):
        self.assertIsNone(self.model().recover(job()))
        self.assertEqual(self.provider.asked, [])  # nothing was sent, so there is nothing to ask
        self.cut_short(leave(b"half"))
        self.assertIsNone(self.model().recover(job()))
        self.provider.recovered = ANSWER
        self.assertEqual(self.model().recover(job()), b"half")
        self.assertEqual(len(self.provider.sent), 1)

    def test_final_text(self):
        self.cut_short()
        self.provider.recovered = ANSWER
        for _ in range(2):
            self.assertEqual(self.model().recover(job()), ANSWER)

    def test_other_input_under_the_same_attempt(self):
        self.cut_short()
        self.provider.recovered = ANSWER
        self.assertIsNone(self.model().recover(job(instructions="Something else.")))
        self.assertEqual(self.provider.asked, [])

    def test_asks_the_provider_that_was_used(self):
        self.cut_short(provider="claude", model="old")
        self.provider.recovered = ANSWER
        other = self.model(provider="t3", model="new", thread="t")
        self.assertEqual(other.recover(job()), ANSWER)
        [(options, job_dir)] = self.provider.asked
        self.assertEqual((options["provider"], options["model"]), ("claude", "old"))
        self.assertNotIn("thread", options)
        self.assertEqual(job_dir, self.provider.sent[0][2])

    def test_a_result_that_was_read_cannot_change_later(self):
        self.provider.work = leave(b"first")
        self.run_job()
        self.provider.recovered = ANSWER
        self.assertEqual(self.model().recover(job()), b"first")
        [folder] = self.folders()
        leave(b"second")(folder)
        self.assertIsNone(self.model().recover(job()))

    def test_text_that_was_accepted_outlasts_the_project_folder(self):
        self.run_job()
        self.provider.recovered = ANSWER
        [folder] = self.folders()
        folder.rename(self.root / "moved")
        self.assertEqual(self.model().recover(job()), ANSWER)

    def test_an_unusable_output_is_no_result(self):
        self.cut_short(lambda folder: (folder / "output" / "result").mkdir())
        self.provider.recovered = ANSWER
        self.assertIsNone(self.model().recover(job()))

    def test_a_damaged_record_is_no_result(self):
        self.cut_short()
        self.provider.recovered = ANSWER
        [sent] = self.state.glob("*/sent.json")
        sent.write_bytes(b'{"attempt_id"')
        self.assertIsNone(self.model().recover(job()))


if __name__ == "__main__":
    unittest.main()
