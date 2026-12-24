"""No real Access, account, external connection or participant."""

import http.client
import os
import sys
import time
from threading import Event, Thread
from uuid import uuid4

import pytest

# ruff: noqa: E402
jwt = pytest.importorskip("jwt", minversion="2.15.1")
pytest.importorskip("waitress")
pytest.importorskip("flask")
pytest.importorskip("argon2")
from cryptography.hazmat.primitives.asymmetric import rsa
from werkzeug.test import Client

from swarmarium import owner_origin as origin
from swarmarium import owner_store as store
from tests.owner_lab import Edge


@pytest.fixture
def edge(tmp_path):
    for name in origin.FILES:
        (tmp_path / name).write_text("private-" + name)
    return Edge(tmp_path)


def make(edge):
    return Client(origin.application(edge.path, edge.path.parent.parent, keys=edge))


def call(
    client,
    edge,
    operation,
    *,
    body=None,
    headers=None,
    remote="127.0.0.1",
    host=origin.HOST,
):
    h = {"Cf-Access-Jwt-Assertion": edge.token(), "Origin": origin.ORIGIN}
    h.update(headers or {})
    common = dict(
        base_url="https://" + host, headers=h, environ_overrides={"REMOTE_ADDR": remote}
    )
    if operation.startswith("/"):
        return client.get(operation, **common)
    return client.post(
        "/owner/v1/" + operation, json={} if body is None else body, **common
    )


def test_empty_start_view_removal_restart_and_logout(edge):
    c = make(edge)

    def api(op, **kw):
        return call(c, edge, op, **kw)

    assert api("session").status_code == 401
    assert api("view").status_code == 401
    start = api("start")
    assert start.status_code == 200
    assert set(start.json) == {"state", "display", "expires", "binding"}
    assert store.now_ms() < start.json["expires"] <= store.now_ms() + 900_000
    cookie = start.headers["Set-Cookie"]
    assert all(
        s in cookie
        for s in (origin.COOKIE, "Path=/", "HttpOnly", "Secure", "SameSite=Strict")
    )
    assert "Domain=" not in cookie
    binding = {"X-Personal-Binding": start.json["binding"]}
    assert api("session").json == start.json
    assert api("view").status_code == 403
    assert api("view", headers=binding).json == dict(state="ready", assignments=[])
    assert api("logout").status_code == 403
    first = edge.command({"op": "add"})["locator"]
    second = edge.command({"op": "add"})["locator"]
    assert len(api("view", headers=binding).json["assignments"]) == 2
    detail = api("view", body={"locator": first}, headers=binding)
    assert detail.json == dict(
        state="ready",
        assignments=[
            dict(
                locator=first,
                project="Glass Orchard",
                brief="Reopen the fictional basket and return Home.",
                criterion="Does the Home view retain the selection?",
                role="owner",
                response=None,
                actions=[],
                version=1,
                expires=None,
            )
        ],
    )
    assert second.encode() not in detail.data
    edge.command({"op": "remove", "locator": first})
    assert api("view", headers=binding, body={"locator": first}).status_code == 404
    saved = c.get_cookie(origin.COOKIE, domain=origin.HOST).value
    with store.transaction(edge.path) as db:
        assert saved not in "\n".join(db.iterdump())
    c = make(edge)
    c.set_cookie(origin.COOKIE, saved, domain=origin.HOST)
    assert api("view", headers=binding).json["assignments"][0]["locator"] == second
    assert api("logout", headers=binding).json == {"state": "signed-out"}
    assert c.get_cookie(origin.COOKIE, domain=origin.HOST) is None
    c.set_cookie(origin.COOKIE, saved, domain=origin.HOST)
    assert api("session").status_code == 401
    assert api("view", headers=binding).status_code == 401
    assert edge.command({"op": "inspect"})["sessions"] == 0


