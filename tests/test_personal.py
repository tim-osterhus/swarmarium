"""Human-only boundary. The browser suite runs separately against the pinned HTTPS lab."""

import json
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("argon2")
pytest.importorskip("flask")

from swarmarium import personal
from swarmarium.personal import Denied, transaction
from swarmarium.personal_http import COOKIE, FILES, application
from tests.personal_lab import BRIEFS, Lab

ORIGIN = "https://test.localhost:41434"
API = "/personal/v1/"


@pytest.fixture
def lab(tmp_path):
    for name in FILES:
        (tmp_path / name).write_text(name)
    result = Lab(tmp_path)
    result.app = application(result.service, ORIGIN, tmp_path)
    return result


def post(client, op, data, binding="", origin=ORIGIN, **kw):
    headers = {"Origin": origin, "X-Personal-Binding": binding, **kw}
    r = client.post(API + op, json=data, base_url=ORIGIN, headers=headers)
    assert r.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in r.headers
    return r


def connect(lab, who):
    c = lab.app.test_client()
    r = post(c, "login", lab.users[who])
    assert r.status_code == 200 and set(r.json) == {
        "binding",
        "expires",
        "display",
        "state",
    }
    assert r.json["state"] == "connected"
    return c, r.json["binding"]


def request(lab, user):
    c, b = connect(lab, user)

    def do(op, key=None, **values):
        if key:
            values["locator"] = lab.links[key]
        return post(c, op, values, b)

    return do


def check(r, status, state):
    assert r.status_code == status and r.json == dict(state=state)


@pytest.mark.parametrize(
    "user,allowed", [("owner", "ABC"), ("reviewer", "A"), ("guest", "B"), ("none", "")]
)
def test_projection_and_forwarded_links(lab, user, allowed):
    ask = request(lab, user)
    items = ask("view").json["assignments"]
    assert {x["brief"] for x in items} == {BRIEFS[k] for k in allowed}
    for x in items:
        assert set(x) == {
            "locator",
            "version",
            "brief",
            "role",
            "actions",
            "expires",
            "response",
            "criterion",
            "project",
        }
        assert x["version"] == 1 and x["response"] is None and x["role"] == user
        assert (x["criterion"] is None) == (user == "guest")
        assert (x["expires"] is None) == (user == "owner")
        assert (
            x["actions"]
            == {"owner": [], "reviewer": ["feedback"], "guest": ["acknowledge"]}[user]
        )
        assert x["project"] in {"Quartz", "Basalt"}
        assert "private-order" not in json.dumps(x)
    missing = ask("view", locator="0" * 32)
    check(missing, 404, "unavailable")
    for key in "ABCD":
        view = ask("view", key)
        if key in allowed:
            assert view.json["assignments"] == [
                next(x for x in items if x["brief"] == BRIEFS[key])
            ]
            check(
                ask("respond", key, version=1, action="approve", text=""),
                403,
                "refused",
            )
        else:
            assert (view.status_code, view.data, dict(view.headers)) == (
                missing.status_code,
                missing.data,
                dict(missing.headers),
            )
            check(
                ask("respond", key, version=1, action="feedback", text="no"),
                404,
                "unavailable",
            )
    lab.command(dict(op="offline", key="D"))
    assert ask("view").json["assignments"] == items
    check(ask("view", "D"), 404, "unavailable")
    assert not lab.inspect()["effects"] and not any(lab.inspect()["counts"].values())


