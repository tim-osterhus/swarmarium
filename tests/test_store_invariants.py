"""Transactional store invariant tests (SQLite + live PostgreSQL + local PG dialect/mock).

Covers ratified Swarmarium core protocol requirements 1-11 at the AuthorityStore layer.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from swarmarium.auth import DEFAULT_TEST_ACTORS, hash_token
from swarmarium.models import (
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    StrictJSONDecodeError,
    ValidationError,
    parse_strict_json_object,
)
from swarmarium.store import (
    _PG_AUTHORITY_LOCK_NAMESPACE,
    PostgresStore,
    SqliteStore,
    _normalize_sqlite_path,
    open_store,
)
from tests.conftest import FakeClock, build_schema_scoped_dsn

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _token_map(seeded: list[dict[str, Any]]) -> dict[str, str]:
    return {entry["actor_id"]: entry["token"] for entry in seeded}


def test_actor_seeding_sha256_auth_and_zero_permission_side_effects(
    backend_dsn: tuple[str, str],
) -> None:
    backend, dsn = backend_dsn
    store = open_store(dsn)
    try:
        seeded = store.seed_default_test_actors()
        tokens = _token_map(seeded)
        expected_ids = {spec["actor_id"] for spec in DEFAULT_TEST_ACTORS}
        assert set(tokens.keys()) == expected_ids

        # Idempotent re-seed does not mutate actors or permissions.
        before_snapshot = store.snapshot_actor_permissions()
        seeded_again = store.seed_default_test_actors(overwrite=False)
        assert _token_map(seeded_again) == tokens
        assert store.snapshot_actor_permissions() == before_snapshot

        # Tokens are stored exclusively as SHA-256 hashes, never plaintext.
        actors = store.list_actors()
        assert len(actors) == len(expected_ids)
        for actor in actors:
            raw = tokens[actor.actor_id]
            assert actor.token_hash == hash_token(raw)
            assert actor.token_hash != raw
            assert raw not in actor.token_hash

        if backend == "sqlite":
            conn = sqlite3.connect(dsn)
            try:
                rows = conn.execute(
                    "SELECT actor_id, display_name, token_hash, permissions_json FROM actors"
                ).fetchall()
            finally:
                conn.close()
            serialized = json.dumps(rows)
            for raw in tokens.values():
                assert raw not in serialized

        # Valid auth returns public actor shape without token_hash.
        me = store.authenticate(tokens["creator-1"])
        pub = me.to_public_dict()
        assert pub["actor_id"] == "creator-1"
        assert pub["active"] is True
        assert "token_hash" not in pub

        # Unknown / empty tokens reject with 401 UNAUTHORIZED.
        for bad_tok in ("", "   ", "swarm-test-nonexistent", tokens["creator-1"] + "x"):
            with pytest.raises(AuthenticationError) as exc_info:
                store.authenticate(bad_tok)
            assert exc_info.value.http_status == 401

        # Full lifecycle + unauthorized + conflict + retry attempts cause zero permission drift.
        created = store.create_work_order(
            tokens["creator-1"],
            title="Permission stability check",
            description="Verify no actor permission mutations occur",
            payload={"case": 1},
            idempotency_key="perm-create-1",
        )
        wo_id = created.body["work_order"]["work_order_id"]

        with pytest.raises(AuthorizationError):
            store.create_work_order(tokens["reader-1"], title="Forbidden")
        with pytest.raises(AuthorizationError):
            store.claim_work_order(tokens["reader-1"], wo_id, expected_version=1)

        claimed = store.claim_work_order(
            tokens["worker-a"], wo_id, expected_version=1, idempotency_key="perm-claim-1"
        )
        fence = claimed.body["lease"]["fence_token"]

        with pytest.raises(AuthorizationError):
            store.submit_work_order(
                tokens["worker-b"],
                wo_id,
                expected_version=2,
                fence_token=fence,
                artifact_ref="git://bad",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )

        store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=fence,
            artifact_ref="git://ok",
            artifact_sha256=SHA_A,
            test_evidence={"pytest": "passed"},
            idempotency_key="perm-submit-1",
        )
        store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Looks good",
            idempotency_key="perm-review-1",
        )
        # Replay idempotent review as well
        replayed = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Looks good",
            idempotency_key="perm-review-1",
        )
        assert replayed.replayed is True

        assert store.snapshot_actor_permissions() == before_snapshot

        # Inactive actor rejects with 401 ACTOR_INACTIVE immediately (fresh DB read).
        store.set_actor_active("reader-1", False)
        with pytest.raises(AuthenticationError) as inactive_exc:
            store.authenticate(tokens["reader-1"])
        assert inactive_exc.value.http_status == 401
        assert inactive_exc.value.code == "ACTOR_INACTIVE"
    finally:
        store.close()


def test_full_lifecycle_monotonic_fences_and_durable_audit(
    backend_dsn: tuple[str, str],
) -> None:
    _backend, dsn = backend_dsn
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())

        res_create = store.create_work_order(
            tokens["creator-1"],
            title="Implement feature X",
            description="End-to-end lifecycle test",
            payload={"priority": "p1"},
        )
        assert res_create.status_code == 201
        wo = res_create.body["work_order"]
        wo_id = wo["work_order_id"]
        assert wo["status"] == "OPEN"
        assert wo["version"] == 1
        assert wo["fence_token"] == 0

        # `available` filter tri-state semantics (None / True / False).
        avail_true = store.list_work_orders(tokens["worker-a"], available=True)
        avail_false = store.list_work_orders(tokens["worker-a"], available=False)
        avail_all = store.list_work_orders(tokens["worker-a"], available=None)
        assert [w["work_order_id"] for w in avail_true["work_orders"]] == [wo_id]
        assert avail_false["work_orders"] == []
        assert [w["work_order_id"] for w in avail_all["work_orders"]] == [wo_id]

        # First claim: OPEN -> CLAIMED (v2, fence=1)
        res_claim1 = store.claim_work_order(
            tokens["worker-a"], wo_id, expected_version=1, lease_seconds=60
        )
        assert res_claim1.status_code == 200
        assert res_claim1.body["work_order"]["status"] == "CLAIMED"
        assert res_claim1.body["work_order"]["version"] == 2
        assert res_claim1.body["work_order"]["fence_token"] == 1
        assert res_claim1.body["lease"]["holder_id"] == "worker-a"
        assert res_claim1.body["lease"]["is_active"] is True

        assert store.list_work_orders(tokens["worker-b"], available=True)["work_orders"] == []
        assert len(store.list_work_orders(tokens["worker-b"], available=False)["work_orders"]) == 1

        # First submit: CLAIMED -> SUBMITTED (v3, rev=1)
        res_sub1 = store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://rev1",
            artifact_sha256=SHA_A,
            test_evidence={"passed": 10},
        )
        assert res_sub1.status_code == 201
        assert res_sub1.body["work_order"]["status"] == "SUBMITTED"
        assert res_sub1.body["work_order"]["version"] == 3
        assert res_sub1.body["submission"]["revision"] == 1

        # First review: REQUEST_CHANGES -> CHANGES_REQUESTED (v4)
        res_rev1 = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="REQUEST_CHANGES",
            notes="Add edge-case coverage",
        )
        assert res_rev1.status_code == 201
        assert res_rev1.body["work_order"]["status"] == "CHANGES_REQUESTED"
        assert res_rev1.body["work_order"]["version"] == 4
        assert res_rev1.body["review"]["verdict"] == "REQUEST_CHANGES"

        # Now claimable again!
        avail_after_rc = store.list_work_orders(tokens["worker-b"], available=True)
        assert [w["work_order_id"] for w in avail_after_rc["work_orders"]] == [wo_id]

        # Second claim by worker-b: CHANGES_REQUESTED -> CLAIMED (v5, fence=2)
        res_claim2 = store.claim_work_order(
            tokens["worker-b"], wo_id, expected_version=4, lease_seconds=60
        )
        assert res_claim2.body["work_order"]["version"] == 5
        assert res_claim2.body["work_order"]["fence_token"] == 2
        assert res_claim2.body["lease"]["holder_id"] == "worker-b"

        # Second submit: CLAIMED -> SUBMITTED (v6, rev=2)
        res_sub2 = store.submit_work_order(
            tokens["worker-b"],
            wo_id,
            expected_version=5,
            fence_token=2,
            artifact_ref="git://rev2",
            artifact_sha256=SHA_B,
            test_evidence={"passed": 15},
        )
        assert res_sub2.body["work_order"]["version"] == 6
        assert res_sub2.body["submission"]["revision"] == 2

        # Before approving rev 2, reviewing stale prior rev 1 or rev 1's SHA_A MUST fail 409.
        with pytest.raises(ConflictError) as stale_rev_exc:
            store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version=6,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            )
        assert stale_rev_exc.value.http_status == 409
        assert stale_rev_exc.value.code == "SUBMISSION_REVISION_MISMATCH"

        with pytest.raises(ConflictError) as stale_sha_exc:
            store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version=6,
                submission_revision=2,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            )
        assert stale_sha_exc.value.http_status == 409
        assert stale_sha_exc.value.code == "ARTIFACT_SHA256_MISMATCH"

        # Final review: APPROVE -> APPROVED (v7)
        res_rev2 = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=6,
            submission_revision=2,
            artifact_sha256=SHA_B,
            verdict="APPROVE",
            notes="Verified clean",
        )
        assert res_rev2.body["work_order"]["status"] == "APPROVED"
        assert res_rev2.body["work_order"]["version"] == 7
    finally:
        store.close()

    # Re-open a fresh store on the same DSN and verify full durable state + ordered audit.
    reopened = open_store(dsn)
    try:
        detail = reopened.get_work_order(tokens["reader-1"], wo_id)
        assert detail["work_order"]["status"] == "APPROVED"
        assert detail["work_order"]["version"] == 7
        assert detail["work_order"]["fence_token"] == 2
        assert detail["lease"] is None
        assert [s["revision"] for s in detail["submissions"]] == [1, 2]
        assert [s["artifact_sha256"] for s in detail["submissions"]] == [SHA_A, SHA_B]
        assert [r["verdict"] for r in detail["reviews"]] == [
            "REQUEST_CHANGES",
            "APPROVE",
        ]

        audit = reopened.list_audit_events(tokens["reader-1"], work_order_id=wo_id)
        events = audit["events"]
        assert len(events) == 7
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == 7
        versions = [e["version"] for e in events]
        assert versions == [1, 2, 3, 4, 5, 6, 7]

        # Pagination via after_seq
        tail = reopened.list_audit_events(
            tokens["reader-1"], work_order_id=wo_id, after_seq=seqs[4]
        )
        assert [e["seq"] for e in tail["events"]] == seqs[5:]

        # Unknown work order audit returns 404
        with pytest.raises(NotFoundError) as nf_exc:
            reopened.list_audit_events(tokens["reader-1"], work_order_id="wo-does-not-exist")
        assert nf_exc.value.http_status == 404
    finally:
        reopened.close()


def test_idempotency_replay_mismatch_and_non_poisoning(
    backend_dsn: tuple[str, str],
) -> None:
    _backend, dsn = backend_dsn
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())

        # Invalid idempotency keys reject with 400 INVALID_IDEMPOTENCY_KEY.
        for bad_key in ("", "   ", "bad\nkey", "k" * 129):
            with pytest.raises(BadRequestError) as bad_exc:
                store.create_work_order(
                    tokens["creator-1"], title="Bad key", idempotency_key=bad_key
                )
            assert bad_exc.value.http_status == 400
            assert bad_exc.value.code == "INVALID_IDEMPOTENCY_KEY"

        # Failed unauthorized write MUST NOT poison an idempotency key.
        with pytest.raises(AuthorizationError):
            store.create_work_order(
                tokens["reader-1"], title="No perm", idempotency_key="k-create-1"
            )

        # Valid create with key.
        c1 = store.create_work_order(
            tokens["creator-1"],
            title="Idempotent WO 1",
            description="desc",
            payload={"n": 1},
            idempotency_key="k-create-1",
        )
        assert c1.replayed is False
        wo1_id = c1.body["work_order"]["work_order_id"]

        # Exact replay returns identical receipt with zero extra work orders or audit events.
        c1_replay = store.create_work_order(
            tokens["creator-1"],
            title="Idempotent WO 1",
            description="desc",
            payload={"n": 1},
            idempotency_key="k-create-1",
        )
        assert c1_replay.replayed is True
        assert c1_replay.status_code == c1.status_code
        assert c1_replay.body == c1.body
        assert len(store.list_work_orders(tokens["reader-1"])["work_orders"]) == 1

        # Same key + different payload -> 409 IDEMPOTENCY_KEY_MISMATCH.
        with pytest.raises(ConflictError) as mismatch_exc:
            store.create_work_order(
                tokens["creator-1"],
                title="Different title",
                description="desc",
                payload={"n": 1},
                idempotency_key="k-create-1",
            )
        assert mismatch_exc.value.http_status == 409
        assert mismatch_exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"

        # Create a second work order to test target-id mismatch on claim/submit/review.
        c2 = store.create_work_order(
            tokens["creator-1"], title="Idempotent WO 2", idempotency_key="k-create-2"
        )
        wo2_id = c2.body["work_order"]["work_order_id"]

        # Failed claim (wrong expected_version) MUST NOT poison key.
        with pytest.raises(ConflictError):
            store.claim_work_order(
                tokens["worker-a"],
                wo1_id,
                expected_version=99,
                lease_seconds=60,
                idempotency_key="k-claim-1",
            )

        cl1 = store.claim_work_order(
            tokens["worker-a"],
            wo1_id,
            expected_version=1,
            lease_seconds=60,
            idempotency_key="k-claim-1",
        )
        assert cl1.replayed is False
        cl1_replay = store.claim_work_order(
            tokens["worker-a"],
            wo1_id,
            expected_version=1,
            lease_seconds=60,
            idempotency_key="k-claim-1",
        )
        assert cl1_replay.replayed is True
        assert cl1_replay.body == cl1.body

        # Same claim key against a different work_order_id -> 409 IDEMPOTENCY_KEY_MISMATCH.
        with pytest.raises(ConflictError) as target_exc:
            store.claim_work_order(
                tokens["worker-a"],
                wo2_id,
                expected_version=1,
                lease_seconds=60,
                idempotency_key="k-claim-1",
            )
        assert target_exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"

        # Submit with idempotency key + replay + payload mismatch.
        sub1 = store.submit_work_order(
            tokens["worker-a"],
            wo1_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://art1",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
            idempotency_key="k-submit-1",
        )
        assert sub1.replayed is False
        sub1_replay = store.submit_work_order(
            tokens["worker-a"],
            wo1_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://art1",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
            idempotency_key="k-submit-1",
        )
        assert sub1_replay.replayed is True
        assert sub1_replay.body == sub1.body

        with pytest.raises(ConflictError) as sub_mm:
            store.submit_work_order(
                tokens["worker-a"],
                wo1_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://art1-modified",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
                idempotency_key="k-submit-1",
            )
        assert sub_mm.value.code == "IDEMPOTENCY_KEY_MISMATCH"

        # Review with idempotency key.
        rev1 = store.review_work_order(
            tokens["reviewer-1"],
            wo1_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="ship it",
            idempotency_key="k-review-1",
        )
        assert rev1.replayed is False
        # Composite (actor_id, action, idempotency_key) scoping:
        # 1) Same actor reusing exact same key across a DIFFERENT action succeeds cleanly.
        # 2) A DIFFERENT actor reusing exact same key on the SAME action succeeds cleanly.
        shared_key = "composite-scope-key"
        c_scope = store.create_work_order(
            tokens["creator-1"], title="Scope test WO", idempotency_key=shared_key
        )
        wo_scope_id = c_scope.body["work_order"]["work_order_id"]
        cl_scope = store.claim_work_order(
            tokens["worker-a"],
            wo_scope_id,
            expected_version=1,
            lease_seconds=60,
            idempotency_key=shared_key,
        )
        assert cl_scope.replayed is False
        sub_scope = store.submit_work_order(
            tokens["worker-a"],
            wo_scope_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://scope-ok",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
            idempotency_key=shared_key,
        )
        assert sub_scope.replayed is False

        # Different actor (worker-b) reusing worker-a's exact key "k-claim-1" on wo2_id succeeds.
        cl_other_actor = store.claim_work_order(
            tokens["worker-b"],
            wo2_id,
            expected_version=1,
            lease_seconds=60,
            idempotency_key="k-claim-1",
        )
        assert cl_other_actor.replayed is False
        assert cl_other_actor.body["lease"]["holder_id"] == "worker-b"

        audit_count_before_reopen = len(
            store.list_audit_events(tokens["reader-1"], work_order_id=wo1_id)["events"]
        )
        assert audit_count_before_reopen == 4
    finally:
        store.close()

    # Reopen store and verify all 4 idempotency receipts replay identically with zero extra audit events.
    reopened = open_store(dsn)
    try:
        assert (
            reopened.create_work_order(
                tokens["creator-1"],
                title="Idempotent WO 1",
                description="desc",
                payload={"n": 1},
                idempotency_key="k-create-1",
            ).body
            == c1.body
        )
        assert (
            reopened.claim_work_order(
                tokens["worker-a"],
                wo1_id,
                expected_version=1,
                lease_seconds=60,
                idempotency_key="k-claim-1",
            ).body
            == cl1.body
        )
        assert (
            reopened.submit_work_order(
                tokens["worker-a"],
                wo1_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://art1",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
                idempotency_key="k-submit-1",
            ).body
            == sub1.body
        )
        assert (
            reopened.review_work_order(
                tokens["reviewer-1"],
                wo1_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
                notes="ship it",
                idempotency_key="k-review-1",
            ).body
            == rev1.body
        )
        audit_after = reopened.list_audit_events(tokens["reader-1"], work_order_id=wo1_id)["events"]
        assert len(audit_after) == audit_count_before_reopen
    finally:
        reopened.close()


def test_concurrent_claim_contention_and_concurrent_idempotent_create(
    backend_dsn: tuple[str, str],
) -> None:
    _backend, dsn = backend_dsn
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())
        wo_id = store.create_work_order(
            tokens["creator-1"], title="Contended work order"
        ).body["work_order"]["work_order_id"]

        # 8 threads racing simultaneously to claim the same work order.
        claimant_tokens = [
            tokens["worker-a"],
            tokens["worker-b"],
            tokens["dual-1"],
            tokens["worker-a"],
            tokens["worker-b"],
            tokens["dual-1"],
            tokens["worker-a"],
            tokens["worker-b"],
        ]
        barrier = threading.Barrier(len(claimant_tokens))
        wins: list[dict[str, Any]] = []
        conflicts: list[ConflictError] = []
        unexpected: list[Exception] = []
        lock = threading.Lock()

        def _race_claim(idx: int, tok: str) -> None:
            barrier.wait()
            try:
                res = store.claim_work_order(
                    tok,
                    wo_id,
                    expected_version=1,
                    lease_seconds=60,
                    idempotency_key=f"race-claim-{idx}",
                )
                with lock:
                    wins.append(res.body)
            except ConflictError as exc:
                with lock:
                    conflicts.append(exc)
            except Exception as exc:  # pragma: no cover - assertion guard
                with lock:
                    unexpected.append(exc)

        threads = [
            threading.Thread(target=_race_claim, args=(i, tok))
            for i, tok in enumerate(claimant_tokens)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            assert not t.is_alive()

        assert unexpected == []
        assert len(wins) == 1
        assert len(conflicts) == len(claimant_tokens) - 1
        assert all(c.http_status == 409 for c in conflicts)
        assert wins[0]["work_order"]["version"] == 2
        assert wins[0]["work_order"]["fence_token"] == 1
        assert wins[0]["lease"]["fence_token"] == 1

        # Exactly 2 audit events: create + single winning claim.
        events = store.list_audit_events(tokens["reader-1"], work_order_id=wo_id)["events"]
        assert len(events) == 2

        # Concurrent identical idempotent create: all threads get exact same work_order_id.
        n_create = 4
        c_barrier = threading.Barrier(n_create)
        c_results: list[str] = []
        c_errors: list[Exception] = []

        def _race_create() -> None:
            c_barrier.wait()
            try:
                res = store.create_work_order(
                    tokens["creator-1"],
                    title="Concurrent idempotent create",
                    payload={"shared": True},
                    idempotency_key="shared-create-key",
                )
                with lock:
                    c_results.append(res.body["work_order"]["work_order_id"])
            except Exception as exc:  # pragma: no cover - assertion guard
                with lock:
                    c_errors.append(exc)

        c_threads = [threading.Thread(target=_race_create) for _ in range(n_create)]
        for t in c_threads:
            t.start()
        for t in c_threads:
            t.join(timeout=30.0)
            assert not t.is_alive()

        assert c_errors == []
        assert len(c_results) == n_create
        assert len(set(c_results)) == 1
        all_wos = store.list_work_orders(tokens["reader-1"])["work_orders"]
        assert len(all_wos) == 2
    finally:
        store.close()


def test_deterministic_lease_expiry_takeover_and_submit_rejections(
    sql_backend_dsn: tuple[str, str],
) -> None:
    _backend, dsn = sql_backend_dsn
    clock = FakeClock(1_700_000_000_000)
    store = open_store(dsn, clock_fn=clock)
    try:
        tokens = _token_map(store.seed_default_test_actors())
        wo_id = store.create_work_order(
            tokens["creator-1"], title="Lease expiry & fencing"
        ).body["work_order"]["work_order_id"]

        claim1 = store.claim_work_order(
            tokens["worker-a"], wo_id, expected_version=1, lease_seconds=10
        )
        expires_at = claim1.body["lease"]["lease_expires_at_ms"]
        assert expires_at == 1_700_000_010_000

        # 1 ms BEFORE expiry: active lease blocks takeover.
        clock.set(expires_at - 1)
        assert store.list_work_orders(tokens["worker-b"], available=True)["work_orders"] == []
        with pytest.raises(ConflictError) as active_exc:
            store.claim_work_order(tokens["worker-b"], wo_id, expected_version=2, lease_seconds=10)
        assert active_exc.value.http_status == 409
        assert active_exc.value.code == "ACTIVE_LEASE_CONFLICT"

        # While active: reject non-holder, unauthorized, stale version, wrong fence, invalid schema.
        with pytest.raises(AuthorizationError) as non_holder_exc:
            store.submit_work_order(
                tokens["worker-b"],
                wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://nonholder",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert non_holder_exc.value.http_status == 403
        assert non_holder_exc.value.code == "NOT_LEASE_HOLDER"

        with pytest.raises(AuthorizationError) as unauth_exc:
            store.submit_work_order(
                tokens["reader-1"],
                wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://unauth",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert unauth_exc.value.http_status == 403
        assert unauth_exc.value.code == "PERMISSION_DENIED"

        with pytest.raises(ConflictError) as stale_ver_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=1,
                fence_token=1,
                artifact_ref="git://stale",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert stale_ver_exc.value.code == "VERSION_CONFLICT"

        with pytest.raises(ConflictError) as bad_fence_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=2,
                fence_token=99,
                artifact_ref="git://badfence",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert bad_fence_exc.value.code == "FENCE_TOKEN_MISMATCH"

        # Validation errors: malformed SHA-256 and bool-as-int.
        with pytest.raises(ValidationError) as bad_sha_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://badsha",
                artifact_sha256="A" * 64,  # uppercase rejected
                test_evidence={"ok": True},
            )
        assert bad_sha_exc.value.http_status == 422

        with pytest.raises(ValidationError) as bool_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=True,  # type: ignore[arg-type]
                fence_token=1,
                artifact_ref="git://bool",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert bool_exc.value.http_status == 422

        # Exact expiry boundary (`now_ms == lease_expires_at_ms`).
        clock.set(expires_at)
        detail_exp = store.get_work_order(tokens["reader-1"], wo_id)
        assert detail_exp["lease"]["status"] == "EXPIRED"
        assert detail_exp["lease"]["is_expired"] is True
        assert detail_exp["lease"]["is_active"] is False

        avail_exp = store.list_work_orders(tokens["worker-b"], available=True)
        assert [w["work_order_id"] for w in avail_exp["work_orders"]] == [wo_id]

        # Original holder submit MUST reject with 409 LEASE_EXPIRED.
        with pytest.raises(ConflictError) as exp_sub_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://late",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert exp_sub_exc.value.http_status == 409
        assert exp_sub_exc.value.code == "LEASE_EXPIRED"

        # Worker-b takes over -> monotonic fence_token=2, version=3.
        claim2 = store.claim_work_order(
            tokens["worker-b"], wo_id, expected_version=2, lease_seconds=30
        )
        assert claim2.body["work_order"]["version"] == 3
        assert claim2.body["work_order"]["fence_token"] == 2
        assert claim2.body["lease"]["holder_id"] == "worker-b"

        # Superseded original holder with old fence_token=1 -> 409 FENCE_TOKEN_MISMATCH.
        with pytest.raises(ConflictError) as sup_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=3,
                fence_token=1,
                artifact_ref="git://superseded",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert sup_exc.value.http_status == 409
        assert sup_exc.value.code == "FENCE_TOKEN_MISMATCH"

        # Superseded original holder trying new fence_token=2 -> 403 NOT_LEASE_HOLDER.
        with pytest.raises(AuthorizationError) as nh2_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=3,
                fence_token=2,
                artifact_ref="git://spoof",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
            )
        assert nh2_exc.value.http_status == 403
        assert nh2_exc.value.code == "NOT_LEASE_HOLDER"

        # New holder succeeds cleanly.
        sub_ok = store.submit_work_order(
            tokens["worker-b"],
            wo_id,
            expected_version=3,
            fence_token=2,
            artifact_ref="git://takeover-ok",
            artifact_sha256=SHA_B,
            test_evidence={"ok": True},
        )
        assert sub_ok.body["work_order"]["status"] == "SUBMITTED"
        assert sub_ok.body["work_order"]["version"] == 4
        assert sub_ok.body["submission"]["fence_token"] == 2
    finally:
        store.close()


def test_review_binding_distinct_reviewer_and_revoked_replay_rejection(
    backend_dsn: tuple[str, str],
) -> None:
    _backend, dsn = backend_dsn
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())
        wo_id = store.create_work_order(
            tokens["creator-1"], title="Review integrity check"
        ).body["work_order"]["work_order_id"]

        # dual-1 has both work:submit and work:review.
        store.claim_work_order(tokens["dual-1"], wo_id, expected_version=1, lease_seconds=60)
        store.submit_work_order(
            tokens["dual-1"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://dual-sub",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
        )

        # Distinct reviewer rule: dual-1 CANNOT review its own submission (403).
        with pytest.raises(AuthorizationError) as self_rev_exc:
            store.review_work_order(
                tokens["dual-1"],
                wo_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            )
        assert self_rev_exc.value.http_status == 403
        assert self_rev_exc.value.code == "SELF_REVIEW_FORBIDDEN"

        # Mismatched submission_revision -> 409.
        with pytest.raises(ConflictError) as rev_mm_exc:
            store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version=3,
                submission_revision=2,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            )
        assert rev_mm_exc.value.http_status == 409
        assert rev_mm_exc.value.code == "SUBMISSION_REVISION_MISMATCH"

        # Mismatched artifact_sha256 -> 409.
        with pytest.raises(ConflictError) as sha_mm_exc:
            store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_C,
                verdict="APPROVE",
            )
        assert sha_mm_exc.value.http_status == 409
        assert sha_mm_exc.value.code == "ARTIFACT_SHA256_MISMATCH"

        # Valid review with Idempotency-Key.
        rev_res = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Verified",
            idempotency_key="rev-auth-check-1",
        )
        assert rev_res.replayed is False

        # Replay while still authorized returns cached receipt.
        rev_replay_ok = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Verified",
            idempotency_key="rev-auth-check-1",
        )
        assert rev_replay_ok.replayed is True
        assert rev_replay_ok.body == rev_res.body

        # Revoke work:review from reviewer-1 -> replaying EXACT same request + key MUST reject 403!
        store.revoke_actor_permission("reviewer-1", "work:review")
        with pytest.raises(AuthorizationError) as revoked_exc:
            store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
                notes="Verified",
                idempotency_key="rev-auth-check-1",
            )
        assert revoked_exc.value.http_status == 403
        assert revoked_exc.value.code == "PERMISSION_DENIED"
    finally:
        store.close()


def test_audit_cursor_never_skips_pending_cross_order_commit(
    sql_backend_dsn: tuple[str, str],
) -> None:
    """R1 regression: cross-order pending commit cannot let another order commit ahead of cursor."""
    _backend, dsn = sql_backend_dsn
    store_a = open_store(dsn, init_schema=True)
    store_b = open_store(dsn, init_schema=False)
    reader_store = open_store(dsn, init_schema=False)
    release_a = threading.Event()
    try:
        tokens = _token_map(store_a.seed_default_test_actors())
        wo_a = store_a.create_work_order(tokens["creator-1"], title="Order A").body[
            "work_order"
        ]["work_order_id"]
        wo_b = store_a.create_work_order(tokens["creator-1"], title="Order B").body[
            "work_order"
        ]["work_order_id"]

        baseline_events = reader_store.list_audit_events(tokens["reader-1"])["events"]
        assert len(baseline_events) == 2
        cursor_seq = baseline_events[-1]["seq"]

        # Pause Writer A strictly AFTER allocating seq_a inside its open uncommitted txn.
        orig_insert_audit = store_a._insert_audit_event
        a_allocated = threading.Event()
        seq_a_holder: dict[str, int] = {}

        def _paused_insert_audit(*args: Any, **kwargs: Any) -> int:
            seq = orig_insert_audit(*args, **kwargs)
            if kwargs.get("work_order_id") == wo_a:
                seq_a_holder["seq"] = seq
                a_allocated.set()
                release_a.wait(timeout=15.0)
            return seq

        store_a._insert_audit_event = _paused_insert_audit  # type: ignore[method-assign]

        a_errors: list[BaseException] = []
        b_errors: list[BaseException] = []
        b_done = threading.Event()

        def _run_a() -> None:
            try:
                store_a.claim_work_order(
                    tokens["worker-a"], wo_a, expected_version=1, lease_seconds=60
                )
            except BaseException as exc:  # pragma: no cover - assertion guard
                a_errors.append(exc)

        thread_a = threading.Thread(target=_run_a)
        thread_a.start()
        assert a_allocated.wait(timeout=10.0), "Writer A did not allocate audit seq in time"
        seq_a = seq_a_holder["seq"]
        assert seq_a > cursor_seq

        b_connected = threading.Event()
        orig_open_raw_b = getattr(store_b, "_open_raw_connection", None)
        if store_b.backend == "sqlite" and callable(orig_open_raw_b):

            def _tracked_open_raw() -> Any:
                conn = orig_open_raw_b()
                b_connected.set()
                return conn

            store_b._open_raw_connection = _tracked_open_raw  # type: ignore[method-assign]

        def _run_b() -> None:
            try:
                store_b.claim_work_order(
                    tokens["worker-b"], wo_b, expected_version=1, lease_seconds=60
                )
            except BaseException as exc:  # pragma: no cover - assertion guard
                b_errors.append(exc)
            finally:
                b_done.set()

        thread_b = threading.Thread(target=_run_b)
        thread_b.start()

        # Deterministically observe Writer B serialized behind uncommitted Writer A.
        if store_b.backend == "postgres":
            b_observed_blocked = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if b_done.is_set():
                    break
                with reader_store._transaction(write=False) as conn:
                    cur = conn.cursor()
                    try:
                        cur.execute(
                            "SELECT 1 FROM pg_locks "
                            "WHERE locktype = 'advisory' "
                            "  AND objsubid = 2 "
                            "  AND classid = %s::oid "
                            "  AND NOT granted "
                            "  AND database = ("
                            "    SELECT oid FROM pg_database WHERE datname = current_database()"
                            "  )",
                            (_PG_AUTHORITY_LOCK_NAMESPACE,),
                        )
                        if cur.fetchone() is not None:
                            b_observed_blocked = True
                            break
                    finally:
                        cur.close()
                time.sleep(0.02)
            assert not b_done.is_set(), (
                "Writer B committed ahead of uncommitted Writer A across work orders!"
            )
            assert b_observed_blocked is True, (
                "Writer B was not observed waiting on PostgreSQL authority advisory lock"
            )
        else:
            assert b_connected.wait(timeout=5.0), "Writer B did not open SQLite connection"
            assert not b_done.wait(timeout=0.25), (
                "Writer B committed ahead of uncommitted Writer A on SQLite!"
            )

        # Independent reader MUST NOT block on the write lock and MUST NOT see B ahead of A.
        in_flight = reader_store.list_audit_events(
            tokens["reader-1"], after_seq=cursor_seq
        )["events"]
        if in_flight:  # pragma: no cover - would fail on unfixed PG
            cursor_seq = in_flight[-1]["seq"]
        assert in_flight == [], f"Audit cursor observed out-of-order commit: {in_flight!r}"

        # Release Writer A; both transactions commit in strict audit-sequence order.
        release_a.set()
        thread_a.join(timeout=15.0)
        thread_b.join(timeout=15.0)
        assert not thread_a.is_alive() and not thread_b.is_alive()
        assert a_errors == []
        assert b_errors == []

        delivered = reader_store.list_audit_events(
            tokens["reader-1"], after_seq=cursor_seq
        )["events"]
        assert len(delivered) == 2
        assert [e["work_order_id"] for e in delivered] == [wo_a, wo_b]
        assert [e["event_type"] for e in delivered] == [
            "WORK_ORDER_CLAIMED",
            "WORK_ORDER_CLAIMED",
        ]
        assert delivered[0]["seq"] == seq_a
        assert delivered[0]["seq"] < delivered[1]["seq"]
        assert (
            reader_store.list_audit_events(
                tokens["reader-1"], after_seq=delivered[-1]["seq"]
            )["events"]
            == []
        )

        # Rollback releases the authority write lock cleanly so another writer proceeds immediately.
        store_a._insert_audit_event = orig_insert_audit  # type: ignore[method-assign]
        with pytest.raises(ConflictError) as rollback_exc:
            store_a.claim_work_order(
                tokens["worker-a"], wo_a, expected_version=99, lease_seconds=60
            )
        assert rollback_exc.value.code == "VERSION_CONFLICT"

        sub_b = store_b.submit_work_order(
            tokens["worker-b"],
            wo_b,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://post-rollback-ok",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
        )
        assert sub_b.status_code == 201
        assert sub_b.body["work_order"]["status"] == "SUBMITTED"
    finally:
        release_a.set()
        reader_store.close()
        store_b.close()
        store_a.close()


def test_get_work_order_snapshot_coherent_across_concurrent_submit_and_review(
    sql_backend_dsn: tuple[str, str],
) -> None:
    """R2 regression: get_work_order returns a single coherent MVCC snapshot across concurrent writes."""
    _backend, dsn = sql_backend_dsn
    writer_store = open_store(dsn, init_schema=True)
    reader_store = open_store(dsn, init_schema=False)
    release_1 = threading.Event()
    release_2 = threading.Event()
    try:
        tokens = _token_map(writer_store.seed_default_test_actors())
        orig_load_wo = reader_store._load_work_order

        # Sub-case 1: CLAIMED -> concurrent submit AND approve while reader is mid-get_work_order.
        wo_1 = writer_store.create_work_order(
            tokens["creator-1"], title="Snapshot subcase 1"
        ).body["work_order"]["work_order_id"]
        writer_store.claim_work_order(
            tokens["worker-a"], wo_1, expected_version=1, lease_seconds=60
        )

        loaded_1 = threading.Event()

        def _paused_load_1(*args: Any, **kwargs: Any) -> Any:
            wo = orig_load_wo(*args, **kwargs)
            if wo.work_order_id == wo_1:
                loaded_1.set()
                release_1.wait(timeout=15.0)
            return wo

        reader_store._load_work_order = _paused_load_1  # type: ignore[method-assign]

        snap_1_holder: dict[str, Any] = {}
        err_1: list[BaseException] = []

        def _read_1() -> None:
            try:
                snap_1_holder["detail"] = reader_store.get_work_order(
                    tokens["reader-1"], wo_1
                )
            except BaseException as exc:  # pragma: no cover - assertion guard
                err_1.append(exc)

        t1 = threading.Thread(target=_read_1)
        t1.start()
        assert loaded_1.wait(timeout=10.0), "Reader did not load work_order wo_1 in time"

        # Commit BOTH submit (v3, rev 1) and review APPROVE (v4) concurrently!
        writer_store.submit_work_order(
            tokens["worker-a"],
            wo_1,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://snap-1",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
        )
        writer_store.review_work_order(
            tokens["reviewer-1"],
            wo_1,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Approved during concurrent read",
        )

        release_1.set()
        t1.join(timeout=15.0)
        assert not t1.is_alive()
        assert err_1 == []

        snap_1 = snap_1_holder["detail"]
        assert snap_1["work_order"]["status"] == "CLAIMED"
        assert snap_1["work_order"]["version"] == 2
        assert snap_1["work_order"]["latest_submission_rev"] == 0
        assert snap_1["lease"] is not None and snap_1["lease"]["is_active"] is True
        assert snap_1["submissions"] == []
        assert snap_1["reviews"] == []

        reader_store._load_work_order = orig_load_wo  # type: ignore[method-assign]
        fresh_1 = reader_store.get_work_order(tokens["reader-1"], wo_1)
        assert fresh_1["work_order"]["status"] == "APPROVED"
        assert fresh_1["work_order"]["version"] == 4
        assert fresh_1["work_order"]["latest_submission_rev"] == 1
        assert len(fresh_1["submissions"]) == 1
        assert len(fresh_1["reviews"]) == 1

        # Sub-case 2: SUBMITTED -> concurrent REQUEST_CHANGES review while reader is mid-get_work_order.
        wo_2 = writer_store.create_work_order(
            tokens["creator-1"], title="Snapshot subcase 2"
        ).body["work_order"]["work_order_id"]
        writer_store.claim_work_order(
            tokens["worker-a"], wo_2, expected_version=1, lease_seconds=60
        )
        writer_store.submit_work_order(
            tokens["worker-a"],
            wo_2,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://snap-2",
            artifact_sha256=SHA_B,
            test_evidence={"ok": True},
        )

        loaded_2 = threading.Event()

        def _paused_load_2(*args: Any, **kwargs: Any) -> Any:
            wo = orig_load_wo(*args, **kwargs)
            if wo.work_order_id == wo_2:
                loaded_2.set()
                release_2.wait(timeout=15.0)
            return wo

        reader_store._load_work_order = _paused_load_2  # type: ignore[method-assign]

        snap_2_holder: dict[str, Any] = {}
        err_2: list[BaseException] = []

        def _read_2() -> None:
            try:
                snap_2_holder["detail"] = reader_store.get_work_order(
                    tokens["reader-1"], wo_2
                )
            except BaseException as exc:  # pragma: no cover - assertion guard
                err_2.append(exc)

        t2 = threading.Thread(target=_read_2)
        t2.start()
        assert loaded_2.wait(timeout=10.0), "Reader did not load work_order wo_2 in time"

        writer_store.review_work_order(
            tokens["reviewer-1"],
            wo_2,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_B,
            verdict="REQUEST_CHANGES",
            notes="Needs tweak",
        )

        release_2.set()
        t2.join(timeout=15.0)
        assert not t2.is_alive()
        assert err_2 == []

        snap_2 = snap_2_holder["detail"]
        assert snap_2["work_order"]["status"] == "SUBMITTED"
        assert snap_2["work_order"]["version"] == 3
        assert len(snap_2["submissions"]) == 1
        assert snap_2["reviews"] == []

        reader_store._load_work_order = orig_load_wo  # type: ignore[method-assign]
        fresh_2 = reader_store.get_work_order(tokens["reader-1"], wo_2)
        assert fresh_2["work_order"]["status"] == "CHANGES_REQUESTED"
        assert fresh_2["work_order"]["version"] == 4
        assert len(fresh_2["submissions"]) == 1
        assert len(fresh_2["reviews"]) == 1
        assert fresh_2["reviews"][0]["verdict"] == "REQUEST_CHANGES"
    finally:
        release_1.set()
        release_2.set()
        reader_store.close()
        writer_store.close()


# ---------------------------------------------------------------------------
# Local always-on PostgresStore dialect / mock unit tests (Req 11)
# ---------------------------------------------------------------------------


class _FakePsycopg3UniqueViolation(Exception):
    """psycopg v3 style unique violation (sqlstate only, no pgcode)."""

    def __init__(self, msg: str = "duplicate key value violates unique constraint") -> None:
        super().__init__(msg)
        self.sqlstate = "23505"


class _FakePsycopg2UniqueViolation(Exception):
    """psycopg2 v2 style unique violation (pgcode only, no sqlstate)."""

    def __init__(self, msg: str = "duplicate key value violates unique constraint") -> None:
        super().__init__(msg)
        self.pgcode = "23505"


class _FakePGCursor:
    def __init__(self, conn: "_FakePGConnection") -> None:
        self._conn = conn
        self.description: list[tuple[str, ...]] | None = None
        self._rows: list[tuple[Any, ...]] = []
        self.rowcount = 0

    def __enter__(self) -> "_FakePGCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._conn.executed.append((sql, params))
        handler = self._conn.on_execute
        if handler is not None:
            cols, rows = handler(sql, params, self._conn)
            self.description = [(c,) for c in cols] if cols is not None else None
            self._rows = list(rows)
            self.rowcount = len(self._rows)
        else:
            self.description = None
            self._rows = []
            self.rowcount = 0

    def fetchone(self) -> tuple[Any, ...] | None:
        if not self._rows:
            return None
        return self._rows.pop(0)

    def fetchall(self) -> list[tuple[Any, ...]]:
        out = list(self._rows)
        self._rows.clear()
        return out

    def close(self) -> None:
        return None


class _FakePGConnection:
    def __init__(
        self,
        dsn: str,
        on_execute: Any = None,
    ) -> None:
        self.dsn = dsn
        self.on_execute = on_execute
        self.autocommit = True  # Store must force False
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> _FakePGCursor:
        return _FakePGCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def _normalize_sql(sql: str) -> str:
    return " ".join(sql.split()).upper()


def _assert_pg_write_preamble(conn: _FakePGConnection) -> None:
    assert conn.autocommit is False
    assert len(conn.executed) >= 2
    assert (
        _normalize_sql(conn.executed[0][0])
        == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE"
    )
    assert (
        _normalize_sql(conn.executed[1][0])
        == "SELECT PG_ADVISORY_XACT_LOCK(%S, HASHTEXT(COALESCE(CURRENT_SCHEMA(), '')))"
    )
    lock_params = conn.executed[1][1]
    assert lock_params == (_PG_AUTHORITY_LOCK_NAMESPACE,)
    ns = lock_params[0]
    assert type(ns) is int and -(2**31) <= ns < 2**31 and ns == 0x53574152
    for sql, _ in conn.executed:
        assert "?" not in sql, f"Unexpected SQLite '?' placeholder in PG SQL: {sql}"
        assert "PG_ADVISORY_LOCK(" not in _normalize_sql(sql), (
            f"Session-level pg_advisory_lock is forbidden: {sql}"
        )


def _assert_pg_read_preamble(conn: _FakePGConnection) -> None:
    assert conn.autocommit is False
    assert len(conn.executed) >= 1
    assert (
        _normalize_sql(conn.executed[0][0])
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    for sql, _ in conn.executed:
        norm = _normalize_sql(sql)
        assert "?" not in sql, f"Unexpected SQLite '?' placeholder in PG SQL: {sql}"
        assert "PG_ADVISORY_XACT_LOCK" not in norm
        assert "PG_ADVISORY_LOCK(" not in norm


def test_build_schema_scoped_dsn_preserves_query_params() -> None:
    base = "postgresql://user:pw@db.example:5432/app?sslmode=require&options=-cstatement_timeout%3D5000"
    scoped = build_schema_scoped_dsn(base, "swarmarium_test_0123456789ab")
    assert "sslmode=require" in scoped
    assert "search_path%3Dswarmarium_test_0123456789ab" in scoped
    assert "statement_timeout%3D5000" in scoped

    # postgres:// scheme is also accepted.
    scoped_short = build_schema_scoped_dsn(
        "postgres://user:pw@db.example:5432/app", "swarmarium_test_0123456789ab"
    )
    assert scoped_short.startswith("postgres://")
    assert "search_path%3Dswarmarium_test_0123456789ab" in scoped_short

    # Unsafe schema names rejected.
    with pytest.raises(ValueError):
        build_schema_scoped_dsn(base, "public; DROP TABLE actors;--")

    # Non-PostgreSQL URI / libpq keyword DSN rejected loudly.
    for bad_dsn in ("host=127.0.0.1 dbname=swarmarium", "sqlite:///local.db", "http://127.0.0.1"):
        with pytest.raises(ValueError):
            build_schema_scoped_dsn(bad_dsn, "swarmarium_test_0123456789ab")

    # open_store selects PostgresStore for both postgresql:// and postgres:// schemes.
    assert isinstance(
        open_store("postgresql://u:p@127.0.0.1:5432/db", init_schema=False), PostgresStore
    )
    assert isinstance(
        open_store("postgres://u:p@127.0.0.1:5432/db", init_schema=False), PostgresStore
    )


def test_postgres_store_dialect_ddl_for_update_and_dsn_preservation() -> None:
    captured_conns: list[_FakePGConnection] = []
    dsn = (
        "postgresql://tester:secret@127.0.0.1:5432/swarmarium"
        "?sslmode=disable&options=-csearch_path%3Dswarmarium_test_abcdef012345"
    )
    now = 1_700_000_000_000
    worker_tok = "swarm-test-worker-a"
    worker_hash = hash_token(worker_tok)
    wo_id = "wo-pg-mock-1"

    def _on_execute(
        sql: str, params: Any, _conn: _FakePGConnection
    ) -> tuple[list[str] | None, list[tuple[Any, ...]]]:
        norm = " ".join(sql.split()).upper()
        # Ensure PostgresStore NEVER uses SQLite '?' placeholders.
        assert "?" not in sql, f"Unexpected SQLite '?' placeholder in PG SQL: {sql}"

        if norm.startswith("SELECT") and "FROM ACTORS" in norm:
            cols = [
                "actor_id",
                "display_name",
                "token_hash",
                "permissions_json",
                "active",
                "created_at_ms",
                "updated_at_ms",
            ]
            row = (
                "worker-a",
                "Worker A",
                worker_hash,
                json.dumps(["work:read", "work:claim", "work:submit"]),
                1,
                now,
                now,
            )
            return cols, [row]

        if norm.startswith("SELECT") and "FROM IDEMPOTENCY_RECORDS" in norm:
            return ["request_hash", "response_status", "response_body_json"], []

        if norm.startswith("SELECT") and "FROM WORK_ORDERS" in norm:
            cols = [
                "work_order_id",
                "title",
                "description",
                "payload_json",
                "status",
                "version",
                "fence_token",
                "created_by",
                "active_holder_id",
                "claimed_at_ms",
                "lease_expires_at_ms",
                "latest_submission_rev",
                "created_at_ms",
                "updated_at_ms",
            ]
            row = (
                wo_id,
                "Mock PG WO",
                "",
                "{}",
                "OPEN",
                1,
                0,
                "creator-1",
                None,
                None,
                None,
                0,
                now,
                now,
            )
            return cols, [row]

        if norm.startswith("INSERT INTO AUDIT_EVENTS"):
            assert "RETURNING SEQ" in norm
            return ["seq"], [(1,)]

        return None, []

    def _connect_fn(passed_dsn: str) -> _FakePGConnection:
        assert passed_dsn == dsn
        conn = _FakePGConnection(passed_dsn, on_execute=_on_execute)
        captured_conns.append(conn)
        return conn

    store = PostgresStore(
        dsn, clock_fn=lambda: now, connect_fn=_connect_fn, init_schema=False
    )
    assert store.backend == "postgres"
    store.init_schema()

    ddl_sql = "\n".join(sql for sql, _ in captured_conns[0].executed)
    _assert_pg_write_preamble(captured_conns[0])
    assert "BIGSERIAL PRIMARY KEY" in ddl_sql.upper()
    assert "AUTOINCREMENT" not in ddl_sql.upper()
    assert captured_conns[0].commits == 1
    assert captured_conns[0].closed is True

    # Claim exercises R1 write lock preamble, %s placeholders, FOR UPDATE row lock, RETURNING seq, and commit.
    res = store.claim_work_order(
        worker_tok, wo_id, expected_version=1, lease_seconds=60, idempotency_key="pg-claim-1"
    )
    assert res.status_code == 200
    assert res.body["work_order"]["status"] == "CLAIMED"
    assert res.body["work_order"]["version"] == 2
    assert res.body["work_order"]["fence_token"] == 1

    claim_conn = captured_conns[-1]
    _assert_pg_write_preamble(claim_conn)
    claim_sqls = [" ".join(sql.split()).upper() for sql, _ in claim_conn.executed]
    assert any("FROM WORK_ORDERS" in s and "FOR UPDATE" in s for s in claim_sqls)
    assert any("%S" in s for s in claim_sqls)
    assert claim_conn.commits == 1
    assert claim_conn.rollbacks == 0
    assert claim_conn.closed is True

    # Error path (stale expected_version -> 409) rolls back cleanly with zero commits.
    with pytest.raises(ConflictError) as conflict_exc:
        store.claim_work_order(worker_tok, wo_id, expected_version=99, lease_seconds=60)
    assert conflict_exc.value.code == "VERSION_CONFLICT"
    err_conn = captured_conns[-1]
    _assert_pg_write_preamble(err_conn)
    assert err_conn.commits == 0
    assert err_conn.rollbacks == 1
    assert err_conn.closed is True


def test_postgres_store_r1_write_lock_and_r2_read_snapshot_preambles() -> None:
    """Verify R1 write advisory lock & R2 REPEATABLE READ READ ONLY across all PG write/read paths."""
    now = 1_700_000_000_000
    creator_tok = "swarm-test-creator-1"
    creator_hash = hash_token(creator_tok)
    wo_id = "wo-pg-r1r2-1"
    conns: list[_FakePGConnection] = []
    missing_actor_mode = {"missing": False}

    def _on_execute(
        sql: str, params: Any, _conn: _FakePGConnection
    ) -> tuple[list[str] | None, list[tuple[Any, ...]]]:
        norm = _normalize_sql(sql)
        assert "?" not in sql
        if norm.startswith("SELECT PG_ADVISORY_XACT_LOCK"):
            return ["pg_advisory_xact_lock"], [(None,)]
        if norm == "SELECT 1":
            return ["?column?"], [(1,)]
        if norm.startswith("SELECT") and "FROM ACTORS" in norm:
            if missing_actor_mode["missing"]:
                return [
                    "actor_id",
                    "display_name",
                    "token_hash",
                    "permissions_json",
                    "active",
                    "created_at_ms",
                    "updated_at_ms",
                ], []
            return [
                "actor_id",
                "display_name",
                "token_hash",
                "permissions_json",
                "active",
                "created_at_ms",
                "updated_at_ms",
            ], [
                (
                    "creator-1",
                    "Creator 1",
                    creator_hash,
                    json.dumps(["work:create", "work:read", "work:review"]),
                    1,
                    now,
                    now,
                )
            ]
        if norm.startswith("SELECT") and "FROM IDEMPOTENCY_RECORDS" in norm:
            return ["request_hash", "response_status", "response_body_json"], []
        if norm.startswith("SELECT") and "FROM WORK_ORDERS" in norm:
            return [
                "work_order_id",
                "title",
                "description",
                "payload_json",
                "status",
                "version",
                "fence_token",
                "created_by",
                "active_holder_id",
                "claimed_at_ms",
                "lease_expires_at_ms",
                "latest_submission_rev",
                "created_at_ms",
                "updated_at_ms",
            ], [
                (
                    wo_id,
                    "PG R1/R2 WO",
                    "",
                    "{}",
                    "OPEN",
                    1,
                    0,
                    "creator-1",
                    None,
                    None,
                    None,
                    0,
                    now,
                    now,
                )
            ]
        if norm.startswith("SELECT") and "FROM SUBMISSIONS" in norm:
            return [
                "submission_id",
                "work_order_id",
                "revision",
                "submitter_actor_id",
                "fence_token",
                "artifact_ref",
                "artifact_sha256",
                "test_evidence_json",
                "created_at_ms",
            ], []
        if norm.startswith("SELECT") and "FROM REVIEWS" in norm:
            return [
                "review_id",
                "work_order_id",
                "submission_revision",
                "artifact_sha256",
                "reviewer_actor_id",
                "verdict",
                "notes",
                "created_at_ms",
            ], []
        if norm.startswith("SELECT") and "FROM AUDIT_EVENTS" in norm:
            return [
                "seq",
                "event_type",
                "work_order_id",
                "actor_id",
                "version",
                "fence_token",
                "payload_json",
                "created_at_ms",
            ], []
        if norm.startswith("INSERT INTO AUDIT_EVENTS"):
            return ["seq"], [(1,)]
        return None, []

    def _connect_fn(dsn: str) -> _FakePGConnection:
        c = _FakePGConnection(dsn, on_execute=_on_execute)
        conns.append(c)
        return c

    store = PostgresStore(
        "postgresql://u:p@127.0.0.1:5432/db",
        clock_fn=lambda: now,
        connect_fn=_connect_fn,
        init_schema=False,
    )

    # Write paths (R1): init_schema, create_work_order, set_actor_permissions, revoke_actor_permission, set_actor_active
    store.init_schema()
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    store.create_work_order(creator_tok, title="PG write check", idempotency_key="pg-w-1")
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    store.set_actor_permissions("creator-1", ["work:create", "work:read"])
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    store.revoke_actor_permission("creator-1", "work:review")
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    store.set_actor_active("creator-1", True)
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    # Missing actor on permission/active mutations rolls back cleanly after acquiring write txn.
    missing_actor_mode["missing"] = True
    with pytest.raises(NotFoundError):
        store.set_actor_permissions("ghost", ["work:read"])
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 0 and conns[-1].rollbacks == 1 and conns[-1].closed is True

    with pytest.raises(NotFoundError):
        store.set_actor_active("ghost", False)
    _assert_pg_write_preamble(conns[-1])
    assert conns[-1].commits == 0 and conns[-1].rollbacks == 1 and conns[-1].closed is True
    missing_actor_mode["missing"] = False

    # Read paths (R2): health_check, authenticate, get_work_order, list_work_orders, list_audit_events
    assert store.health_check()["backend"] == "postgres"
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    assert store.authenticate(creator_tok).actor_id == "creator-1"
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    assert store.get_work_order(creator_tok, wo_id)["work_order"]["work_order_id"] == wo_id
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    assert len(store.list_work_orders(creator_tok)["work_orders"]) == 1
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True

    assert store.list_audit_events(creator_tok, work_order_id=wo_id)["events"] == []
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1 and conns[-1].closed is True


@pytest.mark.parametrize(
    "exc_cls",
    [_FakePsycopg3UniqueViolation, _FakePsycopg2UniqueViolation],
    ids=["psycopg3-sqlstate", "psycopg2-pgcode"],
)
def test_postgres_store_23505_idempotent_create_recovery_and_mismatch(
    exc_cls: type[Exception],
) -> None:
    now = 1_700_000_000_000
    creator_tok = "swarm-test-creator-1"
    creator_hash = hash_token(creator_tok)
    cached_body = {
        "work_order": {
            "work_order_id": "wo-cached-1",
            "title": "Race create",
            "description": "",
            "payload": {},
            "status": "OPEN",
            "version": 1,
            "fence_token": 0,
            "created_by": "creator-1",
            "active_holder_id": None,
            "claimed_at_ms": None,
            "lease_expires_at_ms": None,
            "latest_submission_rev": 0,
            "created_at_ms": now,
            "updated_at_ms": now,
        }
    }

    stored_hash_holder: dict[str, str | None] = {"hash": None, "mismatch": False}
    conns: list[_FakePGConnection] = []

    def _on_execute(
        sql: str, params: Any, _conn: _FakePGConnection
    ) -> tuple[list[str] | None, list[tuple[Any, ...]]]:
        norm = " ".join(sql.split()).upper()
        if norm.startswith("SELECT") and "FROM ACTORS" in norm:
            cols = [
                "actor_id",
                "display_name",
                "token_hash",
                "permissions_json",
                "active",
                "created_at_ms",
                "updated_at_ms",
            ]
            return cols, [
                (
                    "creator-1",
                    "Creator 1",
                    creator_hash,
                    json.dumps(["work:create", "work:read"]),
                    1,
                    now,
                    now,
                )
            ]

        if norm.startswith("SELECT") and "FROM IDEMPOTENCY_RECORDS" in norm:
            if stored_hash_holder["hash"] is None:
                return ["request_hash", "response_status", "response_body_json"], []
            h = (
                hashlib.sha256(b"different").hexdigest()
                if stored_hash_holder["mismatch"]
                else stored_hash_holder["hash"]
            )
            return (
                ["request_hash", "response_status", "response_body_json"],
                [(h, 201, json.dumps(cached_body))],
            )

        if norm.startswith("INSERT INTO AUDIT_EVENTS"):
            return ["seq"], [(1,)]

        if norm.startswith("INSERT INTO IDEMPOTENCY_RECORDS"):
            # Capture the exact request_hash computed by the store, then simulate 23505 race.
            # params order: (actor_id, action, idempotency_key, request_hash, ...)
            stored_hash_holder["hash"] = str(params[3])
            raise exc_cls()

        return None, []

    def _connect_fn(dsn: str) -> _FakePGConnection:
        c = _FakePGConnection(dsn, on_execute=_on_execute)
        conns.append(c)
        return c

    store = PostgresStore(
        "postgresql://u:p@127.0.0.1:5432/db",
        clock_fn=lambda: now,
        connect_fn=_connect_fn,
        init_schema=False,
    )

    # Matching request_hash after 23505 -> rolls back and returns cached receipt.
    res = store.create_work_order(
        creator_tok, title="Race create", idempotency_key="race-k1"
    )
    assert res.replayed is True
    assert res.status_code == 201
    assert res.body == cached_body
    assert len(conns) >= 2
    _assert_pg_write_preamble(conns[-2])
    assert conns[-2].rollbacks == 1
    _assert_pg_read_preamble(conns[-1])
    assert conns[-1].commits == 1

    # Mismatched request_hash after 23505 -> raises 409 IDEMPOTENCY_KEY_MISMATCH.
    stored_hash_holder["hash"] = None
    stored_hash_holder["mismatch"] = True
    with pytest.raises(ConflictError) as mm_exc:
        store.create_work_order(
            creator_tok, title="Race create", idempotency_key="race-k2"
        )
    assert mm_exc.value.http_status == 409
    assert mm_exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"


def test_postgres_store_missing_driver_gives_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name in ("psycopg", "psycopg2"):
            raise ImportError(f"Simulated missing driver: {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)

    # Also patch importlib.import_module in case PostgresStore uses it.
    import importlib

    real_import_module = importlib.import_module

    def _blocked_import_module(name: str, package: str | None = None) -> Any:
        if name in ("psycopg", "psycopg2"):
            raise ImportError(f"Simulated missing driver: {name}")
        return real_import_module(name, package=package)

    monkeypatch.setattr(importlib, "import_module", _blocked_import_module)

    # Lazy construction succeeds when init_schema=False; connecting gives a clear error.
    store = PostgresStore("postgresql://u:p@127.0.0.1:5432/db", init_schema=False)
    with pytest.raises((ImportError, RuntimeError)) as exc_info:
        store.health_check()
    msg = str(exc_info.value).lower()
    assert "psycopg" in msg

    # Default init_schema=True also surfaces the clear missing-driver error immediately.
    with pytest.raises((ImportError, RuntimeError)) as init_exc:
        PostgresStore("postgresql://u:p@127.0.0.1:5432/db")
    assert "psycopg" in str(init_exc.value).lower()


def test_open_store_and_sqlite_store_reject_unrecognized_uri_schemes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 regression: unrecognized explicit URI schemes fail before SQLite fallback with zero FS/secret leaks."""
    monkeypatch.chdir(tmp_path)

    bad_dsns = [
        "mysql://user:secretpass@dbhost.internal/app",
        "http://user:secretpass@127.0.0.1:8000/v1",
        "postgresql+psycopg://user:secretpass@dbhost.internal:5432/app",
        "file:///tmp/swarmarium_should_not_exist.db",
        "FTP://user:secretpass@dbhost.internal/file.db",
    ]
    for bad_dsn in bad_dsns:
        for factory in (open_store, SqliteStore):
            with pytest.raises(ValueError) as exc_info:
                factory(bad_dsn)
            msg = str(exc_info.value)
            assert "secretpass" not in msg
            assert "dbhost.internal" not in msg
            assert "user:" not in msg
            assert bad_dsn not in msg
            assert list(tmp_path.iterdir()) == [], (
                f"Unexpected filesystem side effect for {bad_dsn!r}: {list(tmp_path.iterdir())}"
            )

    # Valid SQLite forms (plain path, nested Path, :memory:, sqlite://, sqlite:///, case-insensitive) still work.
    for valid_sqlite in (
        str(tmp_path / "plain.db"),
        tmp_path / "nested" / "sub.db",
        ":memory:",
        f"sqlite:///{(tmp_path / 'uri3.db').as_posix()}",
        f"SQLITE:///{(tmp_path / 'uri_upper.db').as_posix()}",
        f"sqlite://{(tmp_path / 'uri2.db').as_posix()}",
    ):
        store = open_store(valid_sqlite)
        try:
            assert isinstance(store, SqliteStore)
            assert store.health_check()["backend"] == "sqlite"
        finally:
            store.close()

    # Valid PostgreSQL URI schemes (case-insensitive) still route to PostgresStore.
    for valid_pg in (
        "postgres://u:p@127.0.0.1:5432/db",
        "postgresql://u:p@127.0.0.1:5432/db",
        "POSTGRESQL://u:p@127.0.0.1:5432/db",
    ):
        pg_store = open_store(valid_pg, init_schema=False)
        assert isinstance(pg_store, PostgresStore)