def test_renewal_rotation_expiry_disable_and_worker_separation(edge):
    c = make(edge)
    b = {"X-Personal-Binding": call(c, edge, "start").json["binding"]}
    old = c.get_cookie(origin.COOKIE, domain=origin.HOST).value
    s = call(c, edge, "start")
    assert (
        s.status_code == 200 and call(c, edge, "logout", headers=b).status_code == 403
    )
    other = make(edge)
    other.set_cookie(origin.COOKIE, old, domain=origin.HOST)
    assert call(other, edge, "session").status_code == 401
    assert edge.command({"op": "inspect"})["sessions"] == 1
    edge.command({"op": "expire"})
    assert call(c, edge, "session").status_code == 401
    assert call(c, edge, "start").status_code == 200
    edge.command({"op": "disable"})
    for target in ("/", "/app.js", "/style.css", "start", "session", "view", "logout"):
        assert call(c, edge, target).status_code == 403
    assert call(make(edge), edge, "start").status_code == 403
    edge.command({"op": "enable"})
    assert call(c, edge, "session").status_code == 401
    assert (
        call(
            c, edge, "start", headers={"Authorization": "Bearer synthetic-worker"}
        ).status_code
        == 403
    )
    for path in (
        "/personal/v1/login",
        "/me",
        "/worker",
        "/admin",
        "/cdn-cgi/access/logout",
        "approve",
        "invite",
        "feedback",
        "add",
        "remove",
        "enable",
    ):
        assert call(c, edge, path).status_code == 404
    assert call(c, edge, "start", body={"role": "owner"}).status_code == 400
    assert call(c, edge, "view", body={"locator": None}).status_code == 400
    with store.transaction(edge.path) as db:
        assert {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } == {"owner", "sessions", "assignments", "audit", "review"}
        assert [r[0] for r in db.execute("SELECT event FROM audit")] == [
            "init",
            "enable",
            "start",
            "start",
            "start",
            "disable",
            "enable",
        ]


def test_access_without_optional_typ_header(edge):
    c = make(edge)
    signed = jwt.encode(
        edge.claims(), edge.key, algorithm="RS256", headers={"kid": "synthetic", "typ": None}
    )
    assert set(jwt.get_unverified_header(signed)) == {"alg", "kid"}
    h = {"Cf-Access-Jwt-Assertion": signed}
    assert call(c, edge, "/", headers=h).status_code == 200
    assert call(c, edge, "start", headers=h).json["display"] == "Owner"


