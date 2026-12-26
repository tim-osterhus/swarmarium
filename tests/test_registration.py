"""The `swarm` command, from an empty folder to an approved result. Everything is real except
`swarm.agents`, which is replaced by agents with fixed answers."""

import contextlib
import importlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import unittest
from pathlib import Path
from unittest import mock

from swarm import (
    Hub, NotFound, OrderSpec, Policy, Terms, cli, local_consent, registration, service, sharing,
)
from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness
from swarm.loopback import LoopbackError
from swarm.project_port import ProjectClient, serve_project

REPO = Path(__file__).resolve().parents[1]
WAIT = 30.0

# Also the source for the process test, which cannot share objects with this one.
AGENTS = '''
class Agent:
    def __init__(self, options):
        if options.get("model") == "refused":
            raise ValueError("no such model")
        self.options = options
    def probe(self):
        able = EXCHANGE_CAPABILITIES | set(self.options.get("capabilities", ()))
        # As the real one: held to the job only where its owner gave it a folder to share.
        return Readiness((Check("scripted", True),), able,
                         able if "share" in self.options else frozenset())
    def run(self, job, stop):
        if job.spec.kind == "review":
            return b'{"verdict": "approved"}'
        return job.spec.instructions.encode() + b"\\r\\n\\x00"
make_model = Agent
'''


def scripted():
    module = types.ModuleType("swarm.agents")
    vars(module).update(EXCHANGE_CAPABILITIES=EXCHANGE_CAPABILITIES, Check=Check,
                        Readiness=Readiness, _find=registration.agents._find)
    exec(AGENTS, vars(module))
    return module


