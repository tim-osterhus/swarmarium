"""Private disposable proof. Memory-only project, real scoped loopback HTTP, fake execution."""

import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swarmarium import budgets, orchestration, standing, supervised
from swarmarium.client import SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import canonical_json
from swarmarium.store import SqliteStore
from tests.activation_replay import listening
from tests.supervised_replay import Fixture


class Lab:
    seed = Fixture.seed

    def __init__(self, db=":memory:", clock=None):
        self.store = SqliteStore(db, clock_fn=clock) if clock else SqliteStore(db)
        self.actors, self.devices = {}, {}
        self.project = "sandbox"
        self.store.initialize_project("authority", self.project)
        with self.store._transaction() as conn:
            self.installation = self.store._project_in_txn(conn)["installation_id"]
        for role, perms in (
            ("creator", ["work:read", "work:create"]),
            ("dispatcher", ["work:read"]),
            ("builder", ["work:read", "work:claim", "work:submit"]),
            ("reviewer", ["work:read", "work:review"]),
        ):
            self.seed(role, perms)
        self.creator = orchestration.issue_orchestrator(self.store, "creator", supervised_only=True)
        budgets.configure(self.store, "requests", 1)
        self.until = self.store._now_ms() + 90000

    def bind(self, public):
        self.window = supervised.configure(
            self.store,
            creator="creator",
            dispatcher="dispatcher",
            builder="builder",
            reviewer="reviewer",
            reset_at_ms=self.until + 10000,
            **public,
        )
        return standing.install(
            self.store,
            self.devices["dispatcher"],
            project_id=self.project,
            expected_revision=0,
            creator_grant_id=self.creator["grant_id"],
            workspace=public["workspace"],
            task=supervised.RESULT,
            max_input_bytes=80,
            max_requests=1,
            expires_at_ms=self.until,
        )

    def review(self, r, expected):
        oid = r["work_order_id"]
        token = self.actors["reviewer"]
        (msg,) = self.store.list_pending_inbox(token)["messages"]
        assert msg["work_order_id"] == oid
        self.store.record_receipt(token, msg["message_id"], "OBSERVED")
        ev = supervised.inspect_evidence(self.store, token, project_id=self.project, work_order_id=oid)
        assert ev["text"].encode() == expected and ev["revision"] == 1
        assert ev["sha256"] == msg["artifact_sha256"] == supervised._sha(expected.decode())
        self.store.review_work_order(
            token,
            oid,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=ev["sha256"],
            verdict="APPROVE",
            idempotency_key="review",
        )
        self.store.record_receipt(token, msg["message_id"], "ACKNOWLEDGED")
        return ev

    def cleanup(self):
        orchestration.revoke_grant(self.store, self.creator["grant_id"])
        for role in self.devices:
            self.store.revoke_access(device_id="device-" + role)
        with self.store._transaction() as conn:
            checks = {
                "grants": "scoped_grants WHERE revoked_ms IS NULL",
                "devices": "enrolled_devices WHERE device_revoked_at_ms IS NULL",
                "sessions": "worker_sessions",
                "offers": "budget_windows WHERE withdrawn_ms IS NULL",
                "reserved": "budget_operations WHERE actual IS NULL",
                "settled": "budget_operations WHERE actual=1",
            }
            counts = {
                k: conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                for k, table in checks.items()
            }
        assert counts == {
            "grants": 0,
            "devices": 0,
            "sessions": 0,
            "offers": 0,
            "reserved": 0,
            "settled": 1,
        }
        return counts


def environment(root):
    result = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    return dict(
        result, TEMP=str(root), TMP=str(root), TMPDIR=str(root), HOME=str(root), USERPROFILE=str(root)
    )


def command(root, action, *extra):
    return [
        sys.executable,
        "-I",
        "-B",
        "-c",
        "import sys,os;sys.path.insert(0,os.getcwd());from swarmarium.participant import main;sys.exit(main(fixture=lambda text,workspace:text.upper()))",
        action,
        "--state",
        str(root / "state"),
        "--keys",
        str(root / "keys"),
        *extra,
    ]


