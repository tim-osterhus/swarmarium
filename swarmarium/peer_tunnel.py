"""Foreground, fail-closed OpenSSH loopback forward for an isolated peer gateway."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

KEX = "mlkem768x25519-sha256"


def command(host: str, user: str, key: Path, hosts: Path, ssh_port: int, local: int, gateway: int) -> list[str]:
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", s) for s in (host, user)):
        raise ValueError("Expected a DNS name or IPv4 address and dedicated SSH user")
    if not all(1 <= n <= 65535 for n in (ssh_port, local, gateway)):
        raise ValueError("Invalid port")
    for path in (hosts, key):
        if not path.is_absolute() or not path.is_file() or re.search(r'[%$"\r\n]', str(path)):
            raise ValueError("Expected absolute, literal SSH file paths")
    return [
        "ssh", "-F", "none", "-S", "none", "-vNT", "-a", "-x", "-i", str(key),
        "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
        "-o", "PreferredAuthentications=publickey", "-o", "StrictHostKeyChecking=yes",
        "-o", "GlobalKnownHostsFile=none", "-o", f'UserKnownHostsFile="{hosts.as_posix()}"',
        "-o", "UpdateHostKeys=no", "-o", f"KexAlgorithms={KEX}", "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
        "-L", f"127.0.0.1:{local}:127.0.0.1:{gateway}", "-p", str(ssh_port), "-l", user, host,
    ]


def negotiate(lines, local: int) -> dict:
    kex = authenticated = False
    for line in lines:
        line = line.strip()
        if line.startswith("debug1: kex: algorithm:"):
            if line != f"debug1: kex: algorithm: {KEX}":
                break
            kex = True
        elif kex and line.startswith("Authenticated to ") and line.endswith(' using "publickey".'):
            authenticated = True
        elif authenticated and line == f"debug1: Local forwarding listening on 127.0.0.1 port {local}.":
            return {"kex": KEX, "authentication": "publickey", "local_port": local}
    raise ValueError("Incomplete SSH evidence")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("host", "user"):
        parser.add_argument("--" + name, required=True)
    for name in ("key", "hosts"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--local", type=int, default=18100)
    parser.add_argument("--gateway", type=int, default=8100)
    args = parser.parse_args()
    try:
        cmd = command(**vars(args))
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, errors="replace", env={**os.environ, "LC_ALL": "C"}) as child:
            timer = threading.Timer(20, child.kill)
            try:
                timer.start()
                proof = negotiate(child.stderr, args.local)
                timer.cancel()
                if child.poll() is not None:
                    raise ValueError("Closed connection")
                print(json.dumps(proof), flush=True)
                # Never stream SSH diagnostics, which include local identity paths.
                for _ in child.stderr:
                    pass
                return 1
            finally:
                timer.cancel()
                if child.poll() is None:
                    child.kill()
                child.wait()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        print("Peer tunnel unavailable. Check the dedicated route, pinned host key and required KEX.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
