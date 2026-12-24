"""Real disposable authority, simulated Codex transport. No user threads or provider calls."""

from contextlib import contextmanager, closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Thread
from uuid import uuid4

import pytest

from swarmarium import activation as wake, codex_activation as codex
from swarmarium.client import SwarmariumAPIError
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, replace_private_file
from swarmarium.http_api import create_server
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.test_routing import Pilot, route


class Rig:
    def __init__(self, base, pilot, url, agent):
        self.root = base / "owner"
        make_private_directory(self.root)
        self.p = pilot
        self.thread = str(uuid4())
        (base / "pilot.config.toml").write_text("")
        with open_new_private_file(self.root / "worker") as f:
            f.write(pilot.tokens[agent].encode())
        self.cfg = dict(enabled=True, installation_id=pilot.installation, project_id="pilot", member_id=agent,
                        device_id="device-" + agent, agent_id=agent, events=["work", "review", "completion"],
                        max_hints=2, expires_at_ms=pilot.clock()+600000, gateway=url, token_file=str(self.root/"worker"),
                        target=dict(cli=str(Path(sys.executable).resolve()), cwd=str(base), home=str(base),
                                    user_id="owner", daemon="ws://127.0.0.1:15555", model="gpt-6.2-sol",
                                    profile="pilot", profile_sha256=hashlib.sha256(b"").hexdigest(), thread=self.thread))
        self.update()

    def update(self, **fields):
        self.cfg.update(fields)
        replace_private_file(self.root / "registration.json", json.dumps(self.cfg).encode())

    def inbox(self):
        store = self.p.store
        token = self.p.tokens["first"]
        oid = store.create_work_order(token, title="Do not forward this title").body["work_order"]["work_order_id"]
        store.claim_work_order(token, oid, expected_version=1)
        store.submit_work_order(token, oid, expected_version=2, fence_token=1, artifact_ref="do-not-forward",
                                artifact_sha256="a"*64, test_evidence={"verified": True}, reviewer_actor_id="final")
        return oid

    def run(self):
        return wake.cycle(self.root)

    def entries(self, table="attempts"):
        assert table in ("attempts", "signals")
        with closing(sqlite3.connect(self.root / "activation.sqlite3")) as db:
            return [json.loads(r[0]) for r in db.execute(f"SELECT details FROM {table} ORDER BY rowid")]


@contextmanager
def environment(base, agent="final"):
    clock = FakeClock(wake.now())
    with SqliteStore(base / "authority.db", clock_fn=clock) as store:
        p = Pilot(store, clock)
        with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
            t = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            t.start()
            try:
                yield Rig(base, p, server.base_url, agent)
            finally:
                server.shutdown()
                t.join(3)


class Driver:
    calls = 0
    activity = None

    @contextmanager
    def connect(self, target):
        yield self

    def prepare(self, restore=False):
        return "prior"

    def dispatch(self):
        self.calls += 1
        return dict(writer="exited", delivery="accepted", queue_id=str(uuid4()), resume="unconfirmed", exit_code=0)

    def reconcile(self, attempt):
        if self.activity:
            attempt.update(turn_id="new", activity=self.activity)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with environment(tmp_path.resolve()) as r:
        r.d = Driver()
        monkeypatch.setattr(wake, "now", r.p.clock)
        monkeypatch.setattr(codex, "connect", r.d.connect)
        yield r


def test_coalesce_restart_receipts_and_completion(rig):
    r = rig
    assert r.run() == "idle"
    oid = r.inbox()
    r.inbox()
    assert r.run() == "queued"
    assert r.run() == "held_for_reconciliation"
    assert len(r.entries("signals")) == 2
    aid, = r.entries()
    assert aid["queue_id"] and "activity" not in aid
    reviewer = r.p.tokens["final"]
    old = r.p.store.list_inbox(reviewer)["messages"][0]
    assert old["acknowledged_at_ms"] is old["observed_at_ms"] is None
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    assert r.entries("signals")[0]["acknowledged_at_ms"] is None
    r.p.store.record_receipt(reviewer, old["message_id"], "OBSERVED")
    assert r.run() == "idle"
    assert r.entries("signals")[0]["observed_at_ms"]
    r.p.store.record_receipt(reviewer, old["message_id"], "ACKNOWLEDGED")
    assert r.run() == "idle"
    assert r.entries("signals")[0]["order_status"] == "SUBMITTED"
    r.p.store.review_work_order(reviewer, oid, expected_version=3, submission_revision=1,
                                artifact_sha256="a"*64, verdict="APPROVE")
    assert r.run() == "idle"
    signal = r.entries("signals")[0]
    assert signal["acknowledged_at_ms"] and signal["order_status"] == "APPROVED"
    assert "do-not-forward" not in str(r.entries("signals"))
    assert r.entries()[0]["queue_id"] == aid["queue_id"] and r.d.calls == 1


