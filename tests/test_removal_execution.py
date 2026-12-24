"""Regressions for deleted execution limits: leases, revisions, launch history, route loss and offline intake."""

import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from swarmarium import (
    budgets,
    creator_access,
    launch_authority as ledger,
    orchestration,
    owner_agent as own,
    participant,
    standing,
    supervised,
)
from swarmarium.agent_review import ConfiguredThread
from swarmarium.auth import hash_token
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.codex_activation import Hold
from swarmarium.http_api import MAX_REQUEST_BODY_BYTES, create_server
from swarmarium.models import ConflictError, SwarmariumError, hash_request
from swarmarium.store import SqliteStore
from tests.activation_replay import ROLES, listening
from tests.conftest import FakeClock
from tests.supervised_replay import Fixture
from tests.test_named_thread import Connection

PROJECT = "sandbox"
HOUR = 3_600_000


def profile(installation, until, *, shared=False, **limits):
    return dict(
        installation_id=installation,
        project_id=PROJECT,
        creator_member="member-creator",
        builder_member="member-host",
        request_owner="alpha",
        worker_owner="beta" if shared else "alpha",
        context_sha256="a" * 64,
        configuration_sha256="b" * 64,
        proof_sha256="c" * 64,
        proof_until_ms=until,
        model="owner-model",
        harness="normal-agent",
        mode="simulation",
        required=[],
        **limits,
    )


def attest(p, receipt):
    shared = own.scope(p) == "project"
    return dict(
        profile=own.profile(p),
        scope=own.scope(p),
        mode=p["mode"],
        boundary="reciprocal" if shared else "owner",
        receipt=hash_request(receipt) if receipt is not None else None,
        **({"project_binding": own.project_binding(p)} if shared else {}),
    )


def receipt_for(context, text, **extra):
    return dict(context=context, mode="simulation", complete=True, run="turn-1", actions=[],
                output_sha256=supervised._sha(text), **extra)


class Peer:
    """One participant grant, driven at the protocol level."""

    def __init__(self, rig, name, key, me, device):
        self.rig, self.name, self.key, self.me, self.device = rig, name, key, me, device

    def call(self, action, **data):
        return orchestration.scoped_call(
            self.rig.store, self.key, "peer", dict(action=action, scope=hash_request(self.me), **data)
        )

    def offer(self, until=None):
        self.proof = dict(
            at_ms=self.rig.store._now_ms(), until_ms=until or self.me["expires_at_ms"], model="owner-model",
            workspace=self.me["workspace"], probe=dict(profile=self.me["profile_sha256"], mode="simulation"),
        )
        return self.call("offer", proof=self.proof)

    def begin(self):
        self.call("listen")
        self.ticket = self.call("poll")["ticket"]
        (msg,) = self.call("pickup", ticket=self.ticket)["messages"]
        self.at = dict(ticket=self.ticket, delivery=msg["message_id"])
        self.call("observe", **self.at)
        self.text = self.call("ack", **self.at)["work_order"]["description"]
        assert supervised._sha(self.text) == self.ticket["input_sha256"]
        self.context = self.call("start", **self.at)["context"]
        self.call("check", ticket=self.ticket)
        return self.text

    def give(self, text="answer", **extra):
        return self.call("return", ticket=self.ticket, text=text, sha256=supervised._sha(text),
                         receipt=receipt_for(self.context, text, **extra))


class Rig:
    seed = Fixture.seed

    def __init__(self, folder, *, clock=True, budget=50):
        self.clock = FakeClock() if clock else None
        self.db = folder / "authority.db"
        self.store = SqliteStore(self.db, clock_fn=self.clock) if clock else SqliteStore(self.db)
        self.installation = self.store.initialize_project("authority", PROJECT)["installation_id"]
        self.actors, self.devices, self.peer_id, self.count = {}, {}, None, 0
        for role in ("creator", "dispatcher", "reviewer"):
            self.seed(role, ROLES[role])
        self.grant = orchestration.issue_orchestrator(self.store, "creator", allow_launch=True, ttl_seconds=3000)
        budgets.configure(self.store, "requests", budget)
        self.store.owner_witness = attest
        self.horizon = self.store._now_ms() + 2_000_000

    def creator(self, op, **data):
        return orchestration.scoped_call(self.store, self.grant["token"], op, data)

    def enroll(self, name, binding):
        invitation = self.store.create_invitation(member_id="member-host", device_id="device-" + name,
                                                  agent_id=name, permissions=ROLES["builder"])
        device, worker = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        paired = self.store.pair_device(invitation["invitation"], installation_id=self.installation,
                                        device_key=device, agent_token=worker)
        self.store.decide_device("device-" + name, paired["fingerprint"], approve=True, peer_binding=binding)
        self.configure(name, binding)
        return device

    def configure(self, name, binding):
        self.peer_id = supervised.configure(
            self.store, creator="creator", dispatcher="dispatcher", reviewer="reviewer", builder=name,
            agent_profile=self.p, reset_at_ms=self.horizon, replace_peer_id=self.peer_id, **binding,
        )["peer_id"]

    def route(self, name, *, shared=False, offer=True, until=None, **limits):
        self.p = profile(self.installation, self.horizon, shared=shared, **limits)
        key = secrets.token_urlsafe(32)
        workspace = hash_request(name)
        device = self.enroll(name, dict(workspace=workspace, peer_token_sha256=hash_token(key),
                                        peer_task=own.TASK, profile_sha256=own.profile(self.p)))
        me = orchestration.scoped_call(self.store, key, "me", {})
        peer = Peer(self, name, key, me, device)
        if offer:
            assert peer.offer(until) == {"state": "offered"}
            assert peer.call("listen") == {"state": "idle"}
        return peer

    def install(self, peer, **options):
        with self.store._transaction() as conn:
            previous = standing._latest(conn)
        self.revision = (previous["revision"] if previous else 0) + 1
        return standing.install(
            self.store, self.devices["dispatcher"],
            **dict(dict(project_id=PROJECT, expected_revision=self.revision - 1,
                        creator_grant_id=self.grant["grant_id"], workspace=peer.me["workspace"], task=own.TASK,
                        expires_at_ms=self.horizon), **options),
        )

    def revoke(self, **options):
        return standing.revoke(self.store, self.devices["dispatcher"], project_id=PROJECT,
                               revision=self.revision, **options)

    def extend(self, until):
        return standing.extend(self.store, self.devices["dispatcher"], project_id=PROJECT,
                               revision=self.revision, expires_at_ms=until)

    def order(self, title="Task", bind=True):
        self.count += 1
        fields = dict(title=title, description=f"Do {title}")
        oid = self.creator("create_work_order", **fields, idempotency_key=f"k{self.count}")["work_order_id"]
        if bind:
            wo = self.wo(oid)
            creator_access.enable(self.store, grant_id=self.grant["grant_id"], work_order_id=oid,
                                  expected_version=wo.version, input_sha256=self.pin(oid))
        return oid

    def pin(self, oid):
        wo = self.wo(oid)
        return hash_request(dict(title=wo.title, description=wo.description, payload=wo.payload))

    def select(self, oid, **extra):
        return dict(work_order_id=oid, version=self.wo(oid).version, input_sha256=self.pin(oid),
                    expected_result=own.TASK, **extra)

    def wo(self, oid):
        with self.store._transaction() as conn:
            return self.store._load_work_order(conn, oid)

    def latest(self, oid):
        with self.store._transaction() as conn:
            return ledger.latest(conn, oid)

    def startable(self, oid):
        with self.store._transaction() as conn:
            return ledger.startable(self.store, conn, oid)

    def charges(self):
        with self.store._transaction() as conn:
            return conn.execute("SELECT amount,actual FROM budget_operations ORDER BY created_ms,rowid").fetchall()

    def evidence(self, oid, **options):
        return supervised.inspect_evidence(self.store, self.actors["reviewer"], project_id=PROJECT,
                                           work_order_id=oid, **options)

    def review(self, oid, verdict="APPROVE", notes=""):
        wo = self.wo(oid)
        return self.store.review_work_order(
            self.actors["reviewer"], oid, expected_version=wo.version, submission_revision=wo.latest_submission_rev,
            artifact_sha256=self.evidence(oid)["sha256"], verdict=verdict, notes=notes,
        )

    def rotate(self, oids):
        """The daily owner rotation: a new grant, moved bindings, then the old grant ends."""
        fresh = orchestration.issue_orchestrator(self.store, "creator", allow_launch=True, ttl_seconds=3000)
        for oid in oids:
            with self.store._transaction() as conn:
                bound = creator_access._binding(conn, oid)
            creator_access.rotate(self.store, work_order_id=oid, grant_id=self.grant["grant_id"],
                                  expected_generation=bound["generation"], replacement_grant_id=fresh["grant_id"])
        orchestration.revoke_grant(self.store, self.grant["grant_id"])
        self.grant = fresh


