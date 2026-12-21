"""Real SQLite authority and receipts. The daemon and race boundaries here are simulated."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from swarmarium import activation as wake, activation_view as view, codex_activation as codex
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.models import AuthenticationError, ConflictError, ValidationError
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock, run_cli_json
from tests.test_activation import Driver, Rig, environment
from tests.test_routing import Pilot, route


class LiveDriver(Driver):
    state = "active"
    bumps = 0
    checked = 0
    rejection = None

    def prepare(self, *, allow_active=False, restore=False):
        self.checked += 1
        if self.state == "active":
            if not allow_active:
                raise codex.Hold("busy_or_locked")
            return codex.ActiveTurn("current")
        if self.state == "unloaded":
            if not restore:
                return None
            self.state = "idle"
        if self.state == "locked":
            raise codex.Hold("writer_conflict")
        return "last"

    def steer(self, turn):
        assert turn == "current"
        self.bumps += 1
        if self.rejection:
            reason, self.state = self.rejection
            raise codex.SteerRefused(reason)
        return dict(delivery="accepted", writer="replied", turn_id=turn)


def priority(r, level):
    if level == "critical":
        return view.revoke_and_alert(r.p.store, agent_id="first", message_id=r.mid)["alert"]
    return view.set_priority(r.p.store, level, message_id=r.mid)


@pytest.fixture
def live(tmp_path, monkeypatch):
    with environment(tmp_path.resolve()) as r:
        r.d = LiveDriver()
        r.client = SwarmariumClient(r.cfg["gateway"], r.p.tokens["final"])
        r.oid = r.inbox()
        r.mid = r.client.pickup()["messages"][0]["message_id"]
        r.update(steer_orders=[r.oid], mcp_hints=True)
        monkeypatch.setattr(codex, "connect", r.d.connect)
        monkeypatch.setattr(wake, "now", r.p.clock)
        yield r


@pytest.mark.parametrize("level", view.PRIORITIES)
@pytest.mark.parametrize("state", ["idle", "unloaded", "active", "locked"])
def test_priority_by_state(live, state, level):
    r = live
    r.d.state = state
    assert priority(r, level)["priority"] == level
    if level == "informational":
        assert r.run() == "idle" and not r.d.checked
    elif state == "locked" or (state == "active" and level == "normal"):
        with pytest.raises(codex.Hold):
            r.run()
        assert not r.entries()
        r.d.state = "idle"
        assert r.run() == "queued"
    elif state == "active":
        assert r.run() == "steered"
        assert r.entries()[0]["expected_turn_id"] == "current"
        assert r.d.bumps == 1 and r.d.calls == 0
    else:
        assert r.run() == "queued"
        assert r.d.bumps == 0 and r.d.calls == 1
    message, = r.client.pickup()["messages"]
    assert message["observed_at_ms"] is message["acknowledged_at_ms"] is None
    assert r.client.get_work_order(r.oid)["reviews"] == []
    if level == "critical":
        with pytest.raises(AuthenticationError):
            r.p.store.authenticate(r.p.tokens["first"])


def test_escalation_owner_only_critical_commits_before_alert(live):
    r = live
    with pytest.raises(ValidationError):
        view.set_priority(r.p.store, "critical", message_id=r.mid)
    with pytest.raises(ConflictError):
        view.set_priority(r.p.store, "critical", message_id=r.mid, revoked="first")
    for endpoint, body in (("/v1/activation", {"watch": [], "priority": "high"}),
                           ("/v1/priority", {"message_id": r.mid, "priority": "critical"})):
        with pytest.raises(SwarmariumAPIError):
            r.client.request("POST", endpoint, body=body)
    assert wake.read_view(r.cfg, set())["events"][0]["priority"] == "normal"
    result = view.revoke_and_alert(r.p.store, device_id="device-first", message_id=r.mid+10)
    assert result["alert"]["state"] == "not_marked"
    with pytest.raises(AuthenticationError):
        r.p.store.authenticate(r.p.tokens["first"])
    assert priority(r, "critical")["priority"] == "critical"
    assert priority(r, "normal")["priority"] == "critical"
    r.d.state = "locked"
    with pytest.raises(codex.Hold):
        r.run()
    assert not r.d.calls and not r.d.bumps
    r.p.store.revoke_access(agent_id="final")
    with pytest.raises(SwarmariumAPIError) as exc:
        r.run()
    assert exc.value.status_code == 401
    assert not r.d.calls and not r.d.bumps


@pytest.mark.parametrize("allowed", [[], ["another-order"]])
def test_active_requires_specific_relevance(live, allowed):
    r = live
    r.update(steer_orders=allowed)
    priority(r, "high")
    with pytest.raises(codex.Hold):
        r.run()
    assert not r.d.bumps and not r.d.calls and not r.entries()


@pytest.mark.parametrize("reason", ["turn_changed", "unsupported"])
@pytest.mark.parametrize("after", ["active", "idle", "unloaded"])
def test_one_recheck_no_retarget_after_refusal(live, reason, after):
    r = live
    priority(r, "high")
    r.d.rejection = (reason, after)
    assert r.run() == ("queued" if after == "idle" else "pull")
    a, = r.entries()
    assert a["expected_turn_id"] == "current" and a["steer_result"] == reason
    assert r.d.calls == int(after == "idle") and r.d.bumps == 1
    assert r.d.checked == 2
    r.p.clock.advance(31000)
    r.run()
    assert r.d.bumps == 1 and r.d.calls == int(after == "idle")


def test_lost_steer_reply_never_routes_or_queues(live, monkeypatch):
    r = live
    priority(r, "high")

    def lost(turn):
        attempt, = r.entries()
        assert attempt["expected_turn_id"] == turn and attempt["writer"] == "unknown"
        raise TimeoutError()
    monkeypatch.setattr(r.d, "steer", lost)
    with pytest.raises(codex.Hold, match="reply_unknown"):
        r.run()
    r.p.clock.advance(31000)
    r.d.state = "idle"
    r.d.activity = "completed"
    assert r.run() == "held_for_reconciliation"
    assert wake.cycle(r.root, mcp_client=r.client) is None
    assert r.entries()[0]["delivery"] == "uncertain" and not r.d.calls


def test_unsupported_harness_and_scope_fall_back_to_pull(live):
    r = live
    r.update(harness="other")
    priority(r, "high")
    with pytest.raises(codex.Hold, match="unsupported_harness"):
        r.run()
    assert r.client.pickup()["messages"][0]["message_id"] == r.mid
    assert not r.d.checked
    r.update(harness="codex", events=["completion"])
    assert r.run() == "idle"
    assert wake.cycle(r.root, mcp_client=r.client) == "idle"


def test_notification_budget_and_escalation_across_paths(live):
    r = live
    priority(r, "informational")
    hint = wake.cycle(r.root, mcp_client=r.client)
    assert hint["urgency"] == "informational" and hint["unread"] == 1
    priority(r, "high")
    assert r.run() == "budget_or_cooldown"
    r.p.clock.advance(31000)
    assert r.run() == "steered"
    assert [a["path"] for a in r.entries()] == ["mcp", "steer"]
    priority(r, "normal")
    r.p.clock.advance(31000)
    assert wake.cycle(r.root, mcp_client=r.client) == "idle"
    priority(r, "critical")
    assert wake.cycle(r.root, mcp_client=r.client) == "budget_or_cooldown"
    assert r.run() == "budget_or_cooldown"
    assert r.d.bumps == 1 and not r.d.calls


def test_same_event_cannot_race_mcp_and_steer(live):
    r = live
    priority(r, "high")
    with closing(wake.journal(r.root)):
        pass
    with ThreadPoolExecutor(max_workers=2) as pool:
        auto = pool.submit(r.run)
        passive = pool.submit(wake.cycle, r.root, mcp_client=r.client)
        assert int(auto.result() == "steered") + int(isinstance(passive.result(), dict)) == 1
    assert len(r.entries()) == 1
    assert len(r.entries("signals")) == 1


def test_revocation_during_busy_check_blocks_steering(live, monkeypatch):
    r = live
    priority(r, "high")

    def revoke(**kwargs):
        r.p.store.revoke_access(agent_id="final")
        return codex.ActiveTurn("active")
    monkeypatch.setattr(r.d, "prepare", revoke)
    with pytest.raises(SwarmariumAPIError) as exc:
        r.run()
    assert exc.value.status_code == 401 and not r.d.bumps


def test_assignment_priority_checks_exact_version_and_route(tmp_path, monkeypatch):
    with environment(tmp_path.resolve(), "first") as r:
        d = LiveDriver()
        monkeypatch.setattr(codex, "connect", d.connect)
        model = r.cfg["target"]["model"]
        r.p.order(workers=[route("first", model)])
        r.p.offer("first", model)
        r.update(steer_orders=[r.p.oid])
        for agent, version in (("second", 1), ("first", 2)):
            with pytest.raises(ConflictError):
                view.set_priority(r.p.store, "high", order_id=r.p.oid, agent_id=agent, version=version)
        view.set_priority(r.p.store, "high", order_id=r.p.oid, agent_id="first", version=1)
        assert r.run() == "steered" and r.p.status("first")["state"] == "claim"


def test_steer_rpc_sends_only_exact_ids_and_fixed_hint(monkeypatch):
    client = codex.Codex({"thread": "registered"}, None)
    rpc = []

    def reply(method, **kw):
        rpc.append((method, kw))
        return {"turnId": "unexpected"}
    monkeypatch.setattr(client, "rpc", reply)
    with pytest.raises(codex.Hold, match="steer_unconfirmed"):
        client.steer("exact")
    assert rpc == [("turn/steer", {"threadId": "registered", "expectedTurnId": "exact",
                                   "input": [{"type": "text", "text": codex.HINT, "text_elements": []}]})]


def test_owner_cli_escalates_only_specific_current_message(tmp_path):
    home = tmp_path / "project"
    make_private_directory(home)
    with open_new_private_file(home / "authority.db"):
        pass
    with SqliteStore(home / "authority.db") as store:
        p = Pilot(store, FakeClock(wake.now()))
        r = Rig(tmp_path, p, "http://127.0.0.1:1", "final")
        r.inbox()
        message, = store.list_inbox(p.tokens["final"])["messages"]
        mid = str(message["message_id"])
        _, result, _ = run_cli_json(["priority", "--home", str(home), "--level", "high", "--message", mid])
        assert result == {"event": "message:" + mid, "priority": "high"}
        _, revoked, _ = run_cli_json(["revoke", "--home", str(home), "--agent", "first", "--notify-message", mid])
        assert revoked["revoked_agents"] == 1 and revoked["alert"]["priority"] == "critical"
        assert store.list_inbox(p.tokens["final"])["messages"] == [message]
        with pytest.raises(AuthenticationError):
            store.authenticate(p.tokens["first"])


def test_high_after_confirmed_wake_tracks_the_same_active_turn(live, monkeypatch):
    r = live
    r.d.state = "idle"
    assert r.run() == "queued"
    r.p.clock.advance(31000)
    priority(r, "high")
    r.d.state = "active"

    def activity(attempt):
        attempt.update(turn_id="other", activity="inProgress")
    monkeypatch.setattr(r.d, "reconcile", activity)
    assert r.run() == "held_for_reconciliation"
    assert not r.d.bumps
    monkeypatch.setattr(r.d, "reconcile", lambda attempt: attempt.update(turn_id="current", activity="inProgress"))
    assert r.run() == "steered"
    assert r.d.calls == r.d.bumps == 1
    assert r.entries()[-1]["expected_turn_id"] == "current"


def test_non_codex_piggyback_without_any_daemon_or_turn(live):
    r = live
    r.update(harness="pull-only", steer_orders=[], target={"model": "test"})
    with pytest.raises(codex.Hold, match="unsupported_harness"):
        r.run()
    priority(r, "informational")
    assert wake.cycle(r.root, mcp_client=r.client)["urgency"] == "informational"
    assert not r.d.checked
    assert wake.cycle(r.root, mcp_client=r.client) == "idle"


def test_critical_revocation_survives_transport_failure(live, monkeypatch):
    r = live
    priority(r, "critical")

    def lost(turn):
        raise TimeoutError()
    monkeypatch.setattr(r.d, "steer", lost)
    with pytest.raises(codex.Hold, match="reply_unknown"):
        r.run()
    with pytest.raises(AuthenticationError):
        r.p.store.authenticate(r.p.tokens["first"])
    assert r.client.pickup()["messages"][0]["acknowledged_at_ms"] is None
    assert r.run() == "held_for_reconciliation" and r.d.calls == 0


def test_demotion_during_race_and_dedup_after_resume(live, monkeypatch):
    r = live
    priority(r, "high")

    def preparing(**kwargs):
        priority(r, "informational")
        return codex.ActiveTurn("current")
    with monkeypatch.context() as m:
        m.setattr(r.d, "prepare", preparing)
        with pytest.raises(codex.Hold, match="changed_before_dispatch"):
            r.run()
    assert not r.d.bumps and not r.d.calls
    assert r.client.pickup()["messages"][0]["observed_at_ms"] is None
    r.p.clock.advance(31000)
    assert r.run() == "idle"
    assert wake.cycle(r.root, mcp_client=r.client)["urgency"] == "informational"
    priority(r, "high")
    r.p.clock.advance(31000)
    assert r.run() == "steered"
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    r.p.clock.advance(31000)
    assert r.run() == "idle" and r.d.bumps == 1
    cancelled, offered, sent = r.entries()
    assert wake.settled(cancelled) and cancelled["delivery"] == "cancelled" and cancelled["writer"] == "none"
    assert offered["path"] == "mcp" and sent["path"] == "steer"


@pytest.mark.parametrize("state", ["idle", "active"])
@pytest.mark.parametrize("change", ["ack", "critical"])
def test_no_send_race_reopens_for_fresh_selection(live, monkeypatch, state, change):
    r = live
    priority(r, "high")
    r.update(max_hints=1)
    r.d.state = state
    prepare = r.d.prepare

    def change_during_prepare(**kwargs):
        if change == "ack":
            r.client.record_receipt(r.mid, "ACKNOWLEDGED")
        else:
            priority(r, "critical")
        return prepare(**kwargs)

    with monkeypatch.context() as m:
        m.setattr(r.d, "prepare", change_during_prepare)
        with pytest.raises(codex.Hold, match="changed_before_dispatch"):
            r.run()
    assert not r.d.calls and not r.d.bumps
    if change == "ack":
        later = r.inbox()
        message, = r.client.pickup()["messages"]
        view.set_priority(r.p.store, "high", message_id=message["message_id"])
        r.d.state = "idle"
    else:
        later = r.oid
    r.d.activity = "completed"
    r.p.clock.advance(31000)
    # Each pass reopens the on-disk journal, including after the cancelled intent.
    assert r.run() == ("queued" if r.d.state == "idle" else "steered")
    assert r.entries("signals")[-1]["order"] == later
    assert r.entries("signals")[-1]["priority"] == ("high" if change == "ack" else "critical")
    r.p.clock.advance(31000)
    assert r.run() == "activity_seen"
    assert r.run() == "idle" and r.d.calls + r.d.bumps == 1
    assert wake.cycle(r.root, mcp_client=r.client) == "idle"
    assert len(r.entries()) == 2


@pytest.mark.parametrize("level", ["high", "critical"])
def test_passive_urgent_allows_exactly_one_active_bump(live, level):
    r = live
    r.update(max_hints=3)
    priority(r, level)
    assert wake.cycle(r.root, mcp_client=r.client)["urgency"] == level
    assert r.run() == "budget_or_cooldown" and not r.d.checked
    r.p.clock.advance(31000)
    r.d.state = "idle"
    assert r.run() == "idle" and not r.d.calls
    r.d.state = "active"
    assert r.run() == "steered"
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    r.p.clock.advance(31000)
    assert r.run() == wake.cycle(r.root, mcp_client=r.client) == "idle"
    assert r.d.bumps == 1 and not r.d.calls
    assert [a["path"] for a in r.entries()] == ["mcp", "steer"]


@pytest.mark.parametrize("stop", ["OBSERVED", "ACKNOWLEDGED", "revoked", "budget", "irrelevant", "normal"])
def test_passive_offer_cannot_bypass_receipts_grants_or_owner(live, stop):
    r = live
    if stop == "irrelevant":
        r.update(steer_orders=[])
    if stop == "budget":
        r.update(max_hints=1)
    if stop != "normal":
        priority(r, "high")
    assert wake.cycle(r.root, mcp_client=r.client)["unread"] == 1
    r.p.clock.advance(31000)
    if stop == "revoked":
        r.p.store.revoke_access(agent_id="final")
        with pytest.raises(SwarmariumAPIError):
            r.run()
    else:
        if stop in ("OBSERVED", "ACKNOWLEDGED"):
            r.client.record_receipt(r.mid, stop)
        assert r.run() == ("budget_or_cooldown" if stop == "budget" else "idle")
    assert not r.d.checked and not r.d.calls and not r.d.bumps


def test_observation_during_passive_followup_and_unrelated_mcp(live, monkeypatch):
    r = live
    priority(r, "high")
    assert wake.cycle(r.root, mcp_client=r.client)["unread"] == 1
    r.p.clock.advance(31000)

    def observe(**kwargs):
        r.client.record_receipt(r.mid, "OBSERVED")
        return codex.ActiveTurn("current")

    with monkeypatch.context() as m:
        m.setattr(r.d, "prepare", observe)
        with pytest.raises(codex.Hold, match="changed_before_dispatch"):
            r.run()
    assert r.run() == "idle"
    r.inbox()
    assert wake.cycle(r.root, mcp_client=r.client)["unread"] == 1
    assert not r.d.bumps and not r.d.calls


def test_passive_followup_refusal_cannot_turn_into_idle_wake(live):
    r = live
    priority(r, "high")
    assert wake.cycle(r.root, mcp_client=r.client)["urgency"] == "high"
    r.p.clock.advance(31000)
    r.d.rejection = ("turn_changed", "idle")
    assert r.run() == "pull"
    r.p.clock.advance(31000)
    assert r.run() == "idle" and not r.d.calls and r.d.bumps == 1


def test_cancelled_batch_reselects_only_current_messages(live, monkeypatch):
    r = live
    r.d.state = "idle"
    r.update(max_hints=1)
    other = r.inbox()
    prepare = r.d.prepare

    def ack(**kwargs):
        r.client.record_receipt(r.mid, "ACKNOWLEDGED")
        return prepare(**kwargs)

    with monkeypatch.context() as m:
        m.setattr(r.d, "prepare", ack)
        with pytest.raises(codex.Hold, match="changed_before_dispatch"):
            r.run()
    assert not r.d.calls
    assert r.run() == "queued"
    assert r.entries("signals")[-1]["order"] == other
    assert len(r.entries("signals")) == 3 and r.d.calls == 1
    r.inbox()
    r.p.clock.advance(31000)
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    assert r.run() == "budget_or_cooldown"


def test_interrupted_cancellation_is_never_inferred_on_reopen(live, monkeypatch):
    r = live
    priority(r, "high")

    def changed(**kwargs):
        r.client.record_receipt(r.mid, "ACKNOWLEDGED")
        return codex.ActiveTurn("current")

    def crash_before_commit(db, attempt):
        assert attempt["delivery"] == "cancelled"
        raise SystemExit("interrupted")

    with monkeypatch.context() as m:
        m.setattr(r.d, "prepare", changed)
        m.setattr(wake, "save", crash_before_commit)
        with pytest.raises(SystemExit):
            r.run()
    r.p.clock.advance(62000)
    r.inbox()
    r.d.activity = "completed"
    assert r.run() == "held_for_reconciliation"
    assert wake.cycle(r.root, mcp_client=r.client) is None
    assert r.entries()[0]["delivery"] == "uncertain" and not r.d.bumps and not r.d.calls


def test_two_urgent_messages_coalesce_without_consuming_normal(live):
    r = live
    second = r.inbox()
    normal = r.inbox()
    r.update(steer_orders=[r.oid, second])
    for msg in r.client.pickup()["messages"][:2]:
        view.set_priority(r.p.store, "high", message_id=msg["message_id"])
    assert r.run() == "steered"
    assert len(r.entries("signals")) == 2 and r.d.bumps == 1
    r.p.clock.advance(31000)
    r.d.activity = "completed"
    r.d.state = "idle"
    assert r.run() == "queued"
    assert r.entries("signals")[-1]["order"] == normal and r.d.calls == 1