@pytest.mark.parametrize("phase", ["before_queue", "after_accept", "after_commit"])
def test_launch_gap_and_unknown_writer_never_replay(rig, monkeypatch, phase):
    r = rig
    r.inbox()
    original = r.d.dispatch

    def crash():
        a, = r.entries()
        assert a["writer"] == "unknown" and a["target"]["thread"] == r.thread and a["id"]
        if phase == "after_accept":
            original()
        raise SystemExit("interrupted")

    if phase == "after_commit":
        persist = wake.save

        def save(db, attempt):
            persist(db, attempt)
            raise SystemExit("interrupted")
        monkeypatch.setattr(wake, "save", save)
    else:
        monkeypatch.setattr(r.d, "dispatch", crash)
    with pytest.raises(SystemExit):
        r.run()
    monkeypatch.setattr(r.d, "dispatch", original)
    if phase == "after_commit":
        monkeypatch.setattr(wake, "save", persist)
    before, = r.entries()
    r.p.clock.advance(31000)
    r.inbox()
    r.d.activity = "completed"
    if phase != "after_commit":
        assert r.run() == r.run() == "held_for_reconciliation"
        assert r.entries()[0]["writer"] == "unknown"
    else:
        assert r.run() == "activity_seen"
        assert r.entries()[0]["queue_id"] == before["queue_id"]
    assert r.d.calls == int(phase != "before_queue")
    assert len(r.entries()) == 1


def test_warning_and_conflicting_writer_preserve_result(rig, monkeypatch):
    r = rig
    r.inbox()
    receipt = r.d.dispatch() | {"resume": "warning"}
    monkeypatch.setattr(r.d, "dispatch", lambda: receipt)
    assert r.run() == "held"
    original = r.entries()
    with monkeypatch.context() as m:
        def conflict(_):
            raise codex.Hold("writer_conflict")
        m.setattr(r.d, "reconcile", conflict)
        with pytest.raises(codex.Hold, match="writer_conflict"):
            r.run()
    assert r.entries() == original
    r.d.activity = "completed"
    # The exact turn completed. That evidence resolves the warning, which stays in the record.
    assert r.run() == "activity_seen"
    assert r.entries()[0] == original[0] | {"activity": "completed", "turn_id": "new"}
    assert r.run() == "idle"


def test_offline_busy_revocation_and_retry(rig, monkeypatch):
    r = rig
    r.inbox()
    url = r.cfg["gateway"]
    r.update(gateway="http://127.0.0.1:1")
    with pytest.raises(SwarmariumAPIError):
        r.run()
    r.update(gateway=url)
    with monkeypatch.context() as m:
        def busy():
            raise codex.Hold("busy_or_locked")
        m.setattr(r.d, "prepare", busy)
        with pytest.raises(codex.Hold, match="busy_or_locked"):
            r.run()
    assert not r.entries()
    assert r.run() == "queued"
    r.p.store.revoke_access(device_id="device-final")
    with pytest.raises(SwarmariumAPIError) as exc:
        r.run()
    assert exc.value.status_code == 401 and r.d.calls == 1


def test_opt_in_scope_expiry_budget_and_cooldown(rig):
    r = rig
    r.inbox()
    for fields in (dict(enabled=False), dict(expires_at_ms=r.p.clock()), dict(agent_id="other")):
        old = dict(r.cfg)
        r.update(**fields)
        with pytest.raises(codex.Hold):
            r.run()
        r.update(**old)
    r.update(events=["work"])
    assert r.run() == "idle"
    r.update(events=["review"])
    assert r.run() == "queued"
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    r.inbox()
    assert r.run() == "cooldown"
    r.p.clock.advance(31000)
    assert r.run() == "queued"
    assert r.run() == "activity_seen"
    r.inbox()
    r.p.clock.advance(31000)
    assert r.run() == "lifetime_cap"
    assert r.d.calls == 2
    r.update(max_hints=3)
    assert r.run() == "queued" and r.d.calls == 3


def test_eligible_assignment_requires_current_offer_and_session(tmp_path, monkeypatch):
    with environment(tmp_path.resolve(), "first") as r:
        d = Driver()
        monkeypatch.setattr(codex, "connect", d.connect)
        model = r.cfg["target"]["model"]
        r.p.order(workers=[route("first", model)])
        assert r.run() == "idle"
        r.p.offer("first", model)
        r.p.store.withdraw_session(r.p.tokens["first"], "first")
        assert r.run() == "idle"
        r.p.online("first")
        assert r.run() == "queued"
        assert r.p.status("first")["state"] == "claim"
        assert r.entries("signals")[0]["kind"] == "work"