def test_signed_assertion_scope_signature_time_and_type(edge):
    c = make(edge)
    now = int(time.time())
    true = edge.claims()
    changes = [
        dict(email="other@example.invalid"),
        dict(email_verified=False),
        dict(type="org"),
        dict(type="service"),
        dict(service_token_status=True),
        dict(service_token_id="synthetic"),
        dict(common_name="synthetic"),
        dict(sub=""),
        dict(sub=str(uuid4())),
        dict(iss=true["iss"] + ".invalid"),
        dict(aud=["other"]),
        dict(aud=true["aud"] + ["extra"]),
        dict(exp=now),
        dict(iat=now + 120),
        dict(nbf=now + 120),
        dict(exp=str(now + 60)),
        dict(iat=True),
    ]

    def check(claims, key=edge.key, alg="RS256", **kw):
        headers = dict(kid="synthetic") | kw
        token = jwt.encode(claims, key, algorithm=alg, headers=headers)
        for op in ("/", "start"):
            response = call(c, edge, op, headers={"Cf-Access-Jwt-Assertion": token})
            assert response.status_code == 403 and response.json == dict(
                state="refused"
            )
            assert token.encode() not in response.data

    for change in changes:
        check(true | change)
    for k in true:
        check({name: value for name, value in true.items() if k != name})
    check(true, key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    check(true, typ="at+jwt")
    check(true | {"type": "org"}, typ=None)
    check(true | {"aud": ["other"]}, typ=None)
    check(true | {"sub": str(uuid4())}, typ=None)
    check(true, kid="unknown")
    check(true, jku="https://untrusted.invalid")
    check(true, key=b"S" * 32, alg="HS256")
    assert edge.command({"op": "inspect"})["sessions"] == 0
    exp = int(time.time()) + 45
    signed = jwt.encode(
        true | {"exp": exp}, edge.key, algorithm="RS256", headers={"kid": "synthetic"}
    )
    assert (
        call(c, edge, "start", headers={"Cf-Access-Jwt-Assertion": signed}).json[
            "expires"
        ]
        == exp * 1000
    )


def test_host_origin_and_every_request(edge):
    c = make(edge)
    for path in ("/", "/app.js", "/style.css"):
        res = call(c, edge, path)
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "private, no-store"
        assert "frame-ancestors 'none'" in res.headers["Content-Security-Policy"]
    assert call(c, edge, "start").status_code == 200
    for mode in ("missing", "expired", "wrong-email", "wrong-subject", "outage"):
        edge.mode = mode
        for path in (
            "/",
            "/app.js",
            "/style.css",
            "/unknown",
            "session",
            "start",
            "view",
            "logout",
        ):
            result = call(
                c,
                edge,
                path,
                headers={"Cf-Access-Authenticated-User-Email": edge.identity.email},
            )
            assert result.status_code == (503 if mode == "outage" else 403)
            assert b"private-" not in result.data
    edge.mode = "valid"
    for bad in (
        "127.0.0.1",
        "other.invalid",
        origin.HOST + ".invalid",
        origin.HOST + ":8888",
    ):
        assert (
            call(
                c, edge, "/", host=bad, headers={"X-Forwarded-Host": origin.HOST}
            ).status_code
            == 403
        )
    assert (
        call(
            c, edge, "/", remote="192.0.2.1", headers={"X-Forwarded-For": "127.0.0.1"}
        ).status_code
        == 403
    )
    for extra in (
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": "http://" + origin.HOST},
    ):
        assert call(c, edge, "start", headers=extra).status_code == 403
    assert call(c, edge, "/?next=/").status_code == 403
    assert call(c, edge, "session").status_code == 200
    with store.transaction(edge.path) as db:
        db.execute("UPDATE owner SET subject=?", (str(uuid4()),))
    assert call(c, edge, "session").status_code == 403
    assert call(make(edge), edge, "start").status_code == 403
    edge.path.unlink()
    assert call(c, edge, "/").status_code == 503 and not edge.path.exists()


def test_installer_and_private_state(tmp_path, monkeypatch):
    identity = store.Identity(
        "https://synthetic.cloudflareaccess.com",
        "a" * 64,
        "owner@example.invalid",
        str(uuid4()),
    )
    path = tmp_path / "first" / "owner.sqlite"
    store.initialize(path, identity)
    assert store.administer(path, "status", {}) == dict(
        enabled=False, sessions=0, locators=[]
    )
    with pytest.raises(FileExistsError):
        store.initialize(path, identity)
    for key, value in [
        ("issuer", "http://team.cloudflareaccess.com"),
        ("issuer", "https://a.b.cloudflareaccess.com"),
        ("issuer", "https://fake.invalid"),
        ("audience", ""),
        ("email", "*@example.invalid"),
        ("subject", ""),
    ]:
        with pytest.raises(ValueError):
            store.Identity(**(vars(identity) | {key: value}))
    if os.name == "posix":
        for file in (path, path.parent):
            old = file.stat().st_mode
            try:
                file.chmod(old | 0o040)
                with pytest.raises(PermissionError):
                    store.administer(path, "status", {})
            finally:
                file.chmod(old)
    else:
        with pytest.raises(SystemExit):
            origin.main()
    monkeypatch.setattr(sys, "argv", ["owner_origin", str(path.parent), "status"])
    if sys.platform == "darwin" and os.geteuid() != 0:
        origin.main()


def test_waitress_real_loopback_and_jwks(edge, monkeypatch, caplog):
    # Only the HTTPS cert fetch is replaced. Exercise the production PyJWT client.
    def offline(client):
        assert client.uri == edge.identity.issuer + "/cdn-cgi/access/certs"
        return {
            "keys": [
                dict(
                    jwt.algorithms.RSAAlgorithm.to_jwk(
                        edge.key.public_key(), as_dict=True
                    ),
                    alg="RS256",
                    kid="synthetic",
                    use="sig",
                )
            ]
        }

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", offline)
    token = edge.token()
    listener = origin.server(origin.application(edge.path, edge.path.parent.parent), 0)
    assert listener.socket.getsockname()[0] == "127.0.0.1"
    stop = Event()

    def serve():
        # Let select return before the test closes any listener descriptors.
        while not stop.is_set():
            listener.asyncore.loop(
                timeout=0.1,
                map=listener._map,
                use_poll=listener.adj.asyncore_use_poll,
                count=1,
            )

    t = Thread(target=serve)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(listener.effective_port), timeout=4)
        try:
            conn.request(
                "POST",
                "/owner/v1/start",
                body=b" " * 16384 + b"{}",
                headers={
                    "Host": origin.HOST,
                    "Cf-Access-Jwt-Assertion": token,
                    "Origin": origin.ORIGIN,
                    "Content-Type": "application/json",
                },
            )
            r = conn.getresponse()
            assert r.status == 200
            r.read()
        finally:
            conn.close()
        for host, signed, status in [
            (origin.HOST, False, 403),
            ("localhost", True, 403),
            (origin.HOST, True, 200),
        ]:
            h = {
                "Host": host,
                "X-Forwarded-Host": origin.HOST,
                "X-Forwarded-For": "192.0.2.1",
            }
            if signed:
                h["Cf-Access-Jwt-Assertion"] = token
            conn = http.client.HTTPConnection(
                "127.0.0.1", int(listener.effective_port), timeout=4
            )
            try:
                conn.request("GET", "/", headers=h)
                r = conn.getresponse()
                assert r.status == status
                assert (b"private-index" in r.read()) == (status == 200)
            finally:
                conn.close()
    finally:
        stop.set()
        t.join(5)
        assert not t.is_alive()
        listener.close()
        listener.task_dispatcher.shutdown()
        # The loop can stop before it observes the last client's disconnect.
        for channel in list(listener._map.values()):
            channel.close()
        assert not listener._map
    assert token not in caplog.text and edge.identity.email not in caplog.text


