"""Independent participant enrollment on disposable single-project authorities."""

from concurrent.futures import ThreadPoolExecutor
import json
from secrets import token_urlsafe
from threading import Thread

import pytest

from swarmarium import enrollment, peer_secrets
from swarmarium.client import SwarmariumClient, SwarmariumAPIError, token_from_env
from swarmarium.enrollment_cli import EnrollmentFileError, open_new_private_file
from swarmarium.http_api import create_server
from swarmarium.models import AuthenticationError, AuthorizationError, ConflictError, ValidationError
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock
from tests.test_enrollment import invite


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "owner.db", clock_fn=clock) as store:
        store.initialize_project("local", "isolated")
        yield store, clock


def request(store, invitation):
    device, worker = token_urlsafe(32), token_urlsafe(32)
    result = store.pair_device(invitation["invitation"], installation_id=invitation["installation_id"],
                               device_key=device, agent_token=worker)
    confirm = enrollment.fingerprint(invitation, device, worker)
    assert result["fingerprint"] == confirm and result["status"] == "pending"
    return device, worker, confirm


@pytest.mark.parametrize("inv,life", [(None, None), (1, 1), (86400, 1209600)])
def test_exact_grant_boundaries(project, inv, life):
    store, clock = project
    entry = invite(store, **({} if inv is None else {"invite_ttl": inv, "agent_ttl": life}))
    assert entry["expires_at_ms"] == clock() + (inv or 1200) * 1000
    assert entry["agent_ttl"] == (life or 86400)
    device, worker, confirm = request(store, entry)
    clock.advance((inv or 1200) * 1000 - 1)
    grant = store.decide_device(entry["device_id"], confirm, approve=True)
    assert grant["expires_at_ms"] == clock() + (life or 86400) * 1000
    clock.advance((life or 86400) * 1000 - 1)
    store.authenticate(worker)
    clock.advance(1)
    with pytest.raises(AuthenticationError):
        store.authenticate(worker)
    for seconds in (1, life or 86400, None):
        token = token_urlsafe(32)
        result = store.renew_agent(device, installation_id=entry["installation_id"],
                                   agent_token=token, agent_ttl=seconds)
        assert result["expires_at_ms"] == clock() + (seconds or life or 86400) * 1000
        store.authenticate(token)


@pytest.mark.parametrize("field,seconds", [
    ("invite_ttl", 0), ("invite_ttl", 86401), ("invite_ttl", 1.0), ("invite_ttl", True),
    ("agent_ttl", 0), ("agent_ttl", 1209601), ("agent_ttl", 1.0), ("agent_ttl", False),
])
def test_lifetimes_are_separate_strict_integers(project, field, seconds):
    store, clock = project
    with pytest.raises(ValidationError):
        invite(store, **{field: seconds})
    assert not store.enrollment_history()


@pytest.mark.parametrize("how", ["expired", "declined", "revoked"])
def test_pending_is_never_authority(project, how):
    store, clock = project
    inv = invite(store)
    device, worker, digest = request(store, inv)
    with pytest.raises(AuthenticationError):
        request(store, inv)
    with pytest.raises(ConflictError):
        invite(store)
    for field in ("agent_id", "installation_id", "member_id", "project_id", "device_id",
                  "permissions", "agent_ttl", "expires_at_ms"):
        wrong = enrollment.fingerprint(dict(inv, **{field: "changed"}), device, worker)
        with pytest.raises(ConflictError):
            store.decide_device(inv["device_id"], wrong, approve=True)
    for wrong in (enrollment.fingerprint(inv, device, token_urlsafe(32)),
                  enrollment.fingerprint(inv, token_urlsafe(32), worker)):
        with pytest.raises(ConflictError):
            store.decide_device(inv["device_id"], wrong, approve=True)
    with pytest.raises(ConflictError):
        store.decide_device("other", digest, approve=True)
    with pytest.raises(ValidationError):
        store.decide_device(inv["device_id"], digest, approve="yes")
    assert len(store.pending_devices()) == 1 and not store.list_actors()
    with pytest.raises(AuthenticationError):
        store.renew_agent(device, installation_id=inv["installation_id"], agent_token=token_urlsafe(32))
    if how == "expired":
        clock.advance(1200000)
    elif how == "declined":
        store.decide_device(inv["device_id"], digest, approve=False)
    else:
        assert store.revoke_access(device_id=inv["device_id"])["revoked_invitations"] == 1
    assert store.pending_devices() == []
    invite(store)  # reusing the label cannot revive the old request
    with pytest.raises(ConflictError):
        store.decide_device(inv["device_id"], digest, approve=True)
    with pytest.raises(AuthenticationError):
        store.authenticate(worker)
    with pytest.raises(AuthenticationError):
        request(store, inv)


