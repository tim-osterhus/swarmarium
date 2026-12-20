"""Full persisted SpacetimeDB engine + gateway restart & cold backup/restore tests.

Proves:
1. Stopping BOTH `swarmarium serve` AND `spacetimedb-standalone.exe` and restarting
   `spacetimedb-standalone.exe` on the EXACT SAME persisted `--data-dir` (ZERO
   publish commands, ZERO destructive flags) preserves durable work orders,
   submissions, reviews, ordered audit events, exact idempotency receipt replay
   across all 4 mutations, and live + persisted actor permission revocation.
2. Local offline cold backup (clean stop -> copy persisted `data/` + `keys/`) and
   restore onto a fresh directory & loopback port recovers complete durable state,
   idempotency receipts, and monotonic audit continuation without re-publishing.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Callable

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.store import open_store
from tests.conftest import ManagedServer
from tests.spacetime_fixture import (
    REPO_ROOT,
    STDB_TOKEN_ENV,
    ManagedSpacetimeServer,
    new_disposable_db_name,
)

SHA_A = "a" * 64
SHA_B = "b" * 64


def _token_map(seeded: list[dict[str, Any]]) -> dict[str, str]:
    return {entry["actor_id"]: entry["token"] for entry in seeded}


def _publish_on(
    srv: ManagedSpacetimeServer,
    stdb_instance_factory: Callable[..., ManagedSpacetimeServer],
    db_name: str,
) -> None:
    bundle = stdb_instance_factory.prebuilt_bundle()  # type: ignore[attr-defined]
    if bundle is not None and bundle.is_file():
        srv.publish_module(db_name, js_path=bundle)
    else:
        srv.publish_module(db_name, module_path=stdb_instance_factory.module_dir)  # type: ignore[attr-defined]


def test_spacetime_full_engine_and_gateway_persistent_restart_replay_and_revocation(
    stdb_instance_factory: Callable[..., ManagedSpacetimeServer],
    server_factory: Callable[..., ManagedServer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop & restart BOTH spacetimedb-standalone and HTTP gateway on same persisted data dir."""
    stdb = stdb_instance_factory(name="restart-e2e")
    db_name = new_disposable_db_name("sw-rst")
    _publish_on(stdb, stdb_instance_factory, db_name)
    dsn = stdb.dsn_for(db_name)
    assert stdb.owner_token is not None
    monkeypatch.setenv(STDB_TOKEN_ENV, stdb.owner_token)

    seed_store = open_store(dsn)
    try:
        tokens = _token_map(seed_store.seed_default_test_actors())
    finally:
        seed_store.close()

    # Phase 1: Full lifecycle with explicit Idempotency-Keys through live HTTP gateway #1.
    gw1 = server_factory(dsn, seed_test_actors=False).start()
    creator1 = SwarmariumClient(gw1.base_url, token=tokens["creator-1"])
    worker1 = SwarmariumClient(gw1.base_url, token=tokens["worker-a"])
    reviewer1 = SwarmariumClient(gw1.base_url, token=tokens["reviewer-1"])
    reader1 = SwarmariumClient(gw1.base_url, token=tokens["reader-1"])

    created = creator1.create_work_order(
        title="Full restart durability WO",
        description="Survives engine + gateway stop/restart",
        payload={"generation": 1, "big_int": 9007199254740993},
        idempotency_key="full-rst-create-1",
    )
    wo_id = created["work_order"]["work_order_id"]

    claimed = worker1.claim_work_order(
        wo_id,
        expected_version=1,
        lease_seconds=120,
        idempotency_key="full-rst-claim-1",
    )
    submitted = worker1.submit_work_order(
        wo_id,
        expected_version=2,
        fence_token=1,
        artifact_ref="git://commit/full-rst-1",
        artifact_sha256=SHA_A,
        test_evidence={"pytest": "passed", "exact_n": 9007199254740993},
        reviewer_actor_id="reviewer-1",
        idempotency_key="full-rst-submit-1",
    )
    request, = reviewer1.list_inbox()["messages"]
    saved_ack = reviewer1.record_receipt(request["message_id"], "ACKNOWLEDGED")
    reviewed = reviewer1.review_work_order(
        wo_id,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=SHA_A,
        verdict="APPROVE",
        notes="Verified before full engine restart",
        idempotency_key="full-rst-review-1",
    )
    pre_restart_audit = reader1.get_work_order_audit(wo_id)["events"]
    assert len(pre_restart_audit) == 4
    completion, = worker1.list_inbox()["messages"]

    # Phase 2: Stop BOTH HTTP gateway #1 AND spacetimedb-standalone completely.
    assert gw1.stop() == 0
    stop_res = stdb.stop()
    assert stop_res == stdb.last_stop_result
    assert stop_res.process_stopped is True
    assert stop_res.escalated_to_kill is False

    # Restart spacetimedb-standalone on the EXACT SAME persisted data_dir (NO publish, NO delete-data!).
    stdb.restart()
    gw2 = server_factory(dsn, seed_test_actors=False).start()

    creator2 = SwarmariumClient(gw2.base_url, token=tokens["creator-1"])
    worker2 = SwarmariumClient(gw2.base_url, token=tokens["worker-a"])
    reviewer2 = SwarmariumClient(gw2.base_url, token=tokens["reviewer-1"])
    reader2 = SwarmariumClient(gw2.base_url, token=tokens["reader-1"])

    # Durable state and ordered audit match identically after full engine + gateway restart.
    detail_after = reader2.get_work_order(wo_id)
    assert detail_after["work_order"]["status"] == "APPROVED"
    assert detail_after["work_order"]["version"] == 4
    assert detail_after["work_order"]["payload"]["big_int"] == 9007199254740993
    assert detail_after["submissions"][0]["test_evidence"]["exact_n"] == 9007199254740993
    assert reader2.get_work_order_audit(wo_id)["events"] == pre_restart_audit
    assert reviewer2.record_receipt(request["message_id"], "ACKNOWLEDGED") == saved_ack
    assert worker2.list_inbox()["messages"] == [completion]

    # Exact idempotent replay of ALL 4 pre-restart mutations returns identical receipts, zero duplicates.
    c_st, c_body = creator2.request(
        "POST",
        "/v1/work-orders",
        body={
            "title": "Full restart durability WO",
            "description": "Survives engine + gateway stop/restart",
            "payload": {"generation": 1, "big_int": 9007199254740993},
        },
        idempotency_key="full-rst-create-1",
    )
    assert c_st == 201 and c_body == created

    cl_st, cl_body = worker2.request(
        "POST",
        f"/v1/work-orders/{wo_id}/claim",
        body={"expected_version": 1, "lease_seconds": 120},
        idempotency_key="full-rst-claim-1",
    )
    assert cl_st == 200 and cl_body == claimed

    sub_st, sub_body = worker2.request(
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        body={
            "expected_version": 2,
            "fence_token": 1,
            "artifact_ref": "git://commit/full-rst-1",
            "artifact_sha256": SHA_A,
            "test_evidence": {"pytest": "passed", "exact_n": 9007199254740993},
            "reviewer_actor_id": "reviewer-1",
        },
        idempotency_key="full-rst-submit-1",
    )
    assert sub_st == 201 and sub_body == submitted

    rev_st, rev_body = reviewer2.request(
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        body={
            "expected_version": 3,
            "submission_revision": 1,
            "artifact_sha256": SHA_A,
            "verdict": "APPROVE",
            "notes": "Verified before full engine restart",
        },
        idempotency_key="full-rst-review-1",
    )
    assert rev_st == 201 and rev_body == reviewed

    assert len(reader2.list_work_orders()["work_orders"]) == 1
    assert len(reader2.get_work_order_audit(wo_id)["events"]) == 4

    # Mismatched payload on pre-restart key rejects with 409 IDEMPOTENCY_KEY_MISMATCH.
    with pytest.raises(SwarmariumAPIError) as mm_exc:
        creator2.create_work_order(
            title="Tampered title after restart",
            description="Survives engine + gateway stop/restart",
            payload={"generation": 1, "big_int": 9007199254740993},
            idempotency_key="full-rst-create-1",
        )
    assert mm_exc.value.status_code == 409
    assert mm_exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"

    # Phase 3: Live revocation + second full engine/gateway restart -> revoked replay stays 403!
    admin_store = open_store(dsn, init_schema=False)
    try:
        admin_store.revoke_actor_permission("reviewer-1", "work:review")
    finally:
        admin_store.close()

    with pytest.raises(SwarmariumAPIError) as rev_live_exc:
        reviewer2.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Verified before full engine restart",
            idempotency_key="full-rst-review-1",
        )
    assert rev_live_exc.value.status_code == 403
    assert rev_live_exc.value.code == "PERMISSION_DENIED"

    assert gw2.stop() == 0
    stdb.restart()
    gw3 = server_factory(dsn, seed_test_actors=False).start()
    reviewer3 = SwarmariumClient(gw3.base_url, token=tokens["reviewer-1"])
    assert not reviewer3.list_inbox()["messages"]
    with pytest.raises(SwarmariumAPIError) as denied:
        reviewer3.record_receipt(request["message_id"], "ACKNOWLEDGED")
    assert denied.value.status_code == 403
    reader3 = SwarmariumClient(gw3.base_url, token=tokens["reader-1"])

    with pytest.raises(SwarmariumAPIError) as rev_after_exc:
        reviewer3.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Verified before full engine restart",
            idempotency_key="full-rst-review-1",
        )
    assert rev_after_exc.value.status_code == 403
    assert rev_after_exc.value.code == "PERMISSION_DENIED"
    assert len(reader3.get_work_order_audit(wo_id)["events"]) == 4
    assert gw3.stop() == 0


