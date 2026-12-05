"""Deterministic SpacetimeDB-equivalent concurrency interleaving tests.

Behavioral contracts strictly tailored to SpacetimeDB's single-transaction
`ctx.withTx` model:
- ZERO PostgreSQL lock (`pg_locks`) or SQLite whitebox hook assertions.
- ZERO arbitrary server `sleep()` calls; synchronization uses `threading.Barrier`
  and deterministic client coordination.
- Proves:
  1. Overlapping cross-order mutations interleaved with advancing `after_seq`
     audit cursors NEVER skip earlier commits, reorder sequences, or duplicate rows.
  2. Overlapping `claim -> submit -> review` lifecycle transitions interleaved
     with concurrent `get_work_order` reads ALWAYS observe coherent single-transaction
     detail snapshots (zero torn state across `work_order`, `lease`, `submissions`,
     and `reviews`).
"""

from __future__ import annotations

import threading
from collections import Counter
from typing import Any

from swarmarium.models import ConflictError
from swarmarium.store import open_store
from tests.spacetime_fixture import ManagedSpacetimeServer

SHA_1 = "1" * 64
SHA_2 = "2" * 64


def _token_map(seeded: list[dict[str, Any]]) -> dict[str, str]:
    return {entry["actor_id"]: entry["token"] for entry in seeded}


def _assert_detail_snapshot_coherent(detail: dict[str, Any]) -> None:
    """Verify strict single-transaction coherence across all detail fields."""
    wo = detail["work_order"]
    lease = detail["lease"]
    submissions = detail["submissions"]
    reviews = detail["reviews"]

    status = wo["status"]
    version = int(wo["version"])
    fence = int(wo["fence_token"])
    latest_rev = int(wo["latest_submission_rev"])

    # Exact monotonic version accounting across lifecycle transitions:
    # create(1) + each claim(+1, fence+1) + each submit(+1, rev+1) + each review(+1)
    assert version == 1 + fence + len(submissions) + len(reviews), (
        f"Torn version/history snapshot: status={status} version={version} "
        f"fence={fence} subs={len(submissions)} revs={len(reviews)}"
    )
    assert len(submissions) == latest_rev, (
        f"Torn latest_submission_rev={latest_rev} vs len(submissions)={len(submissions)}"
    )
    assert [int(s["revision"]) for s in submissions] == list(range(1, len(submissions) + 1))
    assert [int(r["submission_revision"]) for r in reviews] == list(range(1, len(reviews) + 1))

    if status == "OPEN":
        assert version == 1
        assert fence == 0
        assert wo["active_holder_id"] is None
        assert lease is None
        assert submissions == []
        assert reviews == []
    elif status == "CLAIMED":
        assert wo["active_holder_id"] is not None
        assert lease is not None
        assert lease["holder_id"] == wo["active_holder_id"]
        assert int(lease["fence_token"]) == fence
        assert len(reviews) == len(submissions)
    elif status == "SUBMITTED":
        assert wo["active_holder_id"] is None
        assert lease is None
        assert latest_rev >= 1
        assert len(reviews) == latest_rev - 1
    elif status == "CHANGES_REQUESTED":
        assert wo["active_holder_id"] is None
        assert lease is None
        assert latest_rev >= 1
        assert len(reviews) == latest_rev
        assert reviews[-1]["verdict"] == "REQUEST_CHANGES"
    elif status == "APPROVED":
        assert wo["active_holder_id"] is None
        assert lease is None
        assert latest_rev >= 1
        assert len(reviews) == latest_rev
        assert reviews[-1]["verdict"] == "APPROVE"
    else:  # pragma: no cover - defensive guard
        raise AssertionError(f"Unexpected status in snapshot: {status!r}")


