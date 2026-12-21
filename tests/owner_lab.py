"""Synthetic Access edge for disposable browser tests only. Private parent pipes."""

import json
import secrets
import sys
import tempfile
import time
from pathlib import Path
from threading import Thread
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from werkzeug.serving import make_server
from werkzeug.wrappers import Response

from swarmarium.owner_origin import HOST, ORIGIN, application
from swarmarium.owner_store import Identity, administer, initialize, transaction
from tests.personal_lab import Quiet, send, tls


class Edge:
    def __init__(self, root):
        self.path = root / "new" / "owner.sqlite"
        self.identity = Identity(
            "https://synthetic.cloudflareaccess.com",
            secrets.token_hex(32),
            "operator@example.invalid",
            str(uuid4()),
        )
        initialize(self.path, self.identity)
        administer(self.path, "enable", {})
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwk = jwt.PyJWK.from_dict(
            dict(
                jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True),
                alg="RS256",
                kid="synthetic",
                use="sig",
            )
        )
        self.mode = "valid"
        self.visits = 0

    def get_signing_key(self, kid):
        if self.mode == "outage":
            raise jwt.PyJWKClientConnectionError("synthetic")
        if kid != self.jwk.key_id:
            raise jwt.PyJWKClientError("synthetic")
        return self.jwk

    def claims(self):
        now = int(time.time())
        i = self.identity
        return dict(
            iss=i.issuer,
            aud=[i.audience],
            type="app",
            sub=i.subject,
            email=i.email,
            iat=now - 60,
            nbf=now - 60,
            exp=now + 1800,
        )

    def token(self):
        if self.mode == "missing":
            return ""
        data = self.claims()
        if self.mode == "wrong-email":
            data["email"] = "other@example.invalid"
        elif self.mode == "wrong-subject":
            data["sub"] = str(uuid4())
        elif self.mode == "expired":
            data["exp"] = int(time.time()) - 1
        return jwt.encode(
            data, self.key, algorithm="RS256", headers={"kid": "synthetic"}
        )

    def wrap(self, origin, assets):
        app = application(self.path, assets, keys=self)

        def edge(env, start):
            if (
                env.get("HTTP_HOST") != origin[8:]
                or env.get("REMOTE_ADDR") != "127.0.0.1"
                or env.get("HTTP_ORIGIN", origin) != origin
                or env.get("HTTP_SEC_FETCH_SITE", "none") not in {"none", "same-origin"}
            ):
                return Response(status=403)(env, start)
            if env["PATH_INFO"] == "/cdn-cgi/access/logout":
                self.visits += 1
                return Response(
                    "Synthetic Access logout visit only", content_type="text/plain"
                )(env, start)
            env["HTTP_HOST"] = HOST
            if "HTTP_ORIGIN" in env:
                env["HTTP_ORIGIN"] = ORIGIN
            env["HTTP_CF_ACCESS_JWT_ASSERTION"] = self.token()
            return app(env, start)

        return edge

    def command(self, cmd):
        op = cmd["op"]
        data = {}
        if op == "mode":
            assert cmd["value"] in (
                "valid",
                "missing",
                "wrong-email",
                "wrong-subject",
                "expired",
                "outage",
            )
            self.mode = cmd["value"]
        elif op in ("enable", "disable"):
            administer(self.path, op, {})
        elif op == "expire":
            with transaction(self.path) as db:
                db.execute("UPDATE sessions SET expires=1")
        elif op == "add":
            data = administer(
                self.path,
                op,
                dict(
                    project="Glass Orchard",
                    brief="Reopen the fictional basket and return Home.",
                    criterion="Does the Home view retain the selection?",
                ),
            )
        elif op == "remove":
            administer(self.path, op, dict(locator=cmd["locator"]))
        elif op == "inspect":
            status = administer(self.path, "status", {})
            data = dict(
                sessions=status["sessions"],
                assignments=len(status["locators"]),
                access_logout=self.visits,
            )
        else:
            raise ValueError
        return dict(ok=True, **data)


def run(root, assets):
    lab = Edge(root)
    host = "owner-" + secrets.token_hex(10) + ".localhost"
    context, pin = tls(root, host)
    port = 0
    while True:
        first = not port
        with make_server(
            "127.0.0.1",
            port,
            None,
            threaded=True,
            request_handler=Quiet,
            ssl_context=context,
        ) as listener:
            port = listener.server_port
            origin = f"https://{host}:{port}"
            listener.app = lab.wrap(origin, assets)
            thread = Thread(target=listener.serve_forever, args=(0.05,))
            thread.start()
            try:
                send(dict(origin=origin, spki=pin) if first else dict(ok=True))
                for line in sys.stdin:
                    cmd = json.loads(line)
                    if cmd["op"] == "stop":
                        return
                    if cmd["op"] == "restart":
                        break
                    send(lab.command(cmd))
                else:
                    return
            finally:
                listener.shutdown()
                thread.join()


if __name__ == "__main__":
    if not __debug__ or sys.stdin.isatty() or sys.stdout.isatty() or len(sys.argv) != 2:
        raise SystemExit("Requires private parent pipes and an asset directory")
    with tempfile.TemporaryDirectory(prefix="owner-lab-") as folder:
        run(Path(folder), Path(sys.argv[1]))
    send(dict(ok=True, removed=not Path(folder).exists()))
