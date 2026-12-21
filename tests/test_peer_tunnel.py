"""Negotiation must be live, complete, exact and restricted to a single forward."""

from pathlib import Path
import pytest

from swarmarium.peer_tunnel import command, negotiate, KEX

KEX_LINE = f"debug1: kex: algorithm: {KEX}"
AUTH = 'Authenticated to fixture ([127.0.0.1]:2222) using "publickey".'
LISTEN = "debug1: Local forwarding listening on 127.0.0.1 port 18100."


@pytest.mark.parametrize("lines", [
    [], ["debug1: kex: algorithm: curve25519-sha256", AUTH, LISTEN],
    [KEX_LINE, "debug1: kex: algorithm: unknown", AUTH, LISTEN],
    [KEX_LINE, AUTH.replace("publickey", "password"), LISTEN],
    [KEX_LINE, LISTEN], [AUTH, LISTEN], [KEX_LINE, AUTH],
    [KEX_LINE, AUTH, LISTEN.replace("127.0.0.1", "0.0.0.0")],
    [KEX_LINE, AUTH, LISTEN.replace("18100", "18101")],
    [KEX_LINE + ",curve25519-sha256", AUTH, LISTEN],
])
def test_incomplete_or_wrong_evidence_denied(lines):
    with pytest.raises(ValueError):
        negotiate(lines, 18100)


def test_strict_peer_profile(tmp_path):
    key = tmp_path / "synthetic"
    hosts = tmp_path / "fixture"
    key.touch()
    hosts.touch()
    args = command("fixture", "swarm-peer", key, hosts, 2222, 18100, 8100)
    assert "-vNT" in args and "127.0.0.1:18100:127.0.0.1:8100" in args
    assert "-F" in args and "-S" in args and "StrictHostKeyChecking=yes" in args
    assert [s for s in args if s.startswith("KexAlgorithms=")] == ["KexAlgorithms=" + KEX]
    assert "IdentityAgent=none" in args and "ExitOnForwardFailure=yes" in args
    assert negotiate([KEX_LINE, AUTH, LISTEN], 18100) == {
        "kex": KEX, "authentication": "publickey", "local_port": 18100,
    }
    with pytest.raises(ValueError):
        command("-bad", "user", key, hosts, 22, 1234, 8100)
    with pytest.raises(ValueError):
        command("owner", "user", key, Path("relative"), 22, 1234, 8100)
    profile = (Path(__file__).resolve().parents[1] / "examples/peer/sshd_config").read_text()
    for line in ("MaxSessions 0", "PermitListen none", "PermitOpen 127.0.0.1:8100",
                 "AllowTcpForwarding local", "AllowStreamLocalForwarding no",
                 "AllowAgentForwarding no", f"KexAlgorithms {KEX}"):
        assert line in profile.splitlines()