@pytest.fixture
def rig(tmp_path):
    lab = Rig(tmp_path)
    yield lab
    lab.store.close()


def refused(code, call, *args, **kwargs):
    with pytest.raises(SwarmariumError) as err:
        call(*args, **kwargs)
    assert err.value.code == code, err.value.code
    return err.value.message


# C3 ------------------------------------------------------------------------------------------------

LIMITS = dict(max_input_bytes=1000, max_output_bytes=2000, max_requests=3, max_seconds=60)


def test_existing_profile_digest_is_fixed_and_limits_are_optional():
    old = profile("install", 1_800_000_000_000, **LIMITS)
    assert own.profile(old) == "62eb0261d27f0c44b1e8a43c0a333c68a70b2218db86197d9652e7f71bea3613"
    bare = profile("install", 1_800_000_000_000)
    assert own.profile(bare) != own.profile(old)
    for name, value in LIMITS.items():
        assert own.limit(old, name) == value and own.limit(bare, name) is None
        own.profile({k: v for k, v in old.items() if k != name})
        for bad in (0, -1, True, "5", None):
            with pytest.raises(SwarmariumError):
                own.profile(dict(old, **{name: bad}))
    with pytest.raises(SwarmariumError):
        own.limit(old, "max_turns")


def test_many_distinct_orders_without_a_request_limit(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.horizon)
    orders = [rig.order(f"job {i}") for i in range(6)]
    for oid in orders:
        text = peer.begin()
        assert peer.ticket["order"] == oid and "Do job" in text
        reply = peer.give(f"done {oid}")
        assert reply["receipt"]["revision"] == 1 and reply["limit"] is None
    assert rig.charges() == [(1, 1)] * 6


def test_configured_request_limit_still_binds(rig):
    peer = rig.route("host", max_requests=2)
    refused("POLICY_LIMIT", rig.install, peer, ordinary_intake=True, max_requests=3)
    rig.install(peer, ordinary_intake=True)
    orders = [rig.order(f"job {i}") for i in range(3)]
    assert [rig.latest(o)["state"] for o in orders] == ["approved", "approved", "requested"]
    assert rig.latest(orders[2])["evaluation"]["reason"] == "POLICY_EXHAUSTED"


def test_project_budget_still_binds_without_a_profile_limit(tmp_path):
    lab = Rig(tmp_path, budget=1)
    peer = lab.route("host")
    lab.install(peer, ordinary_intake=True)
    first, second = lab.order("one"), lab.order("two")
    assert lab.latest(first)["state"] == "approved"
    assert lab.latest(second)["evaluation"]["reason"] == "PROJECT_EXHAUSTED"
    lab.store.close()


def test_long_answer_is_returned_despite_an_output_limit(rig):
    peer = rig.route("host", max_output_bytes=10)
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    peer.give("long answer " * 500)
    seen = rig.evidence(oid, include_actions=True)
    assert seen["text"] == "long answer " * 500
    over = {"limit": 10, "bytes": 6000}
    assert seen["output_over_limit"] == over
    assert rig.creator("work_status", work_order_id=oid)["execution"]["output_over_limit"] == over


@pytest.mark.parametrize("limits", [{}, {"max_output_bytes": 4}])
def test_output_within_or_without_a_limit_has_no_observation(rig, limits):
    peer = rig.route("host", **limits)
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    peer.give("🌱")
    assert "output_over_limit" not in rig.evidence(oid, include_actions=True)
    assert "output_over_limit" not in rig.creator("work_status", work_order_id=oid)["execution"]


# C2 settings ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("settings", [None, dict(model="owner-model", reasoning_effort="xhigh"),
                                      dict(model=None, reasoning_effort=None)])
def test_observed_settings_are_shown_without_changing_the_artifact(rig, settings):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    peer.give("ok", **({"settings": settings} if settings else {}))
    seen = rig.evidence(oid, include_actions=True)
    assert seen.get("settings") == settings and seen["sha256"] == supervised._sha("ok")
    assert rig.creator("work_status", work_order_id=oid)["execution"].get("settings") == settings


@pytest.mark.parametrize("kinds", [["attachments"], ["questions", "attachments"]])
def test_unreturned_parts_are_shown_and_do_not_block(rig, kinds):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    assert peer.give("ok", unreturned=kinds)["state"] == "closed"
    assert rig.evidence(oid, include_actions=True)["unreturned"] == kinds
    assert rig.creator("work_status", work_order_id=oid)["execution"]["unreturned"] == kinds


@pytest.mark.parametrize("kinds", [[], ["other"], ["questions", "questions"], "questions", None, [["questions"]]])
def test_malformed_unreturned_parts_are_refused(rig, kinds):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    rig.order()
    peer.begin()
    refused("RECEIPT_MISMATCH", peer.give, "ok", unreturned=kinds)


@pytest.mark.parametrize("settings", [
    {}, [], dict(model="owner-model"), dict(model=1, reasoning_effort=None),
    dict(model="owner-model", reasoning_effort=""), dict(model="owner-model", reasoning_effort="low", other=1),
    dict(model="owner-model", reasoning_effort="low", rerouted=[{"from": "a"}]),
])
def test_malformed_settings_are_refused(rig, settings):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    refused("RECEIPT_MISMATCH", peer.give, "ok", settings=settings)
    assert rig.latest(oid)["state"] == "running"


@pytest.mark.parametrize("settings", [
    dict(model="other", reasoning_effort=None),
    dict(model="owner-model", reasoning_effort=None, rerouted=[{"from": "owner-model", "to": "other", "reason": "load"}]),
])
def test_rerouted_model_is_held_and_never_recovered(rig, settings):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    held = {"state": "held", "reason": "MODEL_REROUTED"}
    assert peer.give("ok", settings=settings) == held == peer.give("ok", settings=settings)
    status = rig.creator("work_status", work_order_id=oid)
    assert status["blocker_code"] == "MODEL_REROUTED" and status["evidence"] is None
    assert status["execution"]["settings"] == settings
    assert rig.charges() == [(1, None)] and rig.wo(oid).latest_submission_rev == 0
    rig.revoke(reason="ROUTE_REPLACED")
    row = rig.latest(oid)
    refused("MODEL_REROUTED", ledger.recover, rig.store, row["launch_id"], row["attempt_id"], text="ok",
            receipt=receipt_for(peer.context, "ok", settings=settings))
    assert rig.charges() == [(1, None)]


# C4 ------------------------------------------------------------------------------------------------


