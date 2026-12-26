"""Changing the local consent while a service reads it, or while somebody else changes it."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarm import local_consent  # noqa: E402
from swarm.local_consent import ConsentChanged, LocalConsent, LocalShare  # noqa: E402

REPLACE = os.replace
REVOKE_TEN = """
import sys
from pathlib import Path
from swarm import local_consent
sys.stdin.read(1)
for number in range(10):
    local_consent.revoke(Path(sys.argv[1]), "ben", "demo", f"{sys.argv[2]}-{number}")
"""


class Replacing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "consent.json"
        self.consent = LocalConsent("ben", tuple(
            LocalShare(name, "demo", "model") for name in ("s", "tools")))
        local_consent.save(self.path, self.consent)

    def revoke(self, share_id="tools"):
        local_consent.revoke(self.path, "ben", "demo", share_id)

    def revoked(self):
        return {s.share_id for s in local_consent.load(self.path, "ben").shares if s.revoked}

    def only_the_consent_is_left(self):
        self.assertEqual({p.name: p.stat().st_size > 0 for p in self.folder.iterdir()},
                         {"consent.json": True, ".consent.json.lock": False})

    def busy(self, *meanwhile):
        """SIMULATED: a reader is in the way once for each of these, which then happens."""
        todo, attempts = list(meanwhile), []

        def replacing(source, target):
            attempts.append(target)
            if todo:
                todo.pop(0)()
                raise PermissionError(13, "in use")
            REPLACE(source, target)
        return mock.patch.object(local_consent.os, "replace", replacing), attempts

    def test_a_revocation_waits_for_readers(self):
        busy, attempts = self.busy(lambda: None, lambda: None)
        with busy:
            self.revoke()
        self.assertEqual((len(attempts), self.revoked()), (3, {"tools"}))
        self.only_the_consent_is_left()

    def test_a_file_that_stays_in_use_is_an_error_and_unchanged(self):
        before = self.path.read_bytes()
        with mock.patch.object(local_consent, "BUSY_WAIT", 0.05), \
                mock.patch.object(local_consent.os, "replace",
                                  side_effect=PermissionError(13, "no")) as tried, \
                self.assertRaises(PermissionError):
            self.revoke()
        self.assertGreater(tried.call_count, 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.only_the_consent_is_left()

    def test_another_error_is_not_retried(self):
        with mock.patch.object(local_consent.os, "replace",
                               side_effect=OSError(28, "full")) as tried, \
                self.assertRaises(OSError):
            self.revoke()
        self.assertEqual(tried.call_count, 1)
        self.only_the_consent_is_left()

    def test_a_revocation_keeps_an_edit_made_by_hand_while_it_waited(self):
        def edit():  # an editor asks for no lock
            self.path.write_bytes(self.path.read_bytes().replace(
                b'"revoked": false', b'"revoked": true', 1))
        busy, _ = self.busy(edit)
        with busy:
            self.revoke("tools")
        self.assertEqual(self.revoked(), {"s", "tools"})
        self.only_the_consent_is_left()

    def test_two_revocations_at_once_both_hold(self):
        """The first stops after it read the file, or just before it replaces it. The second
        must not have read it by then."""
        for name in ("load", "_write"):
            with self.subTest(name):
                local_consent.save(self.path, self.consent)
                real, calls = getattr(local_consent, name), []
                there, go = threading.Event(), threading.Event()

                def stopping(*args):
                    calls.append(args)
                    found = real(*args) if name == "load" else None
                    if len(calls) == 1:
                        there.set()
                        go.wait(10)
                    return found if name == "load" else real(*args)
                with mock.patch.object(local_consent, name, stopping):
                    first, second = (threading.Thread(target=self.revoke, args=(share,))
                                     for share in ("s", "tools"))
                    first.start()
                    self.assertTrue(there.wait(10))
                    second.start()
                    second.join(0.3)
                    self.assertEqual((second.is_alive(), len(calls)), (True, 1))
                    go.set()
                    first.join(10)
                    second.join(10)
                self.assertEqual(self.revoked(), {"s", "tools"})
                self.only_the_consent_is_left()

    def narrowed(self, consent):
        return replace(consent, shares=tuple(replace(s, max_open=1) for s in consent.shares))

    def test_a_save_of_what_was_loaded_before_a_revocation_changes_nothing(self):
        """Also when it was loaded and queued while that revocation waited for a reader."""
        loaded, problems = [], []

        def save():
            try:
                local_consent.save(self.path, self.narrowed(loaded[0]))
            except ConsentChanged as error:
                problems.append(error)
        second = threading.Thread(target=save)

        def meanwhile():
            loaded.append(local_consent.load(self.path, "ben"))
            second.start()
        busy, _ = self.busy(meanwhile)
        with busy:
            self.revoke("s")
            second.join(10)
        self.assertEqual((len(problems), self.revoked()), (1, {"s"}))
        self.only_the_consent_is_left()
        local_consent.save(self.path, self.narrowed(local_consent.load(self.path, "ben")))
        self.assertEqual(self.revoked(), {"s"})  # loaded again, it is saved, with both changes
        self.assertEqual(local_consent.load(self.path, "ben").shares[1].max_open, 1)

    def test_a_consent_file_that_came_or_went_since_it_was_loaded(self):
        before = local_consent.load(self.path, "ben")
        self.path.unlink()
        nothing = local_consent.load(self.path, "ben")
        with self.assertRaises(ConsentChanged):
            local_consent.save(self.path, self.narrowed(before))
        self.assertFalse(self.path.exists())
        local_consent.save(self.path, replace(nothing, shares=self.consent.shares))
        with self.assertRaises(ConsentChanged):
            local_consent.save(self.path, nothing)
        self.assertEqual(local_consent.load(self.path, "ben"), self.consent)

    def test_an_empty_file_appearing_after_a_missing_load_is_a_change(self):
        self.path.unlink()
        missing = local_consent.load(self.path, "ben")
        self.path.touch()
        with self.assertRaises(ConsentChanged):
            local_consent.save(self.path, replace(missing, shares=self.consent.shares))
        self.assertEqual(self.path.read_bytes(), b"")

    def test_a_consent_made_new_replaces_what_is_there(self):
        self.revoke()
        local_consent.save(self.path, self.consent)
        self.assertEqual(self.revoked(), set())
        self.path.write_bytes(b"{")
        local_consent.save(self.path, self.consent)
        self.assertEqual(local_consent.load(self.path, "ben"), self.consent)

    def test_revocations_from_many_processes_all_hold(self):
        names = {f"{who}-{number}" for who in range(4) for number in range(10)}
        local_consent.save(self.path, LocalConsent("ben", tuple(
            LocalShare(name, "demo", "model") for name in sorted(names))))
        processes = [subprocess.Popen(
            [sys.executable, "-B", "-c", REVOKE_TEN, str(self.path), str(who)], cwd=ROOT,
            stdin=subprocess.PIPE, stderr=subprocess.PIPE) for who in range(4)]
        for process in processes:
            process.stdin.write(b"x")
            process.stdin.flush()
        self.assertEqual([process.communicate(timeout=60)[1] for process in processes], [b""] * 4)
        self.assertEqual(self.revoked(), names)
        self.only_the_consent_is_left()

    def test_a_writer_that_does_not_finish_is_an_error(self):
        lock = sqlite3.connect(self.folder / ".consent.json.lock", isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(local_consent, "BUSY_WAIT", 0.05), self.assertRaises(OSError):
            self.revoke()
        self.assertEqual(self.revoked(), set())  # and readers did not need the lock
        lock.close()
        self.revoke()
        self.assertEqual(self.revoked(), {"tools"})

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace an open file")
    def test_a_real_reader_that_holds_the_file(self):
        refused = threading.Event()

        def replacing(source, target):
            try:
                REPLACE(source, target)
            except PermissionError:
                refused.set()
                raise
        done = []
        with mock.patch.object(local_consent.os, "replace", replacing):
            with open(self.path, "rb") as held:
                thread = threading.Thread(target=lambda: done.append(self.revoke()))
                thread.start()
                self.assertTrue(refused.wait(1.5), "it was never in the way")
                self.assertEqual(done, [])
                self.assertEqual(self.revoked(), set())  # others still read the old one, whole
                self.assertIn(b"swarm-local-consent/1", held.read())
            thread.join(10)
        self.assertEqual((done, self.revoked()), ([None], {"tools"}))
        self.only_the_consent_is_left()

    def test_real_readers_never_see_part_of_it_or_stop_a_change(self):
        stop, seen, wrong = threading.Event(), set(), []

        def read():
            while not stop.is_set():
                try:
                    seen.add(len(local_consent.load(self.path, "ben").shares))
                except local_consent.ConsentUnreadable as error:
                    if not isinstance(error.__cause__, PermissionError):  # it was being replaced
                        wrong.append(error)
        readers = [threading.Thread(target=read) for _ in range(2)]
        for thread in readers:
            thread.start()
        try:
            for _ in range(50):
                local_consent.save(self.path, self.consent)
                self.revoke()
        finally:
            stop.set()
            for thread in readers:
                thread.join()
        self.assertEqual((seen, wrong, self.revoked()), ({2}, [], {"tools"}))
        self.only_the_consent_is_left()


if __name__ == "__main__":
    unittest.main()
