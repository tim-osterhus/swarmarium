"""Disposable exercise only. No invitations, existing databases, accounts or providers."""

from __future__ import annotations

import json
import secrets
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swarmarium import budgets, orchestration
from swarmarium import supervised as core
from swarmarium.auth import hash_token
from swarmarium.local_worker import LocalWorker
from swarmarium.models import SwarmariumError, parse_strict_json_object
from swarmarium.store import SqliteStore


class Fixture:
    def __init__(
        self, directory, *, clock=None, capacity=1, project="sandbox", model=core.MODEL, ttl=240000
    ):
        self.project = project
        self.clock = clock
        directory = Path(directory).resolve()
        self.db = directory / "synthetic.db"
        self.workspace = directory / "worker"
        self.workspace.mkdir(mode=0o700)
        if self.db.exists():
            raise ValueError("Fresh database required")
        self.actors = {}
        self.devices = {}
        self.store = SqliteStore(self.db, clock_fn=clock) if clock else SqliteStore(self.db)
        s = self.store
        s.initialize_project("authority", self.project)
        self.seed("creator", ["work:read", "work:create"])
        self.seed("dispatcher", ["work:read"])
        self.seed("builder", ["work:read", "work:claim", "work:submit"])
        self.seed("reviewer", ["work:read", "work:review"])
        self.creator = orchestration.issue_orchestrator(s, "creator", allow_launch=True)
        self.token = self.creator["token"]
        now = s._now_ms()
        self.window = core.configure(
            s,
            creator="creator",
            dispatcher="dispatcher",
            builder="builder",
            reviewer="reviewer",
            workspace=self.workspace,
            reset_at_ms=now + 600000,
        )
        budgets.configure(s, "requests", 3)
        self.profile = {
            "harness": core.PROFILE,
            "version": "1",
            "os": "synthetic",
            "delivery": "pull",
            "ram_mib": 1,
            "tools": [core.RESULT],
            "data": [],
            "simulators": [],
            "checks": [],
        }
        self.publish()
        self.device(
            "offer",
            unit="requests",
            capacity=capacity,
            parallel=1,
            agents=["builder"],
            models=[model],
            expires_at_ms=now + ttl,
        )
        self.worker = LocalWorker(self.devices["builder"], self.workspace)

    def seed(self, role, permissions):
        # Test-only seed of pre-enrolled rows in a brand new disposable database.
        device, worker = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.store._transaction(write=True) as conn:
            now = self.store._now_ms()
            self.store._reserve_enrollment_hashes(conn, hash_token(device), hash_token(worker))
            conn.execute(
                "INSERT INTO actors (actor_id,display_name,token_hash,permissions_json,active,created_at_ms,updated_at_ms) VALUES (?,?,?,?,1,?,?)",
                (role, role, hash_token(worker), json.dumps(permissions), now, now),
            )
            conn.execute(
                "INSERT INTO enrolled_devices (device_id,agent_id,member_id,device_hash,agent_ttl,paired_at_ms,agent_expires_at_ms) VALUES (?,?,?,?,?,?,?)",
                ("device-" + role, role, "member-" + role, hash_token(device), 3600, now, now + 3600000),
            )
        self.actors[role] = worker
        self.devices[role] = device

    def publish(self):
        self.store.publish_session(self.actors["builder"], self.window["pool"], self.profile)

    def device(self, operation, **fields):
        return budgets.device_action(self.store, self.devices["builder"], operation, self.window | fields)

    def request(self, input_text="lot 17", idempotency_key="case-17"):
        return core.intake(
            self.store,
            self.token,
            project_id=self.project,
            input_text=input_text,
            idempotency_key=idempotency_key,
        )

    def approve(self, r):
        return core.dispatch(self.store, self.devices["dispatcher"], r, approve=True)

    def restart(self):
        self.store.close()
        self.store = (
            SqliteStore(self.db, init_schema=False, clock_fn=self.clock)
            if self.clock
            else SqliteStore(self.db, init_schema=False)
        )

    def outcome(self, r):
        return core.outcome(
            self.store, self.token, project_id=self.project, work_order_id=r["work_order_id"]
        )

    def review(self, r):
        token = self.actors["reviewer"]
        (msg,) = self.store.list_pending_inbox(token)["messages"]
        assert msg["work_order_id"] == r["work_order_id"]
        self.store.record_receipt(token, msg["message_id"], "OBSERVED")
        evidence = core.inspect_evidence(
            self.store, token, project_id=self.project, work_order_id=msg["work_order_id"]
        )
        assert evidence["sha256"] == msg["artifact_sha256"]
        self.store.review_work_order(
            token,
            msg["work_order_id"],
            expected_version=3,
            submission_revision=msg["submission_revision"],
            artifact_sha256=msg["artifact_sha256"],
            verdict="APPROVE",
            idempotency_key="verify-" + r["launch_id"],
        )
        self.store.record_receipt(token, msg["message_id"], "ACKNOWLEDGED")
        (completion,) = self.store.list_pending_inbox(self.actors["builder"])["messages"]
        for stage in ("OBSERVED", "ACKNOWLEDGED"):
            self.store.record_receipt(self.actors["builder"], completion["message_id"], stage)

    def cleanup(self):
        self.device("withdraw")
        orchestration.revoke_grant(self.store, self.creator["grant_id"])
        for name in self.actors:
            self.store.revoke_access(device_id="device-" + name)
        with self.store._transaction() as conn:
            result = {
                "active_devices": conn.execute(
                    "SELECT count(*) FROM enrolled_devices WHERE device_revoked_at_ms IS NULL"
                ).fetchone()[0],
                "active_grants": conn.execute(
                    "SELECT count(*) FROM scoped_grants WHERE revoked_ms IS NULL"
                ).fetchone()[0],
                "reservations": conn.execute(
                    "SELECT count(*) FROM budget_operations WHERE actual IS NULL"
                ).fetchone()[0],
                "settlements": conn.execute(
                    "SELECT count(*) FROM budget_operations WHERE actual IS NOT NULL"
                ).fetchone()[0],
            }
        self.store.close()
        return result


