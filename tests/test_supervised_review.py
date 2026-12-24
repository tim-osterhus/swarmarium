"""Synthetic identities, an empty inventory, and no listener or network."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest

# ruff: noqa: E402
jwt = pytest.importorskip("jwt", minversion="2.15.1")
pytest.importorskip("flask")
pytest.importorskip("argon2")
from cryptography.hazmat.primitives.asymmetric import rsa
from werkzeug.test import Client

from swarmarium import owner_origin as origin, owner_store as store
from tests.owner_lab import Edge


@pytest.fixture
def lab(tmp_path):
    for n in origin.FILES:
        (tmp_path / n).write_bytes(b"private asset")
    e = Edge(tmp_path, True)
    e.items = e.command({"op": "seed"})
    return e


def send(e, c, op="start", body=None, *, identity=None, binding="", token=None):
    h = {
        "Origin": origin.ORIGIN,
        "Cf-Access-Jwt-Assertion": e.token(identity or e.reviewer)
        if token is None
        else token,
        "X-Personal-Binding": binding,
    }
    args = dict(
        headers=h,
        base_url=origin.ORIGIN,
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    if op.startswith("/"):
        return c.get(op, **args)
    return c.post("/owner/v1/" + op, json=body if body is not None else {}, **args)


def client(e):
    return Client(origin.application(e.path, e.path.parent.parent, keys=e))


def stage(e, item="a", seconds=600):
    return e.command(dict(op="stage", locator=e.items[item], seconds=seconds))


def begin(e):
    ref = stage(e)
    e.command({"op": "allow"})
    c = client(e)
    start = send(e, c).json
    assert start["display"] == "Reviewer" and start["expires"] == ref["expires"]
    return (
        c,
        start["binding"],
        dict(
            locator=ref["locator"],
            version=ref["version"],
            action="feedback",
            text="Synthetic input",
        ),
    )


def test_three_day_assignment_can_reopen_and_expires_on_time(lab, monkeypatch):
    # Advance the app clock toward real time so signed assertions stay valid.
    now = store.now_ms() - 72 * 3_600_000
    monkeypatch.setattr(origin, "now_ms", lambda: now)
    monkeypatch.setattr(store, "now_ms", lambda: now)
    ref = stage(lab, seconds=72 * 3600)
    lab.command({"op": "allow"})
    c = client(lab)
    assert send(lab, c).json["expires"] == now + 900_000
    now += 900_001
    assert send(lab, c, "session").status_code == 401
    # Simulate returning with fresh upstream authentication near the deadline.
    now = ref["expires"] - 60_000
    assert send(lab, c).json["expires"] == ref["expires"]
    now = ref["expires"]
    assert send(lab, c).status_code == 403
    assert send(lab, c, "view").status_code == 403


def test_operator_consent_and_denial_before_static(lab):
    e = lab
    c = client(e)
    assert store.administer(e.path, "review-status", {}) == dict(
        active=False, mapping=None
    )
    for seconds in (0, True, -1, 1.5, 259201):
        with pytest.raises(ValueError):
            stage(e, seconds=seconds)
    for i in (
        replace(e.reviewer, subject=e.identity.subject),
        replace(e.reviewer, email=e.identity.email.upper()),
    ):
        with pytest.raises(ValueError):
            store.administer(
                e.path,
                "review-stage",
                dict(locator=e.items["a"], seconds=10, identity=vars(i)),
            )
    for op in ("/", "/app.js", "/style.css", "start", "respond"):
        assert send(e, c, op).status_code == 403
    before = store.now_ms()
    ref = stage(e, seconds=259200)
    assert before <= ref["expires"] - 259_200_000 <= store.now_ms()
    assert send(e, c).status_code == 403
    with pytest.raises(ValueError):
        stage(e, "b")
    with pytest.raises(ValueError):
        store.administer(e.path, "review-enable", dict(locator=e.items["a"]))
    e.command({"op": "allow"})
    assert send(e, c, "/").status_code == 200
    assert send(e, c).json["expires"] <= store.now_ms() + 900000
    for i in (
        e.other,
        replace(e.reviewer, email=e.identity.email),
        replace(e.reviewer, subject=str(uuid4())),
        replace(e.reviewer, issuer="https://wrong.cloudflareaccess.com"),
        replace(e.reviewer, audience="9" * 64),
    ):
        for op in ("/", "/app.js", "view", "respond", "start"):
            assert send(e, c, op, identity=i).status_code == 403
    for mode in ("missing", "expired", "wrong-email", "wrong-subject"):
        e.mode = mode
        assert send(e, c, "/").status_code == 403
    e.mode = "valid"
    for op in (
        "review-enable",
        "review-stage",
        "review-status",
        "approve",
        "grant",
        "admin",
        "me",
        "claim",
        "execute",
    ):
        assert send(e, c, op).status_code == 404
    assert (
        store.administer(e.path, "review-status", {})["mapping"]["locator"]
        == ref["locator"]
    )


def test_exact_projection_siblings_and_cross_role_cookies(lab):
    e = lab
    c, b, d = begin(e)
    response = send(e, c, "view", binding=b)
    assert len(response.json["assignments"]) == 1
    r = response.json["assignments"][0]
    assert r == dict(
        locator=d["locator"],
        project="Glass Orchard",
        brief="Return Home after reopening the fictional basket.",
        criterion="Does the Home view retain the selection?",
        role="reviewer",
        version=1,
        expires=store.administer(e.path, "review-status", {})["mapping"]["expires"],
        actions=["feedback"],
        response=None,
    )
    assert not any(
        k.encode() in response.data
        for k in (
            *[e.items[x] for x in "abc"],
            e.identity.email,
            e.reviewer.email,
            e.reviewer.subject,
        )
    )
    assert (
        send(e, c, "view", dict(locator=d["locator"]), binding=b).json == response.json
    )
    for loc in [e.items[k] for k in "abc"] + ["0" * 32]:
        for op, body in (
            ("view", dict(locator=loc)),
            ("respond", d | dict(locator=loc, version=888, action="approve")),
        ):
            res = send(e, c, op, body, binding=b)
            assert res.status_code == 404 and res.json == dict(state="unavailable")
    assert send(e, c, "session", identity=e.identity).status_code == 401
    assert send(e, c, "respond", d, binding="0" * 64).status_code == 403
    o = client(e)
    ob = send(e, o, identity=e.identity).json["binding"]
    assert send(e, o, "respond", d, identity=e.identity, binding=ob).status_code == 403
    assert send(e, o, "view", binding=ob).status_code == 401
    assert (
        send(
            e,
            o,
            "view",
            identity=e.identity,
            binding=ob,
            body=dict(locator=d["locator"]),
        ).status_code
        == 404
    )
    assert send(e, c, "logout", binding=b).status_code == 200
    assert send(e, c, "respond", d, binding=b).status_code == 401
    assert send(e, o, "session", identity=e.identity).status_code == 200


def test_single_versioned_feedback_two_sessions_race_and_retention(lab, caplog):
    e = lab
    c, b, d = begin(e)
    for change in (
        dict(text="   \n"),
        dict(text=" \ufeff "),
        dict(text=""),
        dict(text=1),
        dict(text="\ud800"),
        dict(subject="x"),
        dict(version=True),
        dict(version=0),
        dict(version=1.0),
    ):
        assert send(e, c, "respond", d | change, binding=b).status_code == 400
    assert (
        send(e, c, "respond", d | dict(action="approve"), binding=b).status_code == 403
    )
    stale = send(e, c, "respond", d | dict(version=2), binding=b)
    assert (stale.status_code, stale.json) == (409, {"state": "stale"})
    c2 = client(e)
    b2 = send(e, c2).json["binding"]
    barrier = Barrier(2, timeout=4)
    d["text"] = "💬" * 5001

    def submit(args):
        barrier.wait()
        return send(e, args[0], "respond", d, binding=args[1])

    with ThreadPoolExecutor(2) as pool:
        replies = sorted(
            pool.map(submit, [(c, b), (c2, b2)]), key=lambda r: r.status_code
        )
    assert [(r.status_code, r.json["state"]) for r in replies] == [
        (200, "recorded"),
        (200, "recorded"),
    ]
    assert e.command({"op": "inspect"})["replies"] == 1
    reopened = client(e)
    reopened.set_cookie(
        origin.COOKIE,
        c.get_cookie(origin.COOKIE, domain=origin.HOST).value,
        domain=origin.HOST,
    )
    assert send(e, reopened, "respond", d, binding=b).status_code == 200
    changed = send(e, reopened, "respond", d | dict(text="Changed"), binding=b)
    assert (changed.status_code, changed.json) == (409, {"state": "duplicate"})
    saved = send(e, reopened, "view", binding=b).json["assignments"][0]
    assert (
        saved["response"] == dict(action="feedback", text=d["text"])
        and saved["actions"] == []
    )
    e.command({"op": "suspend"})
    assert send(e, c, "view", binding=b).status_code == 403
    e.command({"op": "allow"})
    assert send(e, c, "view", binding=b).status_code == 401
    e.command({"op": "revoke"})
    assert send(e, c, "/").status_code == 403
    with store.transaction(e.path) as db:
        assert (
            tuple(
                db.execute(
                    "SELECT locator,email,subject,issuer,audience,expires FROM review"
                ).fetchone()
            )
            == (None,) * 6
        )
        assert (
            db.execute("SELECT count(*) FROM audit WHERE event='feedback'").fetchone()[
                0
            ]
            == 1
        )
        assert not any(
            d["text"] in str(tuple(row)) for row in db.execute("SELECT * FROM audit")
        )
    assert d["text"] not in caplog.text and e.reviewer.email not in caplog.text
    ob = send(e, c, identity=e.identity).json["binding"]
    rows = send(e, c, "view", identity=e.identity, binding=ob).json["assignments"]
    assert len(rows) == 3 and [r["response"] for r in rows] == [
        saved["response"],
        None,
        None,
    ]
    assert all(r["actions"] == [] for r in rows)
    e.reviewer = e.other
    new = stage(e)
    assert new["locator"] != d["locator"] and new["version"] == 2
    e.command({"op": "allow"})
    nb = send(e, c2).json["binding"]
    assert send(e, c2, "respond", d, binding=nb).status_code == 404
    assert (
        send(e, c2, "respond", d | dict(locator=new["locator"]), binding=nb).status_code
        == 409
    )
    assert send(e, c2, "view", binding=nb).json["assignments"][0]["response"] is None
    e.command(dict(op="remove", locator=e.items["a"]))
    assert send(e, c2, "session").status_code == 403
    assert e.command({"op": "inspect"})["reviewer_sessions"] == 0


def test_absolute_expiry_and_owner_disable(lab, monkeypatch):
    e = lab
    c, b, d = begin(e)
    end = store.administer(e.path, "review-status", {})["mapping"]["expires"]
    monkeypatch.setattr(store, "now_ms", lambda: end)
    assert send(e, c, "respond", d, binding=b).status_code == 403
    assert send(e, client(e), "/").status_code == 403
    assert e.command({"op": "inspect"})["replies"] == 0
    with pytest.raises(ValueError):
        e.command({"op": "allow"})
    e.command({"op": "revoke"})
    monkeypatch.undo()
    c, b, d = begin(e)
    e.command({"op": "disable"})
    assert send(e, c, "/").status_code == 403
    e.command({"op": "enable"})
    assert send(e, c, "/").status_code == 403
    assert send(e, c, "/", identity=e.identity).status_code == 200
    assert not store.administer(e.path, "review-status", {})["active"]


def test_revoke_between_authentication_and_transaction(lab, monkeypatch):
    e = lab
    c, b, d = begin(e)
    real = origin.authenticate

    def revoke(*args):
        result = real(*args)
        if result is not None:
            e.command({"op": "revoke"})
            stage(e, "b")
            e.command({"op": "allow"})
        return result

    monkeypatch.setattr(origin, "authenticate", revoke)
    assert send(e, c, "respond", d, binding=b).status_code == 403
    assert e.command({"op": "inspect"})["replies"] == 0


def test_explicit_offline_upgrade_retains_existing_items(lab):
    e = lab
    with store.transaction(e.path) as db:
        db.execute("DROP TABLE review")
    with pytest.raises(ValueError):
        store.administer(e.path, "upgrade", {})
    with store.transaction(e.path) as db:
        db.execute("UPDATE owner SET enabled=0")
    store.administer(e.path, "upgrade", {})
    assert not store.administer(e.path, "review-status", {})["active"]
    e.command({"op": "enable"})
    assert send(e, client(e)).status_code == 403
    assert set(store.administer(e.path, "status", {})["locators"]) == {
        e.items[k] for k in "abc"
    }


def test_independent_key_pins_never_mix_roles(lab, monkeypatch):
    e = lab
    e.reviewer = replace(
        e.reviewer, issuer="https://secondary.cloudflareaccess.com", audience="1" * 64
    )
    reviewer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    seen = set()

    def fetch(keys):
        seen.add(keys.uri)
        key = {
            i.issuer + "/cdn-cgi/access/certs": k
            for i, k in ((e.identity, e.key), (e.reviewer, reviewer_key))
        }[keys.uri]
        # The independent issuers deliberately use the same kid.
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        return dict(keys=[dict(jwk, kid="synthetic", alg="RS256", use="sig")])

    def signed(i, key):
        claims = e.claims() | dict(
            email=i.email, sub=i.subject, iss=i.issuer, aud=[i.audience]
        )
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "synthetic"})

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    c = Client(origin.application(e.path, e.path.parent.parent))
    stage(e)
    e.command({"op": "allow"})
    for who, key in (
        (e.identity, reviewer_key),
        (e.reviewer, e.key),
        (replace(e.reviewer, audience=e.identity.audience), reviewer_key),
        (
            replace(e.reviewer, issuer="https://unconfigured.cloudflareaccess.com"),
            reviewer_key,
        ),
    ):
        assert send(e, c, token=signed(who, key)).status_code == 403
    assert (
        send(e, c, token=signed(e.reviewer, reviewer_key)).json["display"] == "Reviewer"
    )
    assert send(e, c, token=signed(e.identity, e.key)).json["display"] == "Owner"
    assert seen == {
        i.issuer + "/cdn-cgi/access/certs" for i in (e.identity, e.reviewer)
    }