def test_lease_extends_rule_and_running_launch_together(rig):
    peer = rig.route("host")
    end = rig.clock() + 60_000
    rig.install(peer, ordinary_intake=True, expires_at_ms=end)
    oid = rig.order()
    later = rig.order("queued")
    peer.begin()
    rig.clock.advance(50_000)
    assert rig.extend(end + 600_000) == {"revision": 1, "expires_at_ms": end + 600_000}
    assert rig.latest(later)["expires_at_ms"] == end + 600_000
    rig.clock.advance(300_000)
    assert peer.call("check", ticket=peer.ticket) == {"state": "running"}
    assert rig.wo(oid).lease_expires_at_ms == end + 600_000
    refused("LEASE_SHORTENED", rig.extend, end)
    assert peer.give()["state"] == "closed"
    assert rig.charges() == [(1, 1)]
    peer.begin()
    assert peer.ticket["order"] == later


def test_lease_is_bounded_by_each_current_authority(rig):
    peer = rig.route("host", until=rig.clock() + 500_000)
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.clock() + 60_000)
    assert "own consent" in refused("LEASE_CEILING", rig.extend, rig.clock() + 500_001)
    rig.extend(rig.clock() + 500_000)
    message = refused("LEASE_CEILING", rig.extend, rig.horizon + HOUR)
    assert "consent" in message


@pytest.mark.parametrize("change", ["revoked", "expired", "withdrawn", "creator", "paused"])
def test_extension_never_revives_ended_authority(rig, change):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.clock() + 60_000)
    oid = rig.order()
    peer.begin()
    if change == "revoked":
        rig.revoke()
    elif change == "expired":
        rig.clock.advance(60_000)
    elif change == "withdrawn":
        peer.call("withdraw")
    elif change == "paused":
        peer.call("pause")
    else:
        orchestration.revoke_grant(rig.store, rig.grant["grant_id"])
    before = rig.latest(oid)
    with pytest.raises(SwarmariumError):
        rig.extend(rig.clock() + 600_000)
    assert rig.latest(oid) == before
    with pytest.raises(SwarmariumError):
        peer.give()


def test_configured_duration_still_binds_across_renewals(rig):
    peer = rig.route("host", max_seconds=90)
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.clock() + 60_000)
    rig.order()
    peer.begin()
    started = rig.clock()
    rig.extend(started + 600_000)
    rig.clock.advance(89_000)
    peer.call("check", ticket=peer.ticket)
    rig.clock.advance(1_000)
    with pytest.raises(SwarmariumError):
        peer.call("check", ticket=peer.ticket)


def test_contributor_consent_is_a_hard_end_for_shared_work(rig):
    consent = rig.clock() + 120_000
    peer = rig.route("host", shared=True, until=consent)
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.clock() + 60_000)
    rig.extend(consent)
    refused("LEASE_CEILING", rig.extend, consent + 1)


# C5 ------------------------------------------------------------------------------------------------


def test_reviewed_revision_runs_under_the_original_order(rig):
    first = rig.route("one")
    oid = rig.order("Draft")
    rig.install(first, selection=rig.select(oid))
    original = first.begin()
    first.give("version one")
    pin = rig.pin(oid)
    rig.review(oid, "REQUEST_CHANGES", "Add the dates.")
    status = rig.creator("work_status", work_order_id=oid)
    assert status["blocker_code"] == "REVISION_REQUIRED"
    cutoff = rig.creator("list_activity", work_order_id=oid)["cutoff"]
    rig.revoke()
    assert rig.startable(oid) == (True, "READY")

    second = rig.route("two")
    for bad in (dict(revision=2), dict(), dict(revision=True)):
        with pytest.raises(SwarmariumError):
            rig.install(second, selection=rig.select(oid, **bad))
    rig.install(second, selection=rig.select(oid, revision=1))
    text = second.begin()
    assert text.startswith(original) and "Add the dates." in text and rig.pin(oid) == pin
    assert second.give("version two")["receipt"]["revision"] == 2
    assert rig.creator("work_status", work_order_id=oid)["evidence"] is None
    seen = rig.evidence(oid)
    assert seen["text"] == "version two" and seen["revision"] == 2
    rig.review(oid)
    final = rig.creator("work_status", work_order_id=oid)
    assert final["status"] == "APPROVED" and final["evidence"] == seen
    snapshot = rig.creator("project_snapshot", work_order_id=oid)
    assert rig.creator("get_evidence", work_order_id=oid, reference=snapshot["evidence_ref"])["evidence"] == seen
    # A cutoff taken before the revision stays valid, and the history shows both launches.
    changes = rig.creator("get_briefing", work_order_id=oid, since=cutoff)["changes"]
    assert [e["revision"] for e in changes if e["kind"] in ("submitted", "reviewed")] == [2, 2]
    assert rig.charges() == [(1, 1), (1, 1)]
    assert rig.startable(oid) == (False, "WORK_UNAVAILABLE")


def test_revision_can_repeat_and_needs_a_current_binding(rig):
    oid = rig.order()
    for number in range(1, 4):
        peer = rig.route(f"host{number}")
        options = {} if number == 1 else {"revision": number - 1}
        rig.install(peer, selection=rig.select(oid, **options))
        peer.begin()
        assert peer.give(f"v{number}")["receipt"]["revision"] == number
        rig.review(oid, "REQUEST_CHANGES", f"note {number}")
        rig.revoke()
    peer = rig.route("last")
    creator_access.withdraw(rig.store, work_order_id=oid, grant_id=rig.grant["grant_id"], expected_generation=1)
    with pytest.raises(SwarmariumError):
        rig.install(peer, selection=rig.select(oid, revision=3))
    assert rig.charges() == [(1, 1)] * 3


# 14 under one standing consent ----------------------------------------------------------------------


def launches(rig, oid):
    with rig.store._transaction() as conn:
        return ledger.history(conn, oid)


def reviewed(rig, peer, notes="Fix it."):
    """One ordinary order, delivered and sent back by the independent reviewer."""
    oid = rig.order()
    peer.begin()
    peer.give("one")
    rig.review(oid, "REQUEST_CHANGES", notes)
    return oid


def test_shared_standing_consent_covers_the_revision(rig):
    peer = rig.route("host", shared=True, max_requests=2)
    rig.install(peer, ordinary_intake=True)
    oid = reviewed(rig, peer, "Add the dates.")
    first, second = launches(rig, oid)
    assert second["state"] == "approved" and second["grant_id"] == first["grant_id"]
    assert second["supervised"]["route"] == first["supervised"]["route"]
    text = peer.begin()
    assert text.startswith(first["supervised"]["input"]) and "Add the dates." in text
    foreign = dict(peer.context, project_id="elsewhere")
    refused("PROJECT_BOUNDARY", own.project_guard, peer.context,
            dict(context=peer.context, action="delegate",
                 children=[dict(context=foreign, action="tool", children=[])]))
    assert peer.give("two")["receipt"]["revision"] == 2
    rig.review(oid)
    assert rig.creator("work_status", work_order_id=oid)["evidence"]["text"] == "two"
    assert rig.charges() == [(1, 1), (1, 1)]
    with rig.store._transaction() as conn:
        for table, count in (("peer_consent", 1), ("participant_bindings", 1), ("standing_rules", 1)):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (count,)


