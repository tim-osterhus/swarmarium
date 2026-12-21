"""Step 4 admission checks with local observations and real enrollment and lease state."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarmarium import budgets, peer_secrets
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.enrollment_cli import open_new_private_file
from swarmarium.http_api import create_server
from swarmarium.models import (
    AuthenticationError, AuthorizationError, ConflictError, NotFoundError, ValidationError,
)
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock, run_cli_json
from tests.test_enrollment import pair


def enroll(store, agent, member="alice"):
    invite = store.create_invitation(
        device_id="device-" + agent, agent_id=agent, member_id=member,
        permissions=["work:read", "work:create", "work:claim"],
    )
    return pair(store, invite)[:2]


def profile(now, **options):
    return {
        "pool": "group1", "unit": "tokens", "agents": ["a", "b"], "models": ["primary", "fallback"],
        "parallel": 2, "reset_at_ms": now + 5000, "expires_at_ms": now + 5000,
        "limit": 500, "used": 410, "reserved": 30, "share": 50, "source": "owner",
        "observed_at_ms": now, "time_zone": "Pacific/Honolulu",
    } | options


def claim(store, worker, offer, op="op1", amount=50):
    oid = store.create_work_order(worker, title="Run one check").body["work_order"]["work_order_id"]
    store.claim_work_order(worker, oid, expected_version=1, lease_seconds=30)
    return {
        "operation_id": op, "work_order_id": oid, "expected_version": 2, "fence_token": 1,
        "pool": offer["pool"], "reset_at_ms": offer["reset_at_ms"], "unit": "tokens",
        "model": "primary", "amount": amount,
    }


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        installation = store.initialize_project("owner", "project")["installation_id"]
        budgets.configure(store, "tokens", 100)
        key, worker = enroll(store, "a")
        offer = budgets.contribution(profile(clock()), clock())
        offer["installation_id"] = installation
        budgets.device_action(store, key, "offer", offer)
        yield store, clock, key, worker, offer


def window(offer):
    return {k: offer[k] for k in ("installation_id", "pool", "reset_at_ms")}


def settle(store, key, offer, actual, op="op1"):
    return budgets.device_action(store, key, "settle", {
        "installation_id": offer["installation_id"], "operation_id": op, "actual": actual,
    })


def test_private_profile_limits_and_redaction():
    now = FakeClock()()
    data = profile(now, share=100)
    shared = budgets.contribution(data, now)
    assert shared["capacity"] == 60
    assert set(shared) == {"capacity", "pool", "unit", "agents", "models", "parallel", "reset_at_ms", "expires_at_ms"}
    assert budgets.contribution(data | {"used": 500}, now)["capacity"] == 0
    for invalid in [
        {"used": True}, {"limit": None}, {"reserved": -1}, {"source": "estimate"}, {"source": "unknown"},
        {"observed_at_ms": now + 1}, {"expires_at_ms": now}, {"models": []}, {"models": ["bad\n"]},
        {"access_token": "private"}, {"share": 1 << 53}, {"reset_at_ms": now}, {"agents": [None]},
    ]:
        with pytest.raises(ValidationError) as exc:
            budgets.contribution(data | invalid, now)
        assert "private" not in str(exc.value)


def test_two_members_separate_windows_and_project_cap(project):
    store, clock, key, worker, offer = project
    second_key, second = enroll(store, "c", "bob")
    later = offer | {"capacity": 80, "agents": ["c"], "reset_at_ms": clock() + 10000, "expires_at_ms": clock() + 10000}
    budgets.device_action(store, second_key, "offer", later)
    first = claim(store, worker, offer)
    budgets.reserve(store, worker, first)
    settle(store, key, offer, 50)
    assert budgets.device_action(store, key, "offer", offer)["replayed"]
    with pytest.raises(ConflictError) as exc:
        budgets.reserve(store, worker, first | {"operation_id": "op2", "amount": 1})
    assert exc.value.code == "CONTRIBUTION_EXHAUSTED"
    request = claim(store, second, later, "op3", 51)
    with pytest.raises(ConflictError) as exc:
        budgets.reserve(store, second, request)
    assert exc.value.code == "PROJECT_EXHAUSTED"
    budgets.reserve(store, second, request | {"amount": 30})
    prior = budgets.device_action(store, second_key, "status", window(later))
    assert prior == {"used": 0, "reserved": 30, "remaining": 50, "active": True}
    renewal = later | {"agents": ["a"], "capacity": 20}
    with pytest.raises(ConflictError):
        budgets.device_action(store, key, "offer", renewal)
    clock.advance(5000)
    with pytest.raises(ConflictError):
        budgets.reserve(store, worker, first)
    budgets.device_action(store, key, "offer", renewal)
    budgets.reserve(store, worker, first | {"operation_id": "op4", "reset_at_ms": renewal["reset_at_ms"], "amount": 20})
    assert budgets.device_action(store, key, "status", window(offer))["used"] == 50
    assert budgets.device_action(store, second_key, "status", window(later)) == prior
    assert budgets.configure(store, "tokens", 100) == {"unit": "tokens", "limit": 100, "used": 50, "reserved": 50}


@pytest.mark.parametrize("shared", [True, False], ids=["shared-pool", "project-cap"])
def test_race_across_devices_and_models(project, shared):
    store, clock, _, worker, offer = project
    key, other = enroll(store, "b", "alice" if shared else "bob")
    if not shared:
        budgets.device_action(store, key, "offer", offer)
        budgets.configure(store, "tokens", 50)
    one = claim(store, worker, offer)
    two = claim(store, other, offer, "op2") | {"model": "fallback"}
    barrier = threading.Barrier(2)

    def compete(job):
        with SqliteStore(store.path, clock_fn=clock) as db:
            barrier.wait(timeout=5)
            try:
                return budgets.reserve(db, *job)["state"]
            except ConflictError as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, [(worker, one), (other, two)]))
    assert sorted(results) == ["CONTRIBUTION_EXHAUSTED" if shared else "PROJECT_EXHAUSTED", "held"]
    assert budgets.configure(store, "tokens", 50)["reserved"] == 50


def test_uncertain_replay_cancel_and_overage(project):
    store, clock, key, worker, offer = project
    request = claim(store, worker, offer, amount=20)
    assert budgets.reserve(store, worker, request)["replayed"] is False
    with SqliteStore(store.path, clock_fn=clock) as reopened:
        assert budgets.reserve(reopened, worker, request) == {"unit": "tokens", "state": "held", "replayed": True}
        with pytest.raises(ConflictError):
            budgets.reserve(reopened, worker, request | {"model": "fallback"})
    budgets.reserve(store, worker, request | {"operation_id": "op2"})
    with pytest.raises(ConflictError) as error:
        budgets.reserve(store, worker, request | {"operation_id": "op3", "amount": 1})
    assert error.value.code == "CONCURRENCY_LIMIT"
    assert settle(store, key, offer, 0)["replayed"] is False
    assert settle(store, key, offer, 0)["replayed"] is True
    with pytest.raises(ConflictError):
        settle(store, key, offer, 1)
    assert budgets.reserve(store, worker, request)["state"] == "settled"
    settle(store, key, offer, 63, "op2")
    assert budgets.device_action(store, key, "status", window(offer)) == {
        "active": True, "used": 63, "reserved": 0, "remaining": 0,
    }
    with pytest.raises(ConflictError):
        budgets.reserve(store, worker, request | {"operation_id": "op3", "amount": 1})


def test_consent_and_revocation(project):
    store, _, key, worker, offer = project
    other_key, other = enroll(store, "b")
    outsider_key, outsider = enroll(store, "c", "bob")
    request = claim(store, other, offer)
    with pytest.raises(AuthenticationError):
        budgets.device_action(store, worker, "offer", offer)
    with pytest.raises(AuthenticationError):
        budgets.device_action(store, key, "offer", offer | {"installation_id": "wrong"})
    for device in (other_key, outsider_key):
        with pytest.raises(NotFoundError):
            budgets.device_action(store, device, "status", window(offer))
    with pytest.raises(AuthorizationError):
        budgets.reserve(store, outsider, claim(store, outsider, offer))
    with pytest.raises(AuthorizationError):
        budgets.reserve(store, other, request | {"model": "unapproved"})
    with pytest.raises(AuthorizationError):
        budgets.reserve(store, worker, request)
    with pytest.raises(ConflictError):
        budgets.reserve(store, other, request | {"fence_token": 2})
    for change in ({"amount": True}, {"member_id": "alice"}, {"amount": 0}):
        with pytest.raises(ValidationError):
            budgets.reserve(store, other, request | change)
    budgets.reserve(store, other, request)
    with pytest.raises(NotFoundError):
        settle(store, other_key, offer, 0)
    store.revoke_access(device_id="device-a")
    with pytest.raises(AuthorizationError):
        budgets.reserve(store, other, request)
    with pytest.raises(AuthenticationError):
        settle(store, key, offer, 0)
    assert budgets.configure(store, "tokens", 100)["reserved"] == 50


def test_lease_transfer_never_reissues_lost_operation(project):
    store, clock, key, worker, offer = project
    other_key, other = enroll(store, "b", "bob")
    later = offer | {"reset_at_ms": clock() + 60000, "expires_at_ms": clock() + 60000}
    budgets.device_action(store, other_key, "offer", later)
    request = claim(store, worker, offer)
    budgets.reserve(store, worker, request)
    clock.advance(30000)
    with pytest.raises(ConflictError) as exc:
        budgets.reserve(store, worker, request)
    assert exc.value.code == "LEASE_EXPIRED"
    store.claim_work_order(other, request["work_order_id"], expected_version=2)
    successor = request | {"expected_version": 3, "fence_token": 2, "reset_at_ms": later["reset_at_ms"]}
    with pytest.raises(ConflictError) as exc:
        budgets.reserve(store, other, successor)
    assert exc.value.code == "OPERATION_CONFLICT"
    budgets.reserve(store, other, successor | {"operation_id": "op2"})
    with pytest.raises(ConflictError):
        budgets.reserve(store, worker, request)
    settle(store, key, offer, 37)
    assert budgets.device_action(store, key, "status", window(offer))["used"] == 37
    assert budgets.device_action(store, other_key, "status", window(later))["reserved"] == 50


def test_withdrawal_cannot_replenish_or_release_unknown_usage(project):
    store, clock, key, worker, offer = project
    request = claim(store, worker, offer, amount=10)
    budgets.reserve(store, worker, request)
    budgets.device_action(store, key, "withdraw", window(offer))
    with pytest.raises(ConflictError):
        budgets.device_action(store, key, "offer", offer)
    with pytest.raises(ConflictError):
        budgets.device_action(store, key, "offer", offer | {"reset_at_ms": clock() + 6000})
    with pytest.raises(ConflictError):
        budgets.reserve(store, worker, request | {"operation_id": "new"})
    assert budgets.device_action(store, key, "status", window(offer)) == {
        "used": 0, "reserved": 10, "remaining": 0, "active": False,
    }
    settle(store, key, offer, 9)
    assert budgets.configure(store, "tokens", 0)["used"] == 9
    with pytest.raises(ConflictError):
        budgets.configure(store, "requests", 100)


def test_unknown_operation_blocks_concurrent_fallback_across_reset(project):
    store, clock, key, worker, offer = project
    original = claim(store, worker, offer)
    budgets.reserve(store, worker, original)
    clock.advance(5000)
    next_window = offer | {"parallel": 1, "reset_at_ms": clock() + 5000, "expires_at_ms": clock() + 5000}
    budgets.device_action(store, key, "offer", next_window)
    fallback = original | {"operation_id": "op2", "model": "fallback", "reset_at_ms": next_window["reset_at_ms"]}
    with pytest.raises(ConflictError) as exc:
        budgets.reserve(store, worker, fallback)
    assert exc.value.code == "CONCURRENCY_LIMIT"
    settle(store, key, offer, 0)
    assert budgets.reserve(store, worker, fallback)["replayed"] is False
    assert budgets.device_action(store, key, "status", window(offer))["reserved"] == 0


def test_cli_and_http_only_share_the_contribution(tmp_path, monkeypatch):
    home, identity = tmp_path / "home", tmp_path / "identity"
    invitation, path = tmp_path / "invite.json", tmp_path / "private.json"
    env = {"SWARMARIUM_TOKEN": "", "SWARMARIUM_TOKEN_FILE": ""}

    def cli(*args):
        return run_cli_json(list(map(str, args)), env=env)[1]

    keys = tmp_path / "keys"
    cli("peer-keys", "--out", keys)
    env.update(SWARMARIUM_DEVICE_WRAP_FILE=str(keys / "device.wrap"),
               SWARMARIUM_WORKER_WRAP_FILE=str(keys / "worker.wrap"))
    cli("init", "--home", home, "--owner", "lead", "--project", "demo")
    cli("invite", "--home", home, "--member", "alice", "--device", "device-a", "--agent", "a",
        "--permission", "work:read", "--permission", "work:create", "--permission", "work:claim", "--out", invitation)
    now = int(time.time() * 1000)
    reset = now + 300000
    private = profile(now, limit=987654, reset_at_ms=reset, expires_at_ms=reset)
    with open_new_private_file(path) as stream:
        stream.write(json.dumps(private).encode("utf-8"))
    seen = []
    handle = budgets.device_action

    def observe(store, token, action, data):
        seen.append(data)
        return handle(store, token, action, data)

    monkeypatch.setattr(budgets, "device_action", observe)
    with SqliteStore(home / "authority.db") as store, create_server(store, host="127.0.0.1", port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            device = ("--url", server.base_url, "--identity", identity)
            info = cli("pair", *device, "--invitation", invitation)
            cli("approve-device", "--home", home, "--device", "device-a", "--fingerprint", info["fingerprint"])
            worker_path = identity / "worker.token"
            monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", env["SWARMARIUM_WORKER_WRAP_FILE"])
            worker = peer_secrets.unseal("worker", worker_path.read_text(encoding="ascii").strip(), server.base_url)
            env["SWARMARIUM_TOKEN_FILE"] = str(worker_path)
            env["SWARMARIUM_URL"] = server.base_url
            client = SwarmariumClient(server.base_url, worker)
            offer = budgets.contribution(private, now)
            request = claim(store, worker, offer)
            with pytest.raises(SwarmariumAPIError) as error:
                client.reserve_budget(request)
            assert error.value.status_code == 404
            cli("budget-set", "--home", home, "--unit", "tokens", "--limit", 80)
            assert cli("budget-offer", *device, "--profile", path) == {"capacity": 50, "replayed": False}
            assert seen == [offer | {"installation_id": info["installation_id"]}]
            with pytest.raises(SwarmariumAPIError) as error:
                client.device_budget(worker, info["installation_id"], "offer", offer)
            assert error.value.status_code == 401
            args = [arg for k, v in request.items() for arg in ("--" + k.replace("_", "-"), v)]
            assert cli("budget-reserve", *args)["replayed"] is False
            assert client.reserve_budget(request)["replayed"] is True
            select = (*device, "--pool", "group1", "--reset-at-ms", reset)
            assert cli("budget-status", *select)["reserved"] == 50
            assert cli("budget-settle", *device, "--operation-id", "op1", "--actual", 42)["actual"] == 42
            assert cli("budget-status", *select)["remaining"] == 8
            assert cli("budget-withdraw", *select) == {"withdrawn": True}
            assert cli("budget-status", *select)["active"] is False
        finally:
            server.shutdown()
            thread.join(5)
