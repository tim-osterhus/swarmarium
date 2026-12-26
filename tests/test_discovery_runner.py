"""Discovery over the real project port, with the ordinary runner doing the work.

SIMULATED: the harness, which answers at once and counts its sends, and answers that are lost
after the hub acted (`FlakyPort`). One test kills a real hub process.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

if __package__:
    from .test_runner import FlakyPort, ScriptedHarness
else:
    from test_runner import FlakyPort, ScriptedHarness

from swarm import Denied, Hub, OrderSpec, Terms, new_token, project_port, sha256_hex
from swarm import local_consent as consent
from swarm.harness import EXCHANGE_CAPABILITIES
from swarm.journal import Journal
from swarm.loopback import AnswerLost, LoopbackClient, serve
from swarm.project_port import ProjectClient, serve_project
from swarm.protocol import AgentReport, AgentWork, NotFound
from swarm.runner import Runner

ROOT = Path(__file__).resolve().parents[1]
SPEC = OrderSpec("task", "Do it.", inputs={"a.txt": b"one\r\n"})


class PortCase(unittest.TestCase):
    """Ana owns the project and its creator. Ben and Cleo each contribute one machine."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.endpoint = self.folder / "port"
        owner = new_token()
        self.tokens = {"ana": owner}
        self.hub = Hub.create(self.folder / "hub.db", "demo", "ana", "ana", owner)
        self.addCleanup(lambda: self.hub.close())
        self.ana = self.hub.access(owner)
        self.enroll(self.ana, "planner", "ana", "creator")
        self.enroll(self.ana, "checker", "ana", "reviewer")
        self.workers = {}
        for person in ("ben", "cleo"):
            mine = self.enroll(self.ana, person, person, "participant")
            self.enroll(mine, f"{person}-pc", person, "worker")
            self.ana.offer_share(f"{person}-share", f"{person}-pc", Terms())
            mine.consent(f"{person}-share", Terms())
            self.worker(person)
        self.serving = self.enterContext(serve_project(self.hub, self.endpoint))
        self.planner = self.client("planner")

    def enroll(self, by, actor, principal, *roles):
        code, self.tokens[actor] = new_token(), new_token()
        by.enroll(actor, principal, roles, code)
        self.hub.join(code, self.tokens[actor])
        return self.hub.access(self.tokens[actor])

    def client(self, actor):
        return ProjectClient(self.endpoint, self.tokens[actor], project="demo")

    def worker(self, person):
        path = self.folder / f"{person}.json"
        consent.save(path, consent.LocalConsent(person, (
            consent.LocalShare(f"{person}-share", "demo", "scripted"),)))
        port = FlakyPort(self.client(f"{person}-pc"))
        harness = ScriptedHarness(confined=EXCHANGE_CAPABILITIES)
        harness.results["task"] = f"made by {person}".encode()
        self.workers[person] = (port, harness)

    def tick(self, person):
        """One tick of a runner that was just started, so only its files connect the ticks."""
        port, harness = self.workers[person]
        journal = Journal(self.folder / f"{person}.db", runner_id=f"{person}-pc", owner=person)
        try:
            return Runner(port, journal, self.folder / f"{person}.json", {"scripted": harness},
                          project="demo").tick()
        finally:
            journal.close()

    def announce(self, person, sequence=1, **facts):
        return self.client(f"{person}-pc").announce(sequence, AgentReport((AgentWork(
            f"{person}-share", False, True, machine=f"{person}'s PC", **facts),)))

    def tick_all(self):
        """All runners at the same time, as separate machines would."""
        with ThreadPoolExecutor(len(self.workers)) as pool:
            return dict(zip(self.workers, pool.map(self.tick, self.workers)))

    def approve(self, order_id):
        order = self.planner.order(order_id)
        [found] = [s for s in self.client("checker").review_queue() if s.order_id == order_id]
        self.client("checker").review(found.attempt_id, order.revision, found.digest, "approved")
        return self.planner.result(order_id, order.revision).content

    def sends(self):
        return {person: len(harness.sent) for person, (_, harness) in self.workers.items()}


