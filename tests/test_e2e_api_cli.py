"""Portable end-to-end tests over real localhost HTTP v1 API & real CLI subprocesses.

Parametrized across SQLite and live PostgreSQL (`SWARMARIUM_TEST_PG_DSN`).
Covers ratified Swarmarium core protocol requirements 1-11.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.store import open_store
from tests.conftest import ManagedServer, run_cli, run_cli_json

SHA_1 = "1" * 64
SHA_2 = "2" * 64
SHA_BAD = "9" * 64


def _seed_via_cli(dsn: str) -> dict[str, str]:
    _rc, data, _stderr = run_cli_json(["seed-test-actors", "--dsn", dsn])
    assert "actors" in data and isinstance(data["actors"], list)
    return {a["actor_id"]: a["token"] for a in data["actors"]}


def _raw_http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: list[tuple[str, str]] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    """Send a low-level HTTP request (supports duplicate/empty headers & malformed JSON)."""
    parsed = urllib.parse.urlsplit(base_url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=10)
    try:
        conn.putrequest(method, path)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        for k, v in headers or []:
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def test_e2e_cli_lifecycle_restart_durability_and_idempotency(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)

    store = open_store(dsn)
    try:
        perms_before = store.snapshot_actor_permissions()
    finally:
        store.close()

    # Start real localhost server #1 (NO --seed-test-actors: relies on seeded DB).
    srv1 = server_factory(dsn, seed_test_actors=False).start()
    assert srv1.readiness is not None
    assert srv1.readiness["backend"] == backend
    assert srv1.bound_port > 0
    url1 = srv1.base_url

    # 1. Health & /v1/me via real CLI subprocesses.
    _, health, _ = run_cli_json(["health", "--url", url1])
    assert health["status"] == "ok"
    assert health["backend"] == backend

    for actor_id in ("creator-1", "worker-a", "reviewer-1", "reader-1"):
        _, me, _ = run_cli_json(["me", "--url", url1, "--token", tokens[actor_id]])
        assert me["actor_id"] == actor_id
        assert me["active"] is True

    # 2. Full create -> pull -> claim -> submit -> review trace via CLI with Idempotency-Keys.
    _, created, _ = run_cli_json(
        [
            "create",
            "--url",
            url1,
            "--token",
            tokens["creator-1"],
            "--title",
            "CLI E2E work order",
            "--description",
            "Prove restart durability",
            "--payload",
            json.dumps({"ticket": "SW-101"}),
            "--idempotency-key",
            "e2e-cli-create-1",
        ]
    )
    wo_id = created["work_order"]["work_order_id"]
    assert created["work_order"]["status"] == "OPEN"
    assert created["work_order"]["version"] == 1

    _, pulled, _ = run_cli_json(
        ["pull", "--url", url1, "--token", tokens["worker-a"], "--available"]
    )
    assert [w["work_order_id"] for w in pulled["work_orders"]] == [wo_id]

    _, claimed, _ = run_cli_json(
        [
            "claim",
            wo_id,
            "--url",
            url1,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "1",
            "--lease-seconds",
            "120",
            "--idempotency-key",
            "e2e-cli-claim-1",
        ]
    )
    assert claimed["work_order"]["status"] == "CLAIMED"
    assert claimed["work_order"]["version"] == 2
    assert claimed["lease"]["fence_token"] == 1

    _, submitted, _ = run_cli_json(
        [
            "submit",
            wo_id,
            "--url",
            url1,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "2",
            "--fence-token",
            "1",
            "--artifact-ref",
            "git://commit/e2e-1",
            "--artifact-sha256",
            SHA_1,
            "--test-evidence",
            json.dumps({"pytest": "passed", "count": 12}),
            "--idempotency-key",
            "e2e-cli-submit-1",
        ]
    )
    assert submitted["work_order"]["status"] == "SUBMITTED"
    assert submitted["work_order"]["version"] == 3
    assert submitted["submission"]["revision"] == 1

    _, reviewed, _ = run_cli_json(
        [
            "review",
            wo_id,
            "--url",
            url1,
            "--token",
            tokens["reviewer-1"],
            "--expected-version",
            "3",
            "--submission-revision",
            "1",
            "--artifact-sha256",
            SHA_1,
            "--verdict",
            "APPROVE",
            "--notes",
            "Approved via CLI",
            "--idempotency-key",
            "e2e-cli-review-1",
        ]
    )
    assert reviewed["work_order"]["status"] == "APPROVED"
    assert reviewed["work_order"]["version"] == 4

    # STOP server #1 completely and START brand new server #2 against the SAME DSN.
    assert srv1.stop() == 0
    srv2 = server_factory(dsn, seed_test_actors=False).start()
    url2 = srv2.base_url

    # Fresh client verifies stable credentials, durable state, and ordered audit after restart.
    reader_client = SwarmariumClient(url2, token=tokens["reader-1"])
    assert reader_client.me()["actor_id"] == "reader-1"

    detail = reader_client.get_work_order(wo_id)
    assert detail["work_order"]["status"] == "APPROVED"
    assert detail["work_order"]["version"] == 4
    assert detail["work_order"]["fence_token"] == 1
    assert len(detail["submissions"]) == 1
    assert len(detail["reviews"]) == 1

    # Query filtering on /v1/work-orders (?status=APPROVED, ?available=false).
    approved_list = reader_client.list_work_orders(status="APPROVED")
    assert [w["work_order_id"] for w in approved_list["work_orders"]] == [wo_id]
    not_avail_list = reader_client.list_work_orders(available=False)
    assert [w["work_order_id"] for w in not_avail_list["work_orders"]] == [wo_id]
    avail_list = reader_client.list_work_orders(available=True)
    assert avail_list["work_orders"] == []

    audit = reader_client.get_work_order_audit(wo_id)
    events = audit["events"]
    assert len(events) == 4
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == 4
    assert [e["event_type"] for e in events] == [
        "WORK_ORDER_CREATED",
        "WORK_ORDER_CLAIMED",
        "WORK_ORDER_SUBMITTED",
        "WORK_ORDER_REVIEWED",
    ]
    assert [e["actor_id"] for e in events] == [
        "creator-1",
        "worker-a",
        "worker-a",
        "reviewer-1",
    ]
    assert [e["version"] for e in events] == [1, 2, 3, 4]

    # Global /v1/audit endpoint returns the same ordered events.
    global_audit = reader_client.get_audit()
    assert [e["seq"] for e in global_audit["events"]] == seqs

    # Also pull via fresh CLI subprocesses after restart (get, pull filters, scoped & global audit).
    _, cli_get, _ = run_cli_json(
        ["get", wo_id, "--url", url2, "--token", tokens["reader-1"]]
    )
    assert cli_get["work_order"]["status"] == "APPROVED"

    _, cli_pull_approved, _ = run_cli_json(
        [
            "pull",
            "--url",
            url2,
            "--token",
            tokens["reader-1"],
            "--status",
            "APPROVED",
            "--available",
            "false",
        ]
    )
    assert [w["work_order_id"] for w in cli_pull_approved["work_orders"]] == [wo_id]

    _, cli_audit, _ = run_cli_json(
        ["audit", "--work-order-id", wo_id, "--url", url2, "--token", tokens["reader-1"]]
    )
    assert len(cli_audit["events"]) == 4

    _, cli_global_audit, _ = run_cli_json(
        ["audit", "--url", url2, "--token", tokens["reader-1"]]
    )
    assert [e["seq"] for e in cli_global_audit["events"]] == seqs

    # Pre-restart Idempotency-Keys replay exact original receipts with zero duplicated state/audit.
    creator_client = SwarmariumClient(url2, token=tokens["creator-1"])
    c_status, c_body = creator_client.request(
        "POST",
        "/v1/work-orders",
        body={
            "title": "CLI E2E work order",
            "description": "Prove restart durability",
            "payload": {"ticket": "SW-101"},
        },
        idempotency_key="e2e-cli-create-1",
    )
    assert c_status == 201
    assert c_body == created

    worker_client = SwarmariumClient(url2, token=tokens["worker-a"])
    cl_status, cl_body = worker_client.request(
        "POST",
        f"/v1/work-orders/{wo_id}/claim",
        body={"expected_version": 1, "lease_seconds": 120},
        idempotency_key="e2e-cli-claim-1",
    )
    assert cl_status == 200
    assert cl_body == claimed

    sub_status, sub_body = worker_client.request(
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        body={
            "expected_version": 2,
            "fence_token": 1,
            "artifact_ref": "git://commit/e2e-1",
            "artifact_sha256": SHA_1,
            "test_evidence": {"pytest": "passed", "count": 12},
        },
        idempotency_key="e2e-cli-submit-1",
    )
    assert sub_status == 201
    assert sub_body == submitted

    reviewer_client = SwarmariumClient(url2, token=tokens["reviewer-1"])
    rev_status, rev_body = reviewer_client.request(
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        body={
            "expected_version": 3,
            "submission_revision": 1,
            "artifact_sha256": SHA_1,
            "verdict": "APPROVE",
            "notes": "Approved via CLI",
        },
        idempotency_key="e2e-cli-review-1",
    )
    assert rev_status == 201
    assert rev_body == reviewed

    assert len(reader_client.list_work_orders()["work_orders"]) == 1
    assert len(reader_client.get_work_order_audit(wo_id)["events"]) == 4

    assert srv2.stop() == 0

    # Verify zero permission side effects across entire E2E + restart + replays.
    store_after = open_store(dsn)
    try:
        assert store_after.snapshot_actor_permissions() == perms_before
    finally:
        store_after.close()


def test_e2e_cli_verify_latest_submission(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
    tmp_path: Path,
) -> None:
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    url = server_factory(dsn, seed_test_actors=False).start().base_url
    creator = SwarmariumClient(url, token=tokens["creator-1"])
    worker = SwarmariumClient(url, token=tokens["worker-a"])
    reviewer = SwarmariumClient(url, token=tokens["reviewer-1"])
    reader = SwarmariumClient(url, token=tokens["reader-1"])
    env = {"SWARMARIUM_URL": url, "SWARMARIUM_TOKEN": tokens["reader-1"]}

    old_bytes = b"\x00artifact\n\xff"
    latest_bytes = b"\x00artifact\r\n\xff"
    old_file = tmp_path / "old.patch"
    latest_file = tmp_path / "latest.patch"
    old_file.write_bytes(old_bytes)
    latest_file.write_bytes(latest_bytes)
    old_digest = hashlib.sha256(old_bytes).hexdigest()
    latest_digest = hashlib.sha256(latest_bytes).hexdigest()

    created = creator.create_work_order(title="Verify local artifact")
    wo_id = created["work_order"]["work_order_id"]
    args = ["verify", wo_id]
    initial_audit = reader.get_work_order_audit(wo_id)
    no_submission = run_cli([*args, str(latest_file)], env=env)
    assert no_submission.returncode == 1
    assert no_submission.stdout == ""
    assert json.loads(no_submission.stderr)["error"]["code"] == "NO_SUBMISSION"
    assert reader.get_work_order_audit(wo_id) == initial_audit

    worker.claim_work_order(wo_id, expected_version=1)
    worker.submit_work_order(
        wo_id,
        expected_version=2,
        fence_token=1,
        artifact_ref="git://old",
        artifact_sha256=old_digest,
        test_evidence={"ok": True},
    )
    reviewer.review_work_order(
        wo_id,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=old_digest,
        verdict="REQUEST_CHANGES",
    )
    worker.claim_work_order(wo_id, expected_version=4)
    submitted = worker.submit_work_order(
        wo_id,
        expected_version=5,
        fence_token=2,
        artifact_ref="git://latest",
        artifact_sha256=latest_digest,
        test_evidence={"ok": True},
    )
    store = open_store(dsn)
    try:
        store.revoke_actor_permission("reviewer-1", "work:read")
    finally:
        store.close()
    submitted_audit = reader.get_work_order_audit(wo_id)

    _, verified, stderr = run_cli_json([*args, str(latest_file)], env=env)
    assert stderr == ""
    assert verified == {
        "work_order_id": wo_id,
        "submission_revision": 2,
        "artifact_sha256": latest_digest,
        "matches": True,
    }

    missing_file = tmp_path / "missing.patch"
    for tail, code in (
        ([str(old_file)], "ARTIFACT_SHA256_MISMATCH"),
        ([str(missing_file)], "ARTIFACT_READ_ERROR"),
        ([str(latest_file), "--token", tokens["reviewer-1"]], "PERMISSION_DENIED"),
    ):
        failed = run_cli([*args, *tail], env=env)
        assert failed.returncode == 1
        assert failed.stdout == ""
        error = json.loads(failed.stderr)["error"]
        assert error["code"] == code
        if code == "PERMISSION_DENIED":
            assert error["status_code"] == 403

    assert reader.get_work_order(wo_id)["work_order"] == submitted["work_order"]
    assert reader.get_work_order_audit(wo_id) == submitted_audit
    assert old_file.read_bytes() == old_bytes
    assert latest_file.read_bytes() == latest_bytes
    assert not missing_file.exists()


def test_e2e_http_auth_framing_idempotency_mismatch_and_cli_errors(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    store_before = open_store(dsn)
    try:
        perms_before = store_before.snapshot_actor_permissions()
    finally:
        store_before.close()
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    # Missing / malformed / invalid bearer -> 401
    st, err = _raw_http_request(url, "GET", "/v1/me")
    assert st == 401 and "error" in err

    st, err = _raw_http_request(
        url, "GET", "/v1/me", headers=[("Authorization", "Basic abc")]
    )
    assert st == 401

    st, err = _raw_http_request(
        url, "GET", "/v1/me", headers=[("Authorization", "Bearer nope-bad-token")]
    )
    assert st == 401

    # Unknown route -> 404, wrong method -> 405
    auth_hdr = [("Authorization", f"Bearer {tokens['creator-1']}")]
    st, _ = _raw_http_request(url, "GET", "/v1/does-not-exist", headers=auth_hdr)
    assert st == 404

    st, _ = _raw_http_request(url, "DELETE", "/v1/work-orders", headers=auth_hdr)
    assert st == 405

    # Invalid query parameter -> 400
    st, _ = _raw_http_request(
        url, "GET", "/v1/work-orders?available=maybe", headers=auth_hdr
    )
    assert st == 400

    # Malformed JSON & non-object JSON -> 400
    st, _ = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=auth_hdr + [("Content-Type", "application/json")],
        body=b"{not-valid-json",
    )
    assert st == 400

    st, _ = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=auth_hdr + [("Content-Type", "application/json")],
        body=b'["list-not-object"]',
    )
    assert st == 400

    # Invalid Idempotency-Key headers (empty, whitespace, >128, duplicate) -> 400
    valid_create = json.dumps({"title": "Check key"}).encode("utf-8")
    for bad_hdrs in (
        [("Idempotency-Key", "")],
        [("Idempotency-Key", "   ")],
        [("Idempotency-Key", "x" * 129)],
        [("Idempotency-Key", "k1"), ("Idempotency-Key", "k2")],
    ):
        st, body = _raw_http_request(
            url,
            "POST",
            "/v1/work-orders",
            headers=auth_hdr + [("Content-Type", "application/json")] + bad_hdrs,
            body=valid_create,
        )
        assert st == 400
        assert body["error"]["code"] == "INVALID_IDEMPOTENCY_KEY"

    # Unauthorized write -> 403
    reader = SwarmariumClient(url, token=tokens["reader-1"])
    with pytest.raises(SwarmariumAPIError) as unauth:
        reader.create_work_order(title="Should fail")
    assert unauth.value.status_code == 403

    # CLI error emits structured JSON error and exits non-zero.
    rc, cli_err, _ = run_cli_json(
        [
            "create",
            "--url",
            url,
            "--token",
            tokens["reader-1"],
            "--title",
            "Forbidden via CLI",
        ],
        expect_ok=False,
    )
    assert rc != 0
    assert cli_err["error"]["code"] == "PERMISSION_DENIED"

    # Idempotency payload & target mismatches -> 409 IDEMPOTENCY_KEY_MISMATCH.
    creator = SwarmariumClient(url, token=tokens["creator-1"])
    wo1 = creator.create_work_order(title="WO 1", idempotency_key="http-create-1")["work_order"]
    wo2 = creator.create_work_order(title="WO 2", idempotency_key="http-create-2")["work_order"]

    with pytest.raises(SwarmariumAPIError) as mm_payload:
        creator.create_work_order(title="WO 1 changed", idempotency_key="http-create-1")
    assert mm_payload.value.status_code == 409
    assert mm_payload.value.code == "IDEMPOTENCY_KEY_MISMATCH"

    worker = SwarmariumClient(url, token=tokens["worker-a"])
    worker.claim_work_order(
        wo1["work_order_id"], expected_version=1, lease_seconds=60, idempotency_key="http-claim-1"
    )
    with pytest.raises(SwarmariumAPIError) as mm_target:
        worker.claim_work_order(
            wo2["work_order_id"],
            expected_version=1,
            lease_seconds=60,
            idempotency_key="http-claim-1",
        )
    assert mm_target.value.status_code == 409
    assert mm_target.value.code == "IDEMPOTENCY_KEY_MISMATCH"

    # bool where int expected -> 422
    st, _ = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo2['work_order_id']}/claim",
        headers=[
            ("Authorization", f"Bearer {tokens['worker-a']}"),
            ("Content-Type", "application/json"),
        ],
        body=json.dumps({"expected_version": True, "lease_seconds": 60}).encode("utf-8"),
    )
    assert st == 422

    # Actor permissions must remain completely unchanged after all failed/unauthorized attempts.
    srv.stop()
    store_check = open_store(dsn)
    try:
        assert store_check.snapshot_actor_permissions() == perms_before
    finally:
        store_check.close()


def test_e2e_concurrent_http_claim_contention(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    creator = SwarmariumClient(url, token=tokens["creator-1"])
    wo_id = creator.create_work_order(title="HTTP contention race")["work_order"]["work_order_id"]

    racers = [
        tokens["worker-a"],
        tokens["worker-b"],
        tokens["dual-1"],
        tokens["worker-a"],
        tokens["worker-b"],
        tokens["dual-1"],
        tokens["worker-a"],
        tokens["worker-b"],
    ]
    barrier = threading.Barrier(len(racers))
    wins: list[dict[str, Any]] = []
    conflicts: list[SwarmariumAPIError] = []
    unexpected: list[Exception] = []
    lock = threading.Lock()

    def _claim(idx: int, tok: str) -> None:
        client = SwarmariumClient(url, token=tok)
        barrier.wait()
        try:
            res = client.claim_work_order(
                wo_id,
                expected_version=1,
                lease_seconds=60,
                idempotency_key=f"http-race-{idx}",
            )
            with lock:
                wins.append(res)
        except SwarmariumAPIError as exc:
            with lock:
                conflicts.append(exc)
        except Exception as exc:  # pragma: no cover - assertion guard
            with lock:
                unexpected.append(exc)

    threads = [threading.Thread(target=_claim, args=(i, t)) for i, t in enumerate(racers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive()

    assert unexpected == []
    assert len(wins) == 1
    assert len(conflicts) == len(racers) - 1
    assert all(c.status_code == 409 for c in conflicts)
    assert wins[0]["work_order"]["fence_token"] == 1
    assert wins[0]["work_order"]["version"] == 2

    reader = SwarmariumClient(url, token=tokens["reader-1"])
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2


def test_e2e_real_lease_expiry_across_restart_takeover_and_submit_rejections(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)

    srv1 = server_factory(dsn, seed_test_actors=False).start()
    creator = SwarmariumClient(srv1.base_url, token=tokens["creator-1"])
    worker_a = SwarmariumClient(srv1.base_url, token=tokens["worker-a"])

    wo_id = creator.create_work_order(title="Real wall-clock lease expiry")[
        "work_order"
    ]["work_order_id"]

    claim1 = worker_a.claim_work_order(wo_id, expected_version=1, lease_seconds=1)
    assert claim1["work_order"]["version"] == 2
    assert claim1["lease"]["fence_token"] == 1
    expires_at_ms = int(claim1["lease"]["lease_expires_at_ms"])

    # Restart the server while waiting for the 1s lease to expire in real wall time.
    srv1.stop()
    remaining_s = (expires_at_ms - int(time.time() * 1000)) / 1000.0
    if remaining_s > -0.15:
        time.sleep(max(0.0, remaining_s) + 0.25)

    srv2 = server_factory(dsn, seed_test_actors=False).start()
    url2 = srv2.base_url

    worker_a2 = SwarmariumClient(url2, token=tokens["worker-a"])
    worker_b2 = SwarmariumClient(url2, token=tokens["worker-b"])
    reader2 = SwarmariumClient(url2, token=tokens["reader-1"])

    # Ensure server clock is at/past expires_at_ms.
    for _ in range(20):
        detail = reader2.get_work_order(wo_id)
        if detail["lease"] and detail["lease"]["is_expired"]:
            break
        time.sleep(0.1)
    assert detail["lease"]["status"] == "EXPIRED"
    assert detail["lease"]["is_expired"] is True

    avail = worker_b2.list_work_orders(available=True)
    assert [w["work_order_id"] for w in avail["work_orders"]] == [wo_id]

    # Expired original holder submit rejects with 409 LEASE_EXPIRED.
    with pytest.raises(SwarmariumAPIError) as exp_exc:
        worker_a2.submit_work_order(
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://late",
            artifact_sha256=SHA_1,
            test_evidence={"ok": True},
        )
    assert exp_exc.value.status_code == 409
    assert exp_exc.value.code == "LEASE_EXPIRED"

    # Worker-b takes over -> version=3, fence_token=2.
    claim2 = worker_b2.claim_work_order(wo_id, expected_version=2, lease_seconds=60)
    assert claim2["work_order"]["version"] == 3
    assert claim2["work_order"]["fence_token"] == 2
    assert claim2["lease"]["holder_id"] == "worker-b"

    # Superseded original holder with old fence_token=1 -> 409 FENCE_TOKEN_MISMATCH.
    with pytest.raises(SwarmariumAPIError) as sup_exc:
        worker_a2.submit_work_order(
            wo_id,
            expected_version=3,
            fence_token=1,
            artifact_ref="git://superseded",
            artifact_sha256=SHA_1,
            test_evidence={"ok": True},
        )
    assert sup_exc.value.status_code == 409
    assert sup_exc.value.code == "FENCE_TOKEN_MISMATCH"

    # Stale expected_version -> 409 VERSION_CONFLICT.
    with pytest.raises(SwarmariumAPIError) as ver_exc:
        worker_b2.submit_work_order(
            wo_id,
            expected_version=2,
            fence_token=2,
            artifact_ref="git://stale",
            artifact_sha256=SHA_2,
            test_evidence={"ok": True},
        )
    assert ver_exc.value.status_code == 409
    assert ver_exc.value.code == "VERSION_CONFLICT"

    # Non-holder with current version & fence -> 403 NOT_LEASE_HOLDER.
    with pytest.raises(SwarmariumAPIError) as nh_exc:
        worker_a2.submit_work_order(
            wo_id,
            expected_version=3,
            fence_token=2,
            artifact_ref="git://nonholder",
            artifact_sha256=SHA_1,
            test_evidence={"ok": True},
        )
    assert nh_exc.value.status_code == 403
    assert nh_exc.value.code == "NOT_LEASE_HOLDER"

    # Unauthorized actor -> 403 PERMISSION_DENIED.
    with pytest.raises(SwarmariumAPIError) as unauth_exc:
        reader2.submit_work_order(
            wo_id,
            expected_version=3,
            fence_token=2,
            artifact_ref="git://unauth",
            artifact_sha256=SHA_1,
            test_evidence={"ok": True},
        )
    assert unauth_exc.value.status_code == 403
    assert unauth_exc.value.code == "PERMISSION_DENIED"

    # Active holder succeeds cleanly.
    sub_ok = worker_b2.submit_work_order(
        wo_id,
        expected_version=3,
        fence_token=2,
        artifact_ref="git://takeover-ok",
        artifact_sha256=SHA_2,
        test_evidence={"pytest": "passed"},
    )
    assert sub_ok["work_order"]["status"] == "SUBMITTED"
    assert sub_ok["work_order"]["version"] == 4
    assert sub_ok["submission"]["fence_token"] == 2


def test_e2e_review_binding_distinct_reviewer_and_live_revoked_replay(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)

    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    creator = SwarmariumClient(url, token=tokens["creator-1"])
    dual = SwarmariumClient(url, token=tokens["dual-1"])
    reviewer = SwarmariumClient(url, token=tokens["reviewer-1"])
    reader = SwarmariumClient(url, token=tokens["reader-1"])

    wo_id = creator.create_work_order(title="HTTP review guards")["work_order"]["work_order_id"]
    dual.claim_work_order(wo_id, expected_version=1, lease_seconds=60)
    dual.submit_work_order(
        wo_id,
        expected_version=2,
        fence_token=1,
        artifact_ref="git://dual-commit",
        artifact_sha256=SHA_1,
        test_evidence={"ok": True},
    )

    # Distinct reviewer: dual-1 cannot review own submission -> 403 SELF_REVIEW_FORBIDDEN.
    with pytest.raises(SwarmariumAPIError) as self_exc:
        dual.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_1,
            verdict="APPROVE",
        )
    assert self_exc.value.status_code == 403
    assert self_exc.value.code == "SELF_REVIEW_FORBIDDEN"

    # Wrong revision -> 409 SUBMISSION_REVISION_MISMATCH.
    with pytest.raises(SwarmariumAPIError) as rev_exc:
        reviewer.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=2,
            artifact_sha256=SHA_1,
            verdict="APPROVE",
        )
    assert rev_exc.value.status_code == 409
    assert rev_exc.value.code == "SUBMISSION_REVISION_MISMATCH"

    # Wrong artifact_sha256 -> 409 ARTIFACT_SHA256_MISMATCH.
    with pytest.raises(SwarmariumAPIError) as sha_exc:
        reviewer.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_BAD,
            verdict="APPROVE",
        )
    assert sha_exc.value.status_code == 409
    assert sha_exc.value.code == "ARTIFACT_SHA256_MISMATCH"

    # Valid review with Idempotency-Key -> 201.
    rev_body = reviewer.review_work_order(
        wo_id,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=SHA_1,
        verdict="APPROVE",
        notes="LGTM",
        idempotency_key="http-review-auth-1",
    )
    assert rev_body["work_order"]["status"] == "APPROVED"

    # Replay while authorized returns exact receipt and adds zero audit events.
    rev_replay = reviewer.review_work_order(
        wo_id,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=SHA_1,
        verdict="APPROVE",
        notes="LGTM",
        idempotency_key="http-review-auth-1",
    )
    assert rev_replay == rev_body
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 4

    # Revoke reviewer-1's work:review in DB while server is LIVE.
    admin_store = open_store(dsn)
    try:
        admin_store.revoke_actor_permission("reviewer-1", "work:review")
    finally:
        admin_store.close()

    # Replaying the EXACT same review request + Idempotency-Key MUST reject 403!
    with pytest.raises(SwarmariumAPIError) as revoked_exc:
        reviewer.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_1,
            verdict="APPROVE",
            notes="LGTM",
            idempotency_key="http-review-auth-1",
        )
    assert revoked_exc.value.status_code == 403
    assert revoked_exc.value.code == "PERMISSION_DENIED"
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 4


def test_e2e_rejects_unknown_top_level_mutation_fields(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    """R4 regression: reject unknown top-level fields (400) on all 4 mutation routes while preserving valid replay & nested objects."""
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    creator_hdrs = [
        ("Authorization", f"Bearer {tokens['creator-1']}"),
        ("Content-Type", "application/json"),
    ]
    worker_hdrs = [
        ("Authorization", f"Bearer {tokens['worker-a']}"),
        ("Content-Type", "application/json"),
    ]
    reviewer_hdrs = [
        ("Authorization", f"Bearer {tokens['reviewer-1']}"),
        ("Content-Type", "application/json"),
    ]
    reader = SwarmariumClient(url, token=tokens["reader-1"])

    # 1. Exact controller repro on create: valid create -> typo'd unknown field retry 400 -> valid retry 201 original receipt.
    st, created = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=creator_hdrs + [("Idempotency-Key", "r4-create-probe")],
        body=json.dumps({"title": "probe"}).encode("utf-8"),
    )
    assert st == 201
    wo_id = created["work_order"]["work_order_id"]

    st, err = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=creator_hdrs + [("Idempotency-Key", "r4-create-probe")],
        body=json.dumps({"title": "probe", "descripton": "new instructions"}).encode("utf-8"),
    )
    assert st == 400
    assert err["error"]["code"] == "BAD_REQUEST"
    assert len(reader.list_work_orders()["work_orders"]) == 1
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 1

    st, replayed = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=creator_hdrs + [("Idempotency-Key", "r4-create-probe")],
        body=json.dumps({"title": "probe"}).encode("utf-8"),
    )
    assert st == 201
    assert replayed == created
    assert len(reader.list_work_orders()["work_orders"]) == 1
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 1

    # Arbitrary nested keys inside `payload` remain accepted.
    st, nested_created = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=creator_hdrs,
        body=json.dumps(
            {
                "title": "nested payload ok",
                "payload": {"deep": {"custom_key": [1, 2, 3]}, "flag": True},
            }
        ).encode("utf-8"),
    )
    assert st == 201
    assert nested_created["work_order"]["payload"]["deep"]["custom_key"] == [1, 2, 3]

    # 2. Unknown top-level field on claim -> 400; valid claim -> 200.
    st, err = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/claim",
        headers=worker_hdrs,
        body=json.dumps({"expected_version": 1, "lease_seconds": 60, "extra_claim": 1}).encode(
            "utf-8"
        ),
    )
    assert st == 400 and err["error"]["code"] == "BAD_REQUEST"

    st, claimed = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/claim",
        headers=worker_hdrs,
        body=json.dumps({"expected_version": 1, "lease_seconds": 60}).encode("utf-8"),
    )
    assert st == 200 and claimed["work_order"]["version"] == 2

    # 3. Unknown top-level field on submit -> 400; valid submit with nested test_evidence -> 201.
    st, err = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        headers=worker_hdrs,
        body=json.dumps(
            {
                "expected_version": 2,
                "fence_token": 1,
                "artifact_ref": "git://r4-submit",
                "artifact_sha256": SHA_1,
                "test_evidence": {"nested": {"passed": 5}},
                "extra_submit": True,
            }
        ).encode("utf-8"),
    )
    assert st == 400 and err["error"]["code"] == "BAD_REQUEST"

    st, submitted = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        headers=worker_hdrs,
        body=json.dumps(
            {
                "expected_version": 2,
                "fence_token": 1,
                "artifact_ref": "git://r4-submit",
                "artifact_sha256": SHA_1,
                "test_evidence": {"nested": {"passed": 5, "cases": ["a", "b"]}},
            }
        ).encode("utf-8"),
    )
    assert st == 201 and submitted["work_order"]["version"] == 3
    assert submitted["submission"]["test_evidence"]["nested"]["cases"] == ["a", "b"]

    # 4. Unknown top-level field on review -> 400; valid review -> 201.
    st, err = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        headers=reviewer_hdrs,
        body=json.dumps(
            {
                "expected_version": 3,
                "submission_revision": 1,
                "artifact_sha256": SHA_1,
                "verdict": "APPROVE",
                "extra_review": "reject-me",
            }
        ).encode("utf-8"),
    )
    assert st == 400 and err["error"]["code"] == "BAD_REQUEST"

    st, reviewed = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        headers=reviewer_hdrs,
        body=json.dumps(
            {
                "expected_version": 3,
                "submission_revision": 1,
                "artifact_sha256": SHA_1,
                "verdict": "APPROVE",
                "notes": "Clean",
            }
        ).encode("utf-8"),
    )
    assert st == 201 and reviewed["work_order"]["status"] == "APPROVED"
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 4


def test_e2e_rejects_duplicate_json_object_keys_on_review(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    """R7 regression: duplicate JSON object keys (top-level & nested) reject 400 with zero side effects."""
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    creator = SwarmariumClient(url, token=tokens["creator-1"])
    worker = SwarmariumClient(url, token=tokens["worker-a"])
    reader = SwarmariumClient(url, token=tokens["reader-1"])

    wo_id = creator.create_work_order(title="Duplicate JSON key check")["work_order"][
        "work_order_id"
    ]
    worker.claim_work_order(wo_id, expected_version=1, lease_seconds=60)
    worker.submit_work_order(
        wo_id,
        expected_version=2,
        fence_token=1,
        artifact_ref="git://r7-sub",
        artifact_sha256=SHA_1,
        test_evidence={"ok": True},
    )
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3

    reviewer_hdrs = [
        ("Authorization", f"Bearer {tokens['reviewer-1']}"),
        ("Content-Type", "application/json"),
        ("Idempotency-Key", "r7-dup-review-key"),
    ]

    # Duplicate `verdict` member in otherwise valid review request -> 400 BAD_REQUEST.
    dup_review_raw = (
        '{"expected_version":3,"submission_revision":1,'
        f'"artifact_sha256":"{SHA_1}",'
        '"verdict":"APPROVE","verdict":"REQUEST_CHANGES","notes":"ambiguous"}'
    ).encode("utf-8")
    st, err = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        headers=reviewer_hdrs,
        body=dup_review_raw,
    )
    assert st == 400
    assert err["error"]["code"] == "BAD_REQUEST"

    # Zero state or audit side effects: still SUBMITTED v3 with 3 audit events and no reviews.
    detail_after_dup = reader.get_work_order(wo_id)
    assert detail_after_dup["work_order"]["status"] == "SUBMITTED"
    assert detail_after_dup["work_order"]["version"] == 3
    assert detail_after_dup["reviews"] == []
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3

    # Nested duplicate JSON key inside `payload` also rejects 400 with zero side effects.
    st_nested, err_nested = _raw_http_request(
        url,
        "POST",
        "/v1/work-orders",
        headers=[
            ("Authorization", f"Bearer {tokens['creator-1']}"),
            ("Content-Type", "application/json"),
        ],
        body=b'{"title":"nested dup","payload":{"k":1,"k":2}}',
    )
    assert st_nested == 400
    assert err_nested["error"]["code"] == "BAD_REQUEST"
    assert len(reader.list_work_orders()["work_orders"]) == 1

    # Subsequent regular valid review + valid idempotent replay with SAME key still succeed (201).
    valid_review_raw = json.dumps(
        {
            "expected_version": 3,
            "submission_revision": 1,
            "artifact_sha256": SHA_1,
            "verdict": "APPROVE",
            "notes": "Clean review",
        }
    ).encode("utf-8")
    st_ok, reviewed = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        headers=reviewer_hdrs,
        body=valid_review_raw,
    )
    assert st_ok == 201
    assert reviewed["work_order"]["status"] == "APPROVED"
    assert reviewed["work_order"]["version"] == 4
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 4

    st_replay, replayed = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/review",
        headers=reviewer_hdrs,
        body=valid_review_raw,
    )
    assert st_replay == 201
    assert replayed == reviewed
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 4


def test_e2e_cli_rejects_duplicate_json_keys_in_payload_and_test_evidence(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    """R8 regression: real CLI rejects duplicate JSON keys in --payload and --test-evidence locally with exit 2."""
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    reader = SwarmariumClient(url, token=tokens["reader-1"])

    # 1. Duplicate nested key in --payload on `create` -> local INVALID_JSON (exit 2), zero server side effects.
    rc_bad_create, err_create, _ = run_cli_json(
        [
            "create",
            "--url",
            url,
            "--token",
            tokens["creator-1"],
            "--title",
            "CLI duplicate payload check",
            "--payload",
            '{"meta":{"k":1,"k":2}}',
        ],
        expect_ok=False,
    )
    assert rc_bad_create == 2
    assert err_create["error"]["code"] == "INVALID_JSON"
    assert "k" in err_create["error"]["message"]
    assert reader.list_work_orders()["work_orders"] == []
    assert reader.get_audit()["events"] == []

    # Corrected `create` succeeds cleanly.
    _, created, _ = run_cli_json(
        [
            "create",
            "--url",
            url,
            "--token",
            tokens["creator-1"],
            "--title",
            "CLI duplicate payload check",
            "--payload",
            '{"meta":{"k":2}}',
        ]
    )
    wo_id = created["work_order"]["work_order_id"]
    assert created["work_order"]["payload"] == {"meta": {"k": 2}}

    # Claim via CLI (version 1 -> 2, fence_token 1).
    _, claimed, _ = run_cli_json(
        [
            "claim",
            wo_id,
            "--url",
            url,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "1",
            "--lease-seconds",
            "60",
        ]
    )
    assert claimed["work_order"]["status"] == "CLAIMED"
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2

    # 2. Exact repro: duplicate nested --test-evidence on `submit` with Idempotency-Key -> exit 2, zero side effects.
    rc_bad_sub, err_sub, _ = run_cli_json(
        [
            "submit",
            wo_id,
            "--url",
            url,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "2",
            "--fence-token",
            "1",
            "--artifact-ref",
            "git://r8-cli-sub",
            "--artifact-sha256",
            SHA_1,
            "--test-evidence",
            '{"tests":{"failed":5,"failed":0}}',
            "--idempotency-key",
            "r8-cli-sub-1",
        ],
        expect_ok=False,
    )
    assert rc_bad_sub == 2
    assert err_sub["error"]["code"] == "INVALID_JSON"
    assert "failed" in err_sub["error"]["message"]

    detail_before = reader.get_work_order(wo_id)
    assert detail_before["work_order"]["status"] == "CLAIMED"
    assert detail_before["work_order"]["version"] == 2
    assert detail_before["submissions"] == []
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2

    # Corrected valid `submit` with the SAME Idempotency-Key succeeds.
    valid_submit_args = [
        "submit",
        wo_id,
        "--url",
        url,
        "--token",
        tokens["worker-a"],
        "--expected-version",
        "2",
        "--fence-token",
        "1",
        "--artifact-ref",
        "git://r8-cli-sub",
        "--artifact-sha256",
        SHA_1,
        "--test-evidence",
        '{"tests":{"failed":0}}',
        "--idempotency-key",
        "r8-cli-sub-1",
    ]
    _, submitted, _ = run_cli_json(valid_submit_args)
    assert submitted["work_order"]["status"] == "SUBMITTED"
    assert submitted["work_order"]["version"] == 3
    assert submitted["submission"]["test_evidence"] == {"tests": {"failed": 0}}
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3

    # Ordinary replay with the same Idempotency-Key returns the original receipt with zero duplicate audit rows.
    _, replayed, _ = run_cli_json(valid_submit_args)
    assert replayed == submitted
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3


def test_e2e_rejects_duplicate_same_port_bind_and_allows_clean_restart(
    tmp_path: Path,
) -> None:
    """R10 regression: reject duplicate bind on an active 127.0.0.1:port, then allow clean same-port restart."""
    store = open_store(str(tmp_path / "r10_same_port.db"))
    server1 = None
    t1 = None
    server2 = None
    t2 = None
    try:
        server1 = create_server(store, host="127.0.0.1", port=0, quiet=True)
        bound_port = server1.bound_port
        assert bound_port > 0
        t1 = threading.Thread(
            target=server1.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t1.start()

        health1 = SwarmariumClient(server1.base_url).health()
        assert health1["status"] == "ok"
        assert health1["backend"] == "sqlite"

        # A second independent listener on the exact same 127.0.0.1:<bound_port> MUST fail.
        with pytest.raises(OSError) as bind_exc:
            dup_server = create_server(
                store, host="127.0.0.1", port=bound_port, quiet=True
            )
            dup_server.server_close()  # pragma: no cover - defensive cleanup if bind succeeded
        if sys.platform == "win32":
            assert getattr(bind_exc.value, "winerror", None) == 10048
        else:
            assert bind_exc.value.errno == errno.EADDRINUSE

        # Cleanly shut down the first listener.
        server1.shutdown()
        t1.join(timeout=5.0)
        assert not t1.is_alive()
        server1.server_close()
        server1 = None
        t1 = None

        # A fresh listener can immediately re-bind the exact same 127.0.0.1:<bound_port> and serve health.
        server2 = create_server(store, host="127.0.0.1", port=bound_port, quiet=True)
        assert server2.bound_port == bound_port
        t2 = threading.Thread(
            target=server2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t2.start()

        health2 = SwarmariumClient(server2.base_url).health()
        assert health2["status"] == "ok"
        assert health2["backend"] == "sqlite"

        server2.shutdown()
        t2.join(timeout=5.0)
        assert not t2.is_alive()
        server2.server_close()
        server2 = None
        t2 = None
    finally:
        if server1 is not None:
            server1.shutdown()
            if t1 is not None:
                t1.join(timeout=5.0)
            server1.server_close()
        if server2 is not None:
            server2.shutdown()
            if t2 is not None:
                t2.join(timeout=5.0)
            server2.server_close()
        store.close()


def test_e2e_rejects_lossy_floats_and_lone_surrogates_in_http_and_cli(
    backend_dsn: tuple[str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    """R11 regression: HTTP (400) and CLI (exit 2) reject lossy float literals & lone surrogates with zero side effects."""
    _backend, dsn = backend_dsn
    tokens = _seed_via_cli(dsn)
    srv = server_factory(dsn, seed_test_actors=False).start()
    url = srv.base_url

    creator = SwarmariumClient(url, token=tokens["creator-1"])
    worker = SwarmariumClient(url, token=tokens["worker-a"])
    reader = SwarmariumClient(url, token=tokens["reader-1"])

    wo_id = creator.create_work_order(title="R11 strict JSON E2E")["work_order"][
        "work_order_id"
    ]
    worker.claim_work_order(wo_id, expected_version=1, lease_seconds=60)
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2

    idem_key = "r11-strict-submit-1"
    worker_hdrs = [
        ("Authorization", f"Bearer {tokens['worker-a']}"),
        ("Content-Type", "application/json"),
        ("Idempotency-Key", idem_key),
    ]

    # 1. Raw HTTP submit with lossy high-precision float -> 400 BAD_REQUEST, zero side effects.
    lossy_http_body = (
        '{"expected_version":2,"fence_token":1,"artifact_ref":"git://r11",'
        f'"artifact_sha256":"{SHA_1}",'
        '"test_evidence":{"delta":1.00000000000000001}}'
    ).encode("utf-8")
    st, err = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        headers=worker_hdrs,
        body=lossy_http_body,
    )
    assert st == 400
    assert err["error"]["code"] == "BAD_REQUEST"

    # 2. Raw HTTP submit with escaped lone UTF-16 surrogate -> 400 BAD_REQUEST (NOT 500), zero side effects.
    surrogate_http_body = (
        '{"expected_version":2,"fence_token":1,"artifact_ref":"git://r11",'
        f'"artifact_sha256":"{SHA_1}",'
        '"test_evidence":{"note":"\\ud800"}}'
    ).encode("utf-8")
    st_sur, err_sur = _raw_http_request(
        url,
        "POST",
        f"/v1/work-orders/{wo_id}/submit",
        headers=worker_hdrs,
        body=surrogate_http_body,
    )
    assert st_sur == 400
    assert err_sur["error"]["code"] == "BAD_REQUEST"

    detail_mid = reader.get_work_order(wo_id)
    assert detail_mid["work_order"]["status"] == "CLAIMED"
    assert detail_mid["work_order"]["version"] == 2
    assert detail_mid["submissions"] == []
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2

    # 3. Real CLI submit with lossy float -> exit 2, INVALID_JSON on stderr, zero side effects.
    rc_lossy, err_cli_lossy, _ = run_cli_json(
        [
            "submit",
            wo_id,
            "--url",
            url,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "2",
            "--fence-token",
            "1",
            "--artifact-ref",
            "git://r11",
            "--artifact-sha256",
            SHA_1,
            "--test-evidence",
            '{"delta":1.00000000000000002}',
            "--idempotency-key",
            idem_key,
        ],
        expect_ok=False,
    )
    assert rc_lossy == 2
    assert err_cli_lossy["error"]["code"] == "INVALID_JSON"

    # 4. Real CLI submit with escaped lone surrogate -> exit 2, INVALID_JSON on stderr, zero side effects.
    rc_sur, err_cli_sur, _ = run_cli_json(
        [
            "submit",
            wo_id,
            "--url",
            url,
            "--token",
            tokens["worker-a"],
            "--expected-version",
            "2",
            "--fence-token",
            "1",
            "--artifact-ref",
            "git://r11",
            "--artifact-sha256",
            SHA_1,
            "--test-evidence",
            '{"note":"\\ud800"}',
            "--idempotency-key",
            idem_key,
        ],
        expect_ok=False,
    )
    assert rc_sur == 2
    assert err_cli_sur["error"]["code"] == "INVALID_JSON"
    assert reader.get_work_order(wo_id)["work_order"]["status"] == "CLAIMED"
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 2

    # 5. Corrected CLI submit with legitimate decimal + exact string measurement + valid surrogate pair emoji
    #    using the SAME Idempotency-Key succeeds and replays cleanly with zero duplicate audit rows.
    valid_cli_args = [
        "submit",
        wo_id,
        "--url",
        url,
        "--token",
        tokens["worker-a"],
        "--expected-version",
        "2",
        "--fence-token",
        "1",
        "--artifact-ref",
        "git://r11",
        "--artifact-sha256",
        SHA_1,
        "--test-evidence",
        '{"delta":0.1,"exact_delta":"1.00000000000000002","ok_emoji":"\\ud83d\\ude00"}',
        "--idempotency-key",
        idem_key,
    ]
    _, submitted, _ = run_cli_json(valid_cli_args)
    assert submitted["work_order"]["status"] == "SUBMITTED"
    assert submitted["work_order"]["version"] == 3
    assert submitted["submission"]["test_evidence"] == {
        "delta": 0.1,
        "exact_delta": "1.00000000000000002",
        "ok_emoji": "\U0001f600",
    }
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3

    _, replayed, _ = run_cli_json(valid_cli_args)
    assert replayed == submitted
    assert len(reader.get_work_order_audit(wo_id)["events"]) == 3
