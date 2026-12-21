"""Pending inbox HTTP routing and client compatibility."""

from contextlib import contextmanager
from threading import Thread
from unittest.mock import Mock, call, patch

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.store import AuthorityStore, SqliteStore


@contextmanager
def serve(store):
    with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server.base_url
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_pending_pickup_route_framing():
    with SqliteStore(":memory:") as store, serve(store) as url:
        tokens = {actor["actor_id"]: actor["token"] for actor in store.seed_default_test_actors()}
        client = SwarmariumClient(url, tokens["reviewer-1"])
        with patch.object(client, "list_inbox") as history:
            assert client.pickup() == {"messages": []}
            history.assert_not_called()
        for method, query, status, code in (
            ("GET", "?limit=1", 400, "INVALID_QUERY_PARAM"),
            ("POST", "", 405, "METHOD_NOT_ALLOWED"),
        ):
            with pytest.raises(SwarmariumAPIError) as err:
                client.request(method, f"/v1/inbox/pending{query}")
            assert (err.value.status_code, err.value.code) == (status, code)
        with pytest.raises(SwarmariumAPIError, match="UNAUTHORIZED") as err:
            SwarmariumClient(url).pickup()
        assert err.value.status_code == 401


def test_pickup_falls_back_on_route_missing_response():
    # Unsupported stores and older servers both use the router's missing-route response.
    store = Mock(spec=AuthorityStore)
    acknowledged = [{"message_id": seq, "acknowledged_at_ms": 1} for seq in range(1, 101)]
    unread = {"message_id": 102, "acknowledged_at_ms": None}
    store.list_inbox.side_effect = [
        {"messages": acknowledged, "next_after_seq": 100},
        {"messages": [unread], "next_after_seq": 102},
    ]
    with serve(store) as url:
        client = SwarmariumClient(url, "reviewer")
        with pytest.raises(SwarmariumAPIError) as err:
            client.request("GET", "/v1/inbox/pending")
        assert (err.value.status_code, err.value.code) == (404, "NOT_FOUND")
        assert client.pickup() == {"messages": [unread]}
    assert store.list_inbox.call_args_list == [
        call("reviewer", after_seq=0, limit=100, sent=False),
        call("reviewer", after_seq=100, limit=100, sent=False),
    ]


@pytest.mark.parametrize(("status", "code"), [
    (0, "CONNECTION_ERROR"),
    (400, "INVALID_QUERY_PARAM"),
    (401, "ACTOR_INACTIVE"),
    (403, "FORBIDDEN"),
    (404, "HTTP_ERROR"),
    (404, "MESSAGE_NOT_FOUND"),
    (500, "NOT_FOUND"),
])
def test_pickup_propagates_other_errors(status, code):
    client = SwarmariumClient("http://127.0.0.1", "reviewer")
    failure = SwarmariumAPIError(status, code, "Simulated HTTP request failure")
    with patch.object(client, "request", side_effect=failure) as request:
        with pytest.raises(SwarmariumAPIError) as err:
            client.pickup()
    assert err.value is failure
    request.assert_called_once_with("GET", "/v1/inbox/pending")


ITEM = dict(message_id=1, kind="REVIEW_REQUEST", work_order_id="work", submission_revision=1,
            acknowledged_at_ms=None)


@pytest.mark.parametrize("status,body", [
    (202, {"messages": []}),
    (200, {}),
    (200, {"messages": None}),
    (200, {"messages": [None]}),
    (200, {"messages": [{"message_id": 1}]}),
    (200, {"messages": [ITEM | {"message_id": True}]}),
    (200, {"messages": [ITEM | {"acknowledged_at_ms": 1}]}),
    (200, {"messages": [ITEM | {"kind": "UNKNOWN"}]}),
    (200, {"messages": [ITEM | {"submission_revision": 0}]}),
    (200, {"messages": [ITEM, ITEM]}),
    (200, {"messages": [ITEM | {"message_id": 2}, ITEM]}),
    (200, {"messages": [ITEM | {"message_id": i} for i in range(1, 102)]}),
])
def test_pickup_rejects_malformed_pending_response(status, body):
    client = SwarmariumClient("http://127.0.0.1", "reviewer")
    with patch.object(client, "request", return_value=(status, body)) as request:
        with pytest.raises(SwarmariumAPIError, match="INVALID_RESPONSE"):
            client.pickup()
    request.assert_called_once_with("GET", "/v1/inbox/pending")


def test_positive_wait_only_uses_history_even_with_pending_route():
    client = SwarmariumClient("http://127.0.0.1", "reviewer")
    page = {"messages": [ITEM], "next_after_seq": 1}
    with patch.object(client, "request", return_value=(200, page)) as request:
        assert client.pickup(wait_seconds=1) == {"messages": [ITEM]}
    request.assert_called_once_with("GET", "/v1/inbox", query={"after_seq": 0, "limit": 100, "sent": False})