class Registration(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.cwd = self.folder / "swarm root", self.folder / "My projéct"
        self.cwd.mkdir()
        self.enterContext(mock.patch.dict(sys.modules, {"swarm.agents": scripted()}))

    def run_command(self, *args, status=0):
        """What the command printed. It never shows a token."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(cli.main([str(arg) for arg in args]), status, out.getvalue())
        for path in self.root.glob("*/*token"):
            self.assertNotIn(path.read_text(), out.getvalue())
        return out.getvalue()

    def init(self, *flags, status=0, worker="codex", reviewer="claude"):
        return self.run_command("init", self.root, "--cwd", self.cwd, "--worker", worker,
                                "--reviewer", reviewer, *flags, status=status)

    def shared(self, name):
        """A folder to share, on a machine where Claude Code promises to stay in it."""
        self.enterContext(mock.patch.object(sharing, "_check_program"))
        self.enterContext(mock.patch.object(sharing, "_program", lambda options: []))
        (self.folder / name).mkdir()
        return self.folder / name

    def json(self, name):
        return json.loads((self.root / name).read_bytes())

    def options(self, role):
        return self.json(f"{role}/service.json")["model"]["options"]

    def token(self, name):
        return (self.root / name).read_text("ascii")

    # --- registering ---

    def test_everything_belongs_to_the_owner_and_has_its_own_token(self):
        self.init("--project", "mine")
        self.assertEqual(self.json("project.json"), {"project": "mine", "principal": "owner"})
        names = ("hub/owner-token", "creator/token", "worker/token", "reviewer/token")
        self.assertEqual({p.relative_to(self.root).as_posix() for p in self.root.glob("*/*token")},
                         set(names))
        self.assertEqual(len({self.token(name) for name in names}), 4)
        with Hub(self.root / "hub/hub.db") as hub:
            actors = [hub.access(self.token(name)).me() for name in names]
            self.assertEqual([sorted(a.roles) for a in actors],
                             [["owner"], ["creator"], ["worker"], ["reviewer"]])
            self.assertEqual({a.principal for a in actors}, {"owner"})
            owner = hub.access(self.token("hub/owner-token"))
            self.assertEqual(owner.policy()[1], Policy())
            share, = owner.shares()
            self.assertEqual((share.worker, share.offered, share.consented),
                             ("worker", Terms(), Terms()))
        self.assertEqual((self.root / ".gitignore").read_text(), "*\n")

    def test_consent_is_for_own_work_of_any_kind_without_limits(self):
        self.init("--project", "mine")
        for role, share_id in (("worker", "worker"), ("reviewer", "review")):
            share, = local_consent.load(self.root / role / "consent.json", "owner").shares
            self.assertEqual(share, local_consent.LocalShare(
                share_id, "mine", "model", own_work_only=True))

    def test_nothing_is_chosen_for_the_owner(self):
        self.init(worker="t3")
        for role, provider in (("worker", "t3"), ("reviewer", "claude")):
            config = self.json(f"{role}/service.json")
            self.assertEqual(config["model"], {"factory": "swarm.agents:make_model", "options": {
                "provider": provider, "cwd": str(self.cwd),
                "state": str(self.root / role / "state")}})
            self.assertTrue((self.root / role / "state").is_dir())

    def test_each_role_gets_only_its_own_settings(self):
        self.init("--worker-model", "m", "--worker-effort", "high",
                  "--worker-executable", "t3", "--worker-provider-instance", "codex_work",
                  "--worker-t3-project", self.cwd, "--worker-capacity", 3, "--capability", "web",
                  "--capability", "shell", "--reviewer-thread", "thread-2",
                  "--reviewer-executable", os.path.join("tools", "t3"), worker="t3", reviewer="t3")
        worker, reviewer = self.options("worker"), self.options("reviewer")
        for options, role in ((worker, "worker"), (reviewer, "reviewer")):
            self.assertEqual((options.pop("cwd"), options.pop("state")),
                             (str(self.cwd), str(self.root / role / "state")))
        self.assertEqual(worker, {
            "provider": "t3", "model": "m", "effort": "high",
            "executable": "t3", "provider_instance": "codex_work", "project": str(self.cwd),
            "capacity": 3,
            "capabilities": ["shell", "web"]})
        self.assertEqual(reviewer, {"provider": "t3", "thread": "thread-2",
                                    "executable": str(Path("tools/t3").resolve())})
        with Hub(self.root / "hub/hub.db") as hub:
            share, = hub.access(self.token("hub/owner-token")).shares()
            self.assertEqual(share.consented, Terms(capabilities=("shell", "web")))

    def test_the_current_folder_is_the_default_project(self):
        with contextlib.chdir(self.cwd):
            self.run_command("init", self.root, "--worker", "codex", "--reviewer", "claude")
        self.assertEqual(self.json("project.json")["project"], "My-proj-ct")
        self.assertEqual(self.options("worker")["cwd"], str(self.cwd))

    def test_a_refusal_leaves_nothing_behind(self):
        for flags in (["--project", "two words"], ["--cwd", self.folder / "none"],
                      ["--worker-capacity", 0], ["--worker-model", ""], ["--capability", "a b"]):
            with self.subTest(flags):
                self.init(*flags, status=2)
                self.assertFalse(self.root.exists())
        self.assertIn("no such model", self.init("--reviewer-model", "refused", status=2))
        self.assertFalse(self.root.exists())
        self.root.mkdir()
        self.init("--reviewer-model", "refused", status=2)
        self.assertEqual(list(self.root.iterdir()), [])
        self.init()  # so it can simply be tried again

    def test_the_reviewer_cannot_be_the_workers_own_thread(self):
        both = "--worker-thread", "same", "--reviewer-thread", "same"
        self.init(*both, worker="t3", reviewer="t3", status=2)
        self.assertFalse(self.root.exists())
        session = "2c7ad427-159e-4f87-80f0-d0abd665f1be"
        for provider in ("codex", "claude"):
            with self.subTest(provider):
                self.init("--worker-thread", session, "--reviewer-thread", session.upper(),
                          worker=provider, reviewer=provider, status=2)
                self.assertFalse(self.root.exists())

    def test_unusable_t3_options_are_explained_at_registration(self):
        for flags in (["--worker-model", "m"], ["--worker-effort", "high"],
                      ["--worker-thread", "t", "--worker-effort", "high"]):
            with self.subTest(flags):
                error = self.init(*flags, worker="t3", status=2)
                self.assertIn("worker", error)
                self.assertFalse(self.root.exists())

    def test_what_is_there_is_never_replaced(self):
        self.init()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.init(status=2)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)
        other = self.folder / "other"
        other.mkdir()
        (other / "note").write_text("kept")
        self.run_command("init", other, "--cwd", self.cwd, "--worker", "t3", "--reviewer", "t3",
                         status=2)
        self.assertEqual([p.name for p in other.iterdir()], ["note"])

    def test_what_others_add_meanwhile_is_kept(self):
        for existing in (True, False):
            with self.subTest(existing=existing):
                root = self.root = self.folder / f"root-{existing}"
                if existing:
                    root.mkdir()

                def overtaken(*args, **kwargs):
                    root.mkdir(exist_ok=True)
                    (root / "creator").mkdir()
                    (root / "creator/theirs").write_text("kept")
                    return Hub.create(*args, **kwargs)

                with mock.patch.object(registration, "Hub", mock.Mock(create=overtaken)):
                    self.init(status=2)
                self.assertEqual([p.relative_to(root).as_posix() for p in root.rglob("*")],
                                 ["creator", "creator/theirs"])
        self.assertEqual({p.name for p in self.folder.iterdir()},
                         {self.cwd.name, "root-True", "root-False"})

    def test_work_of_others_only_with_a_folder_to_share(self):
        shared = self.shared("shared")
        self.init("--reviewer-share", shared, "--reviewer-share-executable", sys.executable,
                  "--reviewer-thread", "thread:existing", reviewer="t3")
        reviewer = self.options("reviewer")
        self.assertEqual((reviewer["provider"], reviewer["thread"], reviewer["cwd"]),
                         ("t3", "thread:existing", str(self.cwd)))
        self.assertEqual((self.options("worker").get("share"), self.options("worker")["cwd"]),
                         (None, str(self.cwd)))
        for role, own_only in (("worker", True), ("reviewer", False)):
            share, = local_consent.load(self.root / role / "consent.json", "owner").shares
            self.assertIs(share.own_work_only, own_only)

    def test_a_share_that_cannot_be_kept_is_refused_with_the_reason(self):
        shared = self.shared("shared")
        (shared / "owner-token").write_text("x" * 40)
        error = self.init("--worker-share", shared, "--worker-share-executable", sys.executable,
                          "--worker-thread", "existing", status=2)
        self.assertIn("owner-token", error)
        self.assertFalse(self.root.exists())

    def test_shared_provider_is_separate_from_personal_settings(self):
        folder = self.shared("codex")
        self.init("--worker-share-provider", "codex", status=2)
        self.init("--worker-share", folder, "--worker-share-provider", "codex",
                  "--worker-share-executable", sys.executable, "--worker-thread", "mine",
                  "--worker-model", "personal",
                  "--capability", "shell", "--capability", "project.read", worker="t3")
        options = self.options("worker")
        self.assertNotIn("share_read_only", options)
        self.assertEqual((options["provider"], options["thread"], options["model"]),
                         ("t3", "mine", "personal"))
        self.assertEqual(sharing.for_others(options), {
            "provider": "codex", "executable": str(Path(sys.executable).resolve()),
            "cwd": str(folder), "share": str(folder), "state": options["state"],
            "capabilities": ["project.read"]})

    def test_read_only_is_a_worker_share_setting(self):
        self.assertIn("folder", self.init("--worker-share-read-only", status=2))
        folder = self.shared("shared")
        with mock.patch.object(registration.agents, "_find", return_value=sys.executable) as find:
            self.init("--worker-share", folder, "--worker-share-read-only",
                      "--capability", "project.write")
        find.assert_called_once_with("claude")
        self.assertIs(self.options("worker")["share_read_only"], True)
        self.assertEqual(self.options("worker")["capabilities"], ["project.write"])
        self.assertNotIn("share_read_only", self.options("reviewer"))

    def test_matching_codex_can_reuse_its_program_model_and_effort_without_its_session(self):
        self.init("--worker-share", self.shared("codex"), "--worker-share-provider", "codex",
                  "--worker-executable", sys.executable, "--worker-thread", "mine",
                  "--worker-model", "m", "--worker-effort", "high")
        options = self.options("worker")
        shared = sharing.for_others(options)
        self.assertEqual((shared["model"], shared["effort"], shared["executable"]),
                         ("m", "high", options["executable"]))
        self.assertNotIn("thread", shared)

    def test_tokens_are_never_in_a_shared_folder(self):
        for share in (self.folder, self.root):
            self.root.mkdir(exist_ok=True)
            for role in ("worker", "reviewer"):
                self.init(f"--{role}-share", share, status=2)
        self.assertEqual(list(self.root.iterdir()), [])
        inside = self.cwd / "records"  # a share that is also the project folder is no exception
        self.run_command("init", inside, "--cwd", self.cwd, "--worker", "codex", "--reviewer",
                         "claude", "--reviewer-share", self.cwd, status=2)
        self.assertFalse(inside.exists())

    def test_both_agents_must_be_named(self):
        for flags in (["--worker", "codex"], ["--reviewer", "claude"], []):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as end:
                cli.main(["init", str(self.root), *flags])
            self.assertEqual(end.exception.code, 2)
        self.assertFalse(self.root.exists())

    # --- serving ---

    @contextlib.contextmanager
    def served(self, status=0):
        """Stopped at the end of the block, and all of it must then be over."""
        stop, ended, before = threading.Event(), [], set(threading.enumerate())
        thread = threading.Thread(target=lambda: ended.append(cli.serve(self.root, stop)))
        with contextlib.redirect_stdout(io.StringIO()) as log:
            thread.start()
            try:
                yield log
            finally:
                stop.set()
                thread.join(WAIT)
        self.assertEqual(ended, [status], log.getvalue())
        self.assertEqual(set(threading.enumerate()) - before, set())
        self.assertFalse((self.root / "hub/port").exists())

    def until(self, condition, log=None):
        deadline = time.monotonic() + WAIT
        while True:
            with contextlib.suppress(LoopbackError, NotFound):
                if found := condition():
                    return found
            self.assertLess(time.monotonic(), deadline, log and log.getvalue())
            time.sleep(0.05)

    def creator(self):
        return ProjectClient(self.root / "hub/port", self.token("creator/token"))

    def finish(self, order_id, spec, log=None):
        creator = self.creator()
        self.until(lambda: creator.create_order(order_id, spec), log)
        self.until(lambda: creator.order(order_id).status == "approved", log)
        return creator.result(order_id, 1).content

    def test_orders_are_worked_and_reviewed_and_a_restart_continues(self):
        self.init("--capability", "web")
        with self.served() as log:
            self.assertEqual(self.finish("one", OrderSpec("anything", "Say one."), log),
                             b"Say one.\r\n\x00")
        with self.served() as log:
            self.assertEqual(self.until(lambda: self.creator().order("one"), log).status,
                             "approved")
            self.assertEqual(self.finish("two", OrderSpec("else", "Two.", needs=("web",)), log),
                             b"Two.\r\n\x00")

    def test_a_contributors_result_is_reviewed_by_the_owners_shared_reviewer(self):
        self.init("--reviewer-share", self.shared("reviews"), "--reviewer-executable",
                  sys.executable)
        theirs, folder = self.shared("theirs"), self.root / "shared/bea"
        self.run_command("share", self.root, "--principal", "bea")
        with self.served() as log:
            self.until(lambda: self.creator().me(), log)
            self.run_command("accept", folder, "--directory", theirs, "--executable",
                             sys.executable)
            stop = threading.Event()
            worker = threading.Thread(target=service.serve, args=(folder / "service.json", stop))
            worker.start()
            try:  # the owner's own worker was not given what this order needs
                order = OrderSpec("k", "Look.", needs=("project.read",))
                self.assertEqual(self.finish("one", order, log), b"Look.\r\n\x00")
                with Hub(self.root / "hub/hub.db") as hub:
                    attempt, = hub.access(self.token("hub/owner-token")).attempts()
                self.assertEqual(attempt.worker, "bea.worker")
            finally:
                stop.set()
                worker.join(WAIT)

    def test_an_order_made_while_nothing_runs_waits(self):
        self.init()
        with Hub(self.root / "hub/hub.db") as hub:
            hub.access(self.token("creator/token")).create_order("early", OrderSpec("k", "Hi."))
        with self.served() as log:
            self.until(lambda: self.creator().order("early").status == "approved", log)

    def test_a_second_serve_is_refused_and_the_first_goes_on(self):
        self.init()
        with self.served() as log:
            self.until(lambda: self.creator().me(), log)
            self.until(lambda: log.getvalue().count('"started"') == 2, log)
            self.assertEqual(cli.serve(self.root, threading.Event()), 2)
            self.assertIn("already_running", log.getvalue())
            self.assertEqual(self.finish("one", OrderSpec("k", "Go."), log), b"Go.\r\n\x00")

    def test_one_role_that_cannot_run_ends_all_of_them(self):
        self.init()
        (self.root / "reviewer/runs.db").unlink()
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(cli.serve(self.root, threading.Event()), 2)
        refused, = [line for line in log.getvalue().splitlines() if '"refused"' in line]
        self.assertIn('"role": "reviewer", "error": "state_missing"', refused)
        self.assertFalse((self.root / "hub/port").exists())

    def test_only_a_registered_folder_is_served(self):
        self.run_command("serve", self.root, status=2)
        self.assertFalse(self.root.exists())

    # --- the installed command ---

    def test_the_installed_command_is_this_one(self):
        project = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))
        module, _, name = project["project"]["scripts"]["swarm"].partition(":")
        self.assertIs(getattr(importlib.import_module(module), name), cli.main)
        self.assertEqual(project["project"]["dependencies"], [])

    def test_help_names_every_command(self):
        shown = subprocess.run([sys.executable, "-B", "-m", "swarm", "--help"], cwd=REPO,
                               capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        for command in ("init", "serve", "service", "order", "status", "result", "revise",
                        "cancel", "orders", "share", "accept", "withdraw", "inbox"):
            self.assertRegex(shown.stdout, rf"(?m)^\s+{command}\b")

    def test_any_folder_name_can_be_shown(self):
        done = subprocess.run(
            [sys.executable, "-B", "-m", "swarm", "init", str(self.folder / "日本"),
             "--cwd", str(self.cwd), "--worker", "codex", "--reviewer", "claude"], cwd=REPO,
            env={**os.environ, "PYTHONIOENCODING": "ascii"}, capture_output=True, timeout=WAIT)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertIn(b"u65e5", done.stdout)

    def test_a_single_role_can_be_started(self):
        self.init()
        with Hub(self.root / "hub/hub.db") as hub, serve_project(hub, self.root / "hub/port"):
            shown = self.run_command("service", self.root / "worker/service.json", "--once")
        self.assertIn('"role": "worker"', shown)
        self.assertIn('"stopped"', shown)
        self.assertIn("already_initialized", self.run_command(
            "service", self.root / "worker/service.json", "--init", status=2))

    def test_an_interrupt_ends_the_whole_process_cleanly(self):
        self.init()
        code = ("import sys, types\nfrom swarm.cli import main\n"
                "from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness\n"
                "module = types.ModuleType('swarm.agents')\n"
                "vars(module).update(globals())\n"
                f"exec({AGENTS!r}, vars(module))\n"
                "sys.modules['swarm.agents'] = module\n"
                "sys.exit(main(sys.argv[1:]))\n")
        windows = os.name == "nt"
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", code, "serve", str(self.root)], cwd=REPO, text=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0)
        try:
            self.assertEqual(self.finish("one", OrderSpec("k", "Go.")), b"Go.\r\n\x00")
            process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGINT)
            shown = process.communicate(timeout=WAIT)[0]
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        self.assertEqual(process.returncode, 0, shown)
        self.assertEqual(shown.count('"stopped"'), 3, shown)
        self.assertFalse((self.root / "hub/port").exists())


if __name__ == "__main__":
    unittest.main()
