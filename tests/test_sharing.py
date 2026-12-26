"""Sharing one folder: what is refused, what is passed on, and who can end it.

REAL: the hub, its loopback port, the services, the files and links, and the child process.
SIMULATED: Claude Code. A small script stands in for it, so these tests show which arguments it
is given and that they are never left out. They do not show that Claude Code obeys them.
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swarm import Hub, OrderSpec, Policy, Terms, local_consent, new_token, service, sharing
from swarm.agents import make_model
from swarm.harness import EXCHANGE_CAPABILITIES
from swarm.project_port import ProjectClient, serve_project

ALL = EXCHANGE_CAPABILITIES | {"project.read", "project.write"}
HELP = " ".join((*sharing._FLAGS, *sharing._PROMISES, "end"))
# Says its help, or answers one order and leaves a note of how it was started.
PROGRAM = '''
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
if "--help" in sys.argv:
    with open(here / "asked", "a") as asked:
        asked.write("x")
    print((here / "help.txt").read_text())
    sys.exit()
prompt = sys.stdin.buffer.read().decode()
(here / "seen.json").write_text(json.dumps([sys.argv[1:], os.getcwd(), prompt]))
Path("made.txt").write_text("changed by the agent")
def say(**event): print(json.dumps(event))
say(type="system", subtype="init", session_id="s", model="m")
say(type="assistant", message={"model": "m", "content": [{"type": "text", "text": "done"}]})
say(type="result", subtype="success", session_id="s", is_error=False, result="done")
'''


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.directory = self.base / "surface"
        self.directory.mkdir()
        self.tools = self.base / "tools"
        self.tools.mkdir()
        self.program = self.tools / "claude.exe"
        self.program.write_text(PROGRAM)
        self.program.chmod(0o700)
        (self.tools / "help.txt").write_text(HELP)
        for patch in (
                mock.patch("swarm._native._program", lambda path: [sys.executable, path]),
                mock.patch.object(sharing, "_managed", return_value=False),
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.base / "profile")})):
            self.enterContext(patch)

    def options(self, **changes):
        found = {"provider": "claude", "cwd": str(self.directory), "share": str(self.directory),
                 "state": str(self.base / "state"), "executable": str(self.program),
                 "capabilities": ["project.read", "project.write"]} | changes
        return {name: value for name, value in found.items() if value is not None}

    def link(self, path, target):
        """A link that needs no special right on Windows. Its target must be a folder."""
        if os.name != "nt":
            path.symlink_to(target)
            return
        import _winapi
        _winapi.CreateJunction(str(target), str(path))


class Boundary(Case):
    def refused(self, **changes):
        options = self.options(**changes)
        with self.assertRaises(sharing.SharingError) as caught:
            sharing.configure(options)
        self.assertEqual(sharing.scope(options), frozenset())
        return str(caught.exception)

    def test_an_agent_that_shares_nothing_is_untouched(self):
        for options in ({}, {"provider": "codex", "thread": "t", "cwd": "anywhere"},
                        self.options(share=None, thread="t", capabilities=["shell"])):
            self.assertEqual((sharing.configure(options), sharing.scope(options)),
                             ([], frozenset()))
        self.assertFalse((self.tools / "asked").exists())

    def test_file_tools_and_nothing_else(self):
        given = sharing.configure(self.options())
        self.assertEqual(given[given.index("--tools") + 1], "Read,Glob,Grep,Edit,Write")
        self.assertEqual(given[given.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(given[given.index("--permission-prompts") + 1], "none")
        for flag in ("--restricted", "--strict-mcp-config", "--safe-mode", "--no-chrome",
                     "--disable-slash-commands"):
            self.assertIn(flag, given)
        for flag in ("--add-dir", "--mcp-config", "--resume", "--plugin-dir", "--agents"):
            self.assertNotIn(flag, given)
        settings = json.loads(given[given.index("--settings") + 1])
        self.assertTrue(settings["disableAllHooks"])
        self.assertEqual(settings["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"], "1")

    def test_only_what_was_chosen_is_covered(self):
        for chosen in (None, [], ["project.read"]):
            options = self.options(capabilities=chosen)
            self.assertEqual(sharing.scope(options), EXCHANGE_CAPABILITIES | set(chosen or ()))
            given = sharing.configure(options)
            self.assertEqual(given[given.index("--tools") + 1], "Read,Glob,Grep")
            self.assertEqual(given[given.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(sharing.scope(self.options()), ALL)
        self.refused(capabilities=["project.read", "shell"])

    def test_model_effort_and_capacity_are_not_judged(self):
        self.assertEqual(sharing.scope(self.options(model="any", effort="max", capacity=50)), ALL)

    def test_profile_paths_are_checked_as_the_provider_resolves_them(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": str(self.base), "HOME": str(self.base),
                                          "CODEX_HOME": "  ~/surface/profile  "}):
            self.assertIn("agent records", self.refused())

    def test_other_providers_threads_and_settings_are_refused(self):
        for changes in ({"provider": "codex"}, {"provider": "t3"}, {"thread": "an-old-one"},
                        {"t3_options": {"a": 1}}, {"project": "other"}, {"anything": "new"},
                        {"share": "surface"}, {"cwd": str(self.base)}, {"executable": None},
                        {"executable": "claude"}, {"state": None}):
            with self.subTest(changes):
                self.refused(**changes)

    def test_folders_that_hold_more_than_one_project(self):
        def both(path):
            return {"share": str(path), "cwd": str(path)}

        self.refused(**both(self.base / "missing"))
        self.refused(**both(Path(self.base.anchor)))
        self.refused(**both(Path.home().resolve()))
        self.refused(**both(self.base))  # state and Claude's own records are below it
        self.refused(state=str(self.directory / "state"))
        inside = self.base / "state/project"
        inside.mkdir(parents=True)
        self.refused(**both(inside))

    def test_programs_that_the_services_run(self):
        own = self.directory / "claude.exe"
        shutil.copy(self.program, own)
        self.assertIn("program", self.refused(executable=str(own)))
        with mock.patch.object(sharing.sys, "prefix", str(self.directory / ".venv")):
            self.assertIn("program", self.refused())
        code = Path(sharing.__file__).resolve().parents[1]
        self.assertIn("program", self.refused(share=str(code), cwd=str(code)))

    def test_links(self):
        (self.directory / "deep/inner").mkdir(parents=True)
        self.link(self.directory / "deep/near", self.directory / "deep/inner")
        self.assertEqual(sharing.scope(self.options()), ALL)
        outside = self.base / "outside"
        outside.mkdir()
        self.link(self.directory / "deep/far", outside)
        self.assertIn("far", self.refused())
        shutil.rmtree(outside)  # it could be made again
        self.refused()

    def test_hard_links_must_all_be_inside_the_share(self):
        data = self.directory / "data"
        data.write_bytes(b"shared")
        (self.directory / "alias").hardlink_to(data)
        self.assertEqual(sharing.scope(self.options()), ALL)
        (self.base / "elsewhere").hardlink_to(data)
        self.assertIn("hard link", self.refused())

    def test_the_shared_folder_itself_is_named_by_its_real_path(self):
        alias = self.base / "alias"
        self.link(alias, self.directory)
        self.refused(share=str(alias), cwd=str(alias))

    def test_tokens_and_records_of_a_role(self):
        database = b"SQLite format 3\0" + bytes(100)
        role = self.directory / "deep/role"
        role.mkdir(parents=True)
        for name, content in (
                ("owner-token", new_token().encode()), ("token", new_token().encode() + b"\r\n"),
                ("Participant-Token", new_token().encode()), ("hub.db", database),
                ("runs.db", database), ("journal.db", database),
                ("auth.json", b'{"tokens":{"access_token":"private"}}'),
                (".credentials.json", b'{"claudeAiOauth":{"accessToken":"private"}}'),
                ("service.json", b'\xef\xbb\xbf{"role": "worker"}'),
                ("consent.json", b'{"format": "swarm-local-consent/1"}')):
            with self.subTest(name):
                self.assertEqual(sharing.scope(self.options()), ALL)
                (role / name).write_bytes(content)
                self.assertIn(name, self.refused())
                (role / name).unlink()
        # The same names in an ordinary project, and an order's own input.
        (role / "token").write_text("class Token: pass")
        (role / "service.json").write_text('{"port": 80}')
        (role / "consent.json").write_text("[]")
        job = self.directory / ".swarm-jobs/one/inputs"
        job.mkdir(parents=True)
        (job / "token").write_text(new_token())
        self.assertEqual(sharing.scope(self.options()), ALL)

    def test_a_program_that_does_not_promise_it(self):
        for missing in ("--restricted", "--strict-mcp-config", "confines the file tools"):
            with self.subTest(missing):
                (self.tools / "help.txt").write_text(HELP.replace(missing, ""))
                sharing._help.cache_clear()
                self.refused()
        (self.tools / "help.txt").write_text(HELP)
        sharing._help.cache_clear()
        with mock.patch.object(sharing, "_managed", return_value=True):
            self.assertIn("administrator", self.refused())
        self.program.write_text("import sys; sys.exit(1)")
        self.refused()

    def test_help_is_read_again_only_after_an_update(self):
        sharing.scope(self.options())
        sharing.scope(self.options())
        self.assertEqual((self.tools / "asked").read_text(), "x")
        self.program.write_text(PROGRAM + "\n# updated\n")
        sharing.scope(self.options())
        self.assertEqual((self.tools / "asked").read_text(), "xx")


class Contributor(Case):
    def setUp(self):
        super().setUp()
        self.root = self.base / "project"
        (self.root / "hub").mkdir(parents=True)
        owner, self.creator, self.reviewer = new_token(), new_token(), new_token()
        (self.root / "hub/owner-token").write_text(owner)
        (self.root / "project.json").write_text('{"project": "demo", "principal": "owner"}')
        with Hub.create(self.root / "hub/hub.db", "demo", "owner", "owner", owner,
                        policy=Policy(separate_principals=True)) as hub:
            for role, token in (("creator", self.creator), ("reviewer", self.reviewer)):
                code = new_token()
                hub.access(owner).enroll(role, "owner", [role], code)
                hub.join(code, token)
        self.said = ""

    def swarm(self, *args, status=0):
        parser = argparse.ArgumentParser()
        sharing.add_commands(parser.add_subparsers(required=True))
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as problems:
            args = parser.parse_args([str(arg) for arg in args])
            self.assertEqual(args.func(args), status, problems.getvalue())
        self.said = out.getvalue() + problems.getvalue()
        for path in self.root.rglob("*token"):
            self.assertNotIn(path.read_text().strip(), self.said)
        return self.said

    def share(self, name="ben", **how):
        self.swarm("share", self.root, "--principal", name, **how)
        return self.root / "shared" / name

    def accept(self, folder, directory=None, status=0):
        return self.swarm("accept", folder, "--directory", directory or self.directory,
                          "--executable", self.program, status=status)

    @contextlib.contextmanager
    def served(self):
        with Hub(self.root / "hub/hub.db") as hub, serve_project(hub, self.root / "hub/port"):
            yield hub

    def client(self, token):
        return ProjectClient(self.root / "hub/port", token)

    def worker(self, folder):
        return self.client((folder / "token").read_text())

    def order(self, name="one"):
        self.client(self.creator).create_order(
            name, OrderSpec("any", "Read @secret.", needs=("project.read", "project.write")))

    def serve(self, folder):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = service.serve(folder / "service.json", threading.Event(), once=True)
        return status, out.getvalue()

    def test_an_order_of_another_person_is_worked_in_the_shared_folder(self):
        folder = self.share()
        self.assertIn("reviewer covers only your own", self.said)
        with self.served():  # one hub all along, without a restart
            self.order()
            self.assertEqual(self.worker(folder).offers(), ())
            self.accept(folder)
            self.assertIn("Keep other projects", self.said)
            self.assertEqual(self.serve(folder)[0], service.DONE)
            waiting, = self.client(self.reviewer).review_queue()
            self.assertEqual(self.client(self.reviewer).submission(waiting.attempt_id).content,
                             b"done")
        given, cwd, prompt = json.loads((self.tools / "seen.json").read_text())
        options = json.loads((folder / "service.json").read_text())["model"]["options"]
        self.assertEqual(given[-len(sharing.configure(options)):], sharing.configure(options))
        self.assertEqual(Path(cwd).resolve(), self.directory)
        order, = self.directory.glob(".swarm-jobs/*/order.txt")
        self.assertIn(str(order), prompt)
        self.assertNotIn("@secret", prompt)
        self.assertIn("Read @secret.", order.read_text(encoding="utf-8"))
        self.assertEqual((self.directory / "made.txt").read_text(), "changed by the agent")
        self.assertEqual({p.name for p in self.directory.iterdir()}, {"made.txt", ".swarm-jobs"})

    def test_a_folder_that_became_unsafe_stops_the_work_before_a_claim(self):
        folder = self.share()
        with self.served():
            self.order()
            self.accept(folder)
            (self.directory / "owner-token").write_text(new_token())
            self.serve(folder)
            self.assertEqual(self.client(self.creator).order("one").status, "open")
        self.assertFalse((self.tools / "seen.json").exists())

    def test_contributor_can_require_read_only_even_with_a_writable_invitation(self):
        folder = self.share()
        with self.served():
            self.swarm("accept", folder, "--directory", self.directory,
                       "--executable", self.program, "--read-only")
            self.assertNotIn("changed", self.said)
            self.order()
            self.assertEqual(self.worker(folder).offers(), ())
            self.client(self.creator).create_order(
                "two", OrderSpec("any", "Change everything", needs=("project.read",)))
            self.assertEqual(self.serve(folder)[0], service.DONE)
            only, = self.worker(folder).shares()
            self.assertEqual(only.consented.capabilities, ("project.read",))
        args, _, _ = json.loads((self.tools / "seen.json").read_text())
        self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")

    def test_a_narrower_offer_at_the_hub_also_limits_the_local_tools(self):
        folder = self.share()
        with self.served() as hub:
            owner = hub.access((self.root / "hub/owner-token").read_text())
            owner.offer_share("narrower", "ben.worker", Terms(capabilities=("project.read",)))
            path = folder / "offer.json"
            path.write_text(json.dumps({**json.loads(path.read_bytes()), "share_id": "narrower"}))
            self.accept(folder)
        options = json.loads((folder / "service.json").read_bytes())["model"]["options"]
        self.assertEqual(options["capabilities"], ["project.read"])
        self.assertNotIn("Read,Glob,Grep,Edit,Write", sharing.configure(options))

    def test_invitation_capabilities_are_a_set_intersected_with_the_offer(self):
        for name, caps in (("ben", []), ("cat", [sharing.WRITE, sharing.READ])):
            with self.subTest(name):
                folder = self.share(name)
                path = folder / "offer.json"
                path.write_text(json.dumps({**json.loads(path.read_bytes()), "capabilities": caps}))
                with self.served():
                    self.accept(folder)
                    share, = self.worker(folder).shares()
                    self.assertEqual(set(share.consented.capabilities), set(caps))

    def test_reissuing_an_invitation_checks_it_before_reusing_it(self):
        folder = self.share()
        path = folder / "offer.json"
        original = json.loads(path.read_bytes())
        for change in ({"actor": "someone.else"}, {"capabilities": ["shell"]},
                       {"capabilities": [sharing.READ, sharing.READ]}, {"capabilities": [{}]}):
            with self.subTest(change):
                path.write_text(json.dumps({**original, **change}))
                self.share(status=2)
        path.write_text(json.dumps(original))
        self.share()

    def test_accept_codex_requires_its_own_program_and_consent(self):
        folder = self.share()
        with self.served(), mock.patch.object(sharing, "_check_program"):
            self.swarm("accept", folder, "--directory", self.directory, "--provider", "codex",
                       "--executable", self.program, "--read-only", "--model", "m", "--effort", "high")
            self.assertIn("Codex", self.said)
            options = json.loads((folder / "service.json").read_bytes())["model"]["options"]
            self.assertEqual((options["provider"], options["model"], options["effort"]),
                             ("codex", "m", "high"))
            self.assertEqual(options["capabilities"], ["project.read"])
            self.swarm("withdraw", folder)
            self.assertTrue(local_consent.load(folder / "consent.json", "ben").shares[0].revoked)

    def test_the_contract_with_the_agent_adapter(self):
        self.assertEqual(make_model(self.options()).probe().confined, ALL)
        self.assertEqual(make_model(self.options(share=None)).probe().confined, frozenset())

    def test_two_contributors_are_independent(self):
        ben, cat = self.share("ben"), self.share("cat")
        other = self.base / "other"
        other.mkdir()
        tokens = {p.read_text() for f in (ben, cat) for p in f.glob("*token")}
        self.assertEqual(len(tokens), 4)
        with self.served():
            self.order()
            self.accept(ben)
            self.assertEqual(len(self.worker(ben).offers()), 1)
            self.assertEqual(self.worker(cat).offers(), ())
            self.assertFalse((cat / "consent.json").exists())
            self.accept(cat, other)
            actors = [self.worker(folder).me() for folder in (ben, cat)]
            self.assertEqual([(a.principal, sorted(a.roles)) for a in actors],
                             [("ben", ["worker"]), ("cat", ["worker"])])
            before = (cat / "consent.json").read_bytes()
            self.swarm("withdraw", ben)
            self.swarm("withdraw", ben)  # safe to repeat
            self.assertEqual(self.worker(ben).offers(), ())
            self.assertEqual(len(self.worker(cat).offers()), 1)
            self.assertEqual((cat / "consent.json").read_bytes(), before)
        share, = local_consent.load(ben / "consent.json", "ben").shares
        self.assertTrue(share.revoked)
        self.assertEqual((share.kinds, share.expires_at, share.max_open, share.max_total),
                         (None,) * 4)

    def test_withdrawing_without_the_hub_still_ends_it_here(self):
        folder = self.share()
        with self.served():
            self.accept(folder)
        self.assertIn("On this side: withdrawn", self.swarm("withdraw", folder, status=2))
        share, = local_consent.load(folder / "consent.json", "ben").shares
        self.assertTrue(share.revoked)
        with self.served():
            self.swarm("withdraw", folder)

    def test_the_hub_is_asked_even_if_this_side_fails(self):
        folder = self.share()
        with self.served():
            self.order()
            self.accept(folder)
            (folder / "consent.json").write_bytes(b"{")
            said = self.swarm("withdraw", folder, status=2)
            self.assertIn("not withdrawn (unreadable)", said)
            self.assertIn("At the hub: withdrawn", said)
            self.assertEqual(self.worker(folder).offers(), ())

    def test_the_owner_can_end_it_and_offer_again(self):
        folder = self.share()
        with self.served():
            self.order()
            self.accept(folder)
            ledger = (folder / "runs.db").read_bytes()
            self.swarm("withdraw", self.root, "--principal", "ben")
            self.assertEqual(self.worker(folder).offers(), ())
            self.swarm("withdraw", self.root, "--principal", "ben")
            self.accept(folder, status=2)
            self.share()
            self.assertEqual(self.worker(folder).offers(), ())  # needs a new agreement
            other = self.base / "other"
            other.mkdir()
            with service._only_one(folder / "runs.db"):
                self.assertIn("stop this worker", self.accept(folder, other, status=2))
            self.accept(folder, other)
            self.assertEqual(len(self.worker(folder).offers()), 1)
        self.assertEqual((folder / "runs.db").read_bytes(), ledger)
        shares = local_consent.load(folder / "consent.json", "ben").shares
        self.assertEqual([share.revoked for share in shares], [True, False])
        config = json.loads((folder / "service.json").read_text())
        self.assertEqual(config["model"]["options"]["share"], str(other))

    def test_refusals_leave_no_consent(self):
        folder = self.share()
        inner = self.root / "hub/inner"
        inner.mkdir()
        self.assertIn("served", self.accept(folder, status=2))  # nobody serves the hub
        with self.served():
            self.order()
            for directory in (self.root, inner, folder, self.base, self.base / "missing"):
                with self.subTest(directory):
                    self.accept(folder, directory, status=2)
            self.assertFalse((folder / "consent.json").exists())
            self.assertEqual(self.worker(folder).offers(), ())
            with mock.patch.object(sharing.local_consent, "save", side_effect=OSError):
                self.accept(folder, status=2)
            self.assertFalse((folder / "consent.json").exists())
            self.accept(folder)  # finishes what was cut short
            self.accept(folder, status=2)  # and is not repeated by accident
        self.swarm("accept", self.root, "--directory", self.directory, status=2)
        self.swarm("withdraw", self.directory, status=2)

    def test_an_invitation_can_be_repeated_but_not_taken_over(self):
        folder = self.share()
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        self.share()
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        elsewhere = self.base / "elsewhere"
        self.swarm("share", self.root, "--principal", "ben", "--folder", elsewhere, status=2)
        self.assertFalse(elsewhere.exists())
        self.swarm("share", self.root, "--principal", "cat", "--folder", folder, status=2)
        self.swarm("share", self.root, "--principal", "cat", "--folder", self.tools, status=2)
        for name in ("owner", "not a name", "a:b"):
            self.swarm("share", self.root, "--principal", name, status=2)
        self.swarm("share", self.directory, "--principal", "cat", status=2)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_an_invitation_cut_short_can_be_finished(self):
        with mock.patch.object(Hub, "join", side_effect=OSError):
            self.swarm("share", self.root, "--principal", "ben", status=2)
        folder = self.share()
        with self.served():
            self.accept(folder)

    @unittest.skipUnless(os.name == "posix", "Windows uses the rights of the parent folder")
    def test_tokens_are_private_files(self):
        folder = self.share()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((folder / "token").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
