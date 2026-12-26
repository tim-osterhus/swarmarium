"""What a running worker tells the project about itself, and that this never concerns the work.

REAL: the hub, its port, `serve` in threads, the journal, the ledger and consent files. In the
last class also `swarm init`, the agent adapter and child processes, as in test_own_and_shared.
SIMULATED: the models. INJECTED: an older hub, an older gateway, a crash and a clock set back.
"""

import json
import os
import platform
import time
import unittest
from unittest import mock

from swarm import OrderSpec, Terms, local_consent, new_token, project_port, service
from swarm._t3 import T3Running
from swarm.agents import make_model
from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness
from swarm.loopback import AnswerLost
from swarm.project_port import ProjectClient
from swarm.remote import ENDPOINT_NAME
from test_own_and_shared import Case
from test_service import Base, RecoveringModel

READ, SHELL, PRIVATE = "project.read", "shell", "my.private-tool"


class Tools(RecoveringModel):
    """SIMULATED. Everything for its owner, and only reading is confined."""
    ready = True

    def probe(self):
        self.probes += 1
        return Readiness((Check("scripted", self.ready),),
                         EXCHANGE_CAPABILITIES | {READ, SHELL, PRIVATE},
                         EXCHANGE_CAPABILITIES | {READ})


class Inventory(Base):
    """Ben may place orders too, so his worker has work of his own and of others."""

    @staticmethod
    def enroll(hub, by, actor_id, principal, role, token):
        code = new_token()
        roles = [role, "creator"] if role == "participant" else [role]
        hub.access(by).enroll(actor_id, principal, roles, code)
        hub.join(code, token)

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(service, "REPORT_GAP", 0.0))
        self.share("tools", Terms(capabilities=(READ, SHELL)))
        self.allow("s", "tools")
        self.initialize(self.worker)

    def share(self, share_id, terms):
        self.access("ana").offer_share(share_id, "ben-worker", terms)
        self.access("ben").consent(share_id, terms)

    def allow(self, *share_ids, **limits):
        local_consent.save(self.dir / "ben/consent.json", local_consent.LocalConsent("ben", tuple(
            local_consent.LocalShare(name, "demo", "model", **limits) for name in share_ids)))

    def seen(self, by="planner", **wanted):
        """(presence, state and free of each share) of the one worker, or None."""
        found = self.access(by).agents(**wanted)
        if not found:
            return None
        self.assertEqual([agent.agent_id for agent in found], ["ben-worker"])
        return found[0].presence, *((scope.state, scope.free) for scope in found[0].scopes)

    def until_seen(self, *wanted, by="planner"):
        self.until(lambda: self.seen(by) == wanted, f"{wanted}, not {self.seen(by)}")

    # --- ordinary ---

    def test_each_caller_sees_what_the_agent_can_do_for_them(self):
        self.assertEqual(self.seen(), None)  # it has said nothing, and Ben is somebody else
        model = Tools()
        with self.authority():
            _, finish, _ = self.background(self.worker, model)
            self.until_seen("live", ("available", None), ("available", None))
            for by, abilities, machine in (("planner", (READ,), ""),
                                           ("ben", (READ, SHELL),
                                            platform.node().partition(".")[0])):
                with self.subTest(by):
                    (_, scope), = [a.scopes for a in self.access(by).agents()]
                    self.assertEqual((scope.capabilities, scope.machine, scope.thread),
                                     (abilities, machine, ""))
                    self.assertNotIn(PRIVATE, repr(self.access(by).agents()))
            self.assertIsNone(self.seen(kind="notes", needs=(SHELL,)))
            self.order()
            self.until(lambda: self.status() == "in_review", "picked up without being asked")
            finish()
        self.assertEqual(self.seen(), ("offline", ("offline", None), ("offline", None)))

    def test_one_that_is_not_confined_is_no_agent_for_others(self):
        model = Tools()
        everything = Readiness((Check("scripted", True),), EXCHANGE_CAPABILITIES | {SHELL})
        with self.authority(), mock.patch.object(model, "probe", return_value=everything) as probe:
            _, finish, _ = self.background(self.worker, model)
            self.until_seen("live", ("available", None), ("available", None), by="ben")
            self.assertIsNone(self.seen())
            finish()
            probe.return_value = Readiness((Check("scripted", False),))
            _, finish, _ = self.background(self.worker, model)  # nor when that cannot be told
            self.until_seen("live", ("not_ready", None), ("not_ready", None), by="ben")
            self.assertIsNone(self.seen())
            finish()

    def test_one_that_cannot_read_an_order_or_return_a_result_is_not_available(self):
        """However much else it can do, and also for its owner, as the runner decides too."""
        for missing in sorted(EXCHANGE_CAPABILITIES):
            able = (EXCHANGE_CAPABILITIES | {READ, SHELL}) - {missing}
            for confined in (frozenset(), able):
                model, order_id = Tools(), f"{missing}-{len(confined)}"
                model.probe = lambda: Readiness((Check("scripted", True),), able, confined)
                self.access("ben").create_order(order_id, OrderSpec("notes", "Plain."))
                with self.subTest(order_id), self.authority():
                    output, finish, _ = self.background(self.worker, model)
                    self.until_seen("live", ("not_ready", None), ("not_ready", None), by="ben")
                    self.assertIsNone(self.seen())
                    self.until(lambda: "capability_unavailable" in output.getvalue(), "refused")
                    finish()
                    self.assertEqual((model.jobs, self.status_for_ben(order_id)), ([], "open"))
                self.access("ben").cancel(order_id)

    def status_for_ben(self, order_id):
        return self.access("ben").order(order_id).status

    # --- one at a time, and side by side ---

    def test_a_serial_agent_is_busy_and_a_parallel_one_is_not(self):
        for capacity, runs, state in ((1, 1, ("busy", 0)), (3, 2, ("available", 1)),
                                      (None, 2, ("available", None))):
            names = [f"{capacity}-{n}" for n in range(2)]
            model = Tools(held=True)
            model.capacity = capacity
            with self.subTest(capacity), self.authority():
                _, finish, _ = self.background(self.worker, model)
                self.until_seen("live", *[("available", capacity)] * 2)
                for name in names:
                    self.order(name)
                self.until(lambda: len(model.jobs) == runs, "as many as it has room for")
                self.until_seen("live", state, state)
                self.assertEqual(len(model.jobs), runs)
                model.go.set()
                self.until(lambda: all(self.status(n) == "in_review" for n in names), "both done")
                self.until_seen("live", *[("available", capacity)] * 2)
                finish()

    def test_the_owners_limits_count(self):
        self.allow("s", max_open=2, max_total=3)
        model = Tools(held=True)
        with self.authority():
            _, finish, _ = self.background(self.worker, model)
            self.until_seen("live", ("available", 2))
            self.order("o1")
            self.until_seen("live", ("available", 1))
            self.order("o2")
            self.until_seen("live", ("busy", 0))
            model.go.set()
            self.until_seen("live", ("available", 1))
            self.order("o3")
            self.until_seen("live", ("not_ready", 0))  # and it stays so
            finish()

    def test_a_model_that_is_not_ready_is_asked_once_for_all_orders(self):
        """Asking can start a program, so many waiting orders must not each do so."""
        for n in range(5):
            self.order(f"o{n}")
        model = Tools()
        model.ready = False
        with self.authority():
            self.assertEqual(self.once(self.worker, model), service.DONE)
            self.assertEqual(set(self.lines[1]["skipped"].values()), {"harness_not_ready"})
            self.assertEqual({a["why"] for a in self.lines[1]["advice"].values()},
                             {"model,scripted"})
        self.assertEqual(model.probes, 2)  # at the start, and in the one step

    # --- the way there ---

    def test_older_hubs_and_gateways_change_nothing_but_the_view(self):
        real = project_port._OneProject.get

        def older(operations, path):
            return None if path.endswith("announce") else real(operations, path)
        for number, how in enumerate((
                mock.patch.object(project_port._OneProject, "get", older),
                mock.patch.object(ProjectClient, "announce",
                                  side_effect=AnswerLost("bad_answer")))):
            with self.subTest(number), self.authority(), how, \
                    mock.patch.object(service._Reports, "_send", autospec=True,
                                      side_effect=service._Reports._send) as sent:
                output, finish, _ = self.background(self.worker, Tools())
                for name in (f"{number}-a", f"{number}-b"):
                    self.order(name)
                    self.until(lambda: self.status(name) == "in_review", "done as ever")
                time.sleep(0.2)
                self.assertEqual(finish(), service.DONE)
                self.assertEqual(sent.call_count, 1)  # and not again for a while
                self.assertNotIn("offline", output.getvalue())
            self.assertIsNone(self.seen())

    def test_a_worker_that_crashed_is_not_live_for_long(self):
        with self.authority(), mock.patch.object(service, "VALID_SECONDS", 0.6), \
                mock.patch.object(service, "REPORT_SECONDS", 0.1):
            with mock.patch.object(service._Reports, "close"):  # INJECTED: it never says so
                _, finish, _ = self.background(self.worker, Tools())
                self.until_seen("live", *[("available", None)] * 2)
                time.sleep(1.0)
                self.assertEqual(self.seen()[0], "live")  # it keeps saying so
                finish()
            self.until_seen("offline", *[("offline", None)] * 2)

    def test_a_clock_that_was_set_back_does_not_silence_a_new_start(self):
        later = time.time_ns() + 10 ** 15
        with self.authority():
            with mock.patch.object(service.time, "time_ns", return_value=later):
                _, finish, _ = self.background(self.worker, Tools())
                self.until_seen("live", *[("available", None)] * 2)
                finish()
            self.assertEqual(self.seen()[0], "offline")
            _, finish, _ = self.background(self.worker, Tools())
            self.until_seen("live", *[("available", None)] * 2)
            finish()

    def test_a_hub_that_came_back_is_told_at_once(self):
        output, finish, _ = self.background(self.worker, Tools())
        self.until(lambda: '"offline"' in output.getvalue(), "no hub yet")
        for _ in range(2):
            with self.authority():
                self.until(lambda: (self.seen() or ("",))[0] == "live", "told")
                self.access("ben-worker").announce(time.time_ns() + 10 ** 9, None)  # forgotten
            self.until(lambda: output.getvalue().splitlines()[-1].count('"offline"'), "away")
            time.sleep(1.1)  # past the sequence used here
        finish()

    # --- consent, revocation and recovery ---

    def test_ending_one_share_leaves_the_other_and_its_run_alone(self):
        self.allow("s", "tools")
        model = Tools(held=True)
        with self.authority():
            _, finish, _ = self.background(self.worker, model)
            self.order("o1")  # it goes under the older share
            self.until(lambda: len(model.jobs) == 1, "under way")
            [mine] = self.access("ana").attempts()
            self.assertEqual(mine.share_id, "s")
            local_consent.revoke(self.dir / "ben/consent.json", "ben", "demo", "tools")
            self.until_seen("live", ("available", None))
            model.go.set()
            self.until(lambda: self.status("o1") == "in_review", "not cut short")

            (self.dir / "ben/consent.json").write_text("{")
            self.until_seen("live", ("not_ready", None))  # it takes nothing just now
            self.allow("s")
            self.until_seen("live", ("available", None))
            self.access("ana").withdraw("s")
            self.assertIsNone(self.seen())
            finish()

    def test_a_run_that_goes_on_elsewhere_keeps_its_agent_busy_after_a_restart(self):
        self.order("o1")
        first = Tools(held=True)
        first.capacity = 1
        with self.authority():
            _, finish, _ = self.background(self.worker, first)
            self.until(lambda: first.jobs, "sent")
            finish()
            [sent] = first.jobs
            self.order("o2")
            second, answers = Tools(), [T3Running()]
            second.capacity = 1

            def recover(job):
                if isinstance(answers[0], Exception):
                    raise answers[0]
                return answers[0]
            with mock.patch.object(second, "recover", recover):
                _, finish, _ = self.background(self.worker, second)
                self.until_seen("live", ("busy", 0), ("busy", 0))
                self.assertEqual((second.jobs, self.status("o2")), ([], "open"))
                answers[0] = b"it was done after all"
                self.until(lambda: self.status("o1") == "in_review", "found")
                self.until(lambda: self.status("o2") == "in_review", "then the next one")
                self.until_seen("live", ("available", 1), ("available", 1))
                finish()
        self.assertEqual(len(second.jobs), 1)
        self.assertNotEqual(second.jobs[0].attempt_id, sent.attempt_id)