@pytest.mark.parametrize("change,code", [
    ("exhausted", "POLICY_EXHAUSTED"), ("budget", "PROJECT_EXHAUSTED"), ("withdraw", "WITHDRAWN"),
    ("pause", "WITHDRAWN"), ("revoked", "POLICY_REVOKED"), ("expired", "POLICY_EXPIRED"),
    ("superseded", "POLICY_SUPERSEDED"), ("creator", "UNAUTHORIZED"), ("unbound", "NOT_FOUND"),
])
def test_blocked_revision_keeps_the_review_and_shows_why(rig, change, code):
    peer = rig.route("host", max_requests=1 if change == "exhausted" else 5)
    rig.install(peer, ordinary_intake=True, expires_at_ms=rig.clock() + 60_000)
    oid = rig.order()
    peer.begin()
    peer.give("one")
    if change == "budget":
        budgets.configure(rig.store, "requests", 1)
    elif change in ("withdraw", "pause"):
        peer.call(change)
    elif change == "revoked":
        rig.revoke()
    elif change == "expired":
        rig.clock.advance(60_000)
    elif change == "superseded":
        rig.revoke()
        rig.install(rig.route("next"), ordinary_intake=True)
    elif change == "creator":
        orchestration.revoke_grant(rig.store, rig.grant["grant_id"])
    elif change == "unbound":
        creator_access.withdraw(rig.store, work_order_id=oid, grant_id=rig.grant["grant_id"], expected_generation=1)
    rig.review(oid, "REQUEST_CHANGES", "Fix it.")
    assert rig.wo(oid).status == "CHANGES_REQUESTED" and rig.charges() == [(1, 1)]
    (row,) = launches(rig, oid)
    assert row["revision_blocked"] == code and rig.startable(oid) == (True, "READY")
    if change not in ("creator", "unbound"):
        status = rig.creator("work_status", work_order_id=oid)
        assert status["blocker_code"] == "REVISION_REQUIRED"
        assert status["execution"]["revision_blocked"] == code


def test_offline_revision_waits_for_the_next_check_in(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    peer.give("one")
    rig.clock.advance(400_000)
    rig.store.owner_witness = None  # The reviewer's own process has no host witness either.
    rig.review(oid, "REQUEST_CHANGES")
    assert launches(rig, oid)[1]["evaluation"]["decision"] == "waiting" and rig.charges() == [(1, 1)]
    rig.store.owner_witness = attest
    peer.begin()
    assert peer.give("two")["receipt"]["revision"] == 2


def test_replayed_review_attaches_nothing_more(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.begin()
    peer.give("one")
    args = dict(expected_version=3, submission_revision=1, artifact_sha256=supervised._sha("one"),
                verdict="REQUEST_CHANGES", notes="again", idempotency_key="review")
    first = rig.store.review_work_order(rig.actors["reviewer"], oid, **args)
    again = rig.store.review_work_order(rig.actors["reviewer"], oid, **args)
    assert again.replayed and again.body == first.body and len(launches(rig, oid)) == 2
    peer.begin()
    peer.give("two")
    rig.store.review_work_order(rig.actors["reviewer"], oid, **args)
    assert len(launches(rig, oid)) == 2 and rig.charges() == [(1, 1), (1, 1)]


def test_exact_selection_is_never_revised_automatically(rig):
    peer = rig.route("host")
    oid = rig.order()
    rig.install(peer, selection=rig.select(oid))
    peer.begin()
    peer.give("one")
    rig.review(oid, "REQUEST_CHANGES")
    (row,) = launches(rig, oid)
    assert "revision_blocked" not in row and rig.startable(oid) == (True, "READY")


def test_order_created_after_a_withdrawal_does_not_wait_forever(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    peer.call("withdraw")
    evaluation = rig.latest(rig.order())["evaluation"]
    assert (evaluation["decision"], evaluation["reason"]) == ("exception", "WITHDRAWN")


# C6 ------------------------------------------------------------------------------------------------


def manual(rig, oid):
    return rig.creator("request_worker", work_order_id=oid, expected_version=rig.wo(oid).version,
                       builder_id="someone", model="any", idempotency_key="m" + oid)["launch_id"]


@pytest.mark.parametrize("ending", ["expired", "declined", "cancelled"])
def test_never_started_manual_launch_strands_nothing(rig, ending):
    oid = rig.order()
    lid = manual(rig, oid)
    assert rig.startable(oid) == (False, "LAUNCH_PENDING")
    peer = rig.route("host")
    refused("LAUNCH_PENDING", rig.install, peer, selection=rig.select(oid))
    if ending == "expired":
        with rig.store._transaction(write=True) as conn:
            row = ledger._get(conn, lid)
            row["expires_at_ms"] = rig.clock()
            ledger._put(conn, row)
    elif ending == "cancelled":
        rig.creator("cancel_launch", launch_id=lid, idempotency_key="stop")
    else:
        orchestration.decide_launch(rig.store, lid, rig.latest(oid)["digest"], approve=False)
    assert rig.startable(oid) == (True, "READY")
    assert rig.creator("project_snapshot", work_order_id=oid)["reason"] == "NOT_DISPATCHED"
    fresh = orchestration.issue_orchestrator(rig.store, "creator", allow_launch=True, ttl_seconds=3000)
    creator_access.rotate(rig.store, work_order_id=oid, grant_id=rig.grant["grant_id"], expected_generation=1,
                          replacement_grant_id=fresh["grant_id"])
    rig.grant = fresh
    rig.install(peer, selection=rig.select(oid))
    peer.begin()
    peer.give()
    with rig.store._transaction() as conn:
        assert [r["state"] for r in ledger.history(conn, oid)] == [ending, "closed"]
    assert rig.creator("work_status", work_order_id=oid)["blocker_code"] == "REVIEW_REQUIRED"
    assert rig.charges() == [(1, 1)]


def race(count, call):
    barrier = threading.Barrier(count)

    def run(index):
        barrier.wait()
        try:
            return call(index)
        except SwarmariumError as exc:
            return exc

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count)))


