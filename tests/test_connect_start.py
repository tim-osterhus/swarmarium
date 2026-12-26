"""Starting the one service of a connection while other commands look whether it runs.

REAL: the processes, their files and the lease. The project is that of `test_connect`.
"""

import contextlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import connect, service, sharing
from test_connect import CODE, NETWORK, ORIGIN, Case

READERS = 4


@contextlib.contextmanager
def children(count, *command):
    """That many processes, each once it printed its first line."""
    found = []
    try:
        for _ in range(count):
            found.append(subprocess.Popen(
                [sys.executable, "-B", *map(str, command)], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, text=True))
        for child in found:
            child.stdout.readline()
        yield found
    finally:
        for child in found:
            child.kill()
            child.wait()
            child.stdout.close()


class Lease(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.base / "runs.db"
        self.stop = self.base / "stop-looking"

    def script(self, body):
        return "-c", (f"import sys, time\nfrom pathlib import Path\nsys.path.insert(0, {str(CODE)!r})\n"
                      f"from swarm import service\nstate = Path({str(self.state)!r})\n"
                      f"stop = Path({str(self.stop)!r})\n{body}")

    def looking(self):
        return children(READERS, *self.script(
            "print(flush=True)\nseen = []\n"
            "while not stop.exists():\n    seen.append(service._is_running(state))\n"
            "print(len(seen), sum(seen))"))

    def test_looks_do_not_take_each_other_for_a_service(self):
        with self.looking() as readers:
            time.sleep(2)
            self.stop.touch()
            for reader in readers:
                looks, running = map(int, reader.stdout.readline().split())
                self.assertGreater(looks, 10)
                self.assertEqual(running, 0)

    def test_looks_do_not_keep_a_service_from_its_lease(self):
        with self.looking():
            for _ in range(40):
                with service._only_one(self.state):
                    self.assertTrue(service._is_running(self.state))

    def test_a_look_that_is_not_over_only_delays_a_service(self):
        look = service.sqlite3.connect(self.state.with_name("runs.db.service"),
                                       isolation_level=None, check_same_thread=False)
        self.addCleanup(look.close)
        look.execute("BEGIN")
        look.execute("SELECT 1 FROM sqlite_master").fetchall()
        self.assertFalse(service._is_running(self.state))  # it is no service either
        end = threading.Timer(0.2, look.rollback)
        end.start()
        self.addCleanup(end.join)
        with service._only_one(self.state):
            self.assertTrue(service._is_running(self.state))

    def test_a_service_keeps_its_lease_until_its_process_ends(self):
        with children(1, *self.script(
                "with service._only_one(state):\n    print(flush=True)\n    time.sleep(60)")) as held:
            begun = time.monotonic()
            self.assertTrue(service._is_running(self.state))
            self.assertLess(time.monotonic() - begun, 2)
            with self.assertRaisesRegex(service.ServiceError, "already_running"):
                with service._only_one(self.state):
                    self.fail("two services")
            self.assertLess(time.monotonic() - begun, 10)
            self.assertTrue(service._is_running(self.state))
            held[0].kill()
            held[0].wait()
            self.assertFalse(service._is_running(self.state))
            with service._only_one(self.state):
                pass


class Starting(Case):
    def setUp(self):
        super().setUp()
        self.project.invite()

    def asking(self):
        """`--status`, again and again, in processes of their own."""
        self.command()
        script = self.project.root / "status.py"
        script.write_text(NETWORK + f'''
import contextlib, io
from swarm.cli import main
install(Path({str(self.project.root)!r}))
print(flush=True)
while True:
    with contextlib.redirect_stdout(io.StringIO()):
        main(["connect", {ORIGIN!r}, "--state", {str(self.state)!r}, "--status"])
''')
        return children(READERS, script)

    def reached(self, process):
        self.assertIsNone(process.poll(), "it was refused")
        now = connect._load(self.folder())
        return connect._running(now) and connect._report(now).reached  # not what the last one said

    def test_it_starts_and_stops_while_others_ask_for_its_status(self):
        with self.project.served():
            self.connected()
            with self.asking():
                for _ in range(4):
                    with self.running() as process:
                        self.wait(lambda: self.reached(process))
                        self.assertIn("State:    running", self.swarm("--status"))
                        self.assertIn("Stopped", self.swarm("--stop"))
                        self.assertEqual(process.wait(10), service.DONE)

    def test_only_one_of_several_starts_wins_and_keeps_its_log(self):
        with self.project.served():
            folder = self.connected()
            with self.asking(), self.running() as one, self.running() as two, \
                    self.running() as three:
                every = one, two, three
                self.wait(lambda: sum(p.poll() is None for p in every) == 1)
                self.assertEqual(sorted(p.poll() for p in every if p.poll() is not None), [2, 2])
                winner, = (p for p in every if p.poll() is None)
                self.wait(lambda: self.reached(winner))
                log = (folder / connect.LOG).read_bytes()
                self.assertIn("already running", self.swarm("--start", status=2))
                self.assertIsNone(winner.poll())
                self.assertTrue((folder / connect.LOG).read_bytes().startswith(log))

    def test_a_second_start_never_waits_for_the_first_to_end(self):
        with self.project.served():
            folder = self.connected()
            with service._only_one(folder / "runs.db"), \
                    mock.patch.object(service, "_only_one", side_effect=AssertionError):
                self.assertIn("already running", self.swarm("--start", status=2))

    def delayed(self, action, meanwhile, status=2):
        """What `action` says if `meanwhile` happens during its sign-in."""
        def sign_in(origin):
            self.sign_in.side_effect = None
            meanwhile()

        self.sign_in.side_effect = sign_in
        return self.swarm(action, status=status)

    def replaced(self):
        """The share ends, and the same worker gets another."""
        self.swarm("--withdraw")
        self.project.invite(share="share-2")
        self.connected()

    def test_a_delayed_start_does_not_outlive_its_agreement(self):
        with self.project.served(), \
                mock.patch.object(service, "_serve_role", return_value=service.DONE) as role:
            folder = self.connected()
            log, stop = folder / connect.LOG, folder / connect.STOP

            def refused(end):
                def meanwhile():
                    end()
                    log.write_text("kept")
                    stop.touch()

                self.assertIn("changed while this started", self.delayed("--start", meanwhile))
                self.assertEqual((log.read_text(), stop.exists()), ("kept", True))
                role.assert_not_called()

            refused(self.replaced)
            self.swarm("--start")  # for the new one, which is there and unharmed
            role.assert_called_once()
            self.assertFalse(stop.exists())
            role.reset_mock()
            # A withdrawal revokes first. That is enough, whatever comes of the rest.
            refused(lambda: sharing._revoke(folder / "consent.json", "ben"))
            self.assertEqual(self.stage(), connect.ACCEPTED)

    def test_a_delayed_start_does_not_follow_a_withdrawal(self):
        with self.project.served(), mock.patch.object(service, "_serve_role") as role:
            self.connected()
            self.assertIn("changed while this started",
                          self.delayed("--start", lambda: self.swarm("--withdraw")))
            role.assert_not_called()
        self.assertEqual(self.stage(), connect.ENDED)

    def test_a_delayed_start_uses_the_config_it_checked(self):
        with self.project.served():
            config = self.connected() / "service.json"

        def change():
            body = json.loads(config.read_bytes())
            body["model"]["options"]["model"] = "not-agreed"
            config.write_text(json.dumps(body))

        with mock.patch.object(service, "_serve_role", return_value=service.DONE) as role:
            self.delayed("--start", change, status=0)
            self.assertEqual(role.call_args.args[0].model["options"]["model"], "my-model")
            self.assertIn("not what you agreed", self.swarm("--start", status=2))
            role.assert_called_once()

    @staticmethod
    def ran(config, *args):
        service._say(config, "waiting", hub=None)
        service._say(config, "stopped")
        return service.DONE

    def test_a_background_start_waits_for_its_own_report(self):
        with self.project.served(), contextlib.ExitStack() as held:
            folder = self.connected()
            child = mock.Mock(pid=123)
            child.poll.return_value = None

            def meanwhile():
                with mock.patch.object(service, "_serve_role", self.ran):
                    self.swarm("--start")

            def detach(*args):
                # The new child holds the lease but has yet to replace the previous log.
                held.enter_context(service._only_one(folder / "runs.db"))
                return child

            def ready(seconds):
                lines = [{"state": "background", "independent": True, "pid": child.pid},
                         {"at": "this time", "state": "waiting", "hub": None}]
                (folder / connect.LOG).write_text("".join(json.dumps(line) + "\n" for line in lines))

            with mock.patch.object(connect, "_detach", detach), \
                    mock.patch.object(connect, "time", wraps=time) as clock:
                clock.sleep.side_effect = ready
                said = self.delayed("--background", meanwhile, status=0)
                self.assertIn("since this time", said)

    def test_a_delayed_start_in_the_background_does_not_take_another_agreement(self):
        with self.project.served():
            folder = self.connected()
            errors = folder / connect.ERRORS

            def meanwhile():
                self.replaced()
                with mock.patch.object(service, "_serve_role", self.ran):
                    self.swarm("--start")
                errors.write_text("kept")

            with mock.patch.object(connect, "_detach") as detach:
                self.assertIn("changed while this started",
                              self.delayed("--background", meanwhile))
                detach.assert_not_called()
            self.assertEqual(errors.read_text(), "kept")
            self.assertFalse(connect._running(connect._load(folder)))
            self.assertEqual(connect._report(connect._load(folder)).state, "stopped")

    def test_stopped_is_not_ready_even_while_the_service_finishes(self):
        with self.project.served():
            folder = self.connected()

            def finish(config, *args):
                self.ran(config)
                self.assertFalse(connect._report(connect._load(folder)).reached)
                self.assertIn("Service:  stopped", self.swarm("--status"))
                self.assertIn("Service:  stopped", self.swarm("--background",
                                                             status=service.INCOMPLETE))
                return service.DONE

            with mock.patch.object(service, "_serve_role", finish):
                self.swarm("--start")

    def test_no_other_start_can_clear_a_stop_or_write_a_log_before_the_lease(self):
        with self.project.served():
            folder = self.connected()
        asked, log = folder / connect.STOP, folder / connect.LOG
        log.write_text('{"state":"waiting","at":"earlier","hub":null}\n')
        serve = service.serve

        def before_lease(config, stop):
            self.assertFalse(connect._report(connect._load(folder)).reached)
            asked.touch()
            self.assertIn("already starting", self.swarm("--start", status=2))
            self.assertTrue(asked.exists())
            return serve(config, stop)

        with log.open("rb"), mock.patch.object(service, "serve", before_lease), \
                mock.patch.object(service, "_serve_role") as role:
            self.assertIn("a stop was requested", self.swarm("--start", status=2))
            role.assert_not_called()

    def test_a_background_start_does_not_trust_a_reused_pid_or_launch_twice(self):
        with self.project.served():
            folder = self.connected()
            child = mock.Mock(pid=123)
            child.poll.return_value = None
            (folder / connect.LOG).write_text(
                '{"state":"background","pid":123,"independent":true}\n'
                '{"state":"waiting","at":"earlier","hub":null}\n')

            def detach(*args):
                self.assertIn("already starting", self.swarm("--background", status=2))
                return child

            with mock.patch.object(connect, "_detach", side_effect=detach) as launch, \
                    mock.patch.object(connect, "START_SECONDS", 0):
                self.swarm("--background", status=service.INCOMPLETE)
                launch.assert_called_once()

    def test_a_renewal_does_not_report_success_after_the_service_stops(self):
        with self.project.served(), contextlib.ExitStack() as held:
            folder = self.connected()
            with mock.patch.object(service, "_serve_role", self.ran):
                self.swarm("--start")
            held.enter_context(service._only_one(folder / "runs.db"))
            self.assertIn("did not keep running", self.delayed("--background", held.close))

    def test_a_delayed_start_leaves_the_service_that_came_first_alone(self):
        with self.project.served(), contextlib.ExitStack() as held:
            folder = self.connected()

            def meanwhile():
                held.enter_context(service._only_one(folder / "runs.db"))
                (folder / connect.LOG).write_text("kept")
                (folder / connect.STOP).touch()  # which the other one has yet to see

            self.assertIn("stop this worker", self.delayed("--start", meanwhile))
            self.assertEqual((folder / connect.LOG).read_text(), "kept")
            self.assertTrue((folder / connect.STOP).exists())

    def test_a_service_that_just_starts_cannot_miss_a_stop(self):
        with self.project.served():
            folder = self.connected()
        asked = folder / connect.STOP
        lease = service._only_one

        @contextlib.contextmanager
        def just_started(state):
            self.assertTrue(self.sign_in.called)  # no exclusive lease before sign-in
            with lease(state):
                asked.touch()  # --stop saw this lease before the worker could begin
                yield

        self.sign_in.reset_mock()
        with mock.patch.object(service, "_only_one", just_started), \
                mock.patch.object(service, "_serve_role") as role:
            self.assertIn("a stop was requested", self.swarm("--start", status=2))
            role.assert_not_called()
            self.assertTrue(asked.exists())


if __name__ == "__main__":
    unittest.main()
