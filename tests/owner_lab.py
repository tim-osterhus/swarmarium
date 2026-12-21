"""Synthetic Access edge for disposable browser tests only. Private parent pipes."""

import json
import secrets
import sys
import tempfile
import time
from dataclasses import replace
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
    def __init__(self, root, extended=False):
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
        self.extended = extended
        self.reviewer = replace(
            self.identity, subject=str(uuid4()), email="reviewer@example.invalid"
        )
        self.other = replace(
            self.identity, subject=str(uuid4()), email="unrelated@example.invalid"
        )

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

    def token(self, identity=None):
        if self.mode == "missing":
            return ""
        data = self.claims()
        if identity:
            data.update(
                sub=identity.subject,
                email=identity.email,
                iss=identity.issuer,
                aud=[identity.audience],
            )
        if self.mode == "wrong-email":
            data["email"] = "other@example.invalid"
        elif self.mode == "wrong-subject":
            data["sub"] = str(uuid4())
        elif self.mode == "expired":
            data["exp"] = int(time.time()) - 1
        return jwt.encode(
            data, self.key, algorithm="RS256", headers={"kid": "synthetic"}
        )

    def wrap(self, origins, assets):
        app = application(self.path, assets, keys=self)
        identities = {
            url[8:]: getattr(self, role, None) for role, url in origins.items()
        }

        def edge(env, start):
            host = env.get("HTTP_HOST")
            origin = "https://" + str(host)
            if (
                host not in identities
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
            env["HTTP_CF_ACCESS_JWT_ASSERTION"] = self.token(identities[host])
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
        elif op == "seed" and self.extended:
            assert not administer(self.path, "status", {})["locators"]
            for k, brief in zip(
                "abc",
                (
                    "Return Home after reopening the fictional basket.",
                    "Sibling blue lantern",
                    "Unrelated winter orchard",
                ),
            ):
                item = dict(
                    project="Glass Orchard" if k != "c" else "Winter Meadow",
                    brief=brief,
                    criterion="Does the Home view retain the selection?",
                )
                data[k] = administer(self.path, "add", item)["locator"]
        elif op == "stage" and self.extended:
            data = administer(
                self.path,
                "review-stage",
                dict(
                    identity=vars(self.reviewer),
                    locator=cmd["locator"],
                    seconds=cmd["seconds"],
                ),
            )
        elif op in ("allow", "suspend", "revoke") and self.extended:
            mapping = administer(self.path, "review-status", {})["mapping"]
            action = "enable" if op == "allow" else op
            administer(self.path, "review-" + action, dict(locator=mapping["locator"]))
        elif op == "inspect":
            status = administer(self.path, "status", {})
            data = dict(
                sessions=status["sessions"],
                assignments=len(status["locators"]),
                access_logout=self.visits,
            )
            if self.extended:
                data["reviewing"] = administer(self.path, "review-status", {})["active"]
                with transaction(self.path) as db:
                    data["replies"] = db.execute(
                        "SELECT count(feedback) FROM review"
                    ).fetchone()[0]
                    data["reviewer_sessions"] = db.execute(
                        "SELECT count(*) FROM sessions WHERE owner LIKE 'review:%' AND expires>?",
                        (time.time_ns() // 1000000,),
                    ).fetchone()[0]
                    data["sessions"] += data["reviewer_sessions"]
        else:
            raise ValueError
        return dict(ok=True, **data)


def run(root, assets, extended=False):
    lab = Edge(root, extended)
    roles = ("origin", "reviewer", "other") if extended else ("origin",)
    hosts = {role: "owner-" + secrets.token_hex(10) + ".localhost" for role in roles}
    context, pin = tls(root, hosts["origin"])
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
            origins = {role: f"https://{host}:{port}" for role, host in hosts.items()}
            listener.app = lab.wrap(origins, assets)
            thread = Thread(target=listener.serve_forever, args=(0.05,))
            thread.start()
            try:
                send(dict(**origins, spki=pin) if first else dict(ok=True))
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
    if (
        not __debug__
        or sys.stdin.isatty()
        or sys.stdout.isatty()
        or len(sys.argv) < 2
        or sys.argv[2:] not in ([], ["reviewer"])
    ):
        raise SystemExit("Requires private parent pipes and an asset directory")
    with tempfile.TemporaryDirectory(prefix="owner-lab-") as folder:
        run(Path(folder), Path(sys.argv[1]), len(sys.argv) == 3)
    send(dict(ok=True, removed=not Path(folder).exists()))
