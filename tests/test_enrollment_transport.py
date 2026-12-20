"""Worker credentials and the public side of the enrollment boundary."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from unittest.mock import call, patch

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient, token_from_env
from swarmarium.http_api import create_server
from swarmarium.store import SqliteStore


def test_worker_credentials_are_unambiguous_and_errors_are_private(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARMARIUM_TOKEN", raising=False)
    path = tmp_path / "worker.token"
    monkeypatch.setenv("SWARMARIUM_TOKEN_FILE", str(path))
    with pytest.raises(ValueError, match="Could not read"):
        token_from_env()
    path.write_text("first\n")
    assert token_from_env() == "first"
    path.write_text("second\n")
    assert token_from_env() == "second"
    path.write_text("private\nunexpected")
    with pytest.raises(ValueError) as error:
        token_from_env()
    assert "private" not in str(error.value)
    monkeypatch.setenv("SWARMARIUM_TOKEN", "other")
    with pytest.raises(ValueError, match="only one"):
        token_from_env()


def test_enrollment_rejects_plaintext_remote_without_making_request():
    user = SwarmariumClient("http://some-host.invalid", "worker")
    with patch.object(user._opener, "open") as send:
        with pytest.raises(SwarmariumAPIError, match="INSECURE_TRANSPORT"):
            user.me()
        with pytest.raises(SwarmariumAPIError, match="INSECURE_TRANSPORT"):
            user.pair_device("private", installation_id="site", device_key="device", agent_token="worker")
        send.assert_not_called()


def test_credentials_are_never_forwarded_on_redirect():
    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path)
            self.send_response(302 if len(paths) == 1 else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(SwarmariumAPIError) as err:
                SwarmariumClient(f"http://127.0.0.1:{server.server_port}", "worker").me()
            assert err.value.status_code == 302
            assert paths == ["/v1/me"]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_enrollment_rejects_extra_grants_without_reflecting_inputs():
    with SqliteStore(":memory:") as store, create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = SwarmariumClient(server.base_url, "secret-invite")
            for op in ("pair", "renew"):
                with pytest.raises(SwarmariumAPIError) as err:
                    client.request("POST", f"/v1/devices/{op}", body={
                        "installation_id": "site", "agent_token": "secret-agent", "device_key": "secret-device",
                        "permissions": ["work:review"], "secret-extra": "extra",
                    })
                assert err.value.status_code == 400
                assert "secret" not in json.dumps(err.value.body)
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_pickup_reconnects_without_losing_unacknowledged_messages():
    client = SwarmariumClient("http://127.0.0.1", "worker")
    page = {"messages": [{"message_id": i, "acknowledged_at_ms": 1} for i in range(1, 101)],
            "next_after_seq": 100}
    unread = {"message_id": 102, "acknowledged_at_ms": None}
    replies = [page, SwarmariumAPIError(0, "CONNECTION_ERROR", "offline"),
               {"messages": [unread], "next_after_seq": 102}]
    with patch.object(client, "list_inbox", side_effect=replies) as pull, patch("swarmarium.client.time.sleep"):
        assert client.pickup(10) == {"messages": [unread]}
        assert pull.call_args_list == [call(after_seq=i, limit=100) for i in (0, 100, 100)]
    with patch.object(client, "list_inbox", side_effect=SwarmariumAPIError(401, "ACTOR_INACTIVE", "revoked")) as pull:
        with pytest.raises(SwarmariumAPIError, match="ACTOR_INACTIVE"):
            client.pickup(10)
        assert pull.call_count == 1
    with pytest.raises(SwarmariumAPIError, match="INVALID_WAIT"):
        client.pickup(-1)
