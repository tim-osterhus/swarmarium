"""Owner HTTPS and certificate checks on a disposable loopback authority."""

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from queue import Queue
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from swarmarium import cli
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file
from tests.conftest import REPO_ROOT


@pytest.fixture
def tls_flags():
    openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    if not Path(openssl).is_file():
        pytest.skip("OpenSSL is required to generate the disposable TLS test certificate")
    with TemporaryDirectory() as directory:
        private_dir = Path(directory) / "tls"
        make_private_directory(private_dir)
        certificate = private_dir / "certificate.pem"
        key = private_dir / "key.pem"
        with open_new_private_file(key):
            pass
        subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
             "-out", str(certificate), "-keyout", str(key)],
            check=True, capture_output=True, timeout=15,
        )
        yield ["--tls-cert", str(certificate), "--tls-key", str(key)]


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    assert cli.main(["init", "--home", str(path), "--owner", "owner", "--project", "project"]) == 0
    return path


@pytest.fixture
def authority(home, tls_flags, monkeypatch, capsys):
    ready = Queue()
    stop = Event()
    serve = cli.serve_until_stopped

    def serve_until_stopped(server, *, on_ready, close_store):
        def notify(srv):
            on_ready(srv)
            ready.put(srv.bound_port)

        serve(server, on_ready=notify, stop_event=stop, close_store=close_store)

    monkeypatch.setattr(cli, "serve_until_stopped", serve_until_stopped)
    capsys.readouterr()
    status = []
    args = ["serve", "--home", str(home), "--port", "0", *tls_flags]
    thread = Thread(target=lambda: status.append(cli.main(args)), daemon=True)
    thread.start()
    try:
        port = ready.get(timeout=5)
        url = f"https://127.0.0.1:{port}"
        assert json.loads(capsys.readouterr().out)["url"] == url
        yield url, port, tls_flags[1]
    finally:
        stop.set()
        thread.join(timeout=5)
        assert status == [0]


@pytest.fixture
def identity(authority, home, tmp_path, monkeypatch, capsys):
    url, _, certificate = authority
    monkeypatch.setenv("SWARMARIUM_CA_FILE", certificate)
    monkeypatch.delenv("SWARMARIUM_TOKEN", raising=False)
    with TemporaryDirectory(dir=tmp_path) as directory:
        keys = Path(directory) / "keys"
        assert cli.main(["peer-keys", "--out", str(keys)]) == 0
        for role in ("device", "worker"):
            monkeypatch.setenv(f"SWARMARIUM_{role.upper()}_WRAP_FILE", str(keys / f"{role}.wrap"))
        invitation = Path(directory) / "invitation.json"
        path = Path(directory) / "identity"
        assert cli.main(["invite", "--home", str(home), "--member", "member", "--device", "device",
                         "--agent", "agent", "--permission", "work:read", "--out", str(invitation)]) == 0
        assert cli.main(["pair", "--url", url, "--invitation", str(invitation), "--identity", str(path)]) == 0
        digest = json.loads((path / "identity.json").read_bytes())["fingerprint"]
        assert cli.main(["approve-device", "--home", str(home), "--device", "device", "--fingerprint", digest]) == 0
        monkeypatch.setenv("SWARMARIUM_TOKEN_FILE", str(path / "worker.token"))
        invite_secret = json.loads(invitation.read_text(encoding="ascii"))["invitation"]
        device_key = (path / "device.token").read_text(encoding="ascii").strip()
        worker_token = (path / "worker.token").read_text(encoding="ascii").strip()
        yield path
        output = capsys.readouterr()
        rotated = (path / "worker.token").read_text(encoding="ascii").strip()
        if any(secret in output.out + output.err for secret in (invite_secret, device_key, worker_token, rotated)):
            pytest.fail("An HTTPS enrollment credential appeared in command output", pytrace=False)


def test_verified_https_enrollment_and_renewal(authority, identity):
    url, port, _ = authority
    from swarmarium.client import token_from_env
    old_token = token_from_env(url)
    with socket.create_connection(("127.0.0.1", port), timeout=2):
        # A healthy request succeeds while the other connection is awaiting its handshake.
        SwarmariumClient(url, timeout=2).health()
    assert cli.main(["renew", "--url", url, "--identity", str(identity)]) == 0
    assert cli.main(["me", "--url", url]) == 0
    with pytest.raises(SwarmariumAPIError) as exc:
        SwarmariumClient(url, old_token).me()
    assert exc.value.status_code == 401


