"""Withdrawing twice, and withdrawing while a pickup is under way.

REAL: the hub, the journal, local consent and the folder handoff.
SIMULATED: the worker, and the interleaving. `Interleaved` runs the other side at
one exact point between two file operations, so no test depends on timing.
"""

import os
import shutil
import unittest
from unittest import mock

from swarm import dropbox_harness as dropbox
from swarm import local_consent as consent
from swarm.dropbox_harness import ExchangeError
from test_runner import Base
from test_runner_dropbox import DropboxTests


class RepeatWithdrawal(Base):
    def test_a_second_withdrawal_after_recovery_reaches_the_folder(self):
        self.order()
        self.runner.tick()
        attempt_id = self.only("running").attempt_id
        marker = self.exchange / "withdrawn" / attempt_id
        pickup_id, _ = dropbox.pickup(self.exchange, attempt_id, worker="s1")

        self.ana.withdraw("own")
        self.runner.tick()
        first = self.only("running")
        self.assertEqual((first.denied, first.withdrawal),
                         ("withdrawn", "withdrawal_posted_after_pickup"))
        self.assertTrue(marker.exists())
        before = self.journal.events(attempt_id)

        # The hub's recovery alone restores nothing on this machine.
        self.share("again", "ana-laptop", max_attempts=0)
        self.ana.recover(attempt_id, "again")
        self.runner.tick()
        self.assertEqual(self.only("running"), first)
        self.assertEqual(self.journal.events(attempt_id), before)

        self.allow(consent.LocalShare("own", "demo", "handoff"),
                   consent.LocalShare("again", "demo", "handoff", max_total=0))
        self.runner.tick()
        recovered = self.only("running")
        self.assertEqual((recovered.share_id, recovered.denied, recovered.withdrawal),
                         ("again", None, None))
        self.assertTrue(marker.exists())  # only the owner removes it
        shutil.rmtree(marker)
        self.restart().tick()
        self.assertFalse(marker.exists())  # still permitted, so not posted again

        self.ana.withdraw("again")
        self.restart().tick()
        second = self.only("running")
        self.assertEqual((second.denied, second.withdrawal),
                         ("withdrawn", "withdrawal_posted_after_pickup"))
        with self.assertRaisesRegex(ExchangeError, "withdrawn"):
            dropbox.deliver(self.exchange, attempt_id, pickup_id=pickup_id, result=b"x")
        self.assertFalse((self.exchange / "inbox" / attempt_id).exists())

        self.runner.tick()  # once for each withdrawal, not once for each tick
        events = self.journal.events(attempt_id)
        self.assertEqual(events[:len(before)], before)
        self.assertEqual(events[len(before):], [
            ("recovered", "again"), ("denied", "withdrawn"),
            ("withdrawal", "withdrawal_posted_after_pickup")])
        self.assertEqual(self.outbox(), [attempt_id])
        self.assertEqual((self.laptop_port.count("begin"), self.laptop_port.count("submit")),
                         (1, 0))


class Interleaved(unittest.TestCase):
    setUp = DropboxTests.setUp

    def publishing(self, folder, *, before=lambda: None, after=lambda: None):
        """Run the other side right before or after one publication into `folder`."""
        real, waiting = dropbox._publish, [True]

        def publish(staged, final):
            ours = final.parent.name == folder and waiting and waiting.pop()
            if ours:
                before()
            published = real(staged, final)
            if ours:
                after()
            return published

        return mock.patch.object(dropbox, "_publish", publish)

    def take(self, worker="s1"):
        return dropbox.pickup(self.root, self.id, worker=worker, workdir=self.dir / "work")[0]

    def refused(self):
        with self.assertRaisesRegex(ExchangeError, "withdrawn"):
            self.take()
        self.assertFalse((self.dir / "work").exists())

    def test_withdrawal_between_the_check_and_the_pickup(self):
        self.harness.start(self.job)
        said = []
        with self.publishing("pickup", before=lambda: said.append(self.harness.withdraw(self.job))):
            self.refused()
        self.assertEqual(said, ["withdrawn_before_pickup"])
        self.refused()

        # The refused pickup stays on file, and is that worker's again once the
        # owner has recovered the attempt and removed the marker.
        self.assertTrue((self.root / "pickup" / self.id).exists())
        shutil.rmtree(self.root / "withdrawn" / self.id)
        with self.assertRaisesRegex(ExchangeError, "another worker"):
            self.take("s2")
        pickup_id = self.take()
        self.assertEqual((self.dir / "work" / "a" / "b.txt").read_bytes(), b"\x00\r\n")
        self.assertEqual(dropbox.pickup(self.root, self.id, worker="s1")[0], pickup_id)

    def test_withdrawal_right_after_the_pickup_is_published(self):
        """Both sides may see each other. The report then claims less, not more."""
        self.harness.start(self.job)
        said = []
        with self.publishing("pickup", after=lambda: said.append(self.harness.withdraw(self.job))):
            self.refused()
        self.assertEqual(said, ["withdrawal_posted_after_pickup"])

    def test_pickup_while_the_withdrawal_is_being_posted(self):
        self.harness.start(self.job)
        with self.publishing("withdrawn", before=self.take):
            self.assertEqual(self.harness.withdraw(self.job), "withdrawal_posted_after_pickup")
        self.assertTrue((self.dir / "work" / "a" / "b.txt").exists())

    def test_pickup_right_after_the_withdrawal_is_posted(self):
        self.harness.start(self.job)
        with self.publishing("withdrawn", after=self.refused):
            self.assertEqual(self.harness.withdraw(self.job), "withdrawn_before_pickup")
        self.assertEqual(os.listdir(self.root / "pickup"), [])

    def test_repeated_pickup_that_loses_the_race_is_refused_too(self):
        """The same worker already holds it. The report must not say otherwise."""
        self.harness.start(self.job)
        pickup_id, _ = dropbox.pickup(self.root, self.id, worker="s1")
        real, said = dropbox._read_json, []

        def read(path):
            if path.name == "pickup.json" and not said:
                said.append(self.harness.withdraw(self.job))
            return real(path)

        with mock.patch.object(dropbox, "_read_json", read):
            self.refused()
        self.assertEqual(said, ["withdrawal_posted_after_pickup"])
        self.assertEqual(self.harness.observe(self.job).refs["pickup_id"], pickup_id)


del DropboxTests  # borrowed for its setUp only; do not run it twice

if __name__ == "__main__":
    unittest.main()