def replay(data):
    if not __debug__ or set(data) != {"input_text", "idempotency_key"}:
        raise ValueError("Expected one bounded order")
    with tempfile.TemporaryDirectory() as d:
        demo = Fixture(d)
        r = demo.request(**data)
        assert demo.request(**data) == r
        target = {"project_id": demo.project, "work_order_id": r["work_order_id"]}
        before = core.read(demo.store, demo.token, "get_briefing", **target)
        decision = demo.approve(r)
        assert demo.approve(r) == decision
        assert demo.worker.poll(demo.store) == "closed"
        demo.restart()
        assert demo.worker.poll(demo.store) is None
        assert demo.outcome(r)["evidence"] is None
        demo.review(r)
        result = demo.outcome(r)
        assert result["evidence"]["text"].encode() == data["input_text"].encode().upper()
        assert result["settled_units"] == 1
        briefing = core.read(demo.store, demo.token, "get_briefing", **target, since=before["cutoff"])
        assert (
            core.read(
                demo.store, demo.token, "get_evidence", **target, reference=briefing["evidence_ref"]
            )["evidence"]
            == result["evidence"]
        )
        events = core.activity(
            demo.store, demo.token, project_id=demo.project, work_order_id=r["work_order_id"]
        )
        cleanup = demo.cleanup()
        assert cleanup == {"active_devices": 0, "active_grants": 0, "reservations": 0, "settlements": 1}
        return {
            "intake": r,
            "outcome": result,
            "events": events,
            "briefing": briefing,
            "cleanup": cleanup,
        }


if __name__ == "__main__":
    try:
        print(json.dumps(replay(parse_strict_json_object(sys.stdin.read(4097))), sort_keys=True))
    except (SwarmariumError, ValueError) as exc:
        print(json.dumps({"error": getattr(exc, "code", "INVALID_INPUT")}), file=sys.stderr)
        sys.exit(2)
