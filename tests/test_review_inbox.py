"""Review inbox conformance on SQLite, PostgreSQL and SpacetimeDB."""

from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.store import open_store
from tests.conftest import run_cli_json

SHA = "b" * 64
REF = "git:review.patch"
CONTEXT = "git:437ddce:checks.md"


def rejected(status, fn, *args, **kwargs):
    with pytest.raises(SwarmariumAPIError) as err:
        fn(*args, **kwargs)
    assert err.value.status_code == status
    return err.value.code


@pytest.fixture
def project(backend_dsn, server_factory):
    _, dsn = backend_dsn
    with open_store(dsn) as store:
        tokens = {a["actor_id"]: a["token"] for a in store.seed_default_test_actors()}

        def start():
            server = server_factory(dsn).start()
            clients = {k: SwarmariumClient(server.base_url, v) for k, v in tokens.items()}
            return server, clients

        yield store, start


def claim(clients, worker="worker-a"):
    order = clients["creator-1"].create_work_order("Review delivery")["work_order"]
    oid = order["work_order_id"]
    clients[worker].claim_work_order(oid, 1)
    return oid


def test_inbox_restart_retry_receipt_and_completion(project):
    _, start = project
    server, clients = start()
    oid = claim(clients)
    args = (oid, 2, 1, REF, SHA, {"tests": 1})
    opts = dict(reviewer_actor_id="reviewer-1", context_ref=CONTEXT, idempotency_key="submit")
    worker = clients["worker-a"]
    submitted = worker.submit_work_order(*args, **opts)
    server.stop()  # No reviewer has connected yet.

    server, clients = start()
    worker, reviewer = clients["worker-a"], clients["reviewer-1"]
    assert worker.submit_work_order(*args, **opts) == submitted
    for changes in ({"context_ref": "other"}, {"reviewer_actor_id": "dual-1"}):
        rejected(409, worker.submit_work_order, *args, **(opts | changes))
    env = {"SWARMARIUM_URL": server.base_url, "SWARMARIUM_TOKEN": reviewer.token}
    _, page, _ = run_cli_json(["inbox", "--limit", "1", "--after-seq", "0"], env=env)
    assert reviewer.list_inbox() == page == worker.list_inbox(sent=True)
    msg, = page["messages"]
    mid = msg["message_id"]
    assert page["next_after_seq"] == mid
    assert reviewer.list_inbox(after_seq=mid) == {"messages": [], "next_after_seq": mid}
    assert msg == dict(message_id=mid, work_order_id=oid, kind="REVIEW_REQUEST",
                       sender_actor_id="worker-a", recipient_actor_id="reviewer-1",
                       submission_revision=1, artifact_ref=REF, artifact_sha256=SHA,
                       context_ref=CONTEXT, verdict=None, created_at_ms=submitted["submission"]["created_at_ms"],
                       observed_at_ms=None, acknowledged_at_ms=None, status="PENDING")
    audit = worker.get_work_order_audit(oid)["events"]
    assert mid == audit[-1]["seq"] and CONTEXT not in json.dumps(audit)
    assert CONTEXT not in json.dumps(clients["reader-1"].get_work_order(oid))
    assert worker.list_inbox()["messages"] == []
    observed = reviewer.record_receipt(mid, "OBSERVED")
    assert observed["observed_at_ms"] and observed["acknowledged_at_ms"] is None
    _, ack, _ = run_cli_json(["receipt", str(mid), "--stage", "ACKNOWLEDGED"], env=env)
    assert ack["observed_at_ms"] == observed["observed_at_ms"] <= ack["acknowledged_at_ms"]
    assert worker.list_inbox(sent=True)["messages"][0]["acknowledged_at_ms"] == ack["acknowledged_at_ms"]
    assert reviewer.get_work_order(oid)["work_order"]["status"] == "SUBMITTED"
    assert worker.get_work_order_audit(oid)["events"] == audit
    server.stop()

    _, clients = start()
    reviewer = clients["reviewer-1"]
    assert reviewer.record_receipt(mid, "ACKNOWLEDGED") == ack
    assert reviewer.record_receipt(mid, "OBSERVED")["observed_at_ms"] == ack["observed_at_ms"]
    review = (oid, 3, 1, SHA, "APPROVE")
    # Two identical requests contend as after a lost reply.
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: reviewer.review_work_order(
            *review, idempotency_key="approve"), range(2)))
    assert results[0] == results[1]
    assert reviewer.list_inbox()["messages"][0]["status"] == "COMPLETED"
    completion, = clients["worker-a"].list_inbox()["messages"]
    assert completion["kind"] == "REVIEW_COMPLETED"
    assert completion["verdict"] == "APPROVE" and completion["status"] == "COMPLETED"
    assert completion["recipient_actor_id"] == "worker-a"
    assert completion["sender_actor_id"] == "reviewer-1"
    assert completion["context_ref"] is None and completion["submission_revision"] == 1
    assert completion["artifact_sha256"] == SHA and completion["work_order_id"] == oid
    assert reviewer.list_inbox(sent=True)["messages"] == [completion]
    assert len(reviewer.get_work_order_audit(oid)["events"]) == 4