def test_origin_cookie_rotation_binding_and_logout(lab):
    c = lab.app.test_client()
    check(post(c, "view", {}), 401, "signed-out")
    check(post(c, "session", {}), 401, "signed-out")
    check(
        post(c, "login", lab.users["none"], origin="https://wrong.localhost"),
        403,
        "refused",
    )
    check(
        post(c, "login", lab.users["owner"], **{"Sec-Fetch-Site": "cross-site"}),
        403,
        "refused",
    )
    check(post(c, "login", {**lab.users["guest"], "role": "owner"}), 400, "invalid")
    auth = post(c, "login", lab.users["reviewer"])
    attrs = auth.headers["Set-Cookie"]
    assert all(
        x in attrs
        for x in (COOKIE + "=", "Secure", "HttpOnly", "SameSite=Strict", "Path=/")
    )
    assert "Domain" not in attrs and "Max-Age" not in attrs
    first = c.get_cookie(COOKIE, domain="test.localhost").value
    assert post(c, "session", {}).json == auth.json
    check(post(c, "view", {}, Authorization="Bearer ignored"), 403, "refused")
    check(post(c, "view", {}), 401, "signed-out")
    b = auth.json["binding"]
    check(post(c, "view", {"user": "owner"}, b), 400, "invalid")
    new = post(c, "login", lab.users["guest"]).json
    check(post(c, "view", {}, b), 401, "signed-out")
    check(post(c, "logout", {}, b), 401, "signed-out")
    assert lab.service.call("session", {}, first)[0] == 401
    second = c.get_cookie(COOKIE, domain="test.localhost").value
    assert first != second and new["binding"] != b
    check(post(c, "logout", {}, new["binding"]), 200, "signed-out")
    check(post(c, "session", {}), 401, "signed-out")
    assert lab.service.call("view", {}, second, new["binding"])[0] == 401


def test_credential_boundary_and_throttle(lab):
    c = lab.app.test_client()
    who = lab.users["reviewer"]
    for i in range(8):
        check(
            post(
                c,
                "login",
                dict(username="reviewer" if i % 2 else "missing", password="wrong"),
            ),
            401,
            "signed-out",
        )
    check(post(c, "login", who), 429, "limited")
    with transaction(lab.service.path) as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert (
            db.execute("SELECT verifier FROM people LIMIT 1")
            .fetchone()[0]
            .startswith("$argon2id$")
        )
        assert who["password"] not in "".join(db.iterdump())


def test_action_versions_and_restart(lab):
    ask = request(lab, "reviewer")
    guest = request(lab, "guest")
    owner = request(lab, "owner")
    reply = dict(version=1, action="feedback", text="  長い文 🌱\nRésumé\n" * 3500)
    check(guest("respond", "B", **reply), 403, "refused")
    check(
        guest("respond", "B", version=1, action="acknowledge", text="payload"),
        400,
        "invalid",
    )
    check(
        guest("respond", "B", version=1, action="acknowledge", text=""), 200, "recorded"
    )
    check(owner("respond", "A", **reply), 403, "refused")
    for field, value in (
        ("text", " "),
        ("text", " \ufeff\n"),
        ("text", False),
        ("version", True),
        ("version", 2**65),
    ):
        check(ask("respond", "A", **{**reply, field: value}), 400, "invalid")
    for verb in ("execute", "spend", "merge", "approve", "APPROVE", "acknowledge"):
        check(ask("respond", "A", **{**reply, "action": verb}), 403, "refused")
    check(ask("respond", "A", **reply), 200, "recorded")
    check(ask("respond", "A", **reply), 409, "duplicate")
    check(ask("respond", "A", **{**reply, "text": "changed"}), 409, "duplicate")
    lab.command(dict(op="restart"))
    assert lab.inspect() == dict(effects=0, counts=dict(A=1, B=1, C=0, D=0))
    for key, action, text in [
        ("A", "feedback", reply["text"]),
        ("B", "acknowledge", ""),
    ]:
        item = owner("view", key).json["assignments"][0]
        assert (
            item["response"] == dict(action=action, text=text) and not item["actions"]
        )
    lab.assign("A", revise=True)
    check(ask("respond", "A", **reply), 409, "stale")
    current = ask("view", "A").json["assignments"][0]
    assert current["version"] == 2 and current["response"] is None
    with transaction(lab.paths["A"]) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM human_audit WHERE operation='feedback'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT count(*) FROM human_audit WHERE operation='acknowledge'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT count(*) FROM human_audit WHERE operation='revise'"
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 2


