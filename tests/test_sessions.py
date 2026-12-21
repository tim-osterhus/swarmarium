"""Session directory acceptance on disposable SQLite authorities."""

from secrets import token_urlsafe

import pytest

from swarmarium.models import AuthenticationError, AuthorizationError, NotFoundError, ValidationError
from swarmarium.store import SqliteStore
from tests.conftest import FakeClock


CAPABILITIES = {
    "harness": "codex-cli",
    "version": "0.177.3",
    "os": "linux",
    "delivery": "pull",
    "tools": ["python3"],
    "data": [],
    "simulators": [],
    "checks": ["pytest"],
    "cpu_count": 2,
    "ram_mib": 512,
}


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        yield store, clock, store.initialize_project("owner", "project")


def enroll(store, agent_id, **limits):
    invitation = store.create_invitation(
        agent_id=agent_id, member_id=f"member-{agent_id}", device_id=f"device-{agent_id}",
        permissions=["work:read"], **limits,
    )
    device_key, token = token_urlsafe(32), token_urlsafe(32)
    pending = store.pair_device(
        invitation["invitation"], installation_id=invitation["installation_id"],
        device_key=device_key, agent_token=token,
    )
    store.decide_device(invitation["device_id"], pending["fingerprint"], approve=True)
    return device_key, token


def test_publish_and_list_across_connections(project):
    store, clock, info = project
    _, worker = enroll(store, "worker")
    _, reader = enroll(store, "reader")
    assert store.list_sessions(reader) == {"sessions": []}
    assert store.withdraw_session(worker, "session-a") == {"withdrawn": False}

    published = store.publish_session(worker, "session-a", CAPABILITIES)
    expected = {
        "installation_id": info["installation_id"],
        "project_id": "project",
        "member_id": "member-worker",
        "device_id": "device-worker",
        "agent_id": "worker",
        "session_id": "session-a",
        "capabilities": CAPABILITIES,
        "updated_at_ms": clock(),
        "expires_at_ms": clock() + 300_000,
    }
    assert published == {"session": expected}
    with SqliteStore(store.path, clock_fn=clock) as reopened:
        assert reopened.list_sessions(reader) == {"sessions": [expected]}


def test_reconnect_replaces_session_and_stale_withdraw_is_scoped(project):
    store, clock, _ = project
    _, worker = enroll(store, "worker")
    _, reader = enroll(store, "reader")
    store.publish_session(worker, "session-a", CAPABILITIES)
    clock.advance(1_000)
    replaced = store.publish_session(worker, "session-b", CAPABILITIES | {"cpu_count": 8})["session"]
    assert replaced["updated_at_ms"] == clock()
    assert replaced["expires_at_ms"] == clock() + 300_000
    assert replaced["capabilities"]["cpu_count"] == 8
    assert store.withdraw_session(worker, "session-a") == {"withdrawn": False}
    assert store.withdraw_session(reader, "session-b") == {"withdrawn": False}

    peer = store.publish_session(reader, "session-b", CAPABILITIES)["session"]
    assert store.list_sessions(reader) == {"sessions": [peer, replaced]}
    assert store.withdraw_session(worker, "session-b") == {"withdrawn": True}
    assert store.withdraw_session(worker, "session-b") == {"withdrawn": False}
    assert store.list_sessions(reader) == {"sessions": [peer]}


def test_session_expiry_is_clipped_to_worker_grant(project):
    store, clock, _ = project
    _, brief = enroll(store, "brief", agent_ttl=5)
    _, worker = enroll(store, "worker")
    _, reader = enroll(store, "reader")
    brief_session = store.publish_session(brief, "brief-session", CAPABILITIES)["session"]
    worker_session = store.publish_session(worker, "worker-session", CAPABILITIES)["session"]
    assert brief_session["expires_at_ms"] == clock() + 5_000
    clock.advance(4_999)
    assert store.list_sessions(reader) == {"sessions": [brief_session, worker_session]}
    clock.advance(1)
    assert store.list_sessions(reader) == {"sessions": [worker_session]}
    with pytest.raises(AuthenticationError):
        store.publish_session(brief, "another-session", CAPABILITIES)
    with pytest.raises(AuthenticationError):
        store.list_sessions(brief)
    with pytest.raises(AuthenticationError):
        store.withdraw_session(brief, "brief-session")
    clock.advance(294_999)
    assert store.list_sessions(reader) == {"sessions": [worker_session]}
    clock.advance(1)
    assert store.list_sessions(reader) == {"sessions": []}
    assert store.withdraw_session(worker, "worker-session") == {"withdrawn": False}


