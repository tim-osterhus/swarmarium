"""Owner enrollment acceptance on disposable SQLite authorities."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from stat import S_IMODE
from threading import Barrier, Thread

import pytest

from swarmarium.http_api import create_server
from swarmarium.models import AuthenticationError, AuthorizationError, SwarmariumError
from swarmarium.store import SqliteStore
from swarmarium.workspace import build_manifest
from tests.conftest import FakeClock, run_cli


@pytest.fixture
def project(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        info = store.initialize_project("owner", "project")
        yield store, clock, info["installation_id"]


def invite(store, agent_id="agent", permissions=("work:read",), **limits):
    return store.create_invitation(
        device_id=f"device-{agent_id}", agent_id=agent_id, member_id="member",
        permissions=list(permissions), **limits,
    )


def assert_private(output, *secrets):
    if any(secret in output for secret in secrets):
        pytest.fail("Credential disclosed", pytrace=False)


def pair(store, invitation):
    device_key, worker_token = token_urlsafe(32), token_urlsafe(32)
    metadata = store.pair_device(
        invitation["invitation"], installation_id=invitation["installation_id"],
        device_key=device_key, agent_token=worker_token,
    )
    assert_private(json.dumps(metadata), invitation["invitation"], device_key, worker_token)
    assert metadata["status"] == "pending"
    metadata = store.decide_device(invitation["device_id"], metadata["fingerprint"], approve=True)
    return device_key, worker_token, metadata


def renew(store, installation, device_key):
    token = token_urlsafe(32)
    metadata = store.renew_agent(device_key, installation_id=installation, agent_token=token)
    assert_private(json.dumps(metadata), device_key, token)
    return token, metadata


def test_invitation_has_one_winner_across_connections(project):
    store, clock, installation = project
    invitation = invite(store, agent_ttl=20)
    with pytest.raises(SwarmariumError):
        invite(store)
    credentials = [(token_urlsafe(32), token_urlsafe(32)) for _ in range(2)]
    gate = Barrier(2)

    def attempt(keys):
        device_key, worker_token = keys
        with SqliteStore(store.path, clock_fn=clock) as contender:
            gate.wait(timeout=10)
            try:
                return contender.pair_device(
                    invitation["invitation"], installation_id=installation,
                    device_key=device_key, agent_token=worker_token,
                )
            except SwarmariumError as error:
                assert_private(str(error), invitation["invitation"], device_key, worker_token)
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, credentials))

    winners = [index for index, result in enumerate(outcomes) if result is not None]
    assert len(winners) == 1
    winner = winners[0]
    device_key, worker_token = credentials[winner]
    metadata = outcomes[winner]
    assert_private(json.dumps(metadata), invitation["invitation"], device_key, worker_token)
    with pytest.raises(AuthenticationError):
        store.list_work_orders(worker_token)
    metadata = store.decide_device("device-agent", metadata["fingerprint"], approve=True)
    assert metadata == {
        "installation_id": installation, "project_id": "project", "member_id": "member",
        "device_id": "device-agent", "agent_id": "agent", "permissions": ["work:read"],
        "expires_at_ms": clock() + 20_000,
    }
    assert store.list_work_orders(worker_token)["work_orders"] == []
    for denied in (credentials[1 - winner][1], invitation["invitation"], device_key):
        with pytest.raises(AuthenticationError):
            store.authenticate(denied)
    with pytest.raises(AuthorizationError):
        store.create_work_order(worker_token, title="Out of scope")
    assert store.list_work_orders(worker_token)["work_orders"] == []


def test_rejects_invalid_mismatched_expired_and_revoked_invitations(project):
    store, clock, installation = project
    invitation = invite(store, invite_ttl=3)
    with SqliteStore(":memory:") as other:
        other_installation = other.initialize_project("owner", "project")["installation_id"]
    device_key, worker_token = token_urlsafe(32), token_urlsafe(32)

    def reject(secret, install, token):
        with pytest.raises(SwarmariumError) as error:
            store.pair_device(secret, installation_id=install, device_key=device_key, agent_token=token)
        assert_private(str(error.value), secret, device_key, token)

    reject(token_urlsafe(32), installation, worker_token)
    reject(invitation["invitation"], other_installation, worker_token)
    reject(invitation["invitation"], installation, device_key)
    clock.advance(3_000)
    reject(invitation["invitation"], installation, worker_token)

    pending = invite(store, "pending")
    store.revoke_access(agent_id="pending")
    reject(pending["invitation"], installation, worker_token)
    assert store.list_actors() == []


@pytest.mark.parametrize("selector", ["device_id", "agent_id"])
def test_worker_rotation_and_revocation_reject_stale_replay(project, selector):
    store, clock, installation = project
    device_key, original, grant = pair(
        store, invite(store, permissions=("work:read", "work:create"), agent_ttl=5),
    )
    request = {"title": "Existing history", "idempotency_key": "enrolled-create"}
    created = store.create_work_order(original, **request).body["work_order"]
    clock.advance(5_000)
    with pytest.raises(AuthenticationError):
        store.create_work_order(original, **request)
    with pytest.raises(AuthenticationError):
        store.list_work_orders(original)
    with pytest.raises(SwarmariumError):
        renew(store, installation, original)
    with pytest.raises(SwarmariumError):
        store.renew_agent(device_key, installation_id=installation, agent_token=original)

    rotated, refreshed = renew(store, installation, device_key)
    assert refreshed == grant | {"expires_at_ms": clock() + 5_000}
    with pytest.raises(AuthenticationError):
        store.create_work_order(original, **request)
    assert store.create_work_order(rotated, **request).body["work_order"] == created

    store.revoke_access(**{selector: grant[selector]})
    with pytest.raises(AuthenticationError):
        store.list_work_orders(rotated)
    with pytest.raises(AuthenticationError):
        store.create_work_order(rotated, **request)
    with pytest.raises(SwarmariumError):
        renew(store, installation, device_key)
    _, reader, _ = pair(store, invite(store, "reader"))
    assert store.list_work_orders(reader)["work_orders"] == [created]


@pytest.mark.parametrize("operation", ["submission", "checkpoint"])
def test_review_recipient_must_have_an_active_grant(project, tmp_path, operation):
    store, clock, installation = project
    _, worker, _ = pair(store, invite(store, permissions=(
        "work:read", "work:create", "work:claim", "work:submit",
    )))
    reviewer_device, _, _ = pair(store, invite(
        store, "reviewer", ("work:read", "work:review"), agent_ttl=5,
    ))
    options = {"expected_version": 2, "fence_token": 1, "reviewer_actor_id": "reviewer"}
    if operation == "submission":
        send = store.submit_work_order
        options.update(artifact_ref="revision", artifact_sha256="a" * 64,
                       test_evidence={"passed": True})
    else:
        send = store.publish_checkpoint
        (tmp_path / "AGENTS.md").write_text("Project map", encoding="utf-8")
        progress = dict.fromkeys(
            ("objective", "criteria", "stage", "procedure", "completed", "next_action", "review_stop"),
            "Review the work",
        )
        options["manifest"] = build_manifest(tmp_path, "AGENTS.md", [], progress)

    work = store.create_work_order(worker, title="Review eligibility").body["work_order"]
    oid = work["work_order_id"]
    store.claim_work_order(worker, oid, expected_version=1, lease_seconds=30)

    clock.advance(5_000)
    with pytest.raises(AuthorizationError) as error:
        send(worker, oid, idempotency_key="review-eligibility", **options)
    assert error.value.code == "INVALID_RECIPIENT"
    renew(store, installation, reviewer_device)
    assert send(worker, oid, idempotency_key="review-eligibility", **options).status_code == 201

    other = store.create_work_order(worker, title="Review after revocation").body["work_order"]
    other_id = other["work_order_id"]
    store.claim_work_order(worker, other_id, expected_version=1, lease_seconds=30)
    store.revoke_access(agent_id="reviewer")
    with pytest.raises(AuthorizationError) as error:
        send(worker, other_id, idempotency_key="revoked", **options)
    assert error.value.code == "INVALID_RECIPIENT"


def test_legacy_sqlite_still_operates_without_installation(tmp_path, project):
    managed, _, _ = project
    with pytest.raises(SwarmariumError):
        managed.seed_default_test_actors()
    with pytest.raises(SwarmariumError):
        managed.initialize_project("another-owner", "another-project")
    assert managed.project_info()["owner_id"] == "owner"

    with SqliteStore(tmp_path / "legacy.db") as legacy:
        seeded = legacy.seed_default_test_actors()
        creator = next(actor["token"] for actor in seeded if actor["actor_id"] == "creator-1")
        assert legacy.create_work_order(creator, title="Legacy work").status_code == 201
        with pytest.raises(SwarmariumError):
            legacy.project_info()
        with pytest.raises(SwarmariumError):
            invite(legacy)
        with pytest.raises(SwarmariumError):
            legacy.initialize_project("owner", "project")
        assert len(legacy.list_work_orders(creator)["work_orders"]) == 1


def test_cli_enrollment_files_and_worker_token_flow(tmp_path, capfd):
    home = tmp_path / "home"
    invite_path = tmp_path / "invitation.json"
    identity = tmp_path / "identity"
    env = {"SWARMARIUM_TOKEN": "", "SWARMARIUM_TOKEN_FILE": ""}
    output = []

    def cli(*args, ok=True):
        proc = run_cli(list(args), env=env)
        output.extend((proc.stdout, proc.stderr))
        if (proc.returncode == 0) != ok:
            pytest.fail(f"Unexpected exit code {proc.returncode} from {args[0]}", pytrace=False)
        return proc.stdout

    vault = tmp_path / "keys"
    cli("peer-keys", "--out", str(vault))
    env.update(SWARMARIUM_DEVICE_WRAP_FILE=str(vault / "device.wrap"),
               SWARMARIUM_WORKER_WRAP_FILE=str(vault / "worker.wrap"))
    cli("init", "--home", str(home), "--owner", "owner", "--project", "project")
    cli("invite", "--home", str(home), "--member", "member", "--device", "device",
        "--agent", "agent", "--permission", "work:read", "--out", str(invite_path))
    invitation = json.loads(invite_path.read_text(encoding="utf-8"))["invitation"]

    with SqliteStore(home / "authority.db") as store, create_server(store, host="127.0.0.1", port=0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = server.base_url
            pair_args = ("--url", url, "--invitation", str(invite_path))
            request = json.loads(cli("pair", *pair_args, "--identity", str(identity)))
            assert request["status"] == "pending"
            pending = json.loads(cli("pending-devices", "--home", str(home)))["devices"]
            assert pending[0]["fingerprint"] == request["fingerprint"]
            cli("approve-device", "--home", str(home), "--device", "device",
                "--fingerprint", request["fingerprint"])
            worker_path = identity / "worker.token"
            worker = worker_path.read_text(encoding="utf-8").strip()
            device = (identity / "device.token").read_text(encoding="utf-8").strip()
            secrets = (invitation, device, worker)
            assert_private((identity / "identity.json").read_text(encoding="utf-8"), *secrets)
            cli("pair", *pair_args, "--identity", str(tmp_path / "replay"), ok=False)

            env["SWARMARIUM_TOKEN_FILE"] = str(worker_path)
            assert json.loads(cli("me", "--url", url))["actor_id"] == "agent"
            cli("renew", "--url", url, "--identity", str(identity), "--agent-ttl", "101")
            events = json.loads(cli("enrollment-history", "--home", str(home)))["events"]
            assert events[-1]["agent_ttl"] == 101
            rotated = worker_path.read_text(encoding="utf-8").strip()
            assert json.loads(cli("me", "--url", url))["actor_id"] == "agent"
            cli("revoke", "--home", str(home), "--device", "device")
            cli("renew", "--url", url, "--identity", str(identity), ok=False)
            cli("me", "--url", url, ok=False)
        finally:
            server.shutdown()
            thread.join(timeout=5)

    log = capfd.readouterr()
    assert_private("".join(output) + log.out + log.err, *secrets, rotated)
    for path in home.glob("authority.db*"):
        assert_private(path.read_bytes(), *(value.encode() for value in (*secrets, rotated)))
    if os.name != "nt":
        assert S_IMODE(home.stat().st_mode) == S_IMODE(identity.stat().st_mode) == 0o700
        for path in (invite_path, worker_path, identity / "device.token", identity / "identity.json"):
            assert S_IMODE(path.stat().st_mode) == 0o600


def test_private_file_replacement_waits_for_a_reader(tmp_path):
    """On Windows a reader that has the file open makes one replace attempt fail. The write must still land."""
    from threading import Event

    from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, replace_private_file

    make_private_directory(tmp_path / "state")
    path = tmp_path / "state" / "journal.json"
    with open_new_private_file(path) as stream:
        stream.write(b"old")
    opened, done = Event(), Event()

    def reader():
        with path.open("rb"):
            opened.set()
            done.wait(0.15)

    thread = Thread(target=reader)
    thread.start()
    opened.wait(5)
    try:
        replace_private_file(path, b"new")
    finally:
        done.set()
        thread.join()
    assert path.read_bytes() == b"new"
    assert [p.name for p in path.parent.iterdir()] == ["journal.json"]