class OverThePort(PortCase):
    def test_answers_are_those_of_the_hub(self):
        found = self.announce("ben", free=2, kinds=("task",))
        self.assertEqual((found.sequence, found.recorded), (1, True))
        direct = self.hub.access(self.tokens["planner"])
        self.assertEqual(self.planner.agents(), direct.agents())
        self.assertEqual(self.planner.agents("task", (), 3), direct.agents("task", (), 3))
        [agent] = self.planner.agents()
        self.assertEqual((agent.agent_id, agent.presence, agent.scopes[0].machine,
                          agent.scopes[0].free), ("ben-pc", "live", "ben's PC", 2))
        self.planner.create_order_for("o1", SPEC, ("ben-pc",))
        self.planner.route_order("o1", 1, (), "k")
        self.assertEqual(self.planner.order_agents("o1"), direct.order_agents("o1"))
        self.assertFalse(self.client("ben-pc").announce(1, None).recorded)
        self.assertIsNone(self.client("ben-pc").announce(2, None).valid_until)
        self.assertEqual(self.planner.agents(), ())

    def test_a_shared_connector_is_told_apart_from_a_personal_creator(self):
        self.enroll(self.ana, "tool", "tool", "creator")
        tool = self.client("tool")
        self.assertEqual(tool.connector_identity(), tool.me())
        with self.assertRaises(Denied) as caught:
            self.planner.connector_identity()
        self.assertEqual(caught.exception.code, "personal_identity")
        self.assertEqual(self.planner.me().actor_id, "planner")
        known = dict(project_port._PROJECT_OPERATIONS)
        del known["connector_identity"]  # as an older hub, which must not pass for a yes
        with mock.patch.object(project_port, "_PROJECT_OPERATIONS", known):
            with self.assertRaises(project_port.NotThisProject) as caught:
                tool.connector_identity()
        self.assertEqual(caught.exception.code, "project_unconfirmed")

    def test_the_runners_own_transport_stays_as_it_was(self):
        with serve(self.hub.access) as port:
            client = LoopbackClient(port, self.tokens["planner"])
            for name in ("agents", "announce", "create_order_for", "route_order", "order_agents"):
                self.assertFalse(hasattr(client, name))
                client._operations = {name: type(self.planner)._operations["me"]}
                with self.assertRaises(NotFound) as caught:
                    client._call(name, {})
                self.assertEqual(caught.exception.code, "unknown_operation")

    def test_a_lost_routed_order_can_be_sent_again(self):
        self.announce("ben")
        flaky = FlakyPort(self.planner)
        flaky.lose["create_order_for"] = 1
        with self.assertRaises(ConnectionResetError):
            flaky.create_order_for("o1", SPEC, ("ben-pc",))
        self.assertTrue(flaky.create_order_for("o1", SPEC, ("ben-pc",)).replayed)
        self.assertEqual(self.planner.order_agents("o1").agents, ("ben-pc",))


