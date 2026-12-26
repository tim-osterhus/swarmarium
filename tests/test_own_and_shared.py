"""One registered worker or reviewer, for its owner and for others.

An owner who gives a role a folder to share keeps that role's own agent as it was: its folder,
program, tools, thread and room. Only work that is the owner's alone, ordered and made, goes
there. Everything else goes to the shared folder, confined, or waits.

REAL: `swarm init`, the hub, its port, the services, files, and the child processes.
SIMULATED: Claude Code and Codex. One small script stands in for both and notes how it was
started. INJECTED: where a test says so, an answer that is lost after the program gave it.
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
from dataclasses import replace
from pathlib import Path
from unittest import mock

from swarm import (
    Hub, OrderSpec, Terms, _native, cli, local_consent, model_harness, new_id, new_token, service,
    sha256_hex, sharing,
)
from swarm.agents import JOBS, make_model
from swarm.harness import Job, NotSent
from swarm.project_port import serve_project

WAIT = 30.0
ANSWER = '{"verdict": "approved"}'  # serves as a result and as a verdict
HELP = " ".join((*sharing._FLAGS, *sharing._PROMISES, "end"))
PROGRAM = f'''
import json, os, sys, time, uuid
from pathlib import Path
program, given = Path(__file__), sys.argv[1:]
if "--help" in given:
    print({HELP!r})
    sys.exit()
notes, place = program.parents[1] / "notes", Path.cwd().name
note = json.dumps({{"program": str(program), "args": given, "cwd": os.getcwd(),
                   "prompt": sys.stdin.buffer.read().decode(),
                   "env": {{name: os.environ.get(name) for name in {list(sharing.ENVIRONMENT)!r}}}}})
draft = notes / f"{{time.time_ns()}}-{{os.getpid()}}.new"
draft.write_text(note)
draft.rename(draft.with_suffix(".json"))
def say(**event): print(json.dumps(event), flush=True)
if given[0] == "exec":
    session = given[-2] if "resume" in given else str(uuid.uuid4())
    say(type="thread.started", thread_id=session)
    say(type="turn.started")
else:
    session = given[given.index("--resume") + 1] if "--resume" in given else str(uuid.uuid4())
    say(type="system", subtype="init", session_id=session, model="m")
while (notes / f"hold-{{place}}").exists():
    time.sleep(0.02)
if (notes / f"die-{{place}}").exists():
    sys.exit(1)
if given[0] == "exec":
    say(type="item.completed", item={{"type": "agent_message", "text": {ANSWER!r}}})
    say(type="turn.completed", usage={{}})
else:
    say(type="assistant", message={{"model": "m", "content": [
        {{"type": "text", "text": {ANSWER!r}}}]}})
    say(type="result", subtype="success", session_id=session, is_error=False, result={ANSWER!r})
'''


class Case:
    """`home` is the owner's own project folder and `surface` the one that is shared."""

    role = None  # the one that is served here
    before = after = None  # the status of an order that this role has not done, and has

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.notes = self.base / "root", self.base / "notes"
        self.home, self.surface = self.base / "home", self.base / "surface"
        for folder in (self.notes, self.home, self.surface):
            folder.mkdir()
        self.own_program, self.shared_program = map(self.program, ("own", "shared"))
        for context in (
                mock.patch("swarm._native._program", lambda path: [sys.executable, path]),
                mock.patch.object(sharing, "_managed", return_value=False),
                mock.patch.dict(os.environ, {  # and nothing installed here is ever found
                    "CLAUDE_CONFIG_DIR": str(self.base / "profile"),
                    "PATH": str(self.own_program.parent)}),
                contextlib.redirect_stdout(io.StringIO())):
            self.enterContext(context)

    def program(self, name):
        path = self.base / name / ("claude.exe" if os.name == "nt" else "claude")
        path.parent.mkdir()
        path.write_text(PROGRAM)
        path.chmod(0o700)
        return path

    # --- the project ---

    def init(self, *flags, provider="claude"):
        """The ordinary command. Only the served role shares a folder."""
        other = "reviewer" if self.role == "worker" else "worker"
        with contextlib.redirect_stderr(io.StringIO()) as problem:
            try:
                status = cli.main(list(map(str, (
                    "init", self.root, "--project", "demo", "--cwd", self.home,
                    f"--{self.role}", provider, f"--{self.role}-executable", self.own_program,
                    f"--{self.role}-share", self.surface, f"--{other}", "claude",
                    f"--{other}-executable", self.own_program, *flags))))
            except SystemExit as end:
                status = end.code
        self.assertEqual(status, 0, problem.getvalue())
        self.config = self.root / self.role / "service.json"
        self.edit_config(interval=0.05)
        self.hub = self.enterContext(Hub(self.root / "hub/hub.db"))
        self.enterContext(serve_project(self.hub, self.root / "hub/port"))
        self.actors = {
            name: self.hub.access((self.root / path).read_text().strip()) for name, path in (
                ("owner", "hub/owner-token"), ("creator", "creator/token"),
                ("worker", "worker/token"))}
        # Cal orders. Bea has a worker of her own.
        self.enroll("owner", "cal", "cal", "creator")
        self.enroll("owner", "bea", "bea", "participant")
        self.enroll("bea", "bea.worker", "bea", "worker")
        self.actors["owner"].offer_share("bea", "bea.worker", Terms())
        self.actors["bea"].consent("bea", Terms())

    def enroll(self, by, actor, principal, role):
        code, token = new_token(), new_token()
        self.actors[by].enroll(actor, principal, [role], code)
        self.hub.join(code, token)
        self.actors[actor] = self.hub.access(token)

    def edit_config(self, **changes):
        body = json.loads(self.config.read_bytes())
        self.config.write_text(json.dumps(body | changes))

    def edit_consent(self, **changes):
        path = self.config.with_name("consent.json")
        found = local_consent.load(path, "owner")
        local_consent.save(path, replace(found, shares=tuple(
            replace(share, **changes) for share in found.shares)))

    def order(self, name, creator="creator", **fields):
        self.actors[creator].create_order(name, OrderSpec("any", f"Do {name}.", **fields))

    def submit(self, name, worker="worker"):
        """A finished result, straight at the hub, whoever's service would have made it."""
        actor = self.actors[worker]
        offer = next(offer for offer in actor.offers() if offer.order_id == name)
        attempt = new_id()
        actor.claim(attempt, name, offer.revision, offer.input_digest, offer.share_id)
        actor.begin(attempt)
        actor.report(attempt, "sent")
        actor.submit(attempt, name.encode(), sha256_hex(name.encode()))

    def give(self, *names):
        """Work for the served role. The owner has the only part in "own..."."""
        for name in names:
            self.order(name, "creator" if name.startswith("own") else "cal")
            if self.role == "reviewer":
                self.submit(name)

    def status(self, name):
        return self.actors["owner"].order(name).status

    def assertDone(self, *names):
        self.assertEqual({n: self.status(n) for n in names}, dict.fromkeys(names, self.after))

    def assertWaiting(self, *names):
        self.assertEqual({n: self.status(n) for n in names}, dict.fromkeys(names, self.before))

    # --- the served role ---

    def once(self):
        """One whole life of the service. Only files are left of the one before."""
        return service.serve(self.config, threading.Event(), once=True)

    @contextlib.contextmanager
    def served(self):
        stop, ended = threading.Event(), []
        thread = threading.Thread(target=lambda: ended.append(service.serve(self.config, stop)))
        thread.start()
        try:
            yield
        finally:
            for hold in self.notes.glob("hold-*"):
                hold.unlink()
            stop.set()
            thread.join(WAIT)
        self.assertEqual(ended, [service.DONE])

    def until(self, condition, what):
        end = time.monotonic() + WAIT
        while not condition():
            self.assertLess(time.monotonic(), end, f"never happened: {what}")
            time.sleep(0.02)

    def calls(self):
        """Every start of a program for a job, by the folder it was started in."""
        found = {"home": [], "surface": []}
        for path in sorted(self.notes.glob("*.json")):
            call = json.loads(path.read_bytes())
            found[Path(call["cwd"]).name].append(call)
        return found

    def assertCalls(self, home, surface):
        found = self.calls()
        self.assertEqual({where: len(calls) for where, calls in found.items()},
                         {"home": home, "surface": surface})
        for call in found["home"]:
            self.assertEqual([flag for flag in sharing._FLAGS if flag in call["args"]], [])
            self.assertEqual(call["env"], {name: os.environ.get(name)
                                           for name in sharing.ENVIRONMENT})
        for call in found["surface"]:
            self.assertEqual([flag for flag in sharing._FLAGS if flag not in call["args"]], [])
            self.assertEqual(call["env"], sharing.ENVIRONMENT)
            self.assertNotIn("--resume", call["args"])
        # Files were put in place for these runs and for no other.
        self.assertEqual({folder.name: len(list(folder.glob(f"{JOBS}/*/job.json")))
                          for folder in (self.home, self.surface)},
                         {"home": home, "surface": surface})
        return found


