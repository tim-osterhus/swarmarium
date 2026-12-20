"""Private workspace checkpoint conformance across all three backends."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import time

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.store import open_store
from tests.conftest import run_cli_json


PROGRESS = {
    "objective": "Keep the café migration plan",
    "criteria": "Restore the exact plan bytes",
    "stage": "Implementation",
    "procedure": "Read the project map",
    "completed": "Saved the current plan",
    "next_action": "Check the expected database revision",
    "review_stop": "Request review after validation",
}
PROJECT_MAP = b"# Workspace\r\nRead notes/plan.bin.\r\n"
PLAN = b"\x00plan\xff\n"


@pytest.fixture
def project(backend_dsn, server_factory):
    _, dsn = backend_dsn
    with open_store(dsn) as store:
        tokens = {actor["actor_id"]: actor["token"] for actor in store.seed_default_test_actors()}

        def start():
            server = server_factory(dsn).start()
            return server, {
                actor_id: SwarmariumClient(server.base_url, token)
                for actor_id, token in tokens.items()
            }

        yield store, start


def claim(clients, *, lease_seconds=300):
    oid = clients["creator-1"].create_work_order("Preserve project state")["work_order"]["work_order_id"]
    claimed = clients["worker-a"].claim_work_order(oid, 1, lease_seconds=lease_seconds)
    return oid, claimed["lease"]


def manifest(progress=PROGRESS):
    files = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(),
         "data": base64.b64encode(data).decode("ascii")}
        for path, data in (("AGENTS.md", PROJECT_MAP), ("notes/plan.bin", PLAN))
    ]
    return {"entrypoint": "AGENTS.md", "progress": progress, "files": files}


def rejects(status, code, operation, *args, **kwargs):
    with pytest.raises(SwarmariumAPIError) as error:
        operation(*args, **kwargs)
    assert (error.value.status_code, error.value.code) == (status, code)


def cli_env(server, client):
    return {"SWARMARIUM_URL": server.base_url, "SWARMARIUM_TOKEN": client.token}


def work_state(client, oid):
    detail = client.get_work_order(oid)
    del detail["server_time_ms"]
    return detail


def test_cli_checkpoint_recovery_privacy_and_replay(project, tmp_path):
    store, start = project
    server, clients = start()
    oid, lease = claim(clients)
    worker = clients["worker-a"]
    source = tmp_path / "source"
    (source / "notes").mkdir(parents=True)
    (source / "AGENTS.md").write_bytes(PROJECT_MAP)
    (source / "notes/plan.bin").write_bytes(PLAN)
    (source / "notes/local.txt").write_text("Unselected", encoding="utf-8")
    progress_path = tmp_path / "progress.json"
    progress_path.write_text(json.dumps(PROGRESS, ensure_ascii=False), encoding="utf-8")
    _, receipt, _ = run_cli_json([
        "checkpoint", oid, "--expected-version", "2", "--fence-token", "1",
        "--idempotency-key", "keep", "--root", str(source), "--entrypoint", "AGENTS.md",
        "--file", "notes/plan.bin", "--progress-file", str(progress_path),
        "--successor-actor-id", "worker-b", "--reviewer-actor-id", "reviewer-1",
    ], env=cli_env(server, worker))

    expected = manifest()
    canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    meta = receipt["checkpoint"]
    assert meta == {
        "work_order_id": oid, "version": 3, "fence_token": 1, "author_actor_id": "worker-a",
        "successor_actor_id": "worker-b", "reviewer_actor_id": "reviewer-1",
        "manifest_sha256": digest, "created_at_ms": meta["created_at_ms"],
    }
    assert isinstance(meta["created_at_ms"], int)
    reader = clients["reader-1"]
    detail = work_state(reader, oid)
    assert detail["lease"] == lease
    assert detail["work_order"]["version"] == 3
    assert detail["work_order"]["status"] == "CLAIMED"
    audit = reader.get_work_order_audit(oid)["events"]
    assert audit[-1]["event_type"] == "WORK_CHECKPOINT_PUBLISHED"
    assert audit[-1]["payload"] == {"manifest_sha256": digest}
    ordinary_views = json.dumps([detail, audit, reader.list_work_orders()])
    for private_value in ("worker-b", "reviewer-1", "notes/plan.bin", expected["files"][1]["data"]):
        assert private_value not in ordinary_views
    for actor_id in ("reader-1", "creator-1", "dual-1"):
        rejects(403, "CHECKPOINT_ACCESS_DENIED", clients[actor_id].get_checkpoint, oid)
    assert clients["worker-b"].get_checkpoint(oid) == {"checkpoint": meta, "manifest": expected}
    other, _ = claim(clients)
    rejects(404, "CHECKPOINT_NOT_FOUND", worker.get_checkpoint, other, version=3)
    rejects(403, "CHECKPOINT_ACCESS_DENIED", clients["reviewer-1"].resume_checkpoint, oid)

    server.stop()
    server, clients = start()
    worker, reviewer = clients["worker-a"], clients["reviewer-1"]
    opts = dict(expected_version=2, fence_token=1, manifest=expected, idempotency_key="keep",
                successor_actor_id="worker-b", reviewer_actor_id="reviewer-1")
    assert worker.publish_checkpoint(oid, **opts) == receipt
    for change in ({"reviewer_actor_id": None}, {"manifest": manifest(PROGRESS | {"stage": "Edited"})}):
        rejects(409, "IDEMPOTENCY_KEY_MISMATCH", worker.publish_checkpoint, oid, **(opts | change))
    assert worker.get_work_order_audit(oid)["events"] == audit

    (source / "notes/plan.bin").write_bytes(b"Changed after publication")
    output = tmp_path / "restored"
    _, recovered, _ = run_cli_json(["recover", oid, "--version", "3", "--output", str(output)],
                                  env=cli_env(server, reviewer))
    assert recovered["checkpoint"] == meta
    assert recovered["entrypoint"] == "AGENTS.md"
    assert recovered["progress"] == PROGRESS
    assert {p.relative_to(output).as_posix(): p.read_bytes()
            for p in output.rglob("*") if p.is_file()} == {"AGENTS.md": PROJECT_MAP, "notes/plan.bin": PLAN}
    assert work_state(clients["reader-1"], oid) == detail

    newer = manifest(PROGRESS | {"stage": "Validated"})
    second = worker.publish_checkpoint(oid, expected_version=3, fence_token=1,
                                       manifest=newer, idempotency_key="second")["checkpoint"]
    assert second["version"] == 4
    assert worker.get_checkpoint(oid) == {"checkpoint": second, "manifest": newer}
    rejects(403, "CHECKPOINT_ACCESS_DENIED", reviewer.get_checkpoint, oid)
    assert reviewer.get_checkpoint(oid, version=3) == {"checkpoint": meta, "manifest": expected}
    rejects(404, "CHECKPOINT_NOT_FOUND", worker.get_checkpoint, oid, version=2)
    store.revoke_actor_permission("reviewer-1", "work:review")
    rejects(403, "CHECKPOINT_ACCESS_DENIED", reviewer.get_checkpoint, oid, version=3)
    store.revoke_actor_permission("worker-b", "work:claim")
    rejects(403, "CHECKPOINT_ACCESS_DENIED", clients["worker-b"].get_checkpoint, oid, version=3)
    assert worker.publish_checkpoint(oid, **opts) == receipt
    store.revoke_actor_permission("worker-a", "work:submit")
    rejects(403, "CHECKPOINT_ACCESS_DENIED", worker.get_checkpoint, oid, version=3)
    rejects(403, "PERMISSION_DENIED", worker.publish_checkpoint, oid, **opts)


def test_failed_publication_leaves_work_and_idempotency_unchanged(project):
    store, start = project
    _, clients = start()
    oid, _ = claim(clients)
    worker = clients["worker-a"]
    before = work_state(worker, oid)
    audit = worker.get_work_order_audit(oid)
    data = manifest()
    opts = dict(expected_version=2, fence_token=1, manifest=data, idempotency_key="retry")
    bad_file = data["files"][0] | {"sha256": "0" * 64}
    bad_manifest = data | {"files": [bad_file, data["files"][1]]}
    store.set_actor_active("reviewer-1", False)
    for status, code, changes in (
        (400, "IDEMPOTENCY_KEY_REQUIRED", {"idempotency_key": None}),
        (422, "INVALID_CHECKPOINT", {"manifest": bad_manifest}),
        (403, "INVALID_RECIPIENT", {"successor_actor_id": "worker-a"}),
        (403, "INVALID_RECIPIENT", {"successor_actor_id": "reviewer-1"}),
        (403, "INVALID_RECIPIENT", {"successor_actor_id": "dual-1", "reviewer_actor_id": "dual-1"}),
        (403, "INVALID_RECIPIENT", {"reviewer_actor_id": "reviewer-1"}),
        (409, "VERSION_CONFLICT", {"expected_version": 1}),
        (409, "FENCE_TOKEN_MISMATCH", {"fence_token": 2}),
    ):
        rejects(status, code, worker.publish_checkpoint, oid, **(opts | changes))
    rejects(403, "NOT_LEASE_HOLDER", clients["worker-b"].publish_checkpoint, oid, **opts)
    assert work_state(worker, oid) == before
    assert worker.get_work_order_audit(oid) == audit
    rejects(404, "CHECKPOINT_NOT_FOUND", worker.get_checkpoint, oid)
    store.set_actor_active("reviewer-1", True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker.publish_checkpoint(
            oid, **opts, reviewer_actor_id="reviewer-1"), range(2)))
    assert results[0] == results[1]
    assert results[0]["checkpoint"]["version"] == 3
    assert len(worker.get_work_order_audit(oid)["events"]) == len(audit["events"]) + 1


def test_resume_after_takeover_checks_fence_effects_and_later_revision(project):
    _, start = project
    _, clients = start()
    oid, lease = claim(clients, lease_seconds=3)
    author, successor = clients["worker-a"], clients["worker-b"]
    data = manifest()
    opts = dict(expected_version=2, fence_token=1, manifest=data,
                successor_actor_id="worker-b", idempotency_key="first")
    published = author.publish_checkpoint(oid, **opts)["checkpoint"]
    rejects(409, "ACTIVE_CLAIM_REQUIRED", successor.resume_checkpoint, oid)

    remaining = lease["lease_expires_at_ms"] / 1000 - time.time()
    time.sleep(max(0, remaining) + 0.1)
    assert author.get_work_order(oid)["lease"]["is_expired"]
    assert author.get_checkpoint(oid)["checkpoint"] == published
    rejects(409, "ACTIVE_CLAIM_REQUIRED", author.resume_checkpoint, oid)
    rejects(409, "LEASE_EXPIRED", author.publish_checkpoint, oid,
            **(opts | {"expected_version": 3, "idempotency_key": "expired"}))

    takeover = successor.claim_work_order(oid, 3)
    assert takeover["lease"]["fence_token"] == 2
    resumed = successor.resume_checkpoint(oid)
    assert resumed["checkpoint"] == published
    assert resumed["manifest"] == data
    assert resumed["lease"] == takeover["lease"]
    rejects(409, "ACTIVE_CLAIM_REQUIRED", author.resume_checkpoint, oid)
    rejects(409, "FENCE_TOKEN_MISMATCH", author.publish_checkpoint, oid,
            **(opts | {"expected_version": 4, "idempotency_key": "stale"}))

    uncertain = manifest(PROGRESS | {"effects": [{"status": "unknown", "reference": "job-17"}]})
    latest = successor.publish_checkpoint(oid, expected_version=4, fence_token=2, manifest=uncertain,
                                          idempotency_key="uncertain")["checkpoint"]
    assert successor.get_checkpoint(oid)["manifest"] == uncertain
    rejects(409, "UNKNOWN_EFFECT", successor.resume_checkpoint, oid)

    artifact_digest = "a" * 64
    successor.submit_work_order(oid, 5, 2, "git:plan.patch", artifact_digest, {"passed": True})
    clients["reviewer-1"].review_work_order(oid, 6, 1, artifact_digest, "REQUEST_CHANGES")
    successor.claim_work_order(oid, 7)
    rejects(409, "STALE_CHECKPOINT", successor.resume_checkpoint, oid)
    assert successor.get_checkpoint(oid, version=5)["checkpoint"] == latest
