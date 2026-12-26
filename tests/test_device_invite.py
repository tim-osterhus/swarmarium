"""Two computers of one contributor: what each may do, and ending one without the other.

REAL: the hub, its loopback port, the worker services and the files. SIMULATED: Claude Code, by
the script of test_sharing.
"""

import argparse
import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from swarm import Hub, NotFound, OrderSpec, Terms, device_invite, local_consent, service, sharing
from swarm.protocol import Denied, new_token

import test_sharing


class Devices(test_sharing.Contributor):
    # Its helpers only. Its own tests run where they are.
    locals().update(dict.fromkeys(
        (name for name in dir(test_sharing.Contributor) if name.startswith("test_")), None))

    def swarm(self, *args, status=0):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(required=True)
        sharing.add_commands(commands)
        device_invite.add_commands(commands)
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as problems:
            args = parser.parse_args([str(arg) for arg in args])
            self.assertEqual(args.func(args), status, out.getvalue() + problems.getvalue())
        self.said = out.getvalue() + problems.getvalue()
        for path in self.base.rglob("*token"):
            self.assertNotIn(path.read_text().strip(), self.said)
        return self.said

    def device(self, name="laptop", principal="ben", *more, status=0):
        self.swarm("share-device", self.root, "--principal", principal, f"--device={name}",
                   *more, status=status)
        return self.root / "shared" / f"{principal}.device-{name}"

    def end(self, *which, principal="ben", status=0):
        return self.swarm("withdraw-device", self.root, "--principal", principal, *which,
                          status=status)

    def surface(self, name):
        path = self.base / name
        path.mkdir()
        return path

    def files(self, folder):
        return {path.name: path.read_bytes() for path in folder.iterdir()
                if path.is_file()}

    def open_shares(self):
        with Hub(self.root / "hub/hub.db") as hub:
            owner = hub.access((self.root / "hub/owner-token").read_text())
            return {share.worker for share in owner.shares() if share.withdrawn_by is None}

    def test_two_computers_are_accepted_and_ended_one_at_a_time(self):
        first = self.share()
        before = self.files(first)
        second = self.device()
        self.assertIn(str(second), self.said)
        self.assertEqual(self.files(first), before)
        one, two = (json.loads((folder / "offer.json").read_bytes()) for folder in (first, second))
        self.assertEqual({name for name in one if one[name] != two[name]}, {"actor", "share_id"})
        self.assertEqual(one.keys(), two.keys())
        self.assertNotEqual((first / "token").read_text(), (second / "token").read_text())
        with self.served():
            self.order()
            for folder in (first, second):  # an invitation alone permits nothing
                self.assertEqual(self.worker(folder).offers(), ())
            self.accept(first)
            self.assertEqual(self.worker(second).offers(), ())
            self.assertFalse((second / "consent.json").exists())
            self.accept(second, self.surface("other"))
            actors = [self.worker(folder).me() for folder in (first, second)]
            self.assertEqual([(a.actor_id, a.principal, a.roles) for a in actors],
                             [("ben.worker", "ben", {"worker"}),
                              ("ben.device-laptop", "ben", {"worker"})])
            self.end("--device", "laptop")
            self.assertEqual(self.worker(second).offers(), ())
            self.assertEqual(len(self.worker(first).offers()), 1)
            self.assertIn("no open share", self.end("--device", "laptop"))  # safe to repeat
            self.assertEqual(self.serve(first)[0], service.DONE)  # still at work
            self.assertEqual(self.client(self.creator).order("one").status, "in_review")

    def test_the_first_computer_can_be_ended_and_the_other_kept(self):
        first, second = self.share(), self.device()
        with self.served():
            self.order()
            self.accept(first)
            self.accept(second, self.surface("other"))
            self.end("--device", "first")
            self.assertEqual(self.worker(first).offers(), ())
            self.assertEqual(len(self.worker(second).offers()), 1)
            self.share()  # invites the first again, and touches no other
            self.assertEqual(len(self.worker(second).offers()), 1)

    def test_a_contributor_ends_one_computer_from_its_own_folder(self):
        first, second = self.share(), self.device()
        with self.served():
            self.order()
            self.accept(first)
            self.accept(second, self.surface("other"))
            self.swarm("withdraw", second)
            self.assertEqual(len(self.worker(first).offers()), 1)
        for folder, revoked in ((first, False), (second, True)):
            share, = local_consent.load(folder / "consent.json", "ben").shares
            self.assertEqual(share.revoked, revoked)

    def test_the_owner_can_end_every_computer_at_once(self):
        """`sharing.end` has to cover the devices too, and nobody else's."""
        self.share()
        self.device()
        self.device("the-desktop-in-the-back-office-on-the-second-floor")
        self.share("cat")
        self.device("laptop", "cat")
        self.swarm("withdraw", self.root, "--principal", "ben")
        self.assertEqual(self.open_shares(), {"cat.worker", "cat.device-laptop"})

    def test_whole_person_withdrawal_uses_registered_ownership(self):
        ben, cat = self.share(), self.share("cat")
        with sharing._authority(self.root) as (hub, owner):
            for folder, actor in ((ben, "separate-desktop"), (cat, "ben.device-other")):
                person = hub.access((folder / "participant-token").read_text())
                with self.assertRaises(Denied):
                    person.contributor_shares("ben")
                code = new_token()
                person.enroll(actor, person.me().principal, ["worker"], code)
                hub.join(code, new_token())
                owner.offer_share("share-" + actor, actor, Terms())
        self.swarm("withdraw", self.root, "--principal", "ben")
        self.assertEqual(self.open_shares(), {"cat.worker", "ben.device-other"})

    def test_a_worker_sees_nothing_of_the_other(self):
        first, second = self.share(), self.device()
        with self.served():
            self.order()
            self.accept(first)
            self.accept(second, self.surface("other"))
            ours, theirs = self.worker(first), self.worker(second)
            offer, = ours.offers()
            ours.claim("our-attempt", offer.order_id, offer.revision, offer.input_digest,
                       offer.share_id)
            ours.begin("our-attempt")
            self.assertEqual([s.worker for s in theirs.shares()], ["ben.device-laptop"])
            self.assertEqual(theirs.resume().unresolved, ())
            self.assertNotIn("our-attempt", str(theirs.resume().events))
            for ask in (lambda: theirs.brief("one", 1),
                        lambda: theirs.report("our-attempt", "sent"),
                        lambda: theirs.withdraw(offer.share_id),
                        lambda: theirs.consent(offer.share_id, Terms())):
                with self.assertRaises(NotFound):
                    ask()
            own, = theirs.shares()
            with self.assertRaises(Denied):  # nor can it speak for the person
                theirs.consent(own.share_id, Terms())
            # Ending the other one leaves this attempt alone.
            self.end("--device", "laptop")
            self.assertIsNone(ours.resume().unresolved[0].blocked)

    def test_a_repeat_changes_nothing_and_a_withdrawn_one_gets_a_new_share(self):
        first, second = self.share(), self.device()
        before = self.files(second)
        self.device()
        self.assertEqual(self.files(second), before)
        with self.served():
            self.order()
            self.accept(second)
            self.end("--folder", second)
            self.device()
            after = self.files(second)
            self.assertNotEqual(after["offer.json"], before["offer.json"])
            for name in ("token", "participant-token"):
                self.assertEqual(after[name], before[name])
            self.assertEqual(self.worker(second).offers(), ())  # needs a new agreement
            self.accept(second)
            self.assertEqual(len(self.worker(second).offers()), 1)
        self.assertEqual(self.open_shares(), {"ben.worker", "ben.device-laptop"})
        self.assertFalse((first / "consent.json").exists())

    def test_an_invitation_cut_short_can_be_finished(self):
        self.share()
        for name, target, method in (("a", Hub, "join"), ("b", sharing, "_token"),
                                     ("c", sharing, "_write_new")):
            with self.subTest(name):
                with mock.patch.object(target, method, side_effect=OSError):
                    self.device(name, status=2)
                self.device(name)
        self.assertEqual(self.open_shares(), {"ben.worker", *(f"ben.device-{n}" for n in "abc")})

    def test_no_other_folder_or_actor_is_taken_over(self):
        first, second, other = self.share(), self.device(), self.share("cat")
        folders = (first, second, other)
        before, shares = [self.files(folder) for folder in folders], self.open_shares()
        elsewhere = self.base / "elsewhere"
        for folder in (elsewhere, first, other, self.tools, self.root / "hub/x", first / "x",
                       self.root / "shared"):
            with self.subTest(folder):
                self.device("laptop", "ben", "--folder", folder, status=2)
        self.device("desktop", "ben", "--folder", second, status=2)
        for name in ("first", "Laptop", "a.b", "a:b", "", "-x", "x" * 128):
            with self.subTest(name):
                self.device(name, "ben", "--folder", elsewhere, status=2)
        self.device("new", "ben", "--invite", other, status=2)  # another person's
        self.device("new", "ben", "--invite", second, status=2)  # not the first
        self.device("new", "dan", status=2)  # never invited
        self.device("new", "owner", status=2)
        self.assertFalse(elsewhere.exists())
        self.assertFalse((self.root / "shared/ben.device-new").exists())
        self.assertEqual([self.files(folder) for folder in folders], before)
        self.assertEqual(self.open_shares(), shares)

    def test_an_edited_invitation_gives_nobody_anothers_place(self):
        first, second, other = self.share(), self.device(), self.share("cat")
        path = second / "offer.json"
        original = json.loads(path.read_bytes())
        victim = json.loads((other / "offer.json").read_bytes())
        shares = self.open_shares()
        for change in ({"actor": "ben.worker"}, {"principal": "cat"}, {"project": "x"},
                       {"endpoint": str(self.base / "port")}):
            with self.subTest(change):
                path.write_text(json.dumps({**original, **change}))
                self.device(status=2)
                self.end("--folder", second, status=2)
        for share_id in (victim["share_id"], "one-more"):  # would leave two open shares
            path.write_text(json.dumps({**original, "share_id": share_id}))
            self.device(status=2)
        self.assertEqual(self.open_shares(), shares)
        self.end("--folder", second)  # goes by the worker, whatever share the file names
        self.assertEqual(self.open_shares(), shares - {"ben.device-laptop"})
        # A participant-token of somebody else enrolls nothing.
        (first / "participant-token").write_bytes((other / "participant-token").read_bytes())
        self.device("new", status=2)
        (first / "participant-token").write_bytes((first / "token").read_bytes())
        self.device("new", status=2)

    def test_withdrawal_is_exact(self):
        self.share()
        self.device()
        self.share("cat")
        shares = self.open_shares()
        for which in (("--device", "lap"), ("--device", "Laptop"),
                      ("--folder", self.root / "shared/cat"), ("--folder", self.tools)):
            with self.subTest(which):
                self.end(*which, status=2)
        self.end("--device", "laptop", principal="cat", status=2)
        self.assertEqual(self.open_shares(), shares)
        self.end("--folder", self.root / "shared/ben")
        self.assertEqual(self.open_shares(), shares - {"ben.worker"})

    def test_the_first_folder_can_be_somewhere_else_and_its_offer_limits_the_next(self):
        first, second = self.base / "first", self.base / "second"
        self.swarm("share", self.root, "--principal", "ben", "--folder", first)
        self.device(status=2)
        path = first / "offer.json"
        path.write_text(json.dumps({**json.loads(path.read_bytes()),
                                    "capabilities": [sharing.READ]}))
        self.device("laptop", "ben", "--invite", first, "--folder", second)
        with self.served():
            self.client(self.creator).create_order(
                "write", OrderSpec("any", "Edit.", needs=(sharing.WRITE,)))
            self.accept(second)
            share, = self.worker(second).shares()
            self.assertEqual(share.offered.capabilities, (sharing.READ,))
            self.assertEqual(self.worker(second).offers(), ())

    def test_it_runs_on_its_own(self):
        self.share()
        done = subprocess.run(
            [sys.executable, "-m", "swarm.device_invite", "share-device", str(self.root),
             "--principal", "ben", "--device", "laptop"], capture_output=True, text=True,
            cwd=Path(device_invite.__file__).parents[1])
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("ben.device-laptop", done.stdout)
        self.assertIn("ben.device-laptop", self.open_shares())


if __name__ == "__main__":
    unittest.main()