def test_racing_pickups_admit_one_execution(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    peer.call("listen")
    stores = [SqliteStore(rig.db, init_schema=False, clock_fn=rig.clock) for _ in range(6)]
    for s in stores:
        s.owner_witness = attest

    def poll(i):
        return orchestration.scoped_call(stores[i], peer.key, "peer",
                                         dict(action="poll", scope=hash_request(peer.me)))

    results = race(6, poll)
    assert {json.dumps(r, sort_keys=True) for r in results} == {json.dumps(results[0], sort_keys=True)}
    assert len({r["ticket"]["attempt"] for r in results}) == 1 and rig.charges() == [(1, None)]

    def install_again(i):
        return standing.install(
            stores[i], rig.devices["dispatcher"], project_id=PROJECT, expected_revision=1,
            creator_grant_id=rig.grant["grant_id"], workspace=peer.me["workspace"], task=own.TASK,
            expires_at_ms=rig.horizon, selection=rig.select(oid))

    assert all(isinstance(r, SwarmariumError) for r in race(6, install_again))
    assert rig.startable(oid) == (False, "ALREADY_STARTED")
    for s in stores:
        s.close()


def test_racing_selection_and_manual_request_leave_one_live_launch(rig):
    peer = rig.route("host")
    oid = rig.order()
    selection = rig.select(oid)
    other = SqliteStore(rig.db, init_schema=False, clock_fn=rig.clock)
    other.owner_witness = attest

    def go(i):
        if i:
            return rig.install(peer, selection=selection)
        return orchestration.scoped_call(other, rig.grant["token"], "request_worker", dict(
            work_order_id=oid, expected_version=1, builder_id="someone", model="any", idempotency_key="race"))

    results = race(2, go)
    assert sum(isinstance(r, SwarmariumError) for r in results) == 1, results
    with rig.store._transaction() as conn:
        assert conn.execute("SELECT count(*) FROM launches WHERE unresolved=1").fetchone() == (1,)
    other.close()


# C7, C12, C13 --------------------------------------------------------------------------------------


@contextmanager
def uncertain(rig, reason="ROUTE_REPLACED", **route):
    """A was sent, its transport was lost, and its route is retired. B then runs on a new route."""
    a = rig.route("one", **route)
    oid = rig.order("A")
    rig.install(a, selection=rig.select(oid))
    a.begin()
    if reason:
        rig.revoke(reason=reason)
    row = rig.latest(oid)
    a.result = dict(text="exact answer", receipt=receipt_for(a.context, "exact answer"))
    a.recover = lambda **changed: ledger.recover(
        rig.store, row["launch_id"], row["attempt_id"], **dict(a.result, **changed))
    yield a, oid


def test_route_replacement_preserves_the_uncertain_attempt(rig):
    with uncertain(rig) as (a, oid):
        before = rig.latest(oid)
        assert rig.startable(oid) == (False, "RECONCILE")
        b = rig.route("two")
        other = rig.order("B")
        rig.install(b, selection=rig.select(other))
        b.begin()
        assert rig.latest(oid) == before and rig.charges() == [(1, None), (1, None)]
        with pytest.raises(SwarmariumError):
            a.give()

        first = a.recover()
        assert first == {"work_order_id": oid, "revision": 1, "artifact_sha256": supervised._sha("exact answer")}
        assert a.recover() == first
        refused("ARTIFACT_MISMATCH", a.recover, text="other", receipt=receipt_for(a.context, "other"))
        assert rig.charges() == [(1, 1), (1, None)]
        with rig.store._transaction() as conn:
            assert conn.execute("SELECT count(*) FROM launches").fetchone() == (2,)
            assert conn.execute("SELECT revoked_ms FROM scoped_grants WHERE grant_id=?",
                                (a.me["window"],)).fetchone()[0]
        assert b.give("b")["state"] == "closed"
        assert rig.evidence(oid)["text"] == "exact answer"
        rig.review(oid)
        assert rig.creator("work_status", work_order_id=oid)["evidence"]["text"] == "exact answer"
        kinds = [e["kind"] for e in rig.creator("list_activity", work_order_id=oid)["events"]]
        assert kinds.count("submitted") == kinds.count("settled") == kinds.count("recovered") == 1


def test_route_replacement_works_while_a_result_awaits_review(rig):
    a = rig.route("one")
    oid = rig.order()
    rig.install(a, selection=rig.select(oid))
    a.begin()
    a.give()
    refused("POLICY_ACTIVE", rig.route, "early")
    rig.revoke()
    rig.route("two")
    rig.review(oid)
    assert rig.creator("work_status", work_order_id=oid)["evidence"]["text"] == "answer"


def test_active_peer_cannot_be_replaced(rig):
    a = rig.route("one")
    assert refused("PEER_ACTIVE", rig.route, "two")
    a.call("withdraw")


def test_expired_claim_can_be_recovered_until_someone_claims_again(rig):
    with uncertain(rig) as (a, oid):
        rig.clock.advance(1_990_000)
        assert rig.wo(oid).lease_expires_at_ms <= rig.horizon
        rig.clock.advance(20_000)
        assert rig.wo(oid).lease_expires_at_ms < rig.clock()
        assert a.recover()["revision"] == 1


@pytest.mark.parametrize("reason,code", [
    ("POLICY_REVOKED", "POLICY_REVOKED"), ("withdraw", "WITHDRAWN"), ("pause", "PAUSED"),
    ("creator_before", "CANCELLED"), ("creator_after", "CANCELLED"), ("owner_after", "CANCELLED"),
    (None, "RUNNING"), ("later_revoke", "POLICY_REVOKED"), ("device", "REVOKED"),
])
def test_recovery_refuses_every_other_ending(rig, reason, code):
    with uncertain(rig, reason=None) as (a, oid):
        lid = rig.latest(oid)["launch_id"]
        cancel = dict(launch_id=lid, idempotency_key="stop")
        if reason in ("withdraw", "pause"):
            a.call(reason)
        elif reason == "creator_before":
            rig.creator("cancel_launch", **cancel)
            rig.revoke(reason="ROUTE_REPLACED")
        elif reason == "POLICY_REVOKED":
            rig.revoke()
        elif reason is not None:
            rig.revoke(reason="ROUTE_REPLACED")
            if reason == "creator_after":
                rig.creator("cancel_launch", **cancel)
            elif reason == "owner_after":
                orchestration.cancel_local(rig.store, lid)
            elif reason == "later_revoke":
                rig.revoke()
            else:
                rig.store.revoke_access(device_id="device-one")
        refused(code, a.recover)
        assert rig.charges() == [(1, None)] and rig.wo(oid).latest_submission_rev == 0


@pytest.mark.parametrize("change", ["input", "claim", "context", "text", "creator", "reviewer", "binding"])
def test_recovery_rechecks_order_receipt_and_authority(rig, change):
    with uncertain(rig) as (a, oid):
        changed = {}
        with rig.store._transaction(write=True) as conn:
            if change == "input":
                conn.execute("UPDATE work_orders SET description='new' WHERE work_order_id=?", (oid,))
            if change == "claim":
                conn.execute("UPDATE work_orders SET version=version+1,fence_token=fence_token+1 "
                             "WHERE work_order_id=?", (oid,))
        if change == "context":
            changed["receipt"] = receipt_for(dict(a.context, attempt="0" * 32), "exact answer")
        elif change == "text":
            changed["text"] = "edited"
        elif change == "creator":
            orchestration.revoke_grant(rig.store, rig.grant["grant_id"])
        elif change == "reviewer":
            rig.store.revoke_access(device_id="device-reviewer")
        elif change == "binding":
            creator_access.withdraw(rig.store, work_order_id=oid, grant_id=rig.grant["grant_id"],
                                    expected_generation=1)
        with pytest.raises(SwarmariumError):
            a.recover(**changed)
        assert rig.charges() == [(1, None)] and not rig.latest(oid).get("submission")


def test_recovery_is_same_owner_only(rig):
    with uncertain(rig, shared=True) as (a, _):
        refused("PROJECT_BOUNDARY", a.recover)


def test_racing_recoveries_settle_once(rig):
    with uncertain(rig) as (a, oid):
        row = rig.latest(oid)
        stores = [SqliteStore(rig.db, init_schema=False, clock_fn=rig.clock) for _ in range(4)]
        results = race(4, lambda i: ledger.recover(stores[i], row["launch_id"], row["attempt_id"], **a.result))
        assert all(r == results[0] for r in results), results
        assert results[0]["revision"] == 1
        assert rig.charges() == [(1, 1)]
        for s in stores:
            s.close()


@pytest.mark.parametrize("cancelled", [False, True])
def test_uncertain_attempt_survives_a_creator_rotation(rig, cancelled):
    with uncertain(rig, reason=None) as (a, oid):
        fresh = orchestration.issue_orchestrator(rig.store, "creator", allow_launch=True)
        refused("ACTIVE_ASSIGNMENT", creator_access.rotate, rig.store, work_order_id=oid,
                grant_id=rig.grant["grant_id"], expected_generation=1, replacement_grant_id=fresh["grant_id"])
        if cancelled:
            rig.creator("cancel_launch", launch_id=rig.latest(oid)["launch_id"], idempotency_key="stop")
            refused("ACTIVE_ASSIGNMENT", creator_access.rotate, rig.store, work_order_id=oid,
                    grant_id=rig.grant["grant_id"], expected_generation=1, replacement_grant_id=fresh["grant_id"])
        rig.revoke(reason="ROUTE_REPLACED")
        before = rig.latest(oid)
        rig.rotate([oid])
        assert rig.latest(oid) == before and rig.startable(oid) == (False, "RECONCILE")
        assert rig.creator("project_snapshot", work_order_id=oid)["waiting_on"] == "controller"
        if cancelled:
            refused("CANCELLED", a.recover)
            assert rig.charges() == [(1, None)]
        else:
            assert a.recover()["revision"] == 1 and rig.charges() == [(1, 1)]
            assert rig.creator("work_status", work_order_id=oid)["blocker_code"] == "REVIEW_REQUIRED"


def test_withdrawn_binding_still_cannot_rotate(rig):
    with uncertain(rig) as (_, oid):
        creator_access.withdraw(rig.store, work_order_id=oid, grant_id=rig.grant["grant_id"], expected_generation=1)
        with pytest.raises(SwarmariumError):
            rig.rotate([oid])


# 16 ------------------------------------------------------------------------------------------------


def test_order_created_while_offline_waits_for_the_next_check_in(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    rig.clock.advance(400_000)  # Far past the presence window and the published session.
    oid = rig.order()
    status = rig.creator("work_status", work_order_id=oid)
    assert status["authorization"]["decision"] == "waiting" and status["authorization"]["next"] == "wait"
    snapshot = rig.creator("project_snapshot", work_order_id=oid)
    assert snapshot["waiting_on"] == "contributor"
    cutoff = snapshot["cutoff"]
    assert not rig.charges()
    peer.begin()
    assert peer.ticket["order"] == oid
    assert rig.creator("list_activity", work_order_id=oid, since=cutoff)["events"]
    assert peer.give()["state"] == "closed" and rig.charges() == [(1, 1)]


def test_a_creator_process_without_the_host_witness_still_queues(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    rig.store.owner_witness = None
    oid = rig.order()
    assert rig.latest(oid)["evaluation"]["reason"] == "NO_PROOF"
    rig.store.owner_witness = attest
    assert peer.call("listen") == {"state": "available"} and rig.latest(oid)["state"] == "approved"


def test_order_before_the_offer_waits_for_consent(rig):
    peer = rig.route("host", offer=False)
    rig.install(peer, ordinary_intake=True)
    oid = rig.order()
    assert rig.latest(oid)["evaluation"]["decision"] == "waiting"
    peer.offer()
    peer.begin()
    assert peer.ticket["order"] == oid


@pytest.mark.parametrize("change", ["policy", "consent", "grant", "input"])
def test_waiting_order_needs_everything_to_be_current(rig, change):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    rig.clock.advance(400_000)
    oid = rig.order()
    if change == "policy":
        rig.revoke()
    elif change == "consent":
        peer.call("withdraw")
    elif change == "grant":
        orchestration.revoke_grant(rig.store, rig.grant["grant_id"])
    else:
        with rig.store._transaction(write=True) as conn:
            conn.execute("UPDATE work_orders SET description='new' WHERE work_order_id=?", (oid,))
    if change in ("policy", "consent"):
        with pytest.raises(SwarmariumError):
            peer.call("listen")
    else:
        assert peer.call("listen") == peer.call("poll") == {"state": "idle"}
    assert rig.latest(oid)["state"] != "approved" and not rig.charges()


# 21 and C9, over real loopback HTTP -----------------------------------------------------------------


class Host:
    def __init__(self, p, answer="done", during=None):
        self.p, self.answer, self.during, self.runs = p, answer, during, []

    def project_binding(self):
        return own.project_binding(self.p)

    def probe(self, p):
        return own.profile(p)

    def run(self, p, context, text, guard, progress, deadline):
        self.runs.append(text)
        guard(dict(context=context, action="read_assignment", children=[]))
        progress()
        if self.during:
            self.during(context, guard)
        guard()
        return self.answer, receipt_for(context, self.answer)


class Flaky:
    """Drops chosen replies after the authority committed them, or answers 503 from the link."""

    def __init__(self, client, plan):
        self.client, self.plan, self.inner = client, dict(plan), client.scoped_call
        client.scoped_call = self.call

    def call(self, op, data):
        kind = self.plan.pop(data.get("action", op), None)
        if kind == "link":
            raise SwarmariumAPIError(503, "DISCONNECTED", "The private link is reconnecting")
        reply = self.inner(op, data)
        if kind == "lost":
            raise SwarmariumAPIError(0, "CONNECTION_ERROR", "fixture")
        return reply


@contextmanager
def worker(tmp_path, monkeypatch, *, shared=False, limits=None):
    for role in ("DEVICE", "WORKER"):
        monkeypatch.setenv(f"SWARMARIUM_{role}_WRAP_FILE", "")
    rig = Rig(tmp_path, clock=False)
    rig.p = profile(rig.installation, rig.horizon, shared=shared, **(limits or {}))
    paths = [(tmp_path / n).resolve() for n in ("state", "keys", "space")]
    with listening(create_server(rig.store, "127.0.0.1", 0, quiet=True)) as port:
        rig.url = f"http://127.0.0.1:{port}"
        invitation = rig.store.create_invitation(member_id="member-host", device_id="device-host", agent_id="host",
                                                 permissions=ROLES["builder"])
        packet = participant.prepare(*paths, rig.url, rig.installation, PROJECT, invitation, task=own.TASK,
                                     agent_profile=rig.p)
        rig.store.decide_device(**packet, approve=True)
        rig.configure("host", packet["peer_binding"])
        rig.worker = participant.Participant(paths[0], paths[1])
        rig.again = lambda: participant.Participant(paths[0], paths[1])
        rig.space = packet["peer_binding"]["workspace"]
        yield rig
    rig.store.close()


def policy(rig, until, **options):
    options.setdefault("ordinary_intake", True)
    with rig.store._transaction() as conn:
        previous = standing._latest(conn)
    rig.revision = (previous["revision"] if previous else 0) + 1
    return standing.install(rig.store, rig.devices["dispatcher"], project_id=PROJECT,
                            expected_revision=rig.revision - 1, creator_grant_id=rig.grant["grant_id"],
                            workspace=rig.space, task=own.TASK, expires_at_ms=until, **options)


def test_two_different_shared_jobs_stay_inside_the_project(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch, shared=True, limits=dict(max_requests=2)) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        orders = [rig.order("first"), rig.order("second")]

        def tools(context, guard):
            inner = dict(context=context, action="tool", children=[])
            guard(dict(context=context, action="delegate", children=[inner]))
            foreign = dict(inner, context=dict(context, project_id="elsewhere"))
            with pytest.raises(SwarmariumError):
                guard(dict(context=context, action="delegate", children=[dict(inner, children=[foreign])]))

        host = Host(rig.p, during=tools)
        assert rig.worker.serve(until, owner_host=host) == "closed"
        assert ["first" in host.runs[0], "second" in host.runs[1]] == [True, True] and len(host.runs) == 2
        assert all(rig.wo(o).status == "SUBMITTED" for o in orders) and rig.charges() == [(1, 1), (1, 1)]


def test_shared_host_with_another_binding_never_starts(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch, shared=True) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        rig.order()
        host = Host(rig.p)
        host.project_binding = lambda: own.project_binding(dict(rig.p, project_id="elsewhere"))
        with pytest.raises(ValueError):
            rig.worker.serve(until, owner_host=host)
        assert host.runs == [] and rig.charges() == []
        with pytest.raises(ValueError):
            rig.again().serve(until, lambda: None, owner_host=Host(rig.p))


@pytest.mark.parametrize("action", ["offer", "listen", "poll", "pickup", "observe", "ack", "start", "check",
                                    "progress", "return", "withdraw"])
@pytest.mark.parametrize("kind", ["lost", "link"])
def test_disconnection_never_repeats_execution_or_charge(tmp_path, monkeypatch, action, kind):
    monkeypatch.setattr(participant.time, "sleep", lambda _: None)
    with worker(tmp_path, monkeypatch, limits=dict(max_requests=1)) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        oid = rig.order()
        flaky = Flaky(rig.worker.client, {action: kind})
        host = Host(rig.p)
        assert rig.worker.serve(until, owner_host=host) == "closed"
        assert not flaky.plan and len(host.runs) == 1
        assert rig.charges() == [(1, 1)] and rig.wo(oid).latest_submission_rev == 1


@pytest.mark.parametrize("status", [401, 403])
def test_refusal_is_not_retried(tmp_path, monkeypatch, status):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        calls = []

        def refuse(op, data):
            calls.append(op)
            raise SwarmariumAPIError(status, "REVOKED", "no")

        rig.worker.client.scoped_call = refuse
        with pytest.raises(SwarmariumAPIError) as err:
            rig.worker.serve(until, owner_host=Host(rig.p))
        assert not err.value.disconnected and calls == ["me"]


def test_start_reply_is_repeated_only_before_execution(rig):
    peer = rig.route("host")
    rig.install(peer, ordinary_intake=True)
    rig.order()
    peer.call("listen")
    ticket = peer.call("poll")["ticket"]
    at = dict(ticket=ticket, delivery=peer.call("pickup", ticket=ticket)["messages"][0]["message_id"])
    peer.call("observe", **at)
    peer.call("ack", **at)
    assert peer.call("start", **at) == peer.call("start", **at)
    peer.call("check", ticket=ticket)
    with pytest.raises(SwarmariumError):
        peer.call("start", **at)
    assert rig.charges() == [(1, None)]


def test_large_result_is_returned_in_parts_through_the_default_gateway(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch, limits=dict(max_requests=1)) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        oid = rig.order()
        answer = "長🌱\"\\\n\x01" * 300_000
        assert len(answer.encode()) > 3 * MAX_REQUEST_BODY_BYTES
        Flaky(rig.worker.client, {"return": "lost", "part": "lost"})
        host = Host(rig.p, answer)
        assert rig.worker.serve(until, owner_host=host) == "closed"
        assert rig.evidence(oid)["text"] == answer and len(host.runs) == 1 and rig.charges() == [(1, 1)]
        with rig.store._transaction() as conn:
            assert conn.execute("SELECT count(*) FROM peer_parts").fetchone() == (0,)


def test_oversized_request_explains_the_transport_ceiling(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        client = SwarmariumClient(rig.url, rig.grant["token"])
        with pytest.raises(SwarmariumAPIError) as err:
            client.scoped_call("create_work_order", dict(title="x", description="x" * MAX_REQUEST_BODY_BYTES,
                                                         idempotency_key="big"))
        assert str(MAX_REQUEST_BODY_BYTES) in err.value.message


def test_late_authority_loss_keeps_the_finished_answer(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        oid = rig.order()
        host = Host(rig.p)
        run = host.run

        def revoked_after(*args):
            result = run(*args)
            rig.revoke(reason="ROUTE_REPLACED")
            return result

        host.run = revoked_after
        with pytest.raises(SwarmariumAPIError):
            rig.worker.serve(until, owner_host=host)
        journal = json.loads(rig.worker.journal.read_text())
        assert journal["stage"] == "return" and journal["text"] == "done"
        assert rig.wo(oid).latest_submission_rev == 0 and rig.charges() == [(1, None)]
        row = rig.latest(oid)
        ledger.recover(rig.store, row["launch_id"], row["attempt_id"], text=journal["text"],
                       receipt=journal["provider_receipt"])
        assert rig.evidence(oid)["text"] == "done" and rig.charges() == [(1, 1)]


def test_rerouted_answer_stays_in_the_participant_journal(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        oid = rig.order()
        host = Host(rig.p)
        run = host.run

        def rerouted(*args):
            text, receipt = run(*args)
            return text, dict(receipt, settings=dict(model="other", reasoning_effort="low"))

        host.run = rerouted
        assert rig.worker.serve(until, owner_host=host) == "held"
        for _ in range(2):
            journal = json.loads(rig.worker.journal.read_text())
            assert journal["held"] == "MODEL_REROUTED" and journal["text"] == "done"
            assert rig.again().serve(until, owner_host=host) == "held"
        assert len(host.runs) == 1 and rig.charges() == [(1, None)] and rig.wo(oid).latest_submission_rev == 0


def test_participant_renews_while_a_long_turn_runs(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch, limits=dict(max_requests=1)) as rig:
        first = rig.store._now_ms() + 3_000
        renewed = []

        def renew():
            until = rig.store._now_ms() + 3_000
            renewed.append(rig.extend(until)["expires_at_ms"])
            return until

        def slow(context, guard):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                guard()
                time.sleep(0.05)

        host = Host(rig.p, during=slow)

        class Late(participant.Participant):
            def call(self, op, **fields):
                reply = super().call(op, **fields)
                if op == "offer":  # As the installed listener does: consent first, then the policy.
                    policy(rig, first)
                    rig.oid = rig.order()
                return reply

        rig.worker.__class__ = Late
        assert rig.worker.serve(first, renew, owner_host=host) == "closed"
        assert len(renewed) >= 2 and len(host.runs) == 1
        assert rig.wo(rig.oid).status == "SUBMITTED" and rig.charges() == [(1, 1)]


def test_refused_renewal_ends_on_time(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 1_500
        asked = []
        assert rig.worker.serve(until, lambda: asked.append(1), owner_host=Host(rig.p)) == "expired"
        assert asked and rig.store._now_ms() >= until


@pytest.mark.parametrize("ahead,settles", [(0.02, True), (3_600, False)])
def test_lease_ends_on_both_clocks_without_more_work(tmp_path, monkeypatch, ahead, settles):
    """The monotonic clock ends first: by coarse steps, or because the wall clock was set back."""
    with worker(tmp_path, monkeypatch) as rig:
        base, jump, late, asked = time.time_ns() - time.perf_counter_ns(), [0], [], []
        call = rig.worker.client.scoped_call

        def monotonic():
            return time.perf_counter() + jump[0]

        def sleep(seconds):
            if asked and not jump[0]:
                jump[0] = ahead
                seconds = max(0, seconds - ahead)
            time.sleep(seconds)

        def recorded(*args):
            if monotonic() >= rig.worker.deadline:
                late.append(args)
            return call(*args)

        monkeypatch.setattr(rig.worker.client, "scoped_call", recorded)
        monkeypatch.setattr(participant, "time", SimpleNamespace(
            time_ns=lambda: base + time.perf_counter_ns(), monotonic=monotonic, sleep=sleep,
            get_clock_info=lambda name: SimpleNamespace(resolution=1 / 64)))
        until = participant.now() + (1_500 if settles else 6_000)
        assert rig.worker.serve(until, lambda: asked.append(1), owner_host=Host(rig.p)) == "expired"
        assert asked and not late and (participant.now() >= until) == settles
        with pytest.raises(ValueError):
            rig.worker.call("listen")


def test_coarse_clock_does_not_start_another_round_at_the_end(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        base, lag, rounds, step = time.time_ns() - time.perf_counter_ns(), [0], [], rig.worker.step

        def sleep(seconds):
            time.sleep(seconds)
            if time.perf_counter() >= rig.worker.deadline:
                lag[0] = 0.01  # Both clocks still show the step before the end.

        monkeypatch.setattr(rig.worker, "step", lambda: rounds.append(lag[0]) or step())
        monkeypatch.setattr(participant, "time", SimpleNamespace(
            time_ns=lambda: base + time.perf_counter_ns() - int(lag[0] * 1e9),
            monotonic=lambda: time.perf_counter() - lag[0], sleep=sleep,
            get_clock_info=lambda name: SimpleNamespace(resolution=1 / 64)))
        until = participant.now() + 1_500
        assert rig.worker.serve(until, owner_host=Host(rig.p)) == "expired"
        assert lag[0] and participant.now() >= until and rounds and not any(rounds)


class BusyHost(Host):
    """Like the named-thread adapter: busy is raised before anything is sent."""

    def __init__(self, p, busy, on_busy=lambda: None, fault=None):
        super().__init__(p)
        self.busy, self.on_busy, self.fault, self.requests = busy, on_busy, fault, []

    def run(self, p, context, text, guard, progress, deadline):
        self.requests.append(context["request"])
        if self.busy:
            self.busy -= 1
            self.on_busy()
            raise ConflictError("WRITER_BUSY", "busy")
        if self.fault:
            self.runs.append(text)
            raise self.fault
        return super().run(p, context, text, guard, progress, deadline)


def test_busy_thread_is_waited_for_and_gets_one_turn(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch, limits=dict(max_requests=1)) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        rig.order()
        host = BusyHost(rig.p, 2)
        assert rig.worker.serve(until, owner_host=host) == "closed"
        assert len(host.runs) == 1 and len(host.requests) == 3 and len(set(host.requests)) == 1
        assert rig.charges() == [(1, 1)]


@pytest.mark.parametrize("ending", ["lease", "stop", "revoked"])
def test_waiting_for_a_busy_thread_ends_with_its_authority(tmp_path, monkeypatch, ending):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + (2_500 if ending == "lease" else 60_000)
        policy(rig, until)
        rig.order()

        def change():
            if ending == "stop":
                rig.worker.stopped = True
            elif ending == "revoked" and len(host.requests) == 1:
                rig.revoke()

        host = BusyHost(rig.p, 1000, change)
        with pytest.raises((ValueError, SwarmariumAPIError)):
            rig.worker.serve(until, owner_host=host)
        assert host.runs == [] and (ending == "lease" or len(host.requests) == 1)


def test_reconciliation_waits_for_the_original_turn(tmp_path, monkeypatch):
    class Thread(BusyHost, ConfiguredThread):
        def reconcile(self, p, context, guard, deadline):
            self.reads = getattr(self, "reads", 0) + 1
            if self.reads < 3:
                raise ConflictError("TURN_IN_PROGRESS" if self.reads == 1 else "WRITER_BUSY", "later")
            return self.answer, receipt_for(context, self.answer)

    with worker(tmp_path, monkeypatch, limits=dict(max_requests=1)) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        rig.order()
        host = Thread(rig.p, 0, fault=TimeoutError())
        with pytest.raises(TimeoutError):
            rig.worker.serve(until, owner_host=host)
        assert rig.again().serve(until, owner_host=host) == "closed"
        assert host.reads == 3 and len(host.runs) == 1 and rig.charges() == [(1, 1)]


class Switched(Connection):
    """The named-thread script, whose owner can pick another model or account between two connections."""

    model, account, reachable = "owner-model", True, True

    def rpc(self, method, **params):
        if params.get("includeTurns") and not self.reachable:
            raise Hold("disconnected")
        reply = super().rpc(method, **params)
        if method == "thread/read":
            reply["thread"]["model"] = self.model
        return reply

    def adapter(self, p, binding=None):
        self.pinned = p["context_sha256"]

        class Thread(ConfiguredThread):
            def project_binding(self):
                return binding

            def _environment(self, profile):
                if own.scope(profile) == "owner":
                    return super()._environment(profile)
                assert own.project_binding(profile) == binding

        return Thread(self, thread_id=self.thread, observations=lambda *_: [],
                      verify=lambda *seen: self.account and self.verify(*seen))


@contextmanager
def sent_and_disconnected(tmp_path, monkeypatch, shared):
    """The turn finished on the host, but neither its reply nor its history could be read."""
    with worker(tmp_path, monkeypatch, shared=shared, limits=dict(max_requests=1)) as rig:
        rig.until = rig.store._now_ms() + 60_000
        policy(rig, rig.until)
        rig.oid = rig.order()
        rig.thread = Switched()
        rig.thread.fault, rig.thread.reachable = "lost_after", False
        rig.binding = own.project_binding(rig.p) if shared else None
        with pytest.raises(Hold):
            rig.worker.serve(rig.until, owner_host=rig.thread.adapter(rig.p, rig.binding))
        assert json.loads(rig.worker.journal.read_text())["stage"] == "reconciling"
        rig.thread.reachable = True
        yield rig
        assert len(rig.thread.messages) == 1


@pytest.mark.parametrize("shared", [False, True])
def test_sent_turn_is_read_back_after_a_model_switch(tmp_path, monkeypatch, shared):
    with sent_and_disconnected(tmp_path, monkeypatch, shared) as rig:
        rig.thread.model = "another-model"
        assert rig.again().serve(rig.until, owner_host=rig.thread.adapter(rig.p, rig.binding)) == "closed"
        assert rig.wo(rig.oid).status == "SUBMITTED" and rig.charges() == [(1, 1)]


@pytest.mark.parametrize("wrong", ["account", "binding", "host"])
def test_readback_still_proves_owner_and_project(tmp_path, monkeypatch, wrong):
    with sent_and_disconnected(tmp_path, monkeypatch, wrong == "binding") as rig:
        rig.thread.account = wrong != "account"
        if wrong == "binding":
            rig.binding = dict(rig.binding, project_id="elsewhere")
        host = None if wrong == "host" else rig.thread.adapter(rig.p, rig.binding)
        with pytest.raises((ValueError, SwarmariumError)):
            rig.again().serve(rig.until, owner_host=host)
        assert rig.wo(rig.oid).latest_submission_rev == 0 and rig.charges() == [(1, None)]


def test_new_order_on_another_model_is_refused_before_any_send(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        rig.order()
        thread = Switched()
        thread.model = "another-model"
        with pytest.raises(SwarmariumError) as err:
            rig.worker.serve(until, owner_host=thread.adapter(rig.p))
        assert err.value.code == "HOST_CONTROL_UNPROVEN"
        assert thread.messages == [] and rig.charges() == []


def test_timeout_after_the_send_is_never_resent(tmp_path, monkeypatch):
    with worker(tmp_path, monkeypatch) as rig:
        until = rig.store._now_ms() + 60_000
        policy(rig, until)
        rig.order()
        host = BusyHost(rig.p, 1, fault=TimeoutError())
        with pytest.raises(TimeoutError):
            rig.worker.serve(until, owner_host=host)
        assert len(host.runs) == 1 and rig.charges() == [(1, None)]
        assert rig.again().serve(until, owner_host=host) == "held" and len(host.runs) == 1


# Finding 18, HTTP gate only -------------------------------------------------------------------------


@pytest.mark.parametrize("who,status,code", [
    ("reviewer", 400, "BAD_REQUEST"), ("nobody", 400, "BAD_REQUEST"), ("revoked", 400, "BAD_REQUEST"),
])
def test_checkpoint_frame_stays_small_without_submit_access(tmp_path, who, status, code):
    rig = Rig(tmp_path, clock=False)
    rig.seed("builder", ROLES["builder"])
    token = rig.actors.get(who, "x" * 43)
    if who == "revoked":
        token = rig.actors["builder"]
        rig.store.revoke_access(device_id="device-builder")
    with listening(create_server(rig.store, "127.0.0.1", 0, quiet=True)) as port:
        client = SwarmariumClient(f"http://127.0.0.1:{port}", token)
        big = {"data": "x" * MAX_REQUEST_BODY_BYTES}
        with pytest.raises(SwarmariumAPIError) as err:
            client.publish_checkpoint("wo-" + "0" * 32, expected_version=1, fence_token=1, manifest=big)
        assert (err.value.status_code, err.value.code) == (status, code)
        assert str(MAX_REQUEST_BODY_BYTES) in err.value.message
        with pytest.raises(SwarmariumAPIError) as small:
            client.publish_checkpoint("wo-" + "0" * 32, expected_version=1, fence_token=1, manifest={})
        assert small.value.status_code == (403 if who == "reviewer" else 401)
    rig.store.close()