def test_sqlite_uri_normalization_and_cross_cwd_path_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 regression: unambiguous SQLite URI normalization and cross-CWD path identity."""
    # POSIX root slash preserved (and extra leading slashes collapsed to a single '/').
    assert _normalize_sqlite_path("sqlite:///var/tmp/swarmarium.db") == "/var/tmp/swarmarium.db"
    assert _normalize_sqlite_path("SQLITE:///var/tmp/swarmarium.db") == "/var/tmp/swarmarium.db"
    assert _normalize_sqlite_path("sqlite:////var/tmp/swarmarium.db") == "/var/tmp/swarmarium.db"

    # Windows drive-letter absolute file URI strips only the spurious leading '/'.
    assert _normalize_sqlite_path("sqlite:///C:/tmp/swarmarium.db") == "C:/tmp/swarmarium.db"
    assert _normalize_sqlite_path(r"sqlite:///C:\tmp\swarmarium.db") == r"C:\tmp\swarmarium.db"

    # Relative SQLite URI forms stay relative without adding/dropping segments.
    assert _normalize_sqlite_path("sqlite://./rel.db") == "./rel.db"
    assert _normalize_sqlite_path("sqlite://rel.db") == "rel.db"
    assert _normalize_sqlite_path("sqlite://sub/rel.db") == "sub/rel.db"

    # :memory: forms preserved.
    assert _normalize_sqlite_path(":memory:") == ":memory:"
    assert _normalize_sqlite_path("sqlite://:memory:") == ":memory:"
    assert _normalize_sqlite_path("sqlite:///:memory:") == ":memory:"

    # Empty / slash-only SQLite URIs rejected.
    for empty_uri in ("sqlite://", "sqlite:///", "sqlite:////", "sqlite://   "):
        with pytest.raises(ValueError):
            _normalize_sqlite_path(empty_uri)

    # Credentials/authority in sqlite:// URI rejected without echoing secrets.
    cred_uri = "sqlite://user:secretpass@dbhost.internal/app.db"
    with pytest.raises(ValueError) as cred_exc:
        _normalize_sqlite_path(cred_uri)
    cred_msg = str(cred_exc.value)
    assert "secretpass" not in cred_msg
    assert "dbhost.internal" not in cred_msg
    assert "user:" not in cred_msg
    assert cred_uri not in cred_msg

    # Cross-CWD path identity: same host-native absolute sqlite:/// URI resolves to the
    # exact same file from two distinct working directories with zero files created in either CWD.
    abs_dir = tmp_path / "abs_store"
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    abs_dir.mkdir()
    cwd_a.mkdir()
    cwd_b.mkdir()

    db_file = (abs_dir / "shared.db").resolve()
    abs_uri = f"sqlite:///{db_file.as_posix().lstrip('/')}"

    monkeypatch.chdir(cwd_a)
    store_a = open_store(abs_uri)
    try:
        tokens = _token_map(store_a.seed_default_test_actors())
        created = store_a.create_work_order(
            tokens["creator-1"], title="Cross-CWD persistence check"
        )
        wo_id = created.body["work_order"]["work_order_id"]
    finally:
        store_a.close()

    assert db_file.is_file()
    assert list(cwd_a.iterdir()) == []

    monkeypatch.chdir(cwd_b)
    store_b = open_store(abs_uri)
    try:
        detail = store_b.get_work_order(tokens["reader-1"], wo_id)
        assert detail["work_order"]["work_order_id"] == wo_id
        assert detail["work_order"]["title"] == "Cross-CWD persistence check"
        assert Path(_normalize_sqlite_path(abs_uri)).resolve() == db_file
    finally:
        store_b.close()

    assert list(cwd_a.iterdir()) == []
    assert list(cwd_b.iterdir()) == []


def test_sqlite_store_pins_relative_path_and_uri_across_cwd_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R9 regression: relative SQLite paths and sqlite://./ URIs pin to startup-CWD resolved absolute path."""
    cwd_a = tmp_path / "cwd_a"
    cwd_b = tmp_path / "cwd_b"
    cwd_a.mkdir()
    cwd_b.mkdir()

    cases = [
        ("rel_plain/local.db", Path("rel_plain/local.db")),
        ("sqlite://./rel_uri/local_uri.db", Path("rel_uri/local_uri.db")),
    ]
    for dsn_spec, rel_path in cases:
        monkeypatch.chdir(cwd_a)
        expected_abs = (cwd_a / rel_path).resolve()

        store = open_store(dsn_spec)
        try:
            assert isinstance(store, SqliteStore)
            assert Path(store.path).is_absolute()
            assert Path(store.path) == expected_abs

            tokens = _token_map(store.seed_default_test_actors())
            wo_1 = store.create_work_order(
                tokens["creator-1"], title=f"Created in cwd_a ({dsn_spec})"
            ).body["work_order"]["work_order_id"]

            # Change process CWD to cwd_b; existing store instance MUST keep targeting cwd_a's DB.
            monkeypatch.chdir(cwd_b)
            assert store.get_work_order(tokens["reader-1"], wo_1)["work_order"]["status"] == "OPEN"
            claimed = store.claim_work_order(
                tokens["worker-a"], wo_1, expected_version=1, lease_seconds=60
            )
            assert claimed.body["work_order"]["status"] == "CLAIMED"
            wo_2 = store.create_work_order(
                tokens["creator-1"], title=f"Created after chdir ({dsn_spec})"
            ).body["work_order"]["work_order_id"]

            assert Path(store.path) == expected_abs
            assert expected_abs.is_file()
            assert list(cwd_b.iterdir()) == [], (
                f"Unexpected DB files created in cwd_b for {dsn_spec!r}: {list(cwd_b.iterdir())}"
            )
        finally:
            store.close()

        # Reopening directly via cwd_a's resolved path proves both writes landed in the original file.
        reopened = open_store(str(expected_abs))
        try:
            assert reopened.get_work_order(tokens["reader-1"], wo_1)["work_order"]["status"] == "CLAIMED"
            assert reopened.get_work_order(tokens["reader-1"], wo_2)["work_order"]["status"] == "OPEN"
        finally:
            reopened.close()

    # In-memory SQLite store retains literal ":memory:" path.
    mem_store = open_store(":memory:")
    try:
        assert isinstance(mem_store, SqliteStore)
        assert mem_store.path == ":memory:"
    finally:
        mem_store.close()