class Common(Case):
    """What holds for both roles alike."""

    def test_the_share_failing_or_ending_stops_only_the_work_of_others(self):
        self.init()
        self.give("own-1", "cal-1")
        self.once()
        self.assertDone("own-1", "cal-1")
        self.assertCalls(home=1, surface=1)

        (self.surface / "owner-token").write_text(new_token())  # so it is not safe to share now
        self.give("cal-2", "own-2")  # what cannot run is looked at first, and holds up nothing
        self.once()
        self.assertDone("own-2")
        self.assertWaiting("cal-2")
        self.assertCalls(home=2, surface=1)

        (self.surface / "owner-token").unlink()
        self.once()
        self.assertDone("cal-2")
        self.assertCalls(home=2, surface=2)

        self.edit_consent(own_work_only=True)
        self.give("own-3", "cal-3")
        self.once()
        self.assertDone("own-3")
        self.assertWaiting("cal-3")
        self.assertCalls(home=3, surface=2)

    def test_the_owners_own_work_never_moves_to_the_share(self):
        """The other direction: here it is the owner's own folder that cannot be used."""
        self.init()
        away = self.home.rename(self.base / "away")
        self.give("own", "cal")
        self.once()
        self.assertWaiting("own")
        self.assertDone("cal")
        away.rename(self.home)
        self.once()
        self.assertDone("own")
        self.assertCalls(home=1, surface=1)

    def test_a_shared_run_takes_no_room_and_its_withdrawal_ends_only_that(self):
        self.init(f"--{self.role}-capacity", 1)
        (self.notes / "hold-surface").touch()
        with self.served():
            self.give("cal")
            self.until(lambda: self.calls()["surface"], "the shared run")
            self.give("own-1")
            self.until(lambda: self.status("own-1") == self.after, "own work beside it")
            (self.notes / "hold-home").touch()
            self.give("own-2")
            self.until(lambda: len(self.calls()["home"]) == 2, "own work under way")
            self.edit_consent(own_work_only=True)
            self.until(lambda: self.runs_ended() == 2, "the shared run is stopped")
            (self.notes / "hold-home").unlink()
            self.until(lambda: self.status("own-2") == self.after, "own work is not stopped")
        self.assertNotEqual(self.status("cal"), self.after)
        self.assertCalls(home=2, surface=1)

    def runs_ended(self):
        ledger = self.config.with_name("runs.db")
        with contextlib.closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("SELECT COUNT(*) FROM runs WHERE state != 'sent'").fetchone()[0]

    def test_an_unclear_end_is_not_repeated_on_either_route(self):
        self.init()
        for place in ("home", "surface"):
            (self.notes / f"die-{place}").touch()
        self.give("own", "cal")
        self.once()
        self.assertCalls(home=1, surface=1)
        for place in ("home", "surface"):
            (self.notes / f"die-{place}").unlink()
        self.once()
        self.edit_consent(own_work_only=True)
        self.once()
        self.assertCalls(home=1, surface=1)
        for name in ("own", "cal"):
            self.assertNotEqual(self.status(name), self.after)
        self.give("own-next")
        self.once()
        self.assertDone("own-next")

    def test_recovery_advice_follows_the_agent_that_ran(self):
        self.init()
        self.give("own")
        (self.notes / "die-home").touch()
        for _ in range(2):  # include service restart with the same unresolved attempt
            model = make_model(json.loads(self.config.read_bytes())["model"]["options"])
            model.own.recover = None  # only the shared agent can search for an answer
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                service.serve(self.config, threading.Event(), once=True, model=model)
            lines = [json.loads(line) for line in out.getvalue().splitlines()]
            advice, = lines[-2]["advice"].values()
            self.assertTrue(advice["needs_person"])
            self.assertIn("cannot look", advice["next"])
            self.assertFalse(lines[0]["model"]["recovers"])
            self.assertTrue(lines[0]["shared"]["recovers"])
        self.assertCalls(home=1, surface=0)

    def test_a_lost_answer_is_found_on_the_route_that_gave_it(self):
        self.init()
        self.give("own", "cal")
        real = _native.invoke

        def lost(*args):
            real(*args)
            raise RuntimeError("INJECTED: this process never heard the answer")

        with mock.patch.object(_native, "invoke", lost), \
                mock.patch.object(_native, "recover", return_value=None):
            self.once()
        for name in ("own", "cal"):
            self.assertNotEqual(self.status(name), self.after)
        (self.surface / "owner-token").write_text(new_token())  # nothing new could run there
        self.once()
        self.assertDone("own", "cal")
        self.assertCalls(home=1, surface=1)

    def test_personal_thread_and_program_stay_separate_from_shared_calls(self):
        """The owner's own agent goes on in its thread, with its preferences. The worker's is
        not even of the provider that shares."""
        provider = "codex" if self.role == "worker" else "claude"
        thread, model, effort = "the-owners-thread", "the-owners-model", "xhigh"
        self.init(f"--{self.role}-thread", thread, f"--{self.role}-model", model,
                  f"--{self.role}-effort", effort, f"--{self.role}-share-executable",
                  self.shared_program, provider=provider)
        self.give("own-1", "cal-1", "own-2")
        self.once()  # the owner's thread takes one at a time
        self.once()
        self.assertDone("own-1", "own-2", "cal-1")
        found = self.assertCalls(home=2, surface=1)
        for call in found["home"]:
            self.assertEqual(call["program"], str(self.own_program))
            for chosen in (thread, model, effort):
                self.assertIn(chosen, " ".join(call["args"]))
        shared, = found["surface"]
        self.assertEqual(shared["program"], str(self.shared_program))
        for chosen in (thread, model, effort) if provider == "codex" else (thread,):
            self.assertNotIn(chosen, " ".join(shared["args"]))

    def test_a_job_of_unknown_origin_is_never_the_owners(self):
        """Such as one from an older hub or journal, which does not say whose it is."""
        self.init()
        model = make_model(json.loads(self.config.read_bytes())["model"]["options"])
        with contextlib.suppress(NotSent):
            model.run(Job(new_id(), OrderSpec("any", "Whose?")), threading.Event())
        self.assertFalse((self.home / JOBS).exists())
        self.assertEqual(self.calls()["home"], [])

    def test_a_config_from_before_keeps_everything_in_the_share(self):
        """It names no folder of the owner's own, and its share is not one."""
        self.init()
        self.edit_config(model={"factory": "swarm.agents:make_model", "options": {
            "provider": "claude", "cwd": str(self.surface), "share": str(self.surface),
            "state": str(self.root / self.role / "state"),
            "executable": str(self.own_program)}})
        self.edit_consent(own_work_only=False)
        self.give("own", "cal")
        self.once()
        self.assertDone("own", "cal")
        self.assertCalls(home=0, surface=2)


