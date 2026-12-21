"""Pending inbox semantics through the real HTTP API and on-disk SQLite."""

from secrets import token_urlsafe

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.store import SqliteStore


SHA = "b" * 64
CONTEXT = "git:review-context.md"


@pytest.fixture
def authority(tmp_path, server_factory):
    dsn = str(tmp_path / "authority.db")
    with SqliteStore(dsn) as store:
        server = server_factory(dsn, env={"PYTHONDONTWRITEBYTECODE": "1"}).start()
        yield store, server.base_url


@pytest.fixture
def legacy(authority):
    store, url = authority
    clients = {
        actor["actor_id"]: SwarmariumClient(url, actor["token"])
        for actor in store.seed_default_test_actors()
    }
    return store, clients


def submit_for_review(creator, worker, reviewer_id):
    order = creator.create_work_order("Review delivery")["work_order"]
    order_id = order["work_order_id"]
    worker.claim_work_order(order_id, 1)
    worker.submit_work_order(
        order_id, 2, 1, "git:review.patch", SHA, {"tests": 1},
        reviewer_actor_id=reviewer_id, context_ref=CONTEXT,
    )
    return order_id


def assert_pickup_error(client, status):
    with pytest.raises(SwarmariumAPIError) as error:
        client.pickup(wait_seconds=0)
    assert error.value.status_code == status


def test_pending_pickup_crosses_sparse_history_and_drains_at_100(legacy):
    _, clients = legacy
    creator, worker, dual = (clients[key] for key in ("creator-1", "worker-a", "dual-1"))
    for _ in range(104):
        submit_for_review(creator, worker, "dual-1")
    older = dual.list_inbox(limit=500)["messages"]
    observed_id = older[101]["message_id"]
    for message in older:
        message_id = message["message_id"]
        dual.record_receipt(message_id, "OBSERVED" if message_id == observed_id else "ACKNOWLEDGED")

    completed_id = submit_for_review(creator, dual, "reviewer-1")
    clients["reviewer-1"].review_work_order(completed_id, 3, 1, SHA, "APPROVE")
    for _ in range(99):
        submit_for_review(creator, worker, "dual-1")

    first_history_page = dual.list_inbox()
    rest = dual.list_inbox(after_seq=first_history_page["next_after_seq"], limit=500)
    history = first_history_page["messages"] + rest["messages"]
    assert len(history) == 204
    assert all(message["acknowledged_at_ms"] is not None for message in first_history_page["messages"])
    expected = [message for message in history if message["acknowledged_at_ms"] is None]
    assert len(expected) == 101
    assert expected[0]["message_id"] == observed_id
    assert expected[0]["observed_at_ms"] is not None
    assert expected[1]["kind"] == "REVIEW_COMPLETED"
    assert expected[1]["work_order_id"] == completed_id
    assert all(message["observed_at_ms"] is None for message in expected[1:])

    reconnected = SwarmariumClient(dual.base_url, dual.token)
    assert reconnected.request("GET", "/v1/inbox/pending") == (200, {"messages": expected[:100]})
    assert reconnected.pickup(wait_seconds=0) == {"messages": expected[:100]}
    assert reconnected.list_inbox(limit=500)["messages"] == history

    for message in expected[:100]:
        reconnected.record_receipt(message["message_id"], "ACKNOWLEDGED")
    assert reconnected.pickup(wait_seconds=0) == {"messages": expected[100:]}
    reconnected.record_receipt(expected[100]["message_id"], "ACKNOWLEDGED")
    assert reconnected.pickup(wait_seconds=0) == {"messages": []}
    assert [message["message_id"] for message in reconnected.list_inbox(limit=500)["messages"]] == [
        message["message_id"] for message in history
    ]