class OrdinaryPickup(PortCase):
    def test_work_needs_no_discovery_at_all(self):
        self.planner.create_order("o1", SPEC)
        self.assertEqual(self.planner.agents(), ())
        self.tick_all()
        self.tick_all()
        self.assertIn(self.approve("o1"), (b"made by ben", b"made by cleo"))
        self.assertEqual(sum(self.sends().values()), 1)

    def test_competing_runners_do_each_open_order_once(self):
        for person in ("ben", "cleo"):
            self.announce(person)
        for number in range(6):
            self.planner.create_order(f"o{number}", SPEC)
        for _ in range(4):
            self.tick_all()
        for number in range(6):
            self.approve(f"o{number}")
        self.assertEqual(sum(self.sends().values()), 6)
        attempts = [a for a in self.ana.attempts() if a.state != "released"]
        self.assertEqual((len(attempts), sum(a.settled for a in attempts)), (6, 6))

    def test_a_routed_order_and_its_follow_up_reach_the_chosen_machine(self):
        for person in ("ben", "cleo"):
            self.announce(person)
        [chosen] = [a.agent_id for a in self.planner.agents("task")
                    if a.scopes[0].machine == "cleo's PC"]
        self.planner.create_order_for("o1", SPEC, (chosen,))
        for _ in range(3):
            self.tick_all()
        order = self.planner.order("o1")
        digest = sha256_hex(b"made by cleo")
        self.client("checker").review(order.attempt_id, 1, digest, "changes", "again")
        self.planner.revise("o1", 1, OrderSpec("task", "Do it better."))
        port, harness = self.workers["cleo"]
        port.lose["submit"] = 1  # the hub has it, and the runner has to find that out
        harness.results["task"] = b"better"
        for _ in range(4):
            self.tick_all()
        self.assertEqual(self.approve("o1"), b"better")
        self.assertEqual(self.sends(), {"ben": 0, "cleo": 2})
        self.assertEqual(sum(a.settled for a in self.ana.attempts()), 2)

    def test_withdrawal_stops_a_routed_order_until_it_is_opened_again(self):
        self.announce("ben")
        self.planner.create_order_for("o1", SPEC, ("ben-pc",))
        self.client("ben").withdraw("ben-share")
        self.assertEqual(self.planner.agents(), ())
        self.tick_all()
        self.assertEqual((self.planner.order("o1").status, self.sends()),
                         ("open", {"ben": 0, "cleo": 0}))
        self.planner.route_order("o1", 1, (), "open")
        self.tick_all()
        self.tick_all()
        self.assertEqual(self.approve("o1"), b"made by cleo")

    def test_a_route_that_changes_before_the_claim_sends_nothing(self):
        for person in ("ben", "cleo"):
            self.announce(person)
        self.planner.create_order("o1", SPEC)
        port, harness = self.workers["ben"]
        port.before["claim"] = lambda: self.planner.route_order("o1", 1, ("cleo-pc",), "k")
        self.assertEqual(self.tick("ben").skipped, {"o1": "not_routed"})
        self.assertEqual(self.tick("ben").skipped, {})
        self.assertEqual(harness.sent, [])
        for _ in range(2):
            self.tick_all()
        self.assertEqual(self.approve("o1"), b"made by cleo")


SERVER = """
import sys, time
from pathlib import Path
from swarm import Hub
from swarm.project_port import serve_project
with Hub(Path(sys.argv[1])) as hub, serve_project(hub, Path(sys.argv[2])):
    print("up", flush=True)
    time.sleep(120)
"""


class KilledHub(PortCase):
    def start(self):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", SERVER, str(self.folder / "hub.db"),
             str(self.folder / "other-port")], cwd=ROOT, stdout=subprocess.PIPE, text=True)

        def end():
            process.kill()
            process.wait(30)
            process.stdout.close()
        self.addCleanup(end)
        self.assertEqual(process.stdout.readline().strip(), "up")
        return process

    def test_reports_and_routes_survive_a_killed_hub(self):
        self.endpoint = self.folder / "other-port"
        process = self.start()
        planner, worker = self.client("planner"), self.client("ben-pc")
        report = AgentReport((AgentWork("ben-share", False, True, machine="Ben's"),), 3600)
        worker.announce(5, report)
        planner.create_order_for("o1", SPEC, ("ben-pc",))
        before = planner.agents(), planner.order_agents("o1")
        process.kill()
        process.wait(30)
        with self.assertRaises((AnswerLost, ConnectionError)):
            planner.agents()
        self.start()
        self.assertEqual((planner.agents(), planner.order_agents("o1")), before)
        self.assertFalse(worker.announce(5, report).recorded)
        self.assertEqual(self.client("cleo-pc").offers(), ())
        self.assertEqual([offer.order_id for offer in worker.offers()], ["o1"])


if __name__ == "__main__":
    unittest.main()