class Worker(Common, unittest.TestCase):
    role, before, after = "worker", "open", "in_review"

    def test_who_ordered_it_decides_and_each_gets_its_own_order(self):
        self.init()
        self.give("own", "cal")
        self.once()
        found = self.assertCalls(home=1, surface=1)
        self.assertIn("Do own.", found["home"][0]["prompt"])
        self.assertNotIn("Do cal.", found["surface"][0]["prompt"])  # it is told where to read it
        for folder, name in ((self.home, "own"), (self.surface, "cal")):
            job, = folder.glob(f"{JOBS}/*/job.json")
            self.assertEqual(json.loads(job.read_bytes())["instructions"], f"Do {name}.")

    def test_the_owners_tools_are_not_offered_to_others(self):
        self.init("--capability", "shell", "--capability", "project.read")
        self.order("own", needs=("shell",))
        self.order("cal-reads", "cal", needs=("project.read",))
        self.order("cal-shell", "cal", needs=("shell",))
        self.once()
        self.assertDone("own", "cal-reads")
        self.assertWaiting("cal-shell")
        shared, = self.assertCalls(home=1, surface=1)["surface"]
        self.assertEqual(shared["args"][shared["args"].index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual({a.order_id for a in self.actors["owner"].attempts()},
                         {"own", "cal-reads"})  # it was not even claimed

    def test_a_refusal_by_the_share_does_not_delay_the_same_order_of_the_owner(self):
        """INJECTED: the shared program proves it sent nothing. SIMULATED: the clock that
        spaces out the tries. The waits double, so at 31 this input next goes there at 60."""
        self.init()
        now, refused, real = [0.0], [], _native.invoke

        def invoke(options, *args):
            if options.get("share"):
                refused.append(now[0])
                raise NotSent("share_busy")
            return real(options, *args)

        same = OrderSpec("any", "The same for both.")
        with mock.patch.object(_native, "invoke", invoke), \
                mock.patch.object(model_harness, "_now", lambda: now[0]), self.served():
            self.actors["cal"].create_order("cal", same)
            # The provider returns before the harness records the retry time.
            # Advance the clock only after that refusal reaches the ledger.
            self.until(lambda: self.runs_ended() >= 1, "a recorded first refusal")
            now[0] = 30.0
            self.until(lambda: 30.0 in refused and self.runs_ended() == len(refused),
                       "a refusal that is followed by a wait")
            now[0] = 31.0
            self.actors["creator"].create_order("own", same)
            self.until(lambda: self.status("own") == self.after, "own work without the wait")
            self.assertNotIn(31.0, refused)
        self.assertWaiting("cal")
        self.assertCalls(home=1, surface=0)


class Reviewer(Common, unittest.TestCase):
    role, before, after = "reviewer", "in_review", "approved"

    def test_first_tick_knows_which_reviewer_failed_in_prepare(self):
        self.init()
        self.give("own", "cal")
        agent = make_model(json.loads(self.config.read_bytes())["model"]["options"])
        agent.own.recover = None
        agent.prepare = agent.own.prepare = mock.Mock(side_effect=RuntimeError)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            service.serve(self.config, threading.Event(), once=True, model=agent)
        advice = json.loads(out.getvalue().splitlines()[-2])["advice"]
        attempts = self.actors["owner"].attempts()
        self.assertEqual({a.order_id: advice[a.attempt_id]["needs_person"] for a in attempts},
                         {"own": True, "cal": False})
        self.assertCalls(home=0, surface=0)

    def test_who_ordered_and_who_made_it_decide_together(self):
        self.init()
        for creator, worker in (("creator", "worker"), ("cal", "worker"),
                                ("creator", "bea.worker"), ("cal", "bea.worker")):
            self.order(f"{creator}-{worker}", creator)
            self.submit(f"{creator}-{worker}", worker)
        self.once()
        self.assertCalls(home=1, surface=3)
        made, = self.home.glob(f"{JOBS}/*/inputs/submission")
        self.assertEqual(made.read_bytes(), b"creator-worker")
        self.assertDone("creator-worker", "cal-worker", "creator-bea.worker", "cal-bea.worker")


if __name__ == "__main__":
    unittest.main()