def test_pending_pickup_checks_recipient_and_current_grants(legacy):
    store, clients = legacy
    creator, worker, dual, reviewer = (
        clients[key] for key in ("creator-1", "worker-a", "dual-1", "reviewer-1")
    )
    submit_for_review(creator, worker, "dual-1")
    order_id = submit_for_review(creator, dual, "reviewer-1")
    reviewer.review_work_order(order_id, 3, 1, SHA, "APPROVE")
    request, completion = dual.pickup(wait_seconds=0)["messages"]
    assert request["kind"] == "REVIEW_REQUEST" and request["context_ref"] == CONTEXT
    assert completion["kind"] == "REVIEW_COMPLETED" and completion["context_ref"] is None
    for peer in (creator, worker, clients["reader-1"]):
        assert peer.pickup(wait_seconds=0) == {"messages": []}
    reviewer_request, = reviewer.pickup(wait_seconds=0)["messages"]
    assert reviewer_request["work_order_id"] == order_id
    assert reviewer_request["kind"] == "REVIEW_REQUEST"

    store.set_actor_active("dual-1", False)
    assert_pickup_error(dual, 401)
    store.set_actor_active("dual-1", True)
    store.revoke_actor_permission("dual-1", "work:review")
    assert dual.pickup(wait_seconds=0) == {"messages": [completion]}
    store.set_actor_permissions("dual-1", ("work:read", "work:review"))
    assert dual.pickup(wait_seconds=0) == {"messages": [request]}
    store.revoke_actor_permission("dual-1", "work:read")
    assert_pickup_error(dual, 403)
    assert worker.list_inbox(sent=True)["messages"] == [request]
    assert reviewer.list_inbox(sent=True)["messages"] == [completion]


def test_pending_pickup_rejects_rotated_and_revoked_enrollment_credentials(authority):
    store, url = authority
    installation_id = store.initialize_project("owner", "project")["installation_id"]

    def enroll(actor_id, *permissions):
        invite = store.create_invitation(
            device_id=f"device-{actor_id}", agent_id=actor_id, member_id=f"member-{actor_id}",
            permissions=["work:read", *permissions],
        )
        device_key, token = token_urlsafe(32), token_urlsafe(32)
        pending = store.pair_device(
            invite["invitation"], installation_id=installation_id, device_key=device_key, agent_token=token,
        )
        store.decide_device(invite["device_id"], pending["fingerprint"], approve=True)
        return device_key, SwarmariumClient(url, token)

    _, creator = enroll("creator", "work:create")
    _, worker = enroll("worker", "work:claim", "work:submit")
    device_key, reviewer = enroll("reviewer", "work:review")
    submit_for_review(creator, worker, "reviewer")
    message, = reviewer.pickup(wait_seconds=0)["messages"]
    assert message["observed_at_ms"] is None
    observed = reviewer.record_receipt(message["message_id"], "OBSERVED")
    expected = message | {"observed_at_ms": observed["observed_at_ms"]}

    new_token = token_urlsafe(32)
    store.renew_agent(device_key, installation_id=installation_id, agent_token=new_token)
    assert_pickup_error(reviewer, 401)
    replacement = SwarmariumClient(url, new_token)
    assert replacement.pickup(wait_seconds=0) == {"messages": [expected]}
    store.revoke_access(device_id="device-reviewer")
    assert_pickup_error(replacement, 401)
    assert worker.list_inbox(sent=True)["messages"] == [expected]


def test_existing_history_before_and_after_schema_upgrade(tmp_path):
    path = tmp_path / "upgrade.db"
    with SqliteStore(path) as store:
        tokens = {a["actor_id"]: a["token"] for a in store.seed_default_test_actors()}
        reviewer = tokens["reviewer-1"]
        with store._transaction(write=True) as db:
            db.execute("DROP INDEX idx_review_messages_pending_recipient_seq")
        for _ in range(2):
            order = store.create_work_order(tokens["creator-1"], title="Prior work").body["work_order"]
            oid = order["work_order_id"]
            store.claim_work_order(tokens["worker-a"], oid, expected_version=1)
            store.submit_work_order(tokens["worker-a"], oid, expected_version=2, fence_token=1,
                                    artifact_ref="local/result", artifact_sha256=SHA, test_evidence={"tests": 1},
                                    reviewer_actor_id="reviewer-1")
        first, last = store.list_inbox(reviewer)["messages"]
        store.record_receipt(reviewer, first["message_id"], "ACKNOWLEDGED")
        store.record_receipt(reviewer, last["message_id"], "OBSERVED")
        history = store.list_inbox(reviewer)
    for initialize in (False, True, True):
        with SqliteStore(path, init_schema=initialize) as reopened:
            assert reopened.list_pending_inbox(reviewer) == {"messages": history["messages"][1:]}
            assert reopened.list_inbox(reviewer) == history
            with reopened._transaction() as db:
                present = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                                     "AND name='idx_review_messages_pending_recipient_seq'").fetchone()
                assert bool(present) == initialize
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
