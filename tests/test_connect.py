"""Connecting to a project on another computer: review, agree, start, stop and end it.

REAL: the hub and its loopback port, `swarm.sharing`, the services, files, processes and
remote.json with the client that reads it. SIMULATED: the HTTPS request and the sign-in of
`swarm.remote`, whose calls go to the loopback port here, the project's side of pairing, and Codex.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import Hub, OrderSpec, Policy, Terms, _native, connect, new_token, remote, service, sharing
from swarm.cli import main
from swarm.loopback import AnswerLost, LoopbackClient, NotDelivered
from swarm.project_port import ProjectClient, serve_project
from swarm.protocol import Denied
from test_shared_codex import PROGRAM

ORIGIN = "https://project.example"
CODE = Path(connect.__file__).resolve().parents[1]
# Also has a sign-in for each profile, and notes the profile and anything that it should not
# have been given.
CODEX = '''
import os, sys
from pathlib import Path
if sys.argv[1:] == ["login", "status"]:
    print("Logged in as ben@private.example")
    sys.exit((Path(os.environ["CODEX_HOME"]) / "signed-out").exists())
''' + PROGRAM.replace("\nassert \"SWARM_TOKEN\"", '''
(here / "profile").write_text(os.environ.get("CODEX_HOME", ""))
(here / "leaked").write_text(" ".join(k for k in os.environ if "PRIVATE" in k))
assert "SWARM_TOKEN"''', 1)

# What stands in for the network, also in processes that these tests start.
NETWORK = f'''
import json, sys
from pathlib import Path
sys.path.insert(0, {str(CODE)!r})
from swarm import _native, connect, remote
from swarm.loopback import LoopbackClient, NotDelivered
def install(root):
    def exchange(endpoint, token, method, control, parts, arrived, timeout):
        try:
            port = int((root / "port").read_text())
            token = json.loads((root / "tokens").read_text())[token]
        except (OSError, KeyError):
            raise NotDelivered("unreachable") from None
        return LoopbackClient(port, token)._exchange(
            endpoint["project"] + "/" + method, control, parts, arrived)
    remote.exchange = exchange
    _native._program = lambda path: [sys.executable, path]
'''


class Project:
    """The other computer. It alone has the real tokens, and knows which devices use them."""

    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.owner, self.creator, self.person = new_token(), new_token(), new_token()
        self.workers, self.offers, self.paired, self.tokens = {}, [], {}, {}
        self.pairings, self.taken = 0, set()
        with Hub.create(root / "hub.db", "demo", "owner", "ana", self.owner,
                        policy=Policy(separate_principals=True)) as hub:
            for name, principal, role, token in (
                    ("creator", "ana", "creator", self.creator),
                    ("ben.person", "ben", "participant", self.person)):
                code = new_token()
                hub.access(self.owner).enroll(name, principal, [role], code)
                hub.join(code, token)

    def invite(self, actor="ben-laptop", share="share-1", capabilities=sharing.CAPABILITIES):
        with Hub(self.root / "hub.db") as hub:
            if actor not in self.workers:
                code, self.workers[actor] = new_token(), new_token()
                hub.access(self.person).enroll(actor, "ben", ["worker"], code)
                hub.join(code, self.workers[actor])
            hub.access(self.owner).offer_share(share, actor, Terms(capabilities=tuple(capabilities)))
        offer = {"project": "demo", "principal": "ben", "actor": actor, "share_id": share,
                 "capabilities": list(capabilities)}
        self.offers = [known for known in self.offers if known["actor"] != actor] + [offer]
        self.paired = {token: offer if known["actor"] == actor else known
                       for token, known in self.paired.items()}
        return offer

    def fetch_offer(self, origin, worker_token=None):
        if worker_token in self.paired:
            return dict(self.paired[worker_token])
        found = [offer for offer in self.offers if offer["share_id"] not in self.taken]
        if not found:
            raise Denied("no_invitation")
        return dict(found[0])

    def pair(self, origin, offer, worker, participant):
        self.pairings += 1
        self.taken.add(offer["share_id"])
        if self.paired.setdefault(worker, offer) != offer:
            raise AnswerLost("bad_answer")
        self.tokens |= {worker: self.workers[offer["actor"]], participant: self.person}
        (self.root / "tokens").write_text(json.dumps(self.tokens))
        return dict(offer)

    @contextlib.contextmanager
    def served(self):
        with Hub(self.root / "hub.db") as hub, serve_project(hub, self.root / "port"):
            yield hub.access(self.owner)

    def order(self, name="one", needs=("project.read",)):
        self.client().create_order(name, OrderSpec("text", "Read it", needs=needs))

    def client(self, token=None):
        return ProjectClient(self.root / "port", token or self.creator)


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.share, self.home = self.base / "project", self.base / "second-profile"
        for folder in (self.share, self.home, self.base / "tools"):
            folder.mkdir()
        (self.share / "inside").write_text("public")
        self.program = self.base / "tools/codex.exe"
        self.program.write_text(CODEX)
        self.program.chmod(0o700)
        self.state, self.project = self.base / "state", Project(self.base / "elsewhere")
        self.sign_in = mock.Mock()
        found = {}
        exec(NETWORK, found)
        self.enterContext(mock.patch.object(_native, "_program", None))
        self.enterContext(mock.patch.object(remote, "exchange", None))
        found["install"](self.project.root)
        for name in ("fetch_offer", "pair"):
            self.enterContext(mock.patch.object(remote, name, getattr(self.project, name)))
        self.enterContext(mock.patch.object(remote, "sign_in", self.sign_in))
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_HOME": str(self.base / "usual")}))

    def swarm(self, *args, status=0):
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as problems, \
                open(os.devnull) as nothing, mock.patch.object(sys, "stdin", nothing):
            found = main(["connect", ORIGIN, "--state", str(self.state), *map(str, args)])
        said = out.getvalue() + problems.getvalue()
        self.assertEqual(found, status, said)
        for path in self.state.rglob("*token"):
            self.assertNotIn(path.read_text().strip(), said)
        return said

    def choices(self, **changes):
        chosen = {"directory": self.share, "codex-home": self.home, "executable": self.program,
                  "model": "my-model", "effort": "high"} | changes
        return [part for name, value in chosen.items() if value is not None
                for part in (f"--{name}", value)]

    def connected(self, *more, **changes):
        self.swarm(*self.choices(**changes), *more)
        self.swarm("--agree")
        return self.folder()

    def folder(self):
        found, = self.state.iterdir()
        return found

    def stage(self, folder=None):
        return json.loads(((folder or self.folder()) / "connect.json").read_text())["stage"]

    def command(self, *args):
        """In another process, as a person's shell or a setup program would. What that process
        has instead of the network is in files of this test."""
        root = self.project.root
        (root / "child.py").write_text(NETWORK + f'''
sys.argv.pop(1)
def never(*args): raise SystemExit("a browser was opened")
remote.sign_in = remote.fetch_offer = remote.pair = never
install(Path({str(root)!r}))
sys.exit(connect._detached(*sys.argv[1:]))
''')
        (root / "command.py").write_text(NETWORK + f'''
from swarm.cli import main
root = Path({str(root)!r})
install(root)
remote.sign_in = lambda origin: None
connect._CHILD = (root / "child.py").read_text()
sys.exit(main(sys.argv[1:]))
''')
        return [sys.executable, "-B", str(root / "command.py"), "connect", ORIGIN, "--state",
                str(self.state), *args]

    @contextlib.contextmanager
    def running(self):
        process = subprocess.Popen(
            self.command("--start"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env={**os.environ, "PRIVATE_KEY": "secret"})
        try:
            yield process
        finally:
            if process.poll() is None:
                (self.folder() / connect.STOP).touch()
            try:
                process.wait(60)
            finally:
                process.kill()

    def wait(self, ready, seconds=60):
        deadline = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), deadline, "it did not happen")
            time.sleep(0.05)


class Agreement(Case):
    def test_a_review_pairs_and_shares_nothing(self):
        self.project.invite()
        said = self.swarm(*self.choices())
        for part in ("demo", "ben-laptop", str(self.share), str(self.home), str(self.program),
                     "my-model", "changed", "no limit on the number", "--agree"):
            self.assertIn(part, said)
        self.assertEqual([path.name for path in self.folder().iterdir()], ["connect.json"])
        self.assertEqual(self.project.pairings, 0)
        self.assertIn("not agreed", self.swarm("--status"))
        self.swarm("--start", status=2)
        self.swarm("--background", status=2)

    def test_only_reviewed_choices_can_be_agreed_to(self):
        self.project.invite()
        self.assertIn("not reviewed", self.swarm("--agree", status=2))
        self.assertIn("--directory", self.swarm(status=2))
        with self.project.served():
            said = self.swarm(*self.choices(), "--agree", status=2)
            self.assertIn("Review this invitation", said)
            said = self.swarm(*self.choices(), "--read-only", "--agree", status=2)
            self.assertIn("none changed", said)
            self.assertEqual((self.stage(), self.project.pairings), ("reviewed", 0))
            self.swarm(*self.choices(), "--read-only", "--agree")
            only, = self.project.client(self.project.person).shares()
            self.assertEqual(only.consented.capabilities, ("project.read",))

    def test_an_offer_that_changed_after_the_review_is_shown_again(self):
        self.project.invite(capabilities=["project.read"])
        self.assertIn("none changed", self.swarm(*self.choices()))
        self.project.offers[0]["capabilities"] = list(sharing.CAPABILITIES)
        self.assertIn("not agreed", self.swarm("--agree", status=2))
        self.assertEqual((self.stage(), self.project.pairings), ("reviewed", 0))

    def test_a_person_at_the_terminal_types_the_name_of_the_project(self):
        self.project.invite()
        terminal = mock.Mock(**{"isatty.return_value": True})
        with mock.patch.object(connect.sys, "stdin", terminal), \
                mock.patch.object(connect.sys, "stdout", terminal):
            for typed, agreed in (("y", False), ("", False), (EOFError, False), ("demo", True)):
                with mock.patch("builtins.input", side_effect=[typed]):
                    self.assertIs(connect._asked("demo"), agreed)

    def test_answers_that_were_lost_are_asked_for_again_with_the_same_tokens(self):
        self.project.invite()
        self.swarm(*self.choices())

        def lost(*args):
            self.project.pair(*args)
            raise AnswerLost("no_answer")

        with mock.patch.object(remote, "pair", lost):
            self.assertIn("did not answer", self.swarm("--agree", status=2))
        tokens = [(self.folder() / name).read_bytes() for name in connect.TOKENS]
        self.assertIn("not finished", self.swarm())
        self.assertIn("not finished", self.swarm("--start", status=2))
        signed_out = self.home / "signed-out"
        signed_out.touch()
        self.assertIn("not signed in", self.swarm("--agree", status=2))
        self.assertEqual(self.stage(), "agreed")
        signed_out.unlink()
        self.swarm("--agree", status=2)  # paired, and then the project was away
        self.assertEqual(self.stage(), "paired")
        with self.project.served(), \
                mock.patch.object(sharing.local_consent, "save", side_effect=OSError):
            self.swarm("--agree", status=2)  # the hub has the consent, and this side does not
        self.assertFalse((self.folder() / "consent.json").exists())
        with self.project.served():
            self.swarm("--agree")
            self.swarm("--agree")
        self.assertEqual([(self.folder() / name).read_bytes() for name in connect.TOKENS], tokens)
        self.assertEqual((self.project.pairings, len(self.project.paired)), (2, 1))

    def test_another_answer_to_the_pairing_shares_nothing(self):
        offer = self.project.invite()
        self.swarm(*self.choices())
        for change in ({"project": "other"}, {"principal": "cat"}, {"share_id": "x"},
                       {"actor": "ben-desk"}):
            with self.subTest(change), \
                    mock.patch.object(remote, "pair", return_value=offer | change):
                self.swarm("--agree", status=2)
                self.assertEqual(self.stage(), "agreed")
                self.assertFalse((self.folder() / "consent.json").exists())
        self.assertIn("Nothing had been shared", self.swarm("--withdraw"))
        self.swarm(*self.choices())  # it was never ended, so it can be reviewed again
        self.assertEqual(self.stage(), "reviewed")

    def test_folders_that_must_stay_apart_are_refused_before_anything_is_written(self):
        self.project.invite()
        inner = self.share / "profile"
        inner.mkdir()
        self.assertIn("apart", self.swarm(*self.choices(**{"codex-home": inner}), status=2))
        self.swarm(*self.choices(**{"codex-home": self.base / "missing"}), status=2)
        self.swarm(*self.choices(directory=self.base / "missing"), status=2)
        self.assertFalse(self.state.exists())
        self.state = self.share / "state"
        self.swarm(*self.choices(), status=2)
        self.assertFalse(self.state.exists())

    def test_a_profile_that_is_not_signed_in_is_refused_and_left_alone(self):
        self.project.invite()
        out = self.home / "signed-out"
        out.touch()
        self.assertIn("not signed in", self.swarm(*self.choices(), status=2))
        self.assertFalse(self.state.exists())
        out.unlink()
        self.assertNotIn("private.example", self.swarm(*self.choices()))
        out.touch()
        self.assertIn("not signed in", self.swarm("--agree", status=2))
        self.assertEqual((self.stage(), self.project.pairings), ("reviewed", 0))
        out.unlink()
        with self.project.served():
            self.swarm("--agree")
            out.touch()
            for action in ("--start", "--background"):
                self.assertIn("not signed in", self.swarm(action, status=2))
        self.assertEqual([path.name for path in self.home.iterdir()], ["signed-out"])

    def test_the_profile_in_use_is_the_default(self):
        self.project.invite()
        (self.base / "usual").mkdir()
        said = self.swarm(*self.choices(**{"codex-home": None}))
        self.assertIn(str(self.base / "usual"), said)

    def test_command_lines_that_do_not_fit(self):
        self.assertIn("--directory", self.swarm("--read-only", status=2))
        self.assertIn("leave out --model", self.swarm("--start", "--model", "m", status=2))
        with contextlib.redirect_stderr(io.StringIO()):
            for origin in ("http://project.example", "https://project.example/path", "project"):
                self.assertEqual(main(["connect", origin, "--status"]), 2)
            with self.assertRaises(SystemExit):
                main(["connect", ORIGIN, "--start", "--stop"])

    def test_records_are_private(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
        if os.name == "posix":
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            folder.chmod(0o755)
            with self.assertRaises(sharing.SharingError):
                connect._make_private(folder)
            return
        for path in (folder, folder / "token"):
            said = subprocess.run(["icacls", path], capture_output=True, text=True).stdout
            self.assertEqual(said.count(":("), 3, said)  # the owner, the system, administrators

    def test_a_lost_record_is_not_started_over(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            (folder / "connect.json").unlink()
            self.project.paired.clear()
            self.project.taken.clear()
            self.assertIn("connect.json is missing", self.swarm(*self.choices(), status=2))


class Service(Case):
    def test_an_order_is_worked_under_the_chosen_profile_only(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            self.project.order()
            with self.running():
                self.wait(lambda: self.project.client().order("one").status == "in_review")
                self.assertIn("reached the project", self.swarm("--status"))
        self.assertEqual((self.base / "tools/profile").read_text(), str(self.home))
        self.assertEqual((self.base / "tools/leaked").read_text(), "")
        # The ordinary command cannot take the same worker to another account.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(service.main([str(folder / "service.json")]), 2)
        self.assertIn("bad_model", out.getvalue())
        with connect._profile(str(self.home)):
            service._make_model(service.read_config(folder / "service.json"))

    def test_the_profile_applies_to_nothing_after_the_service(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
        stop, before = threading.Event(), dict(os.environ)
        stop.set()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(connect.start(self.state, ORIGIN, stop), service.DONE)
            self.assertIs(sys.stdout, out)
        self.assertEqual(dict(os.environ), before)
        self.assertEqual((folder / "service.log").read_text(), out.getvalue())
        self.assertIn('"stopped"', out.getvalue())

    def test_one_service_that_stops_and_resumes_without_a_new_consent(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            kept = {name: (folder / name).read_bytes() for name in connect.KEPT if ".db" not in name}
            self.assertIn("State:    stopped", self.swarm())
            self.assertIn("not running", self.swarm("--stop"))
            for _ in range(2):
                with self.running() as process:
                    self.wait(lambda: "waits for orders" in self.swarm("--status"))
                    self.assertIn("already running", self.swarm("--start", status=2))
                    self.assertIn("waits for orders", self.swarm("--background"))
                    self.assertIn("Stopped", self.swarm("--stop"))
                self.assertEqual(process.returncode, service.DONE)
            self.assertEqual({name: (folder / name).read_bytes() for name in kept}, kept)
        self.assertEqual(self.project.pairings, 1)

    def test_restart_does_not_advertise_the_previous_workers_readiness(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            ready = {"at": "previous", "state": "waiting", "hub": ""}
            (folder / "service.log").write_text(json.dumps(ready) + "\n")

            def before_first_report(config, stop):
                with service._only_one(folder / "runs.db"):
                    self.assertFalse(connect._report(connect._load(folder)).reached)
                return service.DONE

            with mock.patch.object(service, "serve", side_effect=before_first_report):
                self.swarm("--start")

    def test_a_running_process_is_not_taken_for_a_reachable_project(self):
        self.project.invite()
        with self.project.served():
            self.connected()
        with self.running():
            self.wait(lambda: "cannot reach the project now" in self.swarm("--status"))
            said = self.swarm("--status")
            self.assertIn("State:    running", said)
            self.assertIn("not confirmed: unreachable", said)
            with self.project.served():
                self.wait(lambda: "waits for orders" in self.swarm("--status"))
                self.assertIn("has your consent", self.swarm("--status"))

    def test_nothing_that_is_missing_is_made_or_replaced(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            aside = self.base / "aside"
            for path in (*(folder / name for name in connect.KEPT), self.home, self.share):
                with self.subTest(path.name):
                    path.rename(aside)
                    for action in ("--start", "--background"):
                        self.assertIn(path.name, self.swarm(action, status=2))
                    self.assertFalse(path.exists())
                    aside.rename(path)
        self.sign_in.assert_not_called()

    def test_another_project_share_agent_or_choice_is_refused(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            self.assertIn("other choices", self.swarm(*self.choices(model="other"), status=2))
            self.swarm(*self.choices())  # the same ones are fine
            config = json.loads((folder / "service.json").read_text())
            options = config["model"]["options"]
            for name, change in (
                    ("service.json", {"actor": "ben-desk"}), ("service.json", {"owner": "cat"}),
                    *(("service.json", {"model": {**config["model"], "options": options | one}})
                      for one in ({"model": "x"}, {"codex_home": str(self.base)},
                                  {"share": str(self.base)}, {"provider": "claude"},
                                  {"capabilities": ["shell"]})),
                    ("offer.json", {"share_id": "share-2"}), ("remote.json", {"project": "other"}),
                    ("remote.json", {"origin": "https://other.example"})):
                with self.subTest(name, change=change):
                    before = (folder / name).read_bytes()
                    (folder / name).write_text(json.dumps(json.loads(before) | change))
                    self.assertIn("not what you agreed", self.swarm("--start", status=2))
                    (folder / name).write_bytes(before)

    def test_a_sign_in_that_ended_is_replaced_for_a_running_service(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
        self.sign_in.reset_mock()
        line = {"at": "now", "state": "offline", "hub": "sign_in_required"}
        with service._only_one(folder / "runs.db"), \
                mock.patch.object(connect, "START_SECONDS", 0):
            for hub, how in (("unreachable", {}), ("sign_in_required", {"renew": True}),
                             ("sign_in_refused", {"renew": True})):
                (folder / "service.log").write_text(json.dumps(line | {"hub": hub}) + "\n")
                self.swarm("--background", status=service.INCOMPLETE)
                self.sign_in.assert_called_with(ORIGIN, **how)

    def test_a_failed_sign_in_starts_nothing(self):
        self.project.invite()
        with self.project.served():
            self.connected()
            self.sign_in.side_effect = NotDelivered("sign_in_failed")
            for action in ("--start", "--background"):
                self.assertIn("sign-in did not finish", self.swarm(action, status=2))
            self.assertIn("State:    stopped", self.swarm("--status"))


class Ending(Case):
    def test_it_ends_here_first_and_needs_no_sign_in_for_that(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()

        def sign_in(origin):
            share = connect._load(folder).consent()
            self.assertTrue(share.revoked)
            raise NotDelivered("cloudflared_missing")

        self.sign_in.side_effect = sign_in
        self.assertIn("On this side: withdrawn", self.swarm("--withdraw", status=2))
        self.assertIn("not confirmed at the project", self.swarm("--status"))
        self.swarm("--start", status=2)
        self.sign_in.side_effect = None
        with self.project.served():
            self.swarm("--withdraw")
            self.assertIn("Already withdrawn", self.swarm("--withdraw"))
            share, = self.project.client(self.project.person).shares()
            self.assertEqual(share.withdrawn_by, "ben.person")

    def test_withdrawing_offline_after_a_lost_consent_cannot_be_undone(self):
        self.project.invite()
        self.swarm(*self.choices())
        with self.project.served(), \
                mock.patch.object(sharing.local_consent, "save", side_effect=OSError):
            self.swarm("--agree", status=2)
        self.swarm("--withdraw", status=2)
        with self.project.served():
            self.assertIn("withdrawn here", self.swarm("--status"))
            self.assertIn("you withdrew", self.swarm("--agree", status=2))
            self.swarm(*self.choices(), "--agree", status=2)
            self.swarm("--start", status=2)
            self.assertFalse((self.folder() / "consent.json").exists())
            self.swarm("--withdraw")
            share, = self.project.client(self.project.person).shares()
            self.assertEqual(share.withdrawn_by, "ben.person")
        self.assertEqual(self.stage(), "ended")

    def test_a_running_service_gives_up_its_work(self):
        self.project.invite()
        with self.project.served():
            self.connected()
            with self.running() as process:
                self.wait(lambda: "waits for orders" in self.swarm("--status"))
                self.assertIn("The service has stopped", self.swarm("--withdraw"))
                self.assertEqual(process.wait(10), service.DONE)
            self.project.order()
            self.assertEqual(self.project.client().order("one").status, "open")

    def test_withdrawing_offline_also_stops_the_service(self):
        self.project.invite()
        with self.project.served():
            self.connected()
        with self.running() as process:
            self.wait(lambda: "cannot reach" in self.swarm("--status"))
            self.assertIn("The service has stopped", self.swarm("--withdraw", status=2))
            self.assertEqual(process.wait(10), service.DONE)

    def test_an_ended_share_is_never_paired_again(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            self.swarm("--withdraw")
            for args in (self.choices(), ["--agree"], [*self.choices(), "--agree"]):
                self.swarm(*args, status=2)
            self.assertEqual(self.project.pairings, 1)
        # A new share for the same worker keeps its tokens and its record of earlier work.
        tokens = (folder / "token").read_bytes(), (folder / "runs.db").read_bytes()
        self.project.invite(share="share-2")
        with self.project.served():
            self.assertEqual(self.connected(), folder)
            self.project.order()
            with self.running():
                self.wait(lambda: self.project.client().order("one").status == "in_review")
        self.assertEqual((folder / "token").read_bytes(), tokens[0])

    def test_an_ended_share_whose_consent_was_never_saved_here(self):
        self.project.invite()
        self.swarm(*self.choices())
        self.swarm("--agree", status=2)  # paired, without a consent
        with self.project.served():
            self.swarm("--withdraw")
            self.swarm(*self.choices(), status=2)
        self.assertEqual(self.project.pairings, 1)

    def test_the_owner_can_end_it(self):
        self.project.invite()
        with self.project.served() as owner:
            self.connected()
            owner.withdraw("share-1")
            self.project.order()
            self.assertIn("ended this share", self.swarm("--status"))
            with self.running():
                self.wait(lambda: "waits for orders" in self.swarm("--status"))
                self.assertEqual(self.project.client().order("one").status, "open")

    def test_a_returning_computer_agrees_to_the_offer_that_it_reviewed(self):
        self.project.invite("ben-first", "share-1")
        self.project.invite("ben-laptop", "share-2")
        with self.project.served():
            first, self.state = self.connected(), self.base / "laptop"
            laptop = self.connected()
            token = (laptop / "token").read_bytes()
            self.swarm("--withdraw")
            self.state = first.parent
            self.swarm("--withdraw")
            self.project.invite("ben-first", "share-3")  # an unknown computer would get this one
            self.project.invite("ben-laptop", "share-4")
            self.state = laptop.parent
            self.assertIn("ben-laptop", self.swarm(*self.choices()))
            self.swarm("--agree")
            self.assertEqual((self.folder(), connect._load(laptop).offer["share_id"]),
                             (laptop, "share-4"))
            self.assertEqual((laptop / "token").read_bytes(), token)
            self.swarm("--withdraw")
            self.project.invite("ben-laptop", "share-5")
            for lost in (AnswerLost("no_answer"), NotDelivered("unreachable")):
                with mock.patch.object(remote, "fetch_offer", side_effect=lost) as asked:
                    self.swarm(*self.choices(), status=2)
                    asked.assert_called_once()  # and not again as an unknown computer
            self.swarm(*self.choices())
            self.project.invite("ben-laptop", "share-6")  # and never takes one that it did not see
            self.assertIn("not agreed", self.swarm("--agree", status=2))
            self.assertEqual(self.stage(), "reviewed")
            self.assertEqual(self.project.pairings, 3)

    def test_two_computers_of_one_person_are_independent(self):
        self.project.invite("ben-laptop", "share-1")
        self.project.invite("ben-desk", "share-2")
        with self.project.served():
            laptop, self.state = self.connected(), self.base / "desk"
            desk = self.connected()
            self.assertEqual([connect._load(folder).offer["actor"] for folder in (laptop, desk)],
                             ["ben-laptop", "ben-desk"])
            self.state = laptop.parent
            self.swarm("--withdraw")
            self.state = desk.parent
            self.project.order()
            with self.running():
                self.wait(lambda: self.project.client().order("one").status == "in_review")


class Background(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.stop)

    def stop(self):
        with contextlib.suppress(AssertionError):
            self.swarm("--stop")

    def setup_program(self, *args):
        """Its output is read to the end, so this also shows that the worker does not hold it."""
        done = subprocess.run(
            self.command(*args), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=120, env={**os.environ, "PRIVATE_KEY": "secret"})
        return done.returncode, done.stdout + done.stderr

    def test_the_worker_outlives_the_program_that_started_it(self):
        self.project.invite()
        with self.project.served():
            folder = self.connected()
            code, said = self.setup_program("--background")
            self.assertEqual(code, 0, said)
            self.assertIn("reached the project and waits for orders", said)
            self.project.order()
            self.wait(lambda: self.project.client().order("one").status == "in_review")
            code, said = self.setup_program("--background")  # adds no second one
            self.assertEqual(code, 0, said)
            self.assertEqual((folder / "service.log").read_text().count('"started"'), 1)
            self.assertIn("Stopped", self.swarm("--stop"))
            self.assertIn("State:    stopped", self.swarm("--status"))
            self.assertEqual(self.setup_program("--background")[0], 0)  # and it resumes
            self.swarm("--stop")
        self.assertEqual((self.base / "tools/profile").read_text(), str(self.home))
        self.assertEqual((self.base / "tools/leaked").read_text(), "")
        kept = (folder / "service.log").read_text() + (folder / "errors.txt").read_text()
        for secret in ("secret", *((folder / name).read_text().strip() for name in connect.TOKENS)):
            self.assertNotIn(secret, kept)

    def test_a_start_that_is_not_confirmed_is_not_called_ready(self):
        self.project.invite()
        with self.project.served():
            self.connected()
        self.command()
        with mock.patch.object(connect, "_CHILD", (self.project.root / "child.py").read_text()):
            with mock.patch.object(connect, "START_SECONDS", 3.0):
                said = self.swarm("--background", status=service.INCOMPLETE)
            self.assertIn("State:    running", said)
            self.assertNotIn("waits for orders", said)
            self.swarm("--stop")
        with mock.patch.object(connect, "_CHILD", "import sys; sys.exit('swarm: broken')"):
            self.assertIn("did not keep running: broken", self.swarm("--background", status=2))
        self.assertIn("broken", self.swarm("--status"))


if __name__ == "__main__":
    unittest.main()