def test_https_peer_verification_fails_closed(authority, monkeypatch):
    url, port, certificate = authority
    monkeypatch.delenv("SWARMARIUM_CA_FILE", raising=False)
    with pytest.raises(SwarmariumAPIError, match="CERTIFICATE_VERIFY_FAILED") as untrusted:
        SwarmariumClient(url).health()
    assert untrusted.value.code == "CONNECTION_ERROR"
    monkeypatch.setenv("SWARMARIUM_CA_FILE", certificate)
    with pytest.raises(SwarmariumAPIError, match="CERTIFICATE_VERIFY_FAILED"):
        SwarmariumClient(f"https://localhost:{port}").health()


def test_mcp_uses_verified_https(authority, identity):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    url, _, certificate = authority
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "swarmarium.mcp_server"], cwd=REPO_ROOT,
        env={"SWARMARIUM_URL": url, "SWARMARIUM_CA_FILE": certificate,
             "SWARMARIUM_WORKER_WRAP_FILE": str(identity.parent / "keys" / "worker.wrap"),
             "SWARMARIUM_TOKEN_FILE": str(identity / "worker.token")},
    )

    async def exercise():
        with TemporaryFile(mode="w+", encoding="utf-8") as errlog:
            async with stdio_client(params, errlog=errlog) as (receive, send):
                async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=15)) as session:
                    await session.initialize()
                    result = await session.call_tool("me")
                    assert not result.isError
                    assert result.structuredContent["actor_id"] == "agent"

    asyncio.run(exercise())


def test_bad_ca_file_does_not_reveal_path(tmp_path, monkeypatch):
    path = tmp_path / "private-ca-path.pem"
    path.write_text("invalid PEM", encoding="ascii")
    for filename in ("", str(path), str(tmp_path / "missing-private-ca.pem")):
        monkeypatch.setenv("SWARMARIUM_CA_FILE", filename)
        with pytest.raises(ValueError) as exc:
            SwarmariumClient("https://127.0.0.1")
        assert str(exc.value) == "Could not load SWARMARIUM_CA_FILE"


@pytest.mark.parametrize(("flags", "message"), [
    (["--home", "unused", "--tls-cert", "unused"], "must be supplied together"),
    (["--tls-cert", "unused", "--tls-key", "unused"], "require --home"),
    (["--home", "unused", "--host", "192.168.1.5"], "requires --tls-cert and --tls-key"),
    (["--home", "unused", "--host", "0.0.0.0"], "IPv4 loopback or RFC 1918"),
    (["--home", "unused", "--host", "8.8.8.8", "--tls-cert", "unused", "--tls-key", "unused"],
     "IPv4 loopback or RFC 1918"),
    (["--home", "unused", "--host", "example.invalid"], "explicit IPv4 bind address"),
])
def test_reject_unsafe_managed_settings(flags, message, monkeypatch, capsys):
    create_server = Mock()
    monkeypatch.setattr(cli, "create_server", create_server)
    assert cli.main(["serve", *flags]) == 2
    assert message in json.loads(capsys.readouterr().err)["error"]["message"]
    create_server.assert_not_called()


def test_private_bind_validation_and_safe_tls_file_errors(home, tls_flags, tmp_path, monkeypatch, capsys):
    create_server = Mock()
    monkeypatch.setattr(cli, "create_server", create_server)
    monkeypatch.setattr(cli, "serve_until_stopped", Mock())
    args = ["serve", "--home", str(home), "--host", "192.168.1.5", "--port", "0"]
    assert cli.main([*args, *tls_flags]) == 0
    assert create_server.call_args.kwargs["host"] == "192.168.1.5"
    assert create_server.call_args.kwargs["tls_context"] is not None
    create_server.reset_mock()

    invalid_cert = tmp_path / "private-cert-path.pem"
    invalid_cert.write_text("invalid PEM", encoding="ascii")
    assert cli.main([*args, "--tls-cert", str(invalid_cert), *tls_flags[2:]]) == 2
    assert cli.main([*args, *tls_flags[:2], "--tls-key", str(tmp_path)]) == 1
    output = capsys.readouterr().err
    assert "Could not load the TLS certificate and private key" in output
    assert "regular current-user-only file" in output
    assert str(tmp_path) not in output and invalid_cert.name not in output
    create_server.assert_not_called()