def test_simultaneous_response_once(lab):
    persons = [connect(lab, "reviewer") for _ in range(4)]

    def run(pair):
        c, b = pair
        return post(
            c,
            "respond",
            dict(locator=lab.links["A"], version=1, action="feedback", text="OK"),
            b,
        ).status_code

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(run, persons)) == [200, 409, 409, 409]
    assert lab.inspect()["counts"]["A"] == 1


def test_denial_survives_reconnect_and_regrant(lab):
    review = request(lab, "reviewer")
    owner = request(lab, "owner")
    old = lab.links["A"]
    reply = dict(version=1, action="feedback", text="old")
    lab.command(dict(op="offline", key="A"))
    check(owner("view"), 503, "disconnected")
    assert owner("view", "C").status_code == 200
    check(review("respond", "A", **reply), 503, "disconnected")
    lab.assign("A")
    check(review("view", locator=old), 404, "unavailable")
    lab.command(dict(op="online", key="A"))
    check(review("respond", locator=old, **reply), 404, "unavailable")
    lab.assign("A", "reviewer", "guest")
    check(review("view", locator=old), 404, "unavailable")
    new = review("view", "A").json["assignments"][0]
    assert new["locator"] != old and new["actions"] == ["acknowledge"]
    check(
        review("respond", "A", **{**reply, "version": new["version"]}), 403, "refused"
    )
    assert not lab.inspect()["counts"]["A"]
    with transaction(lab.paths["A"]) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM human_audit WHERE operation='remove'"
            ).fetchone()[0]
            == 1
        )


def test_session_and_grant_exact_expiry(lab, monkeypatch):
    start = personal.now_ms()
    monkeypatch.setattr(personal, "now_ms", lambda: start)
    lab.service.session_seconds = 2
    lab.service.publish(
        lab.homes["A"],
        lab.orders["A"],
        BRIEFS["A"],
        "test",
        person=lab.ids["reviewer"],
        role="reviewer",
        expires=start + 3000,
    )
    ask = request(lab, "reviewer")
    start += 1999
    assert len(ask("view").json["assignments"]) == 1
    start += 1
    check(ask("view"), 401, "signed-out")
    ask = request(lab, "reviewer")
    authorized = ask("view").json["assignments"][0]
    start += 1000
    check(ask("view", locator=authorized["locator"]), 404, "unavailable")
    check(
        ask(
            "respond",
            locator=authorized["locator"],
            version=2,
            action="feedback",
            text="late",
        ),
        404,
        "unavailable",
    )
    assert request(lab, "reviewer")("view").json["assignments"] == []


def test_route_alone_cannot_grant_or_rebind(lab):
    ask = request(lab, "none")
    with transaction(lab.service.path) as db:
        db.execute(
            "INSERT INTO routes VALUES (?,?,?,NULL)",
            (lab.ids["none"], lab.links["A"], lab.homes["A"]),
        )
    check(ask("view", "A"), 404, "unavailable")
    check(
        ask("respond", "A", version=1, action="feedback", text="no"), 404, "unavailable"
    )
    reviewer = request(lab, "reviewer")
    with transaction(lab.service.path) as db:
        db.execute("UPDATE issuer SET id=?", (secrets.token_hex(16),))
    check(reviewer("view"), 503, "disconnected")
    assert lab.inspect()["counts"]["A"] == 0


def test_underlying_work_change_and_path_swap(lab):
    ask = request(lab, "reviewer")
    with transaction(lab.paths["A"]) as db:
        db.execute(
            "UPDATE work_orders SET version=version+1 WHERE work_order_id=?",
            (lab.orders["A"],),
        )
    check(ask("view", "A"), 404, "unavailable")
    check(
        ask("respond", "A", version=1, action="feedback", text="no"), 404, "unavailable"
    )
    with pytest.raises(Denied):
        lab.assign("A", revise=True)
    with transaction(lab.service.path) as db:
        db.execute(
            "UPDATE homes SET path=? WHERE id=?",
            (str(lab.paths["D"]) + ".missing", lab.homes["D"]),
        )
        db.execute(
            "UPDATE homes SET path=? WHERE id=?", (str(lab.paths["D"]), lab.homes["A"])
        )
    check(ask("view"), 503, "disconnected")
    assert lab.inspect()["counts"]["D"] == 0