def test_long_owner_assignment_and_exact_feedback(edge, monkeypatch):
    from io import BytesIO
    import json

    fields = dict(
        project=" Project 🧭 " * 200,
        brief=" Long question\n\n研究⚙ " * 2200,
        criterion=" Check 🧪\r\n" * 1000,
    )
    raw = json.dumps(fields, ensure_ascii=False).encode()
    assert len(raw) > 16384
    assert origin.read_command(BytesIO(raw)) == fields
    for invalid in (raw[:-2], b'{"brief":"a","brief":"b"}', b'{"x":"\\ud800"}'):
        with pytest.raises(ValueError):
            origin.read_command(BytesIO(invalid))
    for field in fields:
        with pytest.raises(ValueError):
            store.administer(edge.path, "add", fields | {field: " \ufeff\t"})
    item = store.administer(edge.path, "add", fields)["locator"]
    sibling = edge.command({"op": "add"})["locator"]
    review = store.administer(
        edge.path, "review-stage", dict(identity=vars(edge.reviewer), locator=item, seconds=1200)
    )
    store.administer(edge.path, "review-enable", dict(locator=review["locator"]))
    client = make(edge)
    signed = {"Cf-Access-Jwt-Assertion": edge.token(edge.reviewer)}
    start = call(client, edge, "start", headers=signed)
    signed["X-Personal-Binding"] = start.json["binding"]
    view = call(client, edge, "view", headers=signed)
    (only,) = view.json["assignments"]
    assert all(only[k] == fields[k] for k in fields)
    assert sibling.encode() not in view.data
    body = dict(
        locator=review["locator"],
        version=review["version"],
        action="feedback",
        text="  Résumé 🌱\n\n続き\r\n" * 3100,
    )

    def send(**changes):
        return call(client, edge, "respond", headers=signed, body=body | changes)

    assert send(locator=sibling).status_code == 404
    assert send(action="approve").status_code == 403
    assert send(version=body["version"] + 1).json == {"state": "stale"}
    assert send(text="\ufeff\n").status_code == 400
    with monkeypatch.context() as patch:
        patch.setattr(origin.Request, "max_content_length", 1024)
        limited = send()
        assert limited.status_code == 413 and limited.json == {"state": "too-large"}
    assert call(client, edge, "view", headers=signed).json["assignments"][0]["response"] is None
    assert send().json == {"state": "recorded"}
    assert send().json == {"state": "recorded"}
    assert send(text="Other").json == {"state": "duplicate"}
    owner = make(edge)
    binding = call(owner, edge, "start").json["binding"]
    readback = call(
        owner, edge, "view", headers={"X-Personal-Binding": binding}, body=dict(locator=item)
    )
    assert readback.json["assignments"][0]["response"] == {
        "action": "feedback",
        "text": body["text"],
    }
    store.administer(edge.path, "review-revoke", dict(locator=review["locator"]))
    assert send().status_code == 403