def test_spacetime_concurrent_cross_order_mutations_and_monotonic_audit_cursor(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Overlapping cross-order writers + concurrent advancing `after_seq` readers never miss events."""
    _srv, _db, dsn, _owner_token = stdb_fresh_db
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())

        num_orders = 6
        order_ids = [
            store.create_work_order(
                tokens["creator-1"],
                title=f"Cross-order {i}",
                idempotency_key=f"xorder-create-{i}",
            ).body["work_order"]["work_order_id"]
            for i in range(num_orders)
        ]

        baseline_events = store.list_audit_events(tokens["reader-1"])["events"]
        assert len(baseline_events) == num_orders
        start_cursor = int(baseline_events[-1]["seq"])
        expected_new_events = num_orders * 3  # claim + submit + review per order
        final_expected_seq = start_cursor + expected_new_events

        num_readers = 2
        barrier = threading.Barrier(num_orders + num_readers)
        first_commit_ready = threading.Event()
        release_remaining_writers = threading.Event()
        readers_advanced = threading.Barrier(
            num_readers, action=release_remaining_writers.set
        )
        writers_done = threading.Event()
        remaining_writers = [num_orders]
        count_lock = threading.Lock()
        writer_errors: list[BaseException] = []
        reader_errors: list[BaseException] = []
        reader_collected: list[list[dict[str, Any]]] = [[] for _ in range(num_readers)]
        early_seqs = [0] * num_readers

        def _abort_sync() -> None:
            for b in (barrier, readers_advanced):
                try:
                    b.abort()
                except Exception:
                    pass
            first_commit_ready.set()
            release_remaining_writers.set()
            writers_done.set()

        def _drive_order(idx: int, wo_id: str) -> None:
            worker_tok = tokens["worker-a"] if idx % 2 == 0 else tokens["worker-b"]
            worker_store = open_store(dsn, init_schema=False)
            try:
                barrier.wait(timeout=15.0)
                if idx != 0:
                    assert release_remaining_writers.wait(timeout=30.0)
                worker_store.claim_work_order(
                    worker_tok,
                    wo_id,
                    expected_version=1,
                    lease_seconds=60,
                    idempotency_key=f"xorder-claim-{idx}",
                )
                if idx == 0:
                    # Signal readers after writer 0's first commit and hold remaining work
                    # until every reader advances its `after_seq` cursor mid-flight.
                    first_commit_ready.set()
                    assert release_remaining_writers.wait(timeout=30.0)

                # Deliberate conflicting stale-version write interleaved mid-flight:
                # must reject 409 without creating audit gaps or poisoning state.
                try:
                    worker_store.claim_work_order(
                        worker_tok,
                        wo_id,
                        expected_version=1,
                        lease_seconds=60,
                        idempotency_key=f"xorder-stale-{idx}",
                    )
                except ConflictError:
                    pass

                worker_store.submit_work_order(
                    worker_tok,
                    wo_id,
                    expected_version=2,
                    fence_token=1,
                    artifact_ref=f"git://xorder/{idx}",
                    artifact_sha256=SHA_1,
                    test_evidence={"order_idx": idx, "ok": True},
                    idempotency_key=f"xorder-submit-{idx}",
                )
                worker_store.review_work_order(
                    tokens["reviewer-1"],
                    wo_id,
                    expected_version=3,
                    submission_revision=1,
                    artifact_sha256=SHA_1,
                    verdict="APPROVE",
                    notes=f"Approved order {idx}",
                    idempotency_key=f"xorder-review-{idx}",
                )
            except BaseException as exc:  # pragma: no cover - assertion guard
                writer_errors.append(exc)
                _abort_sync()
            finally:
                worker_store.close()
                with count_lock:
                    remaining_writers[0] -= 1
                    if remaining_writers[0] == 0:
                        writers_done.set()

        def _cursor_reader(reader_idx: int) -> None:
            r_store = open_store(dsn, init_schema=False)
            cursor = start_cursor
            seen: list[dict[str, Any]] = []
            try:
                barrier.wait(timeout=15.0)
                assert first_commit_ready.wait(timeout=30.0)
                early_batch = r_store.list_audit_events(
                    tokens["reader-1"], after_seq=cursor, limit=2
                )["events"]
                assert len(early_batch) == 1, (
                    "Expected writer 0's committed claim immediately after confirmed commit, "
                    f"got {early_batch!r}"
                )
                first_ev = early_batch[0]
                assert int(first_ev["seq"]) == start_cursor + 1
                assert first_ev["event_type"] == "WORK_ORDER_CLAIMED"
                assert first_ev["work_order_id"] == order_ids[0]
                cursor = int(first_ev["seq"])
                seen.append(first_ev)
                assert not release_remaining_writers.is_set()
                assert start_cursor < cursor < final_expected_seq
                early_seqs[reader_idx] = cursor
                readers_advanced.wait(timeout=30.0)

                while True:
                    batch = r_store.list_audit_events(
                        tokens["reader-1"], after_seq=cursor, limit=5
                    )["events"]
                    for ev in batch:
                        ev_seq = int(ev["seq"])
                        assert ev_seq > cursor, (
                            f"Non-monotonic cursor event: seq={ev_seq} <= cursor={cursor}"
                        )
                        cursor = ev_seq
                        seen.append(ev)
                    if writers_done.is_set() and not batch:
                        # One final drain pass after all writers joined/finished.
                        final_batch = r_store.list_audit_events(
                            tokens["reader-1"], after_seq=cursor, limit=100
                        )["events"]
                        for ev in final_batch:
                            ev_seq = int(ev["seq"])
                            assert ev_seq > cursor
                            cursor = ev_seq
                            seen.append(ev)
                        break
            except BaseException as exc:  # pragma: no cover - assertion guard
                reader_errors.append(exc)
                _abort_sync()
            finally:
                reader_collected[reader_idx] = seen
                r_store.close()

        threads = [
            threading.Thread(target=_drive_order, args=(i, wo_id))
            for i, wo_id in enumerate(order_ids)
        ] + [
            threading.Thread(target=_cursor_reader, args=(r,))
            for r in range(num_readers)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60.0)
            assert not t.is_alive()

        assert writer_errors == []
        assert reader_errors == []
        assert all(start_cursor < seq < final_expected_seq for seq in early_seqs)

        full_tail = store.list_audit_events(
            tokens["reader-1"], after_seq=start_cursor, limit=500
        )["events"]
        assert len(full_tail) == expected_new_events
        full_seqs = [int(e["seq"]) for e in full_tail]
        assert full_seqs == list(range(start_cursor + 1, final_expected_seq + 1))

        # Every concurrent advancing cursor reader MUST have observed 100% of events in exact order.
        for r_idx, collected in enumerate(reader_collected):
            assert [int(e["seq"]) for e in collected] == full_seqs, (
                f"Reader {r_idx} skipped or duplicated cross-order audit events!"
            )
            assert collected == full_tail

        print(
            f"[c2-cursor] start={start_cursor} early_seqs={early_seqs} "
            f"final={full_seqs[-1]} events={len(full_tail)} readers={num_readers}"
        )
    finally:
        store.close()


def test_spacetime_coherent_detail_snapshot_under_concurrent_lifecycle_transitions(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Concurrent `get_work_order` reads across rapid two-round lifecycles never observe torn state."""
    _srv, _db, dsn, _owner_token = stdb_fresh_db
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())

        rounds = 4
        observed_total = 0
        status_counts: Counter[str] = Counter()

        for round_idx in range(rounds):
            wo_id = store.create_work_order(
                tokens["creator-1"], title=f"Coherent detail round {round_idx}"
            ).body["work_order"]["work_order_id"]

            num_readers = 3
            barrier = threading.Barrier(1 + num_readers)
            submitted_ready = threading.Event()
            release_review = threading.Event()
            readers_saw_submitted = threading.Barrier(
                num_readers, action=release_review.set
            )
            done = threading.Event()
            snapshots: list[dict[str, Any]] = []
            snap_lock = threading.Lock()
            errors: list[BaseException] = []

            def _abort_round() -> None:
                for b in (barrier, readers_saw_submitted):
                    try:
                        b.abort()
                    except Exception:
                        pass
                submitted_ready.set()
                release_review.set()
                done.set()

            def _writer() -> None:
                w_store = open_store(dsn, init_schema=False)
                try:
                    barrier.wait(timeout=15.0)
                    # Round 1: CLAIM -> SUBMIT -> (hold review until readers observe SUBMITTED) -> REQUEST_CHANGES
                    w_store.claim_work_order(
                        tokens["worker-a"], wo_id, expected_version=1, lease_seconds=60
                    )
                    w_store.submit_work_order(
                        tokens["worker-a"],
                        wo_id,
                        expected_version=2,
                        fence_token=1,
                        artifact_ref=f"git://round-{round_idx}-rev1",
                        artifact_sha256=SHA_1,
                        test_evidence={"round": round_idx, "rev": 1},
                    )
                    submitted_ready.set()
                    assert release_review.wait(timeout=30.0)
                    w_store.review_work_order(
                        tokens["reviewer-1"],
                        wo_id,
                        expected_version=3,
                        submission_revision=1,
                        artifact_sha256=SHA_1,
                        verdict="REQUEST_CHANGES",
                        notes="Need rev 2",
                    )
                    # Round 2: CLAIM (fence 2) -> SUBMIT (rev 2) -> APPROVE
                    w_store.claim_work_order(
                        tokens["worker-b"], wo_id, expected_version=4, lease_seconds=60
                    )
                    w_store.submit_work_order(
                        tokens["worker-b"],
                        wo_id,
                        expected_version=5,
                        fence_token=2,
                        artifact_ref=f"git://round-{round_idx}-rev2",
                        artifact_sha256=SHA_2,
                        test_evidence={"round": round_idx, "rev": 2},
                    )
                    w_store.review_work_order(
                        tokens["reviewer-1"],
                        wo_id,
                        expected_version=6,
                        submission_revision=2,
                        artifact_sha256=SHA_2,
                        verdict="APPROVE",
                        notes="Approved rev 2",
                    )
                except BaseException as exc:  # pragma: no cover - assertion guard
                    errors.append(exc)
                    _abort_round()
                finally:
                    done.set()
                    w_store.close()

            def _reader() -> None:
                r_store = open_store(dsn, init_schema=False)
                local_snaps: list[dict[str, Any]] = []
                saw_submitted_gate = False
                try:
                    barrier.wait(timeout=15.0)
                    while not done.is_set():
                        snap = r_store.get_work_order(tokens["reader-1"], wo_id)
                        local_snaps.append(snap)
                        if (
                            not saw_submitted_gate
                            and submitted_ready.is_set()
                            and snap["work_order"]["status"] == "SUBMITTED"
                        ):
                            saw_submitted_gate = True
                            readers_saw_submitted.wait(timeout=30.0)
                    local_snaps.append(r_store.get_work_order(tokens["reader-1"], wo_id))
                except BaseException as exc:  # pragma: no cover - assertion guard
                    errors.append(exc)
                    _abort_round()
                finally:
                    with snap_lock:
                        snapshots.extend(local_snaps)
                    r_store.close()

            threads = [threading.Thread(target=_writer)] + [
                threading.Thread(target=_reader) for _ in range(num_readers)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60.0)
                assert not t.is_alive()

            assert errors == []
            assert len(snapshots) >= num_readers
            round_submitted = 0
            for snap in snapshots:
                _assert_detail_snapshot_coherent(snap)
                st = str(snap["work_order"]["status"])
                status_counts[st] += 1
                if st == "SUBMITTED":
                    round_submitted += 1
            assert round_submitted >= num_readers, (
                f"Round {round_idx} readers did not observe intermediate SUBMITTED state"
            )
            observed_total += len(snapshots)

            final_detail = store.get_work_order(tokens["reader-1"], wo_id)
            _assert_detail_snapshot_coherent(final_detail)
            assert final_detail["work_order"]["status"] == "APPROVED"
            assert final_detail["work_order"]["version"] == 7
            assert final_detail["work_order"]["fence_token"] == 2

        assert observed_total >= rounds * 3
        assert status_counts["SUBMITTED"] >= rounds * 3
        assert status_counts["APPROVED"] >= rounds * 3
        print(
            f"[c2-detail] rounds={rounds} snapshots={observed_total} "
            f"statuses={dict(sorted(status_counts.items()))}"
        )
    finally:
        store.close()