def test_strict_http_surface(lab):
    c, b = connect(lab, "owner")
    for data in (
        '{"locator":"x","locator":"y"}',
        '{"locator":"\\ud800"}',
        "null",
        "[{}]",
        '{"x":NaN}',
        " " * 8200,
    ):
        r = c.post(
            API + "view",
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-Personal-Binding": b},
            data=data,
            content_type="application/json",
        )
        check(r, 400, "invalid")
    for url in [
        "/personal/v2/view",
        "/fixture/login",
        "/v1/work-orders",
        "/control",
        "/personal/v1/grant",
    ]:
        check(
            c.post(url, base_url=ORIGIN, headers={"Origin": ORIGIN}, json={}),
            404,
            "unavailable",
        )
    for url in ["/", "/app.js", "/style.css"]:
        r = c.get(url, base_url=ORIGIN)
        assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    for url in ["/identity.sqlite", "/secret", "/../index.html"]:
        assert c.get(url, base_url=ORIGIN).status_code == 404
    assert c.get("/", base_url="https://test.localhost:41435").status_code == 403
    assert c.get("/", base_url="https://unrelated.localhost:41434").status_code in {
        400,
        403,
    }


def test_cold_reader_sees_one_response_then_removal_and_logout(lab):
    """A new interpreter receives only a private pipe, no database handles or cached views."""
    client, binding = connect(lab, "reviewer")
    old = lab.links["A"]
    cookie = client.get_cookie(COOKIE, domain="test.localhost").value
    check(
        post(
            client,
            "respond",
            dict(locator=old, version=1, action="feedback", text="OK"),
            binding,
        ),
        200,
        "recorded",
    )
    script = """
import json,sys
from swarmarium.personal import Personal
path, cookie, binding, locator = json.load(sys.stdin)
service = Personal(path)
status, data, _ = service.call('view', {'locator':locator}, cookie, binding)
if status == 200:
    assert data['assignments'][0]['response'] == {'action':'feedback','text':'OK'}
print(status)
"""

    def cold():
        return int(
            subprocess.check_output(
                [sys.executable, "-B", "-c", script],
                timeout=15,
                input=json.dumps(
                    [str(lab.service.path), cookie, binding, old]
                ).encode(),
            )
        )

    assert cold() == 200
    lab.assign("A")
    assert cold() == 404
    lab.assign("A", "reviewer", "reviewer")
    assert cold() == 404
    new = post(client, "view", {}, binding).json["assignments"][0]
    assert new["response"] is None and new["locator"] != old
    check(post(client, "logout", {}, binding), 200, "signed-out")
    assert cold() == 401


def test_missing_home_stays_missing_and_missing_identity_denies(lab):
    who = request(lab, "owner")
    # Simulate an unmounted local home with an otherwise functioning directory.
    path = lab.paths["C"]
    absent = path.with_suffix(".offline")
    path.rename(absent)
    check(who("view"), 503, "disconnected")
    check(who("view", "C"), 503, "disconnected")
    assert not path.exists()
    assert who("view", "A").status_code == 200
    absent.rename(path)
    assert len(who("view").json["assignments"]) == 3
    lab.service.path.rename(lab.service.path.with_suffix(".offline"))
    check(who("view", "A"), 503, "disconnected")
    assert not lab.service.path.exists()


def test_real_transport_limit_returns_413_without_recording(lab):
    ask = request(lab, "reviewer")
    payload = dict(version=1, action="feedback", text="α🌱" * 1200)
    lab.app.config["MAX_CONTENT_LENGTH"] = 1024
    check(ask("respond", "A", **payload), 413, "too-large")
    assert ask("view", "A").json["assignments"][0]["response"] is None
    lab.app.config["MAX_CONTENT_LENGTH"] = None
    check(ask("respond", "A", **payload), 200, "recorded")
    assert (
        request(lab, "owner")("view", "A").json["assignments"][0]["response"]["text"]
        == payload["text"]
    )