def test_restart_one_decision_and_no_stale_rotation(project):
    store, clock = project
    inv = invite(store, agent_ttl=30)
    device, worker, digest = request(store, inv)

    def approve(_):
        with SqliteStore(store.path, clock_fn=clock) as owner:
            try:
                return owner.decide_device(inv["device_id"], digest, approve=True)
            except ConflictError:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(result) for result in pool.map(approve, (0, 1))) == 1
    assert not store.pending_devices()
    with SqliteStore(":memory:") as other:
        other.initialize_project("local", "isolated")
        with pytest.raises(AuthenticationError):
            other.authenticate(worker)
    worker2 = token_urlsafe(32)
    with SqliteStore(store.path, clock_fn=clock) as restarted:
        with pytest.raises(AuthorizationError):
            restarted.create_work_order(worker, title="not granted")
        with pytest.raises(AuthenticationError):
            restarted.authenticate(device)
        with pytest.raises(AuthenticationError):
            restarted.renew_agent(worker, installation_id=inv["installation_id"], agent_token=worker2)
        for bad in (device, worker, inv["invitation"]):
            with pytest.raises(ConflictError):
                restarted.renew_agent(device, installation_id=inv["installation_id"], agent_token=bad)
        with pytest.raises(AuthorizationError):
            restarted.renew_agent(device, installation_id=inv["installation_id"], agent_token=worker2, agent_ttl=31)
        restarted.authenticate(worker)
        restarted.renew_agent(device, installation_id=inv["installation_id"], agent_token=worker2)
        with pytest.raises(ConflictError):
            restarted.renew_agent(device, installation_id=inv["installation_id"], agent_token=worker2)
        restarted.revoke_access(device_id=inv["device_id"])
    with pytest.raises(AuthenticationError):
        store.authenticate(worker2)
    with pytest.raises(AuthenticationError):
        store.renew_agent(device, installation_id=inv["installation_id"], agent_token=token_urlsafe(32))
    history = store.enrollment_history()
    assert [e["action"] for e in history] == ["invited", "requested", "approved", "renewed", "revoked"]
    assert all(secret not in json.dumps(history) for secret in (device, worker, worker2, inv["invitation"]))


def test_no_remote_decision_and_strict_renewal(project):
    store, clock = project
    i = invite(store, agent_ttl=1209600)
    device, worker, digest = request(store, i)
    with create_server(store, host="127.0.0.1", port=0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = SwarmariumClient(server.base_url)
            fresh = invite(store, "legacy")
            with pytest.raises(SwarmariumAPIError) as rejected:
                client.request("POST", "/v1/devices/pair", token=fresh["invitation"],
                               body=dict(installation_id=i["installation_id"], device_key=token_urlsafe(32),
                                         agent_token=token_urlsafe(32)))
            assert rejected.value.status_code == 400
            accepted = client.pair_device(fresh["invitation"], installation_id=i["installation_id"],
                                          device_key=token_urlsafe(32), agent_token=token_urlsafe(32))
            assert accepted["status"] == "pending"
            for token in (None, i["invitation"], device, worker):
                with pytest.raises(SwarmariumAPIError):
                    SwarmariumClient(server.base_url, token).me()
                with pytest.raises(SwarmariumAPIError):
                    client.request("POST", "/v1/devices/approve", token=token,
                                   body={"device_id": i["device_id"], "fingerprint": digest})
            assert not store.list_actors()
            store.decide_device(i["device_id"], digest, approve=True)
            args = dict(installation_id=i["installation_id"], agent_token=token_urlsafe(32))
            for bad in (True, "1", 1.0, 0, -1, 1209601, None):
                with pytest.raises(SwarmariumAPIError):
                    client.request("POST", "/v1/devices/renew", token=device, body=dict(args, agent_ttl=bad))
            store.authenticate(worker)
            reply = client.renew_agent(device, **args, agent_ttl=1209600)
            assert reply["expires_at_ms"] == clock() + 1209600000
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_encrypted_credential_boundaries(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    peer_secrets.create_keys(vault)
    token = token_urlsafe(32)
    for role in ("device", "worker"):
        monkeypatch.setenv(f"SWARMARIUM_{role.upper()}_WRAP_FILE", str(vault / f"{role}.wrap"))
    url = "http://127.0.0.1:8100"
    monkeypatch.setenv("SWARMARIUM_URL", url)
    sealed = peer_secrets.seal("worker", token, url)
    assert token.encode() not in sealed
    with pytest.raises(EnrollmentFileError):
        peer_secrets.unseal("device", sealed.decode().strip(), url)
    path = tmp_path / "worker.token"
    with open_new_private_file(path) as out:
        out.write(sealed)
    monkeypatch.delenv("SWARMARIUM_TOKEN", raising=False)
    monkeypatch.delenv("SWARMARIUM_DEVICE_WRAP_FILE")
    monkeypatch.setenv("SWARMARIUM_TOKEN_FILE", str(path))
    assert token_from_env() == token
    with pytest.raises(ValueError):
        token_from_env("https://other.invalid")
    monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", str(vault / "device.wrap"))
    with pytest.raises(ValueError):
        token_from_env()
    monkeypatch.delenv("SWARMARIUM_WORKER_WRAP_FILE")
    with pytest.raises(ValueError):
        token_from_env()

def test_old_grant_keeps_owner_duration_across_upgrade(project):
    store, clock = project
    entry = invite(store, agent_ttl=3600)
    device, worker, digest = request(store, entry)
    store.decide_device(entry["device_id"], digest, approve=True)
    # Simulate the previous schema in this disposable project only.
    with store._transaction(write=True) as db:
        db.execute("DROP TABLE enrollment_requests")
        db.execute("DROP TABLE enrollment_events")
    clock.advance(3599999)
    with SqliteStore(store.path, clock_fn=clock) as upgraded:
        assert upgraded.enrollment_history() == [] and upgraded.pending_devices() == []
        upgraded.authenticate(worker)
        clock.advance(1)
        with pytest.raises(AuthenticationError):
            upgraded.authenticate(worker)
        with pytest.raises(AuthorizationError):
            upgraded.renew_agent(device, installation_id=entry["installation_id"],
                                 agent_token=token_urlsafe(32), agent_ttl=86400)
        renewed = upgraded.renew_agent(device, installation_id=entry["installation_id"],
                                       agent_token=token_urlsafe(32))
        assert renewed["expires_at_ms"] == clock() + 3600000
        request(upgraded, invite(upgraded, "newcomer"))
        assert len(upgraded.pending_devices()) == 1
