"""Portable real-HTTPS review, using only the lab's private pipes and a new temp installation."""

import base64
import hashlib
import http.client
import json
import socket
import ssl
import subprocess
import sys
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization as ser


def launch(assets):
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "tests.personal_lab", str(assets)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as lab:

        def command(op, **fields):
            print(json.dumps(dict(op=op, **fields)), file=lab.stdin, flush=True)
            result = json.loads(lab.stdout.readline())
            assert result["ok"]
            return result

        try:
            config = json.loads(lab.stdout.readline())
            origin = config["origin"]
            url = urlsplit(origin)
            assert url.scheme == "https" and url.hostname.endswith(".localhost")
            # Trust only the lab certificate after matching the public key to the
            # parent pipe. Verify hostname, certificate and TLS on every request.
            peer = ("127.0.0.1", url.port)
            pem = ssl.get_server_certificate(peer, timeout=6)
            key = x509.load_pem_x509_certificate(pem.encode()).public_key()
            spki = key.public_bytes(
                ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
            )
            assert (
                base64.b64encode(hashlib.sha256(spki).digest()).decode()
                == config["spki"]
            )
            ctx = ssl.create_default_context(cadata=pem)

            def send(path, who=None, data=None):
                conn = http.client.HTTPSConnection(
                    url.hostname, url.port, context=ctx, timeout=6
                )
                # Never resolve even the random .localhost name outside loopback.
                with socket.create_connection(peer, timeout=6) as sock:
                    conn.sock = ctx.wrap_socket(sock, server_hostname=url.hostname)
                    try:
                        if data is None:
                            conn.request("GET", "/" + path)
                        else:
                            headers = {
                                "Origin": origin,
                                "Content-Type": "application/json",
                            }
                            if who in sessions:
                                headers["Cookie"], headers["X-Personal-Binding"] = (
                                    sessions[who]
                                )
                            conn.request(
                                "POST",
                                "/personal/v1/" + path,
                                json.dumps(data),
                                headers,
                            )
                        r = conn.getresponse()
                        assert r.getheader("Cache-Control") == "no-store"
                        raw = r.read()
                        if data is None:
                            assert (
                                r.status == 200 and raw == (assets / path).read_bytes()
                            )
                            return hashlib.sha256(raw).hexdigest()
                        body = json.loads(raw)
                        if path == "login":
                            assert r.status == 200
                            cookie = SimpleCookie(r.getheader("Set-Cookie"))[
                                "__Host-personal"
                            ]
                            assert (
                                cookie["httponly"]
                                and cookie["secure"]
                                and cookie["samesite"] == "Strict"
                            )
                            sessions[who] = (
                                cookie.OutputString(attrs=[]),
                                body["binding"],
                            )
                        return r.status, body
                    finally:
                        conn.close()

            sessions = {}
            pins = {name: send(name) for name in ("index.html", "style.css", "app.js")}
            assert send("view", None, {}) == (401, {"state": "signed-out"})
            links = config["links"]
            for who, keys in (
                ("owner", "ABC"),
                ("reviewer", "A"),
                ("guest", "B"),
                ("none", ""),
            ):
                send("login", who, config["users"][who])
                status, data = send("view", who, {})
                assert status == 200 and {
                    a["locator"] for a in data["assignments"]
                } == {links[k] for k in keys}
                for k in set(links) - set(keys):
                    assert send("view", who, dict(locator=links[k])) == (
                        404,
                        dict(state="unavailable"),
                    )
            target = dict(locator=links["A"])
            reply = dict(
                **target, version=1, action="feedback", text="The summary is visible."
            )
            assert send("respond", "guest", reply)[0] == 404
            assert send("respond", "reviewer", reply) == (200, dict(state="recorded"))
            command("restart")
            assert send("respond", "reviewer", reply) == (409, dict(state="duplicate"))
            assert (
                send("view", "owner", target)[1]["assignments"][0]["response"]["text"]
                == reply["text"]
            )
            command("remove", key="A")
            command("restart")
            assert send("view", "reviewer", target)[0] == 404
            assert send("respond", "reviewer", reply)[0] == 404
            for who in sessions:
                assert send("logout", who, {}) == (200, dict(state="signed-out"))
                assert send("session", who, {})[0] == 401
            state = command("inspect")
            assert state["effects"] == 0 and state["counts"] == dict(A=1, B=0, C=0, D=0)
        finally:
            assert command("stop")["removed"] and lab.wait(timeout=12) == 0
    print(
        json.dumps(
            dict(
                https_assets=pins,
                separate_signins=4,
                restarts=2,
                cross_scope_denials=11,
                duplicate_after_restart=409,
                removed_after_restart=404,
                worker_effects=0,
                cleanup=True,
            )
        )
    )


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 2:
        raise SystemExit(
            "Usage: python -B -m tests.personal_roundtrip <Web static directory>"
        )
    launch(Path(sys.argv[1]).resolve())
