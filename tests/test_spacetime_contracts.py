"""Live SpacetimeDB v2.17.0 gateway contract tests.

Covers:
- `spacetimedb://` DSN routing, userinfo/credential rejection without secret echo,
  and non-leakage of `SWARMARIUM_SPACETIME_TOKEN` in `__repr__`.
- Owner sender-gating: non-owner SpacetimeDB identity rejected cleanly with zero
  state or metadata leakage.
- Real server-time (`ctx.timestamp`) lease expiry, expired-leader takeover,
  monotonic fencing, stale version/fence/non-holder/unauthorized rejections,
  exact artifact revision/SHA-256 independent review, and live grant revocation.
- Opaque JSON precision preservation (arbitrary-precision Python ints, nested
  objects) across create/submit round-trip and idempotent replay, plus NaN/Inf
  rejection before any side effect.
- Deterministic simulated lost-HTTP-response idempotent replay across create,
  claim, submit, and review, plus same-key payload/target mismatch -> 409 with
  zero duplicate state or audit rows.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import pytest

from swarmarium.auth import hash_token
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.models import (
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    SwarmariumError,
    ValidationError,
)
from swarmarium.store import SqliteStore, open_store
from tests.conftest import ManagedServer
from tests.spacetime_fixture import ManagedSpacetimeServer

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _token_map(seeded: list[dict[str, Any]]) -> dict[str, str]:
    return {entry["actor_id"]: entry["token"] for entry in seeded}


class _DropNextResponseProxy:
    """Deterministic loopback TCP proxy that drops the HTTP response AFTER server commit."""

    def __init__(self, target_host: str, target_port: int) -> None:
        self._target_host = target_host
        self._target_port = target_port
        self._drop_next = threading.Event()
        self._dropped_done = threading.Event()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> "_DropNextResponseProxy":
        self._thread.start()
        return self

    def arm_drop_next_response(self) -> None:
        self._dropped_done.clear()
        self._drop_next.set()

    def wait_until_response_dropped(self, timeout: float = 10.0) -> None:
        assert self._dropped_done.wait(timeout=timeout), "Proxy did not observe committed response to drop"

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=3.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client_sock, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(client_sock,), daemon=True)
            t.start()

    def _handle_conn(self, client_sock: socket.socket) -> None:
        drop_mode = False
        if self._drop_next.is_set():
            self._drop_next.clear()
            drop_mode = True
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            upstream.settimeout(15.0)
            client_sock.settimeout(15.0)
            upstream.connect((self._target_host, self._target_port))

            # Read complete HTTP/1.1 request (headers + Content-Length body)
            req_buf = bytearray()
            while b"\r\n\r\n" not in req_buf:
                chunk = client_sock.recv(65536)
                if not chunk:
                    return
                req_buf.extend(chunk)
            header_end = req_buf.index(b"\r\n\r\n") + 4
            headers_text = req_buf[:header_end].decode("iso-8859-1")
            content_len = 0
            for line in headers_text.split("\r\n")[1:]:
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
                    break
            while len(req_buf) < header_end + content_len:
                chunk = client_sock.recv(65536)
                if not chunk:
                    break
                req_buf.extend(chunk)

            upstream.sendall(bytes(req_buf))

            # Wait for FULL response from upstream (proves server + SpacetimeDB committed)
            resp_buf = bytearray()
            while True:
                chunk = upstream.recv(65536)
                if not chunk:
                    break
                resp_buf.extend(chunk)

            if drop_mode:
                # Simulate lost HTTP response after server commit by closing client without writing.
                self._dropped_done.set()
                return

            client_sock.sendall(bytes(resp_buf))
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass
            try:
                client_sock.close()
            except OSError:
                pass


def test_spacetime_dsn_routing_and_secret_redaction(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Verify spacetimedb:// routing, SqliteStore rejection, userinfo redaction, and safe repr."""
    _srv, _db, dsn, owner_token = stdb_fresh_db

    store = open_store(dsn, init_schema=False)
    try:
        assert store.backend == "spacetimedb"
        assert owner_token not in repr(store)
        health = store.health_check()
        assert health["status"] == "ok"
        assert health["backend"] == "spacetimedb"
        assert isinstance(health["server_time_ms"], int) and health["server_time_ms"] > 0
    finally:
        store.close()

    # SqliteStore must still reject spacetimedb:// URIs loudly.
    with pytest.raises(ValueError):
        SqliteStore(dsn)

    # Embedded userinfo/credentials in spacetimedb:// DSN must fail without echoing secrets.
    bad_cred_dsn = "spacetimedb://owner:supersecret99@127.0.0.1:3161/bad-db"
    with pytest.raises(ValueError) as exc_info:
        open_store(bad_cred_dsn, init_schema=False)
    msg = str(exc_info.value)
    assert "supersecret99" not in msg
    assert "owner:" not in msg
    assert bad_cred_dsn not in msg