def test_spacetime_cold_backup_and_restore_probe(
    stdb_instance_factory: Callable[..., ManagedSpacetimeServer],
    server_factory: Callable[..., ManagedServer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline cold copy of persisted standalone data_dir + keys_dir restores durable state cleanly."""
    stdb = stdb_instance_factory(name="backup-src")
    db_name = new_disposable_db_name("sw-bak")
    _publish_on(stdb, stdb_instance_factory, db_name)
    src_dsn = stdb.dsn_for(db_name)
    assert stdb.owner_token is not None
    monkeypatch.setenv(STDB_TOKEN_ENV, stdb.owner_token)

    src_store = open_store(src_dsn)
    try:
        tokens = _token_map(src_store.seed_default_test_actors())
        created = src_store.create_work_order(
            tokens["creator-1"],
            title="Cold backup durability order",
            payload={"backup_probe": True},
            idempotency_key="bak-create-1",
        )
        wo_id = created.body["work_order"]["work_order_id"]
        claimed = src_store.claim_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=1,
            lease_seconds=120,
            idempotency_key="bak-claim-1",
        )
        submitted = src_store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://backup/rev1",
            artifact_sha256=SHA_A,
            test_evidence={"backup": "ok"},
            idempotency_key="bak-submit-1",
        )
        reviewed = src_store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Completed review before cold backup copy",
            idempotency_key="bak-review-1",
        )
        assert reviewed.status_code == 201
        assert reviewed.replayed is False
        assert reviewed.body["work_order"]["status"] == "APPROVED"
        assert reviewed.body["work_order"]["version"] == 4

        pre_detail = src_store.get_work_order(tokens["reader-1"], wo_id)
        assert len(pre_detail["submissions"]) == 1
        assert len(pre_detail["reviews"]) == 1
        pre_audit = src_store.list_audit_events(tokens["reader-1"], work_order_id=wo_id)["events"]
        assert len(pre_audit) == 4
        assert pre_audit[-1]["event_type"] == "WORK_ORDER_REVIEWED"
    finally:
        src_store.close()

    # Stop source engine without forced-kill escalation and take an offline cold copy of data/ + keys/.
    stop_result = stdb.stop()
    assert stop_result == stdb.last_stop_result
    assert stop_result.process_stopped is True
    assert stop_result.escalated_to_kill is False
    assert stop_result.method == ("ctrl_break" if os.name == "nt" else "sigterm")
    assert stop_result.returncode is not None

    tag = uuid.uuid4().hex[:8]
    backup_dir = stdb.run_dir.parent / f"cold-backup-{tag}"
    restore_dir = stdb.run_dir.parent / f"cold-restore-{tag}"
    assert REPO_ROOT.resolve() not in backup_dir.resolve().parents
    assert REPO_ROOT.resolve() not in restore_dir.resolve().parents

    backup_stats = stdb.cold_backup_to(backup_dir)
    assert backup_stats["file_count"] > 0
    assert backup_stats["total_bytes"] > 0
    owner_token_bytes = stdb.owner_token.encode("utf-8")
    for copied_file in backup_dir.rglob("*"):
        if copied_file.is_file():
            assert owner_token_bytes not in copied_file.read_bytes()

    # Restore backup onto a brand-new runtime dir and new loopback port WITHOUT publishing.
    pool = stdb_instance_factory.port_pool  # type: ignore[attr-defined]
    restore_port = pool.acquire()
    restored = stdb.restore_from_cold_backup(
        backup_dir,
        restore_dir,
        port=restore_port,
        port_pool=pool,
    )
    stdb_instance_factory.register(restored, backup_dir)  # type: ignore[attr-defined]

    restored_dsn = restored.dsn_for(db_name)

    # Verify direct store idempotent receipt replay (replayed=True, exact status/body) across all 4 mutations.
    restored_store = open_store(restored_dsn, init_schema=False)
    try:
        create_replay = restored_store.create_work_order(
            tokens["creator-1"],
            title="Cold backup durability order",
            payload={"backup_probe": True},
            idempotency_key="bak-create-1",
        )
        assert create_replay.replayed is True
        assert create_replay.status_code == created.status_code == 201
        assert create_replay.body == created.body

        claim_replay = restored_store.claim_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=1,
            lease_seconds=120,
            idempotency_key="bak-claim-1",
        )
        assert claim_replay.replayed is True
        assert claim_replay.status_code == claimed.status_code == 200
        assert claim_replay.body == claimed.body

        submit_replay = restored_store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://backup/rev1",
            artifact_sha256=SHA_A,
            test_evidence={"backup": "ok"},
            idempotency_key="bak-submit-1",
        )
        assert submit_replay.replayed is True
        assert submit_replay.status_code == submitted.status_code == 201
        assert submit_replay.body == submitted.body

        review_replay = restored_store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Completed review before cold backup copy",
            idempotency_key="bak-review-1",
        )
        assert review_replay.replayed is True
        assert review_replay.status_code == reviewed.status_code == 201
        assert review_replay.body == reviewed.body
    finally:
        restored_store.close()

    gw = server_factory(restored_dsn, seed_test_actors=False).start()
    try:
        reader = SwarmariumClient(gw.base_url, token=tokens["reader-1"])
        creator = SwarmariumClient(gw.base_url, token=tokens["creator-1"])
        worker = SwarmariumClient(gw.base_url, token=tokens["worker-a"])
        reviewer = SwarmariumClient(gw.base_url, token=tokens["reviewer-1"])

        # Verify restored durable order, submission, completed review, and audit trail match pre-copy identically.
        detail = reader.get_work_order(wo_id)
        for field in ("work_order", "lease", "submissions", "reviews"):
            assert detail[field] == pre_detail[field]
        assert int(detail["server_time_ms"]) >= int(pre_detail["server_time_ms"])
        assert detail["work_order"]["status"] == "APPROVED"
        assert detail["work_order"]["version"] == 4
        assert detail["submissions"][0]["artifact_sha256"] == SHA_A
        assert len(detail["reviews"]) == 1
        assert detail["reviews"][0]["verdict"] == "APPROVE"
        assert detail["reviews"][0]["artifact_sha256"] == SHA_A
        assert detail["reviews"][0]["notes"] == "Completed review before cold backup copy"
        restored_audit = reader.get_work_order_audit(wo_id)["events"]
        assert restored_audit == pre_audit
        assert restored_audit[-1]["event_type"] == "WORK_ORDER_REVIEWED"

        # Verify HTTP replay of pre-copy review receipt returns exact status/body with zero duplicate audit rows.
        rev_http_status, rev_http_body = reviewer.request(
            "POST",
            f"/v1/work-orders/{wo_id}/review",
            body={
                "expected_version": 3,
                "submission_revision": 1,
                "artifact_sha256": SHA_A,
                "verdict": "APPROVE",
                "notes": "Completed review before cold backup copy",
            },
            idempotency_key="bak-review-1",
        )
        assert rev_http_status == 201
        assert rev_http_body == reviewed.body
        assert len(reader.get_work_order_audit(wo_id)["events"]) == 4

        # Verify new post-restore state transitions advance global monotonic audit sequence cleanly.
        post_created = creator.create_work_order(
            title="Post-restore continuation order",
            description="Proves monotonic audit sequence continuation after cold restore",
            payload={"post_restore": True},
            idempotency_key="bak-post-create-1",
        )
        wo2_id = post_created["work_order"]["work_order_id"]
        post_claimed = worker.claim_work_order(
            wo2_id,
            expected_version=1,
            lease_seconds=120,
            idempotency_key="bak-post-claim-1",
        )
        assert post_claimed["work_order"]["status"] == "CLAIMED"
        assert post_claimed["work_order"]["version"] == 2

        post_new_events = reader.get_audit(after_seq=int(pre_audit[-1]["seq"]))["events"]
        assert [ev["event_type"] for ev in post_new_events] == [
            "WORK_ORDER_CREATED",
            "WORK_ORDER_CLAIMED",
        ]
        assert [int(ev["seq"]) for ev in post_new_events] == [
            int(pre_audit[-1]["seq"]) + 1,
            int(pre_audit[-1]["seq"]) + 2,
        ]
        assert all(ev["work_order_id"] == wo2_id for ev in post_new_events)
        assert len(reader.get_work_order_audit(wo_id)["events"]) == 4
    finally:
        gw.stop()
