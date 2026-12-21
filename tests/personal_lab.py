"""One-shot private browser test lab. Stdio is a private parent pipe, never an HTTP admin API."""

import base64
import hashlib
import json
import secrets
import ssl
import sys
import tempfile
from pathlib import Path
from threading import Thread

from cryptography.hazmat.primitives import serialization as ser
from werkzeug.serving import WSGIRequestHandler, generate_adhoc_ssl_pair, make_server

from swarmarium.enrollment import fingerprint
from swarmarium.personal import Personal, now_ms, transaction
from swarmarium.personal_http import application
from swarmarium.store import SqliteStore

BRIEFS = dict(
    A="quartz-rill-3281",
    B="quartz-fern-7946",
    C="basalt-wick-1862",
    D="slate-frost-5039",
)
CRITERION = "Can the summary be reached again?"


class Lab:
    def __init__(self, root):
        self.service = Personal(root / "identity.sqlite")
        self.service.initialize()
        self.users = {}
        self.ids = {}
        for name in ("owner", "reviewer", "guest", "none", "other"):
            pw = secrets.token_urlsafe(24)
            self.ids[name] = self.service.person(name, name.title(), pw)
            if name != "other":
                self.users[name] = dict(username=name, password=pw)
        self.homes = {}
        self.orders = {}
        self.paths = {}
        self.links = {}
        for project, keys in (("Quartz", "AB"), ("Basalt", "C"), ("Slate", "D")):
            path = root / (project + ".sqlite")
            with SqliteStore(path) as store:
                store.initialize_project(
                    self.ids["other" if keys == "D" else "owner"], project
                )
                home = self.service.register(store)
                # A synthetic writer creates real work orders and leaves before any sign-in.
                code = store.create_invitation(
                    device_id="seed",
                    agent_id="seed",
                    member_id="seed",
                    permissions=["work:read", "work:create", "work:claim"],
                )
                device, token = secrets.token_urlsafe(), secrets.token_urlsafe()
                store.pair_device(
                    code["invitation"],
                    installation_id=home,
                    device_key=device,
                    agent_token=token,
                )
                store.decide_device(
                    "seed", fingerprint(code, device, token), approve=True
                )
                for key in keys:
                    self.homes[key] = home
                    self.paths[key] = path
                    self.orders[key] = store.create_work_order(
                        token,
                        title="Private order " + key,
                        description="private-order-detail-" + key,
                        payload={"internal": "never-share-" + key},
                    ).body["work_order"]["work_order_id"]
                store.revoke_access(device_id="seed")
        self.assign("A", "reviewer", "reviewer")
        self.assign("B", "guest", "guest")
        self.assign("C")
        self.assign("D")

    def assign(self, key, user=None, role=None, seconds=3600, revise=False):
        assert user is None or user in ("reviewer", "guest", "none")
        assert type(seconds) is int and 1 <= seconds <= 3600
        self.links[key] = self.service.publish(
            self.homes[key],
            self.orders[key],
            BRIEFS[key],
            CRITERION,
            person=self.ids[user] if user else None,
            role=role,
            expires=now_ms() + seconds * 1000 if user else None,
            revise=revise,
        )

    def inspect(self):
        effects = 0
        counts = {}
        for path in set(self.paths.values()):
            with transaction(path) as db:
                for key, order in self.orders.items():
                    if self.paths[key] == path:
                        counts[key] = db.execute(
                            "SELECT count(*) FROM human_responses WHERE work_order_id=?",
                            (order,),
                        ).fetchone()[0]
                effects += db.execute("""SELECT (SELECT count(*) FROM submissions)+
                  (SELECT count(*) FROM reviews)+(SELECT count(*) FROM review_messages)+
                  (SELECT count(*) FROM work_orders WHERE version<>1 OR status<>'OPEN')+
                  (SELECT count(*) FROM actors WHERE active=1)""").fetchone()[0]
        return dict(effects=effects, counts=counts)

    def command(self, cmd):
        op = cmd["op"]
        key = cmd.get("key")
        extra = {}
        if op == "grant":
            self.assign(key, cmd["user"], cmd["role"], cmd["seconds"])
        elif op == "remove":
            self.assign(key)
        elif op == "revise":
            self.assign(key, revise=True)
        elif op == "offline":
            self.service.offline.add(self.homes[key])
        elif op == "online":
            self.service.offline.discard(self.homes[key])
        elif op == "session":
            assert type(cmd["seconds"]) is int and 1 <= cmd["seconds"] <= 1800
            self.service.session_seconds = cmd["seconds"]
        elif op == "restart":
            self.service = Personal(self.service.path, self.service.session_seconds)
        elif op == "inspect":
            extra = self.inspect()
        else:
            raise ValueError("unsupported control")
        return dict(ok=True, links=self.links, **extra)


class Quiet(WSGIRequestHandler):
    def log(self, *args):
        pass


def tls(root, host):
    cert, key = generate_adhoc_ssl_pair(host)
    public = key.public_key().public_bytes(
        ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
    )
    pin = base64.b64encode(hashlib.sha256(public).digest()).decode()
    pem = root / "loopback.pem"
    pem.write_bytes(
        key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        + cert.public_bytes(ser.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    pem.unlink()
    return context, pin


def send(data):
    print(json.dumps(data), flush=True)


def run(root, assets):
    lab = Lab(root)
    host = "personal-" + secrets.token_hex(10) + ".localhost"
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
        ) as server:
            port = server.server_port
            origin = f"https://{host}:{port}"
            server.app = application(lab.service, origin, assets)
            thread = Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                send(
                    dict(origin=origin, spki=pin, users=lab.users, links=lab.links)
                    if first
                    else dict(ok=True, links=lab.links)
                )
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
                server.shutdown()
                thread.join()
        lab.command({"op": "restart"})


if __name__ == "__main__":
    if not __debug__ or sys.stdin.isatty() or sys.stdout.isatty() or len(sys.argv) != 2:
        raise SystemExit("Requires private parent pipes and the static directory")
    with tempfile.TemporaryDirectory(prefix="personal-lab-") as folder:
        run(Path(folder), Path(sys.argv[1]))
    send(dict(ok=True, removed=not Path(folder).exists()))