def test_spacetime_sender_gate_rejects_non_owner_caller(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-owner SpacetimeDB identity calling gateway procedure MUST be rejected cleanly."""
    stdb, db_name, dsn, _owner_token = stdb_fresh_db

    # Seed valid actors as owner first.
    owner_store = open_store(dsn)
    try:
        tokens = _token_map(owner_store.seed_default_test_actors())
        wo_id = owner_store.create_work_order(
            tokens["creator-1"], title="Owner-only protected order"
        ).body["work_order"]["work_order_id"]
    finally:
        owner_store.close()

    # Mint a distinct non-owner SpacetimeDB identity on the same standalone engine.
    non_owner_id, non_owner_token = stdb.mint_identity()
    assert non_owner_id != stdb.owner_identity

    # Direct HTTP call to /call/gateway?confirmed=true with non-owner Bearer token must fail.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    call_url = f"{stdb.http_url}/v1/database/{db_name}/call/gateway?confirmed=true"
    body = json.dumps(
        ["list_work_orders", hash_token(tokens["reader-1"]), "{}"]
    ).encode("utf-8")
    req = urllib.request.Request(
        call_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {non_owner_token}",
            "Content-Type": "application/json",
            "Connection": "close",
        },
    )
    try:
        with opener.open(req, timeout=10.0) as resp:
            raw_text = resp.read().decode("utf-8")
        # Module procedure returns JSON-encoded string `{status, body, replayed}`
        parsed = json.loads(raw_text)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        assert isinstance(parsed, dict)
        assert int(parsed.get("status", 200)) in (401, 403)
        assert wo_id not in raw_text
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        assert exc.code in (401, 403)
        assert wo_id not in err_text

    # Also verify SpacetimeStore using non-owner token raises auth error and never leaks order.
    monkeypatch.setenv("SWARMARIUM_SPACETIME_TOKEN", non_owner_token)
    rogue_store = open_store(dsn, init_schema=False)
    try:
        with pytest.raises((AuthenticationError, AuthorizationError, SwarmariumError, RuntimeError)) as exc_info:
            rogue_store.list_work_orders(tokens["reader-1"])
        assert non_owner_token not in str(exc_info.value)
        assert wo_id not in str(exc_info.value)
    finally:
        rogue_store.close()


def test_spacetime_real_server_time_lease_expiry_takeover_and_submit_rejections(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Verify STDB lease authority strictly uses real module server time (`ctx.timestamp`)."""
    _srv, _db, dsn, _owner_token = stdb_fresh_db
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())
        wo_id = store.create_work_order(
            tokens["creator-1"], title="Real STDB server-time lease expiry"
        ).body["work_order"]["work_order_id"]

        claim1 = store.claim_work_order(
            tokens["worker-a"], wo_id, expected_version=1, lease_seconds=1
        )
        assert claim1.status_code == 200
        assert claim1.body["work_order"]["version"] == 2
        assert claim1.body["work_order"]["fence_token"] == 1
        assert claim1.body["lease"]["is_active"] is True
        expires_at_ms = int(claim1.body["lease"]["lease_expires_at_ms"])
        claimed_at_ms = int(claim1.body["lease"]["claimed_at_ms"])
        assert expires_at_ms == claimed_at_ms + 1000

        # Active lease checks (immediately after claim, well within 1s window):
        with pytest.raises(ConflictError) as active_exc:
            store.claim_work_order(tokens["worker-b"], wo_id, expected_version=2, lease_seconds=10)
        assert active_exc.value.http_status == 409
        assert active_exc.value.code == "ACTIVE_LEASE_CONFLICT"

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

        with pytest.raises(ValidationError) as bad_sha_exc:
            store.submit_work_order(
                tokens["worker-a"],
                wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://badsha",
                artifact_sha256="A" * 64,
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

        # Wait until real SpacetimeDB server time (`ctx.timestamp`) passes `lease_expires_at_ms`.
        deadline = time.monotonic() + 5.0
        detail_exp = store.get_work_order(tokens["reader-1"], wo_id)
        while time.monotonic() < deadline:
            if detail_exp["lease"] is not None and detail_exp["lease"]["is_expired"]:
                break
            time.sleep(0.1)
            detail_exp = store.get_work_order(tokens["reader-1"], wo_id)
        assert detail_exp["lease"] is not None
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

        # Active holder succeeds cleanly, and independent reviewer approves exact revision + SHA.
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

        rev_ok = store.review_work_order(
            tokens["reviewer-1"],
            wo_id,
            expected_version=4,
            submission_revision=1,
            artifact_sha256=SHA_B,
            verdict="APPROVE",
            notes="Verified after real server-time takeover",
        )
        assert rev_ok.body["work_order"]["status"] == "APPROVED"
        assert rev_ok.body["work_order"]["version"] == 5
    finally:
        store.close()


def test_spacetime_opaque_json_precision_and_non_finite_rejection(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Verify arbitrary-precision Python ints survive STDB without JS IEEE-754 float mangling."""
    _srv, _db, dsn, _owner_token = stdb_fresh_db
    store = open_store(dsn)
    try:
        tokens = _token_map(store.seed_default_test_actors())

        huge_int_1 = 9007199254740993  # 2**53 + 1 (JS Number rounds to 9007199254740992)
        huge_int_2 = 10**40 + 12345678901234567890123456789
        precise_payload = {
            "big_53_plus_1": huge_int_1,
            "huge_40d": huge_int_2,
            "nested": {"list": [huge_int_1, -huge_int_2, 0.125], "flag": True},
        }
        precise_evidence = {
            "exact_counts": {"passed": huge_int_1, "checksum_int": huge_int_2},
            "status": "green",
        }

        # Non-finite floats MUST reject with 422 before any effect.
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValidationError) as exc_info:
                store.create_work_order(
                    tokens["creator-1"],
                    title="Reject non-finite",
                    payload={"bad": bad_val},
                    idempotency_key="opaque-nan-key",
                )
            assert exc_info.value.http_status == 422
        assert store.list_work_orders(tokens["reader-1"])["work_orders"] == []

        c1 = store.create_work_order(
            tokens["creator-1"],
            title="Precision check",
            payload=precise_payload,
            idempotency_key="opaque-create-1",
        )
        assert c1.body["work_order"]["payload"] == precise_payload
        wo_id = c1.body["work_order"]["work_order_id"]

        # Exact replay preserves arbitrary-precision ints identically.
        c1_replay = store.create_work_order(
            tokens["creator-1"],
            title="Precision check",
            payload=precise_payload,
            idempotency_key="opaque-create-1",
        )
        assert c1_replay.replayed is True
        assert c1_replay.body == c1.body
        assert c1_replay.body["work_order"]["payload"]["big_53_plus_1"] == huge_int_1
        assert c1_replay.body["work_order"]["payload"]["huge_40d"] == huge_int_2

        # Mismatch by 1 ULP on >2^53 int MUST trigger 409 IDEMPOTENCY_KEY_MISMATCH!
        slightly_diff_payload = {**precise_payload, "big_53_plus_1": huge_int_1 - 1}
        with pytest.raises(ConflictError) as mm_exc:
            store.create_work_order(
                tokens["creator-1"],
                title="Precision check",
                payload=slightly_diff_payload,
                idempotency_key="opaque-create-1",
            )
        assert mm_exc.value.http_status == 409
        assert mm_exc.value.code == "IDEMPOTENCY_KEY_MISMATCH"

        store.claim_work_order(tokens["worker-a"], wo_id, expected_version=1, lease_seconds=60)
        sub = store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://precision",
            artifact_sha256=SHA_A,
            test_evidence=precise_evidence,
            idempotency_key="opaque-submit-1",
        )
        assert sub.body["submission"]["test_evidence"] == precise_evidence

        sub_replay = store.submit_work_order(
            tokens["worker-a"],
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://precision",
            artifact_sha256=SHA_A,
            test_evidence=precise_evidence,
            idempotency_key="opaque-submit-1",
        )
        assert sub_replay.replayed is True
        assert sub_replay.body == sub.body

        detail = store.get_work_order(tokens["reader-1"], wo_id)
        assert detail["work_order"]["payload"] == precise_payload
        assert detail["submissions"][0]["test_evidence"] == precise_evidence
    finally:
        store.close()


def test_spacetime_simulated_lost_http_response_idempotent_replay_and_mismatch(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
    server_factory: Callable[..., ManagedServer],
) -> None:
    """Simulate dropped HTTP responses after server commit and prove exact idempotent replay."""
    _srv, _db, dsn, _owner_token = stdb_fresh_db
    seed_store = open_store(dsn)
    try:
        tokens = _token_map(seed_store.seed_default_test_actors())
    finally:
        seed_store.close()

    srv = server_factory(dsn, seed_test_actors=False).start()
    proxy = _DropNextResponseProxy(srv.bound_host, srv.bound_port).start()
    try:
        reader = SwarmariumClient(srv.base_url, token=tokens["reader-1"])
        creator_proxy = SwarmariumClient(proxy.base_url, token=tokens["creator-1"])
        worker_proxy = SwarmariumClient(proxy.base_url, token=tokens["worker-a"])
        reviewer_proxy = SwarmariumClient(proxy.base_url, token=tokens["reviewer-1"])

        # 1. CREATE with simulated lost HTTP response after commit.
        proxy.arm_drop_next_response()
        with pytest.raises(SwarmariumAPIError) as lost_create:
            creator_proxy.create_work_order(
                title="Lost response WO",
                description="Committed before drop",
                payload={"step": "create"},
                idempotency_key="lost-http-create-1",
            )
        assert lost_create.value.code == "CONNECTION_ERROR"
        proxy.wait_until_response_dropped()

        # Confirm commit actually landed in SpacetimeDB.
        orders = reader.list_work_orders()["work_orders"]
        assert len(orders) == 1
        committed_wo_id = orders[0]["work_order_id"]

        # Replay with same Idempotency-Key returns exact committed receipt with zero duplicates.
        replayed_create = creator_proxy.create_work_order(
            title="Lost response WO",
            description="Committed before drop",
            payload={"step": "create"},
            idempotency_key="lost-http-create-1",
        )
        assert replayed_create["work_order"]["work_order_id"] == committed_wo_id
        assert len(reader.list_work_orders()["work_orders"]) == 1
        assert len(reader.get_work_order_audit(committed_wo_id)["events"]) == 1

        # Mismatched payload on same key -> 409 IDEMPOTENCY_KEY_MISMATCH, zero side effects.
        with pytest.raises(SwarmariumAPIError) as mm_create:
            creator_proxy.create_work_order(
                title="Different title after drop",
                description="Committed before drop",
                payload={"step": "create"},
                idempotency_key="lost-http-create-1",
            )
        assert mm_create.value.status_code == 409
        assert mm_create.value.code == "IDEMPOTENCY_KEY_MISMATCH"
        assert len(reader.list_work_orders()["work_orders"]) == 1

        # 2. CLAIM with simulated lost HTTP response.
        proxy.arm_drop_next_response()
        with pytest.raises(SwarmariumAPIError) as lost_claim:
            worker_proxy.claim_work_order(
                committed_wo_id,
                expected_version=1,
                lease_seconds=120,
                idempotency_key="lost-http-claim-1",
            )
        assert lost_claim.value.code == "CONNECTION_ERROR"
        proxy.wait_until_response_dropped()

        replayed_claim = worker_proxy.claim_work_order(
            committed_wo_id,
            expected_version=1,
            lease_seconds=120,
            idempotency_key="lost-http-claim-1",
        )
        assert replayed_claim["work_order"]["version"] == 2
        assert replayed_claim["lease"]["fence_token"] == 1
        assert len(reader.get_work_order_audit(committed_wo_id)["events"]) == 2

        # 3. SUBMIT with simulated lost HTTP response.
        proxy.arm_drop_next_response()
        with pytest.raises(SwarmariumAPIError) as lost_submit:
            worker_proxy.submit_work_order(
                committed_wo_id,
                expected_version=2,
                fence_token=1,
                artifact_ref="git://lost-submit",
                artifact_sha256=SHA_A,
                test_evidence={"ok": True},
                reviewer_actor_id="reviewer-1",
                idempotency_key="lost-http-submit-1",
            )
        assert lost_submit.value.code == "CONNECTION_ERROR"
        proxy.wait_until_response_dropped()

        replayed_submit = worker_proxy.submit_work_order(
            committed_wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://lost-submit",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
            reviewer_actor_id="reviewer-1",
            idempotency_key="lost-http-submit-1",
        )
        assert replayed_submit["work_order"]["version"] == 3
        assert replayed_submit["submission"]["revision"] == 1
        assert len(reader.get_work_order_audit(committed_wo_id)["events"]) == 3
        request, = reviewer_proxy.list_inbox()["messages"]
        assert request["work_order_id"] == committed_wo_id
        assert request["status"] == "PENDING"

        proxy.arm_drop_next_response()
        with pytest.raises(SwarmariumAPIError) as lost_ack:
            reviewer_proxy.record_receipt(request["message_id"], "ACKNOWLEDGED")
        assert lost_ack.value.code == "CONNECTION_ERROR"
        proxy.wait_until_response_dropped()
        original, = worker_proxy.list_inbox(sent=True)["messages"]
        ack = reviewer_proxy.record_receipt(request["message_id"], "ACKNOWLEDGED")
        assert original["acknowledged_at_ms"] == ack["acknowledged_at_ms"] is not None

        # 4. REVIEW with simulated lost HTTP response + mismatch check.
        proxy.arm_drop_next_response()
        with pytest.raises(SwarmariumAPIError) as lost_review:
            reviewer_proxy.review_work_order(
                committed_wo_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
                notes="Approved across dropped response",
                idempotency_key="lost-http-review-1",
            )
        assert lost_review.value.code == "CONNECTION_ERROR"
        proxy.wait_until_response_dropped()

        replayed_review = reviewer_proxy.review_work_order(
            committed_wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="Approved across dropped response",
            idempotency_key="lost-http-review-1",
        )
        assert replayed_review["work_order"]["status"] == "APPROVED"
        assert replayed_review["work_order"]["version"] == 4
        assert len(reader.get_work_order_audit(committed_wo_id)["events"]) == 4
        completion, = worker_proxy.list_inbox()["messages"]
        assert completion["work_order_id"] == committed_wo_id
        assert completion["verdict"] == "APPROVE"

        with pytest.raises(SwarmariumAPIError) as mm_review:
            reviewer_proxy.review_work_order(
                committed_wo_id,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="REQUEST_CHANGES",
                notes="Mismatch after drop",
                idempotency_key="lost-http-review-1",
            )
        assert mm_review.value.status_code == 409
        assert mm_review.value.code == "IDEMPOTENCY_KEY_MISMATCH"
        assert len(reader.get_work_order_audit(committed_wo_id)["events"]) == 4
    finally:
        proxy.close()
        srv.stop()


def test_spacetime_identity_binding_admin_hooks(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
) -> None:
    """Verify owner-gated SpacetimeDB identity-to-actor bind/list/unbind hooks."""
    stdb, _db, dsn, _owner_token = stdb_fresh_db
    store = open_store(dsn)
    try:
        store.seed_default_test_actors()
        sub_identity, _sub_token = stdb.mint_identity()

        # Unknown actor fails with 404 ACTOR_NOT_FOUND
        with pytest.raises(SwarmariumError) as missing_exc:
            store.bind_identity(sub_identity, "no-such-actor")
        assert missing_exc.value.http_status == 404
        assert missing_exc.value.code == "ACTOR_NOT_FOUND"

        # Invalid hex fails with 422 VALIDATION_ERROR
        with pytest.raises(ValidationError) as bad_hex_exc:
            store.bind_identity("not-valid-hex", "reader-1")
        assert bad_hex_exc.value.http_status == 422

        bound = store.bind_identity(sub_identity, "reader-1")
        assert bound["actor_id"] == "reader-1"
        assert bound["has_read_grant"] is True

        listed = store.list_identity_bindings(actor_id="reader-1")
        assert any(
            b["actor_id"] == "reader-1"
            and b["identity"].lower().removeprefix("0x")
            == sub_identity.lower().removeprefix("0x")
            for b in listed
        )

        # Revoking work:read updates grant state live
        store.revoke_actor_permission("reader-1", "work:read")
        listed_revoked = store.list_identity_bindings(actor_id="reader-1")
        assert all(b["has_read_grant"] is False for b in listed_revoked)

        unbound = store.unbind_identity(sub_identity)
        assert unbound["unbound"] is True
        assert store.list_identity_bindings(actor_id="reader-1") == []
    finally:
        store.close()


def _run_large_control_int_probe(
    dsn: str,
    server_factory: Callable[..., ManagedServer],
    *,
    is_stdb: bool,
) -> dict[str, tuple[int, str]]:
    """Run identical large control-integer & invalid-type checks via store and live HTTP v1."""
    big_53 = 9007199254740992  # 2**53 (unsafe JS Number)
    big_53_p1 = 9007199254740993  # 2**53 + 1
    big_i64_max = (1 << 63) - 1  # max signed 64-bit SQLite INTEGER
    big_huge = 10**30

    results: dict[str, tuple[int, str]] = {}

    def _expect_store_err(label: str, fn: Callable[[], Any]) -> None:
        with pytest.raises(SwarmariumError) as exc_info:
            fn()
        results[label] = (exc_info.value.http_status, exc_info.value.code)

    def _expect_http_err(label: str, fn: Callable[[], Any]) -> None:
        with pytest.raises(SwarmariumAPIError) as exc_info:
            fn()
        results[label] = (exc_info.value.status_code, exc_info.value.code)

    store = open_store(dsn)
    srv = None
    try:
        tokens = _token_map(store.seed_default_test_actors())
        srv = server_factory(dsn, seed_test_actors=False).start()
        url = srv.base_url

        creator_http = SwarmariumClient(url, token=tokens["creator-1"])
        dual_http = SwarmariumClient(url, token=tokens["dual-1"])
        reviewer_http = SwarmariumClient(url, token=tokens["reviewer-1"])
        reader_http = SwarmariumClient(url, token=tokens["reader-1"])
        bad_http = SwarmariumClient(url, token="unknown-invalid-token")

        wo_id = creator_http.create_work_order(
            title="Large control-int parity order",
            idempotency_key="bigint-create-1",
        )["work_order"]["work_order_id"]

        # 1. after_seq (list_audit_events + HTTP /v1/audit & /v1/work-orders/{id}/audit)
        for tag, seq_val in (("2p53", big_53), ("2p53p1", big_53_p1), ("i64max", big_i64_max)):
            assert store.list_audit_events(tokens["reader-1"], after_seq=seq_val)["events"] == []
            assert (
                store.list_audit_events(
                    tokens["reader-1"], work_order_id=wo_id, after_seq=seq_val
                )["events"]
                == []
            )
            assert reader_http.get_audit(after_seq=seq_val)["events"] == []
            assert reader_http.get_work_order_audit(wo_id, after_seq=seq_val)["events"] == []
            results[f"after_seq_ok_{tag}"] = (200, "OK")
            _expect_store_err(
                f"after_seq_missing_wo_store_{tag}",
                lambda v=seq_val: store.list_audit_events(
                    tokens["reader-1"], work_order_id="wo-missing", after_seq=v
                ),
            )
            _expect_http_err(
                f"after_seq_missing_wo_http_{tag}",
                lambda v=seq_val: reader_http.get_work_order_audit("wo-missing", after_seq=v),
            )

        if is_stdb:
            # SpacetimeDB also handles arbitrary precision beyond signed i64 (e.g. 10**30).
            assert store.list_audit_events(tokens["reader-1"], after_seq=big_huge)["events"] == []
            assert reader_http.get_audit(after_seq=big_huge)["events"] == []
            assert reader_http.get_work_order_audit(wo_id, after_seq=big_huge)["events"] == []
            with pytest.raises(NotFoundError) as nf_huge:
                store.list_audit_events(
                    tokens["reader-1"], work_order_id="wo-missing", after_seq=big_huge
                )
            assert nf_huge.value.code == "WORK_ORDER_NOT_FOUND"

        for bad_tag, bad_val in (("str", "1"), ("bool", True), ("float", 1.5), ("neg", -1)):
            _expect_store_err(
                f"after_seq_bad_store_{bad_tag}",
                lambda v=bad_val: store.list_audit_events(tokens["reader-1"], after_seq=v),  # type: ignore[arg-type]
            )
        for bad_q in ("-1", "1.5", "abc"):
            _expect_http_err(
                f"after_seq_bad_http_{bad_q}",
                lambda q=bad_q: reader_http.request("GET", "/v1/audit", query={"after_seq": q}),
            )

        # 2. claim (expected_version) — use dual-1 so we also test SELF_REVIEW_FORBIDDEN later.
        for tag, ver in (("2p53", big_53), ("2p53p1", big_53_p1), ("1e30", big_huge)):
            _expect_store_err(
                f"claim_big_store_{tag}",
                lambda v=ver: store.claim_work_order(
                    tokens["dual-1"], wo_id, expected_version=v, lease_seconds=60, idempotency_key="bigint-claim-1"
                ),
            )
            _expect_http_err(
                f"claim_big_http_{tag}",
                lambda v=ver: dual_http.claim_work_order(
                    wo_id, expected_version=v, lease_seconds=60, idempotency_key="bigint-claim-1"
                ),
            )

        # Auth/permission precedence BEFORE validation on large/invalid ints
        _expect_store_err(
            "claim_unauth_perm_big_store",
            lambda: store.claim_work_order(tokens["reader-1"], wo_id, expected_version=big_53),
        )
        _expect_store_err(
            "claim_unauth_perm_str_store",
            lambda: store.claim_work_order(tokens["reader-1"], wo_id, expected_version="1"),  # type: ignore[arg-type]
        )
        _expect_http_err(
            "claim_unauth_token_big_http",
            lambda: bad_http.claim_work_order(wo_id, expected_version=big_53),
        )
        for bad_tag, bad_val in (("str", "1"), ("bool", True), ("float", 1.5), ("neg", -1)):
            _expect_store_err(
                f"claim_bad_store_{bad_tag}",
                lambda v=bad_val: store.claim_work_order(tokens["dual-1"], wo_id, expected_version=v),  # type: ignore[arg-type]
            )
            _expect_http_err(
                f"claim_bad_http_{bad_tag}",
                lambda v=bad_val: dual_http.request(
                    "POST", f"/v1/work-orders/{wo_id}/claim", body={"expected_version": v, "lease_seconds": 60}
                ),
            )

        # Failed large-int claims must NOT poison idempotency key "bigint-claim-1"
        claimed = dual_http.claim_work_order(
            wo_id, expected_version=1, lease_seconds=120, idempotency_key="bigint-claim-1"
        )
        assert claimed["work_order"]["version"] == 2
        assert claimed["lease"]["fence_token"] == 1
        assert (
            dual_http.claim_work_order(
                wo_id, expected_version=1, lease_seconds=120, idempotency_key="bigint-claim-1"
            )
            == claimed
        )
        for tag, ver in (("2p53", big_53), ("2p53p1", big_53_p1)):
            _expect_http_err(
                f"claim_replay_mismatch_http_{tag}",
                lambda v=ver: dual_http.claim_work_order(
                    wo_id, expected_version=v, lease_seconds=120, idempotency_key="bigint-claim-1"
                ),
            )

        # 3. submit (expected_version & fence_token)
        for tag, ver in (("2p53", big_53), ("1e30", big_huge)):
            _expect_http_err(
                f"submit_big_ver_http_{tag}",
                lambda v=ver: dual_http.submit_work_order(
                    wo_id,
                    expected_version=v,
                    fence_token=1,
                    artifact_ref="git://bigint/sub",
                    artifact_sha256=SHA_A,
                    test_evidence={"ok": True},
                    idempotency_key="bigint-submit-1",
                ),
            )
            _expect_http_err(
                f"submit_big_fence_http_{tag}",
                lambda v=ver: dual_http.submit_work_order(
                    wo_id,
                    expected_version=2,
                    fence_token=v,
                    artifact_ref="git://bigint/sub",
                    artifact_sha256=SHA_A,
                    test_evidence={"ok": True},
                    idempotency_key="bigint-submit-1",
                ),
            )

        for bad_tag, bad_val in (("str", "1"), ("bool", True), ("float", 1.5), ("neg", -1)):
            _expect_store_err(
                f"submit_bad_ver_store_{bad_tag}",
                lambda v=bad_val: store.submit_work_order(
                    tokens["dual-1"],
                    wo_id,
                    expected_version=v,  # type: ignore[arg-type]
                    fence_token=1,
                    artifact_ref="git://bad",
                    artifact_sha256=SHA_A,
                    test_evidence={"ok": True},
                ),
            )
            _expect_store_err(
                f"submit_bad_fence_store_{bad_tag}",
                lambda v=bad_val: store.submit_work_order(
                    tokens["dual-1"],
                    wo_id,
                    expected_version=2,
                    fence_token=v,  # type: ignore[arg-type]
                    artifact_ref="git://bad",
                    artifact_sha256=SHA_A,
                    test_evidence={"ok": True},
                ),
            )

        submitted = dual_http.submit_work_order(
            wo_id,
            expected_version=2,
            fence_token=1,
            artifact_ref="git://bigint/sub",
            artifact_sha256=SHA_A,
            test_evidence={"ok": True},
            idempotency_key="bigint-submit-1",
        )
        assert submitted["work_order"]["version"] == 3
        assert submitted["submission"]["revision"] == 1
        for tag, fence in (("2p53", big_53), ("2p53p1", big_53_p1)):
            _expect_http_err(
                f"submit_replay_mismatch_fence_{tag}",
                lambda f=fence: dual_http.submit_work_order(
                    wo_id,
                    expected_version=2,
                    fence_token=f,
                    artifact_ref="git://bigint/sub",
                    artifact_sha256=SHA_A,
                    test_evidence={"ok": True},
                    idempotency_key="bigint-submit-1",
                ),
            )

        # 4. review (expected_version & submission_revision + SELF_REVIEW_FORBIDDEN precedence)
        _expect_http_err(
            "review_self_precedence_big_ver",
            lambda: dual_http.review_work_order(
                wo_id,
                expected_version=big_53,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            ),
        )
        _expect_http_err(
            "review_self_precedence_big_rev",
            lambda: dual_http.review_work_order(
                wo_id,
                expected_version=3,
                submission_revision=big_53,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            ),
        )

        for tag, val in (("2p53", big_53), ("1e30", big_huge)):
            _expect_http_err(
                f"review_big_ver_http_{tag}",
                lambda v=val: reviewer_http.review_work_order(
                    wo_id,
                    expected_version=v,
                    submission_revision=1,
                    artifact_sha256=SHA_A,
                    verdict="APPROVE",
                    notes="ok",
                    idempotency_key="bigint-review-1",
                ),
            )
            _expect_http_err(
                f"review_big_rev_http_{tag}",
                lambda v=val: reviewer_http.review_work_order(
                    wo_id,
                    expected_version=3,
                    submission_revision=v,
                    artifact_sha256=SHA_A,
                    verdict="APPROVE",
                    notes="ok",
                    idempotency_key="bigint-review-1",
                ),
            )

        for bad_tag, bad_val in (("str", "1"), ("bool", True), ("float", 1.5), ("neg", -1)):
            _expect_store_err(
                f"review_bad_ver_store_{bad_tag}",
                lambda v=bad_val: store.review_work_order(
                    tokens["reviewer-1"],
                    wo_id,
                    expected_version=v,  # type: ignore[arg-type]
                    submission_revision=1,
                    artifact_sha256=SHA_A,
                    verdict="APPROVE",
                ),
            )
            _expect_store_err(
                f"review_bad_rev_store_{bad_tag}",
                lambda v=bad_val: store.review_work_order(
                    tokens["reviewer-1"],
                    wo_id,
                    expected_version=3,
                    submission_revision=v,  # type: ignore[arg-type]
                    artifact_sha256=SHA_A,
                    verdict="APPROVE",
                ),
            )

        reviewed = reviewer_http.review_work_order(
            wo_id,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=SHA_A,
            verdict="APPROVE",
            notes="ok",
            idempotency_key="bigint-review-1",
        )
        assert reviewed["work_order"]["status"] == "APPROVED"
        for tag, rev in (("2p53", big_53), ("2p53p1", big_53_p1)):
            _expect_http_err(
                f"review_replay_mismatch_rev_{tag}",
                lambda r=rev: reviewer_http.review_work_order(
                    wo_id,
                    expected_version=3,
                    submission_revision=r,
                    artifact_sha256=SHA_A,
                    verdict="APPROVE",
                    notes="ok",
                    idempotency_key="bigint-review-1",
                ),
            )

        # Live permission revocation fires BEFORE validation/idempotency on large/invalid ints
        store.revoke_actor_permission("reviewer-1", "work:review")
        _expect_http_err(
            "review_revoked_big_ver_http",
            lambda: reviewer_http.review_work_order(
                wo_id,
                expected_version=big_53,
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
                notes="ok",
                idempotency_key="bigint-review-1",
            ),
        )
        _expect_store_err(
            "review_revoked_bad_str_store",
            lambda: store.review_work_order(
                tokens["reviewer-1"],
                wo_id,
                expected_version="1",  # type: ignore[arg-type]
                submission_revision=1,
                artifact_sha256=SHA_A,
                verdict="APPROVE",
            ),
        )

        # Exact 4 committed audit events (zero side effects from rejected large/invalid calls)
        assert len(reader_http.get_work_order_audit(wo_id)["events"]) == 4
        return results
    finally:
        if srv is not None:
            srv.stop()
        store.close()


def test_spacetime_large_control_integers_match_sqlite_parity(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
    server_factory: Callable[..., ManagedServer],
    tmp_path: Path,
) -> None:
    """Verify 1:1 HTTP v1 & store status/code parity between SQLite and SpacetimeDB for large control ints."""
    _srv, _db, stdb_dsn, _owner_token = stdb_fresh_db
    sqlite_dsn = str(tmp_path / "sqlite_bigint_parity.db")

    sqlite_results = _run_large_control_int_probe(sqlite_dsn, server_factory, is_stdb=False)
    stdb_results = _run_large_control_int_probe(stdb_dsn, server_factory, is_stdb=True)

    assert stdb_results == sqlite_results
    assert stdb_results["after_seq_ok_2p53"] == (200, "OK")
    assert stdb_results["after_seq_missing_wo_http_2p53"] == (404, "WORK_ORDER_NOT_FOUND")
    assert stdb_results["after_seq_bad_store_str"] == (400, "INVALID_QUERY_PARAM")
    assert stdb_results["claim_big_http_2p53"] == (409, "VERSION_CONFLICT")
    assert stdb_results["claim_replay_mismatch_http_2p53"] == (409, "IDEMPOTENCY_KEY_MISMATCH")
    assert stdb_results["claim_unauth_perm_big_store"] == (403, "PERMISSION_DENIED")
    assert stdb_results["claim_unauth_token_big_http"] == (401, "UNAUTHORIZED")
    assert stdb_results["claim_bad_store_str"] == (422, "VALIDATION_ERROR")
    assert stdb_results["submit_big_ver_http_2p53"] == (409, "VERSION_CONFLICT")
    assert stdb_results["submit_big_fence_http_2p53"] == (409, "FENCE_TOKEN_MISMATCH")
    assert stdb_results["submit_replay_mismatch_fence_2p53"] == (409, "IDEMPOTENCY_KEY_MISMATCH")
    assert stdb_results["review_self_precedence_big_ver"] == (403, "SELF_REVIEW_FORBIDDEN")
    assert stdb_results["review_big_ver_http_2p53"] == (409, "VERSION_CONFLICT")
    assert stdb_results["review_big_rev_http_2p53"] == (409, "SUBMISSION_REVISION_MISMATCH")
    assert stdb_results["review_replay_mismatch_rev_2p53"] == (409, "IDEMPOTENCY_KEY_MISMATCH")
    assert stdb_results["review_revoked_big_ver_http"] == (403, "PERMISSION_DENIED")
    assert stdb_results["review_revoked_bad_str_store"] == (403, "PERMISSION_DENIED")


def _run_http_create_whitespace_parity_probe(
    dsn: str,
    server_factory: Callable[..., ManagedServer],
) -> dict[str, Any]:
    """Run real localhost HTTP v1 POST /v1/work-orders whitespace checks against one backend."""
    store = open_store(dsn)
    srv: ManagedServer | None = None
    try:
        tokens = _token_map(store.seed_default_test_actors())
        srv = server_factory(dsn, seed_test_actors=False).start()
        creator_http = SwarmariumClient(srv.base_url, token=tokens["creator-1"])
        reader_http = SwarmariumClient(srv.base_url, token=tokens["reader-1"])

        # U+FEFF (BOM) is NOT Python str.strip() whitespace -> HTTP 201 preserving exact title.
        bom_status, bom_body = creator_http.request(
            "POST",
            "/v1/work-orders",
            body={"title": "\ufeff", "description": "BOM parity check", "payload": {"bom": True}},
            idempotency_key="ws-parity-bom-1",
        )
        assert bom_status == 201
        wo_id = bom_body["work_order"]["work_order_id"]
        assert bom_body["work_order"]["title"] == "\ufeff"
        fetched = reader_http.get_work_order(wo_id)
        assert fetched["work_order"]["title"] == "\ufeff"

        outcomes: dict[str, Any] = {
            "bom_create": (
                bom_status,
                bom_body["work_order"]["title"],
                fetched["work_order"]["title"],
            ),
        }

        # Python whitespace-only titles -> HTTP 422 VALIDATION_ERROR with zero side effects.
        for label, bad_title in (
            ("nel_u0085", "\u0085"),
            ("fs_u001c", "\u001c"),
            ("ascii_spaces", "   "),
        ):
            with pytest.raises(SwarmariumAPIError) as exc_info:
                creator_http.request(
                    "POST",
                    "/v1/work-orders",
                    body={"title": bad_title, "description": f"reject {label}"},
                )
            outcomes[f"reject_{label}"] = (exc_info.value.status_code, exc_info.value.code)

        listed = reader_http.list_work_orders()["work_orders"]
        assert len(listed) == 1
        assert listed[0]["title"] == "\ufeff"
        outcomes["work_order_count"] = len(listed)
        return outcomes
    finally:
        if srv is not None:
            srv.stop()
        store.close()


def test_spacetime_http_create_whitespace_matches_sqlite_parity(
    stdb_fresh_db: tuple[ManagedSpacetimeServer, str, str, str],
    server_factory: Callable[..., ManagedServer],
    tmp_path: Path,
) -> None:
    """Verify 1:1 localhost HTTP v1 POST /v1/work-orders whitespace parity (U+FEFF vs Python whitespace)."""
    _srv, _db, stdb_dsn, _owner_token = stdb_fresh_db
    sqlite_dsn = str(tmp_path / "sqlite_whitespace_parity.db")

    sqlite_outcomes = _run_http_create_whitespace_parity_probe(sqlite_dsn, server_factory)
    stdb_outcomes = _run_http_create_whitespace_parity_probe(stdb_dsn, server_factory)

    assert stdb_outcomes == sqlite_outcomes
    assert stdb_outcomes["bom_create"] == (201, "\ufeff", "\ufeff")
    assert stdb_outcomes["reject_nel_u0085"] == (422, "VALIDATION_ERROR")
    assert stdb_outcomes["reject_fs_u001c"] == (422, "VALIDATION_ERROR")
    assert stdb_outcomes["reject_ascii_spaces"] == (422, "VALIDATION_ERROR")
    assert stdb_outcomes["work_order_count"] == 1
