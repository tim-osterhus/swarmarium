"""What only SQLite storage promises: the file, its rows, and processes killed while using it.

The rules themselves are shared by every storage; see `hub_contract.py`.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

if __package__:
    from .hub_contract import SPEC, HubCase, SQLiteProject
else:
    from hub_contract import SPEC, HubCase, SQLiteProject

from swarm import Conflict, Denied, Hub, NotFound, Terms, new_id, new_token, sha256_hex

ROOT = Path(__file__).parents[1]


class SQLiteCase(HubCase):
    factory = SQLiteProject

    @property
    def path(self) -> Path:
        return self.project.path

    def sql(self, statement: str, *args):
        db = sqlite3.connect(self.path)
        try:
            with db:
                return db.execute(statement, args).fetchall()
        finally:
            db.close()


class Contract(unittest.TestCase):
    def test_documented_example_runs(self):
        text = (ROOT / "docs" / "contract.md").read_text(encoding="utf-8")
        examples = re.findall(r"```python\n(.*?)```", text, re.S)
        self.assertEqual(len(examples), 1)
        exec(compile(examples[0], "contract.md", "exec"), {})


class Files(SQLiteCase):
    def test_opening_never_creates_or_adopts_a_file(self):
        with self.assertRaises(NotFound):
            Hub(self.path.with_name("missing.db"))
        self.assertFalse(self.path.with_name("missing.db").exists())
        self.refuses(Conflict, "exists", Hub.create, self.path, "x", "x", "x", new_token())
        other = self.path.with_name("other.db")
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE t (x)")
        db.close()
        self.refuses(Conflict, "not_a_project", Hub, other)

    def test_secrets_are_not_stored(self):
        self.restart()
        code, token = new_token(), new_token()
        self.as_("ana").enroll("extra", "ana", ["worker"], code)
        self.hub.join(code, token)
        self.hub.close()
        stored = self.path.read_bytes()
        for secret in (code, token, *self.tokens.values()):
            self.assertNotIn(secret.encode(), stored)
        self.hub = Hub(self.path, clock=self.clock)


class Rows(SQLiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.share("s1", "ben-laptop")
        self.order()

    def settlements(self):
        return self.sql("SELECT attempt_id, units, measured FROM settlements")

    def test_history_cannot_be_rewritten(self):
        attempt_id = self.begun()
        self.submit(attempt_id)
        self.as_("checker").review(attempt_id, 1, sha256_hex(b"answer"), "approved")
        for table in ("blobs", "revisions", "submissions", "settlements", "reviews", "events",
                      "audience", "receipts"):
            column = self.sql(f"PRAGMA table_info({table})")[0][1]
            for statement in (f"DELETE FROM {table}", f"UPDATE {table} SET {column} = {column}"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                    self.sql(statement)

    def test_asking_for_a_receipt_writes_nothing(self):
        attempt_id = self.begun()
        self.submit(attempt_id, units=3)
        laptop, other = self.as_("ben-laptop"), self.as_("ana-desk")

        def dump():
            tables = [name for name, in self.sql("SELECT name FROM sqlite_master WHERE type='table'")]
            self.assertIn("receipts", tables)
            return {name: self.sql(f"SELECT * FROM {name}") for name in tables}
        before = dump()
        laptop.submission_receipt(attempt_id)
        self.refuses(NotFound, "receipt", other.submission_receipt, attempt_id)
        self.assertEqual(dump(), before)

    def test_unsent_work_has_no_settlement(self):
        for outcomes in (("unsent",), ("uncertain", "unsent")):
            attempt_id = self.begun()
            for outcome in outcomes:
                self.as_("ben-laptop").report(attempt_id, outcome)
        self.assertEqual(self.settlements(), [])

    def test_withheld_then_recovered_work_is_settled_once(self):
        attempt_id, laptop = self.begun(), self.as_("ben-laptop")
        self.as_("ben").withdraw("s1")
        for _ in range(2):
            laptop.report(attempt_id, "finished", units=7, digest=sha256_hex(b"answer"))
        self.assertEqual(self.settlements(), [(attempt_id, 7, 1)])
        self.share("s2", "ben-laptop", Terms(max_attempts=0))
        self.as_("ana").recover(attempt_id, "s2")
        self.submit(attempt_id, units=7)
        self.assertEqual(self.settlements(), [(attempt_id, 7, 1)])

    def test_repeated_or_contradicted_submit_is_settled_once(self):
        self.order("o2")
        measured, unmeasured = self.begun(), self.begun(order_id="o2")
        self.submit(measured, units=3)
        self.submit(unmeasured)
        self.refuses(Conflict, "wrong_state", self.as_("ben-laptop").report, unmeasured, "failed")
        self.as_("ben").withdraw("s1")
        self.restart()
        self.submit(measured)
        self.assertCountEqual(self.settlements(), [(measured, 3, 1), (unmeasured, None, 0)])

    def test_same_request_together_makes_one_row(self):
        attempt_id, digest = new_id(), sha256_hex(b"answer")
        self.race(*[
            ("ben-laptop", lambda a: a.claim(attempt_id, "o1", 1, SPEC.digest, "s1"))
        ] * 6)
        self.as_("ben-laptop").begin(attempt_id)
        self.race(*[("ben-laptop", lambda a: a.submit(attempt_id, b"answer", digest))] * 6)
        for table in ("attempts", "submissions", "settlements"):
            self.assertEqual(self.sql(f"SELECT COUNT(*) FROM {table}"), [(1,)], table)


class Crashes(SQLiteCase):
    def crash(self, body: str, *args: str) -> None:
        """Run code in another process that dies without cleaning up."""
        script = (
            "import os, sys\n"
            "from swarm import Hub, sha256_hex\n"
            "hub = Hub(sys.argv[1], clock=lambda: float(sys.argv[2]))\n"
            "me = hub.access(sys.argv[3])\n"
            f"{body}\n"
            "os._exit(9)\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.path), str(self.clock.now),
             self.tokens["ben-laptop"], *args],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, 9, done.stderr)

    def test_committed_begin_survives_a_killed_process(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.claim()
        self.crash("me.begin(sys.argv[4])", attempt_id)
        self.assertEqual(self.attempt(attempt_id).state, "started")
        with self.assertRaises(Denied):
            self.as_("ben-laptop").begin(attempt_id)

    def test_process_killed_inside_a_change_leaves_nothing_behind(self):
        self.share("s1", "ben-laptop")
        self.order()
        attempt_id = self.begun()
        before = self.as_("ana").events().cursor
        # Die after the submission, settlement and event are written but before the commit.
        self.crash(
            "import swarm.hub as h\n"
            "real = h._Tx.event\n"
            "def event(*a, **k):\n"
            "    real(*a, **k)\n"
            "    os._exit(9)\n"
            "h._Tx.event = event\n"
            "me.submit(sys.argv[4], b'answer', sha256_hex(b'answer'))\n"
            "os._exit(1)",
            attempt_id,
        )
        self.assertEqual(self.as_("ana").events().cursor, before)
        self.assertEqual(self.attempt(attempt_id).state, "started")
        self.assertFalse(self.attempt(attempt_id).settled)
        self.assertFalse(self.submit(attempt_id).replayed)


if __name__ == "__main__":
    unittest.main()