@pytest.mark.parametrize("selector", ["agent_id", "device_id"])
def test_rotation_and_revocation_invalidate_advertisements(project, selector):
    store, _, info = project
    device_key, original = enroll(store, "worker")
    _, reader = enroll(store, "reader")
    store.publish_session(original, "session-a", CAPABILITIES)

    rotated = token_urlsafe(32)
    store.renew_agent(device_key, installation_id=info["installation_id"], agent_token=rotated)
    assert store.list_sessions(reader) == {"sessions": []}
    assert store.withdraw_session(rotated, "session-a") == {"withdrawn": False}
    with pytest.raises(AuthenticationError):
        store.publish_session(original, "stale-session", CAPABILITIES)
    with pytest.raises(AuthenticationError):
        store.withdraw_session(original, "session-a")
    with pytest.raises(AuthenticationError):
        store.list_sessions(original)
    replacement = store.publish_session(rotated, "session-b", CAPABILITIES)["session"]
    assert store.list_sessions(reader) == {"sessions": [replacement]}

    selected_id = "worker" if selector == "agent_id" else "device-worker"
    store.revoke_access(**{selector: selected_id})
    assert store.list_sessions(reader) == {"sessions": []}
    with pytest.raises(AuthenticationError):
        store.publish_session(rotated, "stale-session", CAPABILITIES)
    with pytest.raises(AuthenticationError):
        store.withdraw_session(rotated, "session-b")
    with pytest.raises(AuthenticationError):
        store.list_sessions(rotated)


@pytest.mark.parametrize(
    ("setting", "value", "expected_error"),
    [
        ("active", 0, AuthenticationError),
        ("permissions_json", '["work:create"]', AuthorizationError),
    ],
)
def test_directory_requires_current_active_read_grants(project, setting, value, expected_error):
    store, _, _ = project
    _, worker = enroll(store, "worker")
    _, reader = enroll(store, "reader")
    store.publish_session(worker, "session-a", CAPABILITIES)
    with store._transaction(write=True) as conn:
        conn.execute(f"UPDATE actors SET {setting} = ? WHERE actor_id = ?", (value, "worker"))

    assert store.list_sessions(reader) == {"sessions": []}
    with pytest.raises(expected_error):
        store.publish_session(worker, "session-b", CAPABILITIES)
    with pytest.raises(expected_error):
        store.withdraw_session(worker, "session-a")
    with pytest.raises(expected_error):
        store.list_sessions(worker)


def test_rejects_spoofing_and_invalid_session_ids(project):
    store, _, _ = project
    device_key, worker = enroll(store, "worker")
    with pytest.raises(AuthenticationError):
        store.publish_session(device_key, "session-a", CAPABILITIES)
    with pytest.raises(ValidationError):
        store.publish_session(worker, "session-a", CAPABILITIES | {"agent_id": "another-agent"})
    with pytest.raises(ValidationError):
        store.publish_session(worker, "session-a", CAPABILITIES | {"delivery": "wake"})

    for invalid_id in ("", "../path", "contains space", "a" * 65):
        with pytest.raises(ValidationError, match="Invalid session_id"):
            store.publish_session(worker, invalid_id, CAPABILITIES)
        with pytest.raises(ValidationError, match="Invalid session_id"):
            store.withdraw_session(worker, invalid_id)
    assert store.list_sessions(worker) == {"sessions": []}


def test_legacy_work_remains_available_without_a_session_directory(tmp_path):
    with SqliteStore(tmp_path / "legacy.db") as store:
        actors = store.seed_default_test_actors()
        worker = next(actor["token"] for actor in actors if actor["actor_id"] == "reader-1")
        with pytest.raises(NotFoundError) as exc_info:
            store.publish_session(worker, "session-a", CAPABILITIES)
        assert exc_info.value.code == "PROJECT_NOT_INITIALIZED"
        with pytest.raises(NotFoundError):
            store.withdraw_session(worker, "session-a")
        with pytest.raises(NotFoundError):
            store.list_sessions(worker)
        assert store.list_work_orders(worker)["work_orders"] == []