def test_cli_fixed_hint_zero_exit_masked_resume(rig, monkeypatch):
    t = rig.cfg["target"]
    qid = str(uuid4())

    def invoke(argv, **kwargs):
        assert argv == [t["cli"], "queue", "--resume", "--thread", rig.thread, "--profile", "pilot",
                        "--remote", t["daemon"], "--message", codex.HINT]
        assert kwargs["env"]["CODEX_HOME"] == t["home"]
        assert not any(k.startswith("SWARMARIUM") for k in kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, f"Queued message {qid} for thread {rig.thread}.\n".encode(),
                                           b"Warning: could not resume")
    monkeypatch.setattr(subprocess, "run", invoke)
    result = codex.Codex(t, None).dispatch()
    assert result["queue_id"] == qid and result["delivery"] == "accepted" and result["resume"] == "warning"
    assert not wake.settled(result) and wake.settled(result | {"activity": "completed"})


def test_two_listeners_one_committed_intent(rig):
    from concurrent.futures import ThreadPoolExecutor
    r = rig
    r.inbox()
    with closing(wake.journal(r.root)):
        pass
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: r.run(), range(2)))
    assert sorted(results) == ["held_for_reconciliation", "queued"]
    assert len(r.entries()) == r.d.calls == 1


def test_timeout_holds_completed_result_during_writer_conflict(rig, monkeypatch):
    r = rig
    r.inbox()

    def timeout():
        raise subprocess.TimeoutExpired("codex", 10)
    monkeypatch.setattr(r.d, "dispatch", timeout)
    with pytest.raises(codex.Hold, match="reply_unknown"):
        r.run()
    r.d.activity = "completed"
    assert r.run() == "held_for_reconciliation"
    retained, = r.entries()
    assert retained["writer"] == "unknown" and retained["activity"] == "completed"

    def locked(attempt):
        raise codex.Hold("writer_conflict")
    monkeypatch.setattr(r.d, "reconcile", locked)
    with pytest.raises(codex.Hold, match="writer_conflict"):
        r.run()
    assert r.entries() == [retained]


def test_authority_revoked_before_recheck(rig, monkeypatch):
    r = rig
    r.inbox()

    def revoke():
        r.p.store.revoke_access(device_id="device-final")
        return "prior"
    monkeypatch.setattr(r.d, "prepare", revoke)
    with pytest.raises(SwarmariumAPIError) as exc:
        r.run()
    assert exc.value.status_code == 401 and r.d.calls == 0


def test_exact_owner_profile_thread_and_queue(rig, monkeypatch):
    r = rig
    t = r.cfg["target"]
    identity = {"account": {"type": "chatgpt"}, "userId": "owner"}
    codex.check_owner(identity, {"modelProvider": "openai"}, t)
    for bad in (identity | {"userId": "other"}, identity | {"account": {"type": "apiKey"}}):
        with pytest.raises(codex.Hold, match="owner_mismatch"):
            codex.check_owner(bad, {"modelProvider": "openai"}, t)
    for bad in (t | {"thread": "Core"}, t | {"daemon": "ws://example.org:1"}):
        with pytest.raises(ValueError):
            codex.validate_target(bad)
    with pytest.raises(codex.Hold, match="profile_mismatch"):
        codex.validate_target(t | {"profile_sha256": "0"*64})
    client = codex.Codex(t, None)
    monkeypatch.setattr(client, "inspect", lambda: ({"status": {"type": "idle"}}, [{"id": "other"}], []))
    with pytest.raises(codex.Hold, match="queue_occupied"):
        client.prepare()
    attempt = dict(prior_turn="before", queue_id="exact", client_id="mine", writer="unknown")
    item = dict(type="userMessage", clientId="other", content=[{"text": codex.HINT}])
    turns = [dict(id="after", status="completed", items=[item]), {"id": "before"}]
    monkeypatch.setattr(client, "inspect", lambda: ({"status": {"type": "idle"}}, [], turns))
    client.reconcile(attempt)
    assert "activity" not in attempt
    item["clientId"] = "mine"
    client.reconcile(attempt)
    assert attempt["activity"] == "completed" and not wake.settled(attempt)


def test_completion_is_an_independent_event(tmp_path, monkeypatch):
    with environment(tmp_path.resolve(), "first") as r:
        d = Driver()
        monkeypatch.setattr(codex, "connect", d.connect)
        r.update(events=["completion"])
        oid = r.inbox()
        assert r.run() == "idle"
        r.p.store.review_work_order(r.p.tokens["final"], oid, expected_version=3, submission_revision=1,
                                    artifact_sha256="a"*64, verdict="APPROVE")
        assert r.run() == "queued"
        assert r.entries("signals")[0]["kind"] == "completion"

def test_watches_and_pending_events_span_pages(rig):
    ids = [rig.inbox() for _ in range(103)]
    rig.update(steer_orders=ids)
    assert rig.run() == "queued"
    assert len(rig.entries("signals")) == len(ids)