def test_revocation_privacy_and_invalid_delivery_are_atomic(project):
    store, start = project
    _, clients = start()
    reviewer = clients["reviewer-1"]
    worker = clients["dual-1"]
    oid = claim(clients, "dual-1")
    args = (oid, 2, 1, REF, SHA, {"test": True})
    store.set_actor_active("reviewer-1", False)
    for bad in ("dual-1", "worker-b", "reader-1", "unknown", "reviewer-1"):
        assert rejected(403, worker.submit_work_order, *args, reviewer_actor_id=bad,
                        idempotency_key="try") == "INVALID_RECIPIENT"
    assert worker.get_work_order(oid)["work_order"]["status"] == "CLAIMED"
    assert not worker.list_inbox(sent=True)["messages"]
    rejected(400, worker.submit_work_order, *args, context_ref=CONTEXT)
    rejected(422, worker.submit_work_order, oid, 2, 1, REF, "bad", {"ok": True}, context_ref=CONTEXT)
    store.set_actor_active("reviewer-1", True)
    opts = dict(reviewer_actor_id="reviewer-1", context_ref=CONTEXT, idempotency_key="try")
    worker.submit_work_order(*args, **opts)
    msg, = reviewer.list_inbox()["messages"]
    mid = msg["message_id"]
    for other in ("reader-1", "creator-1", "worker-b", "dual-1"):
        peer = clients[other]
        assert peer.list_inbox()["messages"] == []
        assert rejected(404, peer.record_receipt, mid, "ACKNOWLEDGED") == "MESSAGE_NOT_FOUND"
    rejected(400, reviewer.record_receipt, mid, "APPROVED")
    rejected(400, reviewer.request, "GET", "/v1/inbox?after_seq=1&after_seq=2")
    rejected(400, reviewer.request, "POST", f"/v1/inbox/{mid}/receipt",
             body={"stage": "OBSERVED"}, idempotency_key="bad")
    assert reviewer.list_inbox()["messages"] == [msg]
    ack = reviewer.record_receipt(mid, "ACKNOWLEDGED")
    assert ack["observed_at_ms"] == ack["acknowledged_at_ms"]
    store.revoke_actor_permission("reviewer-1", "work:review")
    assert not reviewer.list_inbox()["messages"]
    # A sender replay returns its original receipt without redelivering to a revoked role.
    assert worker.submit_work_order(*args, **opts)["submission"]["revision"] == 1
    assert not reviewer.list_inbox()["messages"]
    rejected(403, reviewer.record_receipt, mid, "ACKNOWLEDGED")
    rejected(403, reviewer.review_work_order, oid, 3, 1, SHA, "APPROVE")
    store.revoke_actor_permission("dual-1", "work:read")
    rejected(403, worker.list_inbox, sent=True)
    rejected(403, worker.submit_work_order, *args, **opts)
    assert len(clients["reader-1"].get_work_order_audit(oid)["events"]) == 3


def test_supersession_paging_independent_reviewer_and_legacy_submit(project):
    _, start = project
    server, clients = start()
    worker, reviewer = clients["worker-a"], clients["reviewer-1"]
    oid = claim(clients)
    env = {"SWARMARIUM_URL": server.base_url, "SWARMARIUM_TOKEN": worker.token}
    run_cli_json(["submit", oid, "--expected-version", "2", "--fence-token", "1",
                  "--artifact-ref", REF, "--artifact-sha256", SHA, "--test-evidence", '{"ok":true}',
                  "--reviewer-actor-id", "reviewer-1", "--context-ref", CONTEXT], env=env)
    clients["dual-1"].review_work_order(oid, 3, 1, SHA, "REQUEST_CHANGES")
    assert clients["dual-1"].list_inbox(sent=True)["messages"][0]["context_ref"] is None
    worker.claim_work_order(oid, 4)
    sha2 = "c" * 64
    worker.submit_work_order(oid, 5, 2, REF, sha2, {"ok": True}, reviewer_actor_id="reviewer-1")
    before = reviewer.list_inbox(limit=1)
    first, = before["messages"]
    assert first["status"] == "SUPERSEDED" and first["submission_revision"] == 1
    second, = reviewer.list_inbox(after_seq=before["next_after_seq"], limit=1)["messages"]
    assert second["status"] == "PENDING" and second["submission_revision"] == 2
    assert second["message_id"] > first["message_id"]
    rejected(409, reviewer.review_work_order, oid, 6, 1, SHA, "APPROVE")
    rejected(409, reviewer.review_work_order, oid, 6, 2, SHA, "APPROVE")
    previous, = worker.list_inbox()["messages"]
    assert previous["verdict"] == "REQUEST_CHANGES" and previous["status"] == "SUPERSEDED"
    reviewer.review_work_order(oid, 6, 2, sha2, "APPROVE")
    legacy = claim(clients)
    worker.submit_work_order(legacy, 2, 1, REF, SHA, {"checks": 1})
    reviewer.review_work_order(legacy, 3, 1, SHA, "APPROVE")
    assert len(worker.list_inbox()["messages"]) == len(reviewer.list_inbox()["messages"]) == 2


def test_zero_wait_pickup_across_backends(project, backend_dsn):
    _, start = project
    _, clients = start()
    oid = claim(clients)
    clients["worker-a"].submit_work_order(oid, 2, 1, REF, SHA, {"ok": True}, reviewer_actor_id="reviewer-1")
    reviewer = clients["reviewer-1"]
    pending = reviewer.list_inbox()["messages"]
    expected_paths = ["/v1/inbox/pending"]
    if backend_dsn[0] != "sqlite":
        expected_paths.append("/v1/inbox")
    with patch.object(reviewer, "request", wraps=reviewer.request) as request:
        assert reviewer.pickup() == {"messages": pending}
        assert [call.args[1] for call in request.call_args_list] == expected_paths
    mid = pending[0]["message_id"]
    reviewer.record_receipt(mid, "OBSERVED")
    assert reviewer.pickup()["messages"] == reviewer.list_inbox()["messages"]
    reviewer.record_receipt(mid, "ACKNOWLEDGED")
    assert reviewer.pickup() == {"messages": []}
    assert reviewer.list_inbox()["messages"][0]["acknowledged_at_ms"] is not None