class Labels(Case, unittest.TestCase):
    role = "worker"
    THREAD, LABEL = "0f0e0d0c-the-native-session", "Release desk"

    def test_only_the_owner_sees_labels_and_nobody_sees_what_is_private(self):
        self.init("--worker-thread", self.THREAD, "--capability", "shell", "--capability", READ)
        body = json.loads(self.config.read_bytes())
        body["model"]["options"]["thread_label"] = self.LABEL
        self.edit_config(model=body["model"])
        sent, real = [], ProjectClient.announce

        def announce(port, sequence, report):
            sent.append(report)
            return real(port, sequence, report)
        with mock.patch.object(ProjectClient, "announce", announce), self.served():
            self.until(lambda: len(self.actors["cal"].agents()) == 1, "told")
            (mine,), = [a.scopes for a in self.actors["creator"].agents() if a.own]
            (theirs,), = [a.scopes for a in self.actors["cal"].agents()]
            (self.surface / "owner-token").write_text("x" * 40)  # not safe to share now
            with mock.patch.object(service, "REPORT_SECONDS", 0.0):
                self.until(lambda: self.actors["cal"].agents()[0].scopes[0].state == "not_ready",
                           "it says so")
                self.assertIn("available", [s.state for a in self.actors["creator"].agents()
                                            for s in a.scopes])
        self.assertEqual((mine.state, mine.free, mine.thread, mine.machine, mine.capabilities),
                         ("available", 1, self.LABEL, platform.node().partition(".")[0],
                          (READ, "shell")))
        self.assertEqual((theirs.state, theirs.free, theirs.thread, theirs.machine,
                          theirs.capabilities), ("available", None, "", "", (READ,)))
        said = repr(sent)
        for hidden in (self.THREAD, str(self.base), self.base.name, "claude", os.sep):
            self.assertNotIn(hidden, said)

    def test_a_label_reaches_no_provider_and_needs_a_thread(self):
        options = {"provider": "t3", "cwd": str(self.home), "state": str(self.base / "state")}
        model = make_model(options | {"thread": "t", "thread_label": self.LABEL})
        self.assertEqual((model.thread_label, model.capacity), (self.LABEL, 1))
        self.assertNotIn("thread_label", model._current())
        self.assertEqual(make_model(options).thread_label, "")
        for wrong in ({"thread_label": self.LABEL}, {"thread": "t", "thread_label": 5}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                make_model(options | wrong)

    def test_labels_stay_on_this_computer(self):
        model = mock.Mock(thread_label=self.LABEL)
        config = service.Config("worker", {"endpoint": self.base / ENDPOINT_NAME})
        self.assertEqual(service._labels(config, model), {})
        config = service.Config("worker", {"endpoint": self.base / "port"})
        self.assertEqual(service._labels(config, model)["thread"], self.LABEL)


if __name__ == "__main__":
    unittest.main()