def dropping_gateway(store, drops, **options):
    server = create_server(store, "127.0.0.1", 0, quiet=True, **options)

    class Faults(server.RequestHandlerClass):
        def _send_json(self, status_code, payload, *args, **kwargs):
            # Faults after durable gateway commits, never inside the store.
            if self.path == "/v1/scoped/peer" and status_code == 200:
                kind = payload.get("state")
                if "messages" in payload:
                    kind = "pickup"
                if "work_order" in payload:
                    kind = "ack"
                if kind in {"assigned", "pickup", "ack", "closed"} and kind not in drops:
                    drops.append(kind)
                    self.close_connection = True
                    return
            return super()._send_json(status_code, payload, *args, **kwargs)

    server.RequestHandlerClass = Faults
    return server


def replay():
    lab = Lab()
    drops = []
    try:
        with tempfile.TemporaryDirectory() as temp, listening(dropping_gateway(lab.store, drops)) as port:
            root = Path(temp).resolve()
            shutil.copytree(
                Path(supervised.__file__).parent,
                root / "swarmarium",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            opts = {
                "cwd": root,
                "env": environment(root),
                "text": True,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "close_fds": True,
            }
            url = f"http://127.0.0.1:{port}"
            prepared = subprocess.run(
                command(
                    root,
                    "prepare",
                    "--url",
                    url,
                    "--workspace",
                    str(root / "work"),
                    "--installation",
                    lab.installation,
                    "--project",
                    lab.project,
                ),
                **opts,
                timeout=15,
                check=True,
            )
            assert prepared.returncode == 0 and not prepared.stderr, prepared.stdout
            public = json.loads(prepared.stdout)
            assert set(public) == {"workspace", "peer_token_sha256"}
            lab.bind(public)
            creator = SwarmariumClient(url, lab.creator["token"])
            args = command(root, "run", "--consent", "--until-ms", str(lab.until))
            with subprocess.Popen(args, **opts) as child:
                try:
                    events = queue.Queue()
                    reader = threading.Thread(
                        target=lambda: events.put(child.stdout.readline()), daemon=True
                    )
                    reader.start()
                    first = events.get(timeout=15)
                    reader.join(2)
                    assert first and json.loads(first)["state"] == "idle", first
                    with lab.store._transaction() as conn:
                        assert conn.execute("SELECT count(*) FROM work_orders").fetchone()[0] == 0
                        assert not conn.execute("PRAGMA database_list").fetchone()[2]
                    # Even the content does not exist until the participant has proved idle.
                    text = "label parcel " + secrets.token_hex(12)
                    expected = text.upper().encode()
                    fields = {
                        "project_id": lab.project,
                        "input_text": text,
                        "idempotency_key": "parcel",
                        "expected_result": supervised.RESULT,
                    }
                    r = creator.scoped_call("supervised_intake", fields)
                    assert creator.scoped_call("supervised_intake", fields) == r
                    stdout, stderr = child.communicate(timeout=20)
                    assert (
                        child.returncode == 0 and not stderr and json.loads(stdout) == {"state": "closed"}
                    ), stdout
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
            assert drops == ["assigned", "pickup", "ack", "closed"]
            target = {"project_id": lab.project, "work_order_id": r["work_order_id"]}
            pending = creator.scoped_call("supervised_outcome", target)
            assert pending["review_state"] == "PENDING" and pending["evidence"] is None
            ev = lab.review(r, expected)
            final = creator.scoped_call("supervised_outcome", target)
            assert (
                final["evidence"] == ev
                and final["review_state"] == "APPROVED"
                and final["settled_units"] == 1
            )
            activity = creator.scoped_call(
                "supervised_read", dict(target, operation="list_activity", options={})
            )
            kinds = [e["kind"] for e in activity["events"]]
            assert all(
                kinds.count(k) == 1
                for k in (
                    "approved",
                    "admitted",
                    "observed",
                    "acknowledged",
                    "running",
                    "submitted",
                    "settled",
                    "reviewed",
                )
            )
            assert not list((root / "work").iterdir())
            assert not list(root.rglob("*.db"))
            return {
                "transport": "loopback-http",
                "authority": "memory-only",
                "idle_before_input": True,
                "dropped_http_responses": drops,
                "separate_participant_process": True,
                "executor": "isolated synthetic uppercase",
                "prior_to_review": pending,
                "creator": final,
                "activity": activity["events"],
                "cleanup": lab.cleanup(),
            }
    finally:
        lab.store.close()


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Enable assertions")
    print(canonical_json(replay()))