def test_parse_strict_json_object_rejects_lossy_floats_and_lone_surrogates() -> None:
    """R11 regression: reject unroundtrippable/overflow/underflow floats & lone surrogates; accept valid values."""
    bad_float_payloads = [
        '{"delta": 1.00000000000000001}',
        '{"delta": 1.00000000000000002}',
        '{"big": 9007199254740993.0}',
        '{"precise": 0.123456789012345678901234567890123456789012345}',
        '{"overflow": 1e309}',
        '{"neg_overflow": -1e400}',
        '{"underflow": 1e-400}',
        '{"huge_underflow": 1e-99999999999999999999}',
    ]
    for raw in bad_float_payloads:
        with pytest.raises(StrictJSONDecodeError) as exc_info:
            parse_strict_json_object(raw)
        assert exc_info.value.kind == "invalid_json"

    bad_surrogate_payloads = [
        '{"note": "\\ud800"}',
        '{"note": "\\udc00"}',
        '{"\\ud800": "bad key"}',
        '{"nested": {"items": ["ok", "\\udfff"]}}',
    ]
    for raw in bad_surrogate_payloads:
        with pytest.raises(StrictJSONDecodeError) as exc_info:
            parse_strict_json_object(raw)
        assert exc_info.value.kind == "invalid_json"

    parsed = parse_strict_json_object(
        '{"d": 0.1, "neg_zero": -0.0, "sci": 1.5e-10, "exp": 1e5, "tiny": 1e-308, '
        '"int_val": 9007199254740993, "exact_str": "1.00000000000000001", '
        '"emoji": "\\ud83d\\ude00"}'
    )
    assert parsed["d"] == 0.1
    assert parsed["neg_zero"] == 0.0
    assert parsed["sci"] == 1.5e-10
    assert parsed["exp"] == 1e5
    assert parsed["tiny"] == 1e-308
    assert parsed["int_val"] == 9007199254740993
    assert parsed["exact_str"] == "1.00000000000000001"
    assert parsed["emoji"] == "\U0001f600"
