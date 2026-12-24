"""Automatic device registration: the real origin and device store behind signed synthetic Access tokens, and the real client.

The dashboard database, Cloudflare Access, Codex and the browser are stand-ins. The server half also runs against the
swarmarium package that the origin's own interpreter has, from SWM_INSTALLED or scratch/installed or ../refs/installed.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4
import zipfile

import pytest

W = Path(__file__).resolve().parents[1]
RUNTIME = os.environ.get("SWM_RUNTIME")  # Set only by the second run below.
if RUNTIME:
    sys.path.insert(0, RUNTIME)

jwt = pytest.importorskip("jwt", minversion="2.15.1")
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
import swarmarium  # noqa: E402
from swarmarium.models import hash_request  # noqa: E402
from werkzeug.test import Client  # noqa: E402

from owner import devices, enroll, owner_origin as origin, owner_store as hosted  # noqa: E402
from tests.windows_privacy import conceal, expose, is_private, link_directory, private_directory  # noqa: E402

HERE = "/owner/v1/contributor/"
KEY, OTHER = "k" * 43, "o" * 43
client_only = pytest.mark.skipif(bool(RUNTIME), reason="The client ships its own package")


def proof(target="macos", usage="included-only", **change):
    billing = {v: k for k, v in enroll.USAGE.items()}.get(usage, "included-only")
    return dict(dict(harness="isolated-text-v1", version="1", binary_sha256="1" * 64, challenge="2" * 64, account_sha256="3" * 64,
                     settings_sha256="4" * 64, platform=target, model="m", effort="medium", billing=billing, tools=[], turns=0), **change)


class Lab:
    """One workspace with an owner, an invited reviewer and an unrelated person."""
    secret = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.PyJWK.from_dict(dict(jwt.algorithms.RSAAlgorithm.to_jwk(secret.public_key(), as_dict=True), alg="RS256", kid="k", use="sig"))

    def __init__(self, root, monkeypatch, project="orchard", packages=None, seconds=600):
        os.umask(0o077)
        self.root, self.state = root/"assets", root/"state"
        self.root.mkdir()
        self.state.mkdir()
        self.path = self.state/"spacetime.json"
        self.path.write_text("{}")
        self.data = dict(version=1, audit=[], rows=dict(owner={}, review={}, sessions={}, assignments={}))
        monkeypatch.setattr(hosted, "call", self.call)
        self.owner, self.person, self.stranger = (self.identity(n) for n in ("owner", "guest", "stranger"))
        hosted.initialize(self.path, self.owner)
        self.admin("enable")
        for name in origin.FILES:
            (self.root/name).write_text(name)
        self.item = self.admin("add", project="Glass Orchard é", brief="Brief", criterion="Question")["locator"]
        self.packages = packages or {target: self.kit(target) for target in ("macos", "windows")}
        self.review = self.invite(self.person, seconds)
        self.project = project
        self.start()

    def kit(self, target, version=1):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("setup.py", f"{target} {version}")
        return out.getvalue()

    def call(self, config, op, data=None):
        """The dashboard database module, in memory."""
        if op == "read":
            return json.loads(json.dumps(dict(self.data, audit=[])))
        assert op == "commit" and data["version"] == self.data["version"]
        self.data["version"] += 1
        for table, edits in json.loads(json.dumps(data["changes"])).items():
            for key, row in edits.items():
                if row is None:
                    del self.data["rows"][table][key]
                else:
                    self.data["rows"][table][key] = row

    def identity(self, name):
        return hosted.Identity("https://synthetic.cloudflareaccess.com", "a" * 64, name + "@example.invalid", str(uuid4()))

    def admin(self, action, **data):
        return hosted.administer(self.path, action, data)

    def invite(self, person, seconds=600):
        ref = self.admin("review-stage", identity=vars(person), locator=self.item, seconds=seconds)
        self.admin("review-enable", locator=ref["locator"])
        return ref

    def start(self):
        """A fresh origin process: it knows only the files and the dashboard."""
        for target, data in self.packages.items():
            (self.state/f"swarmarium-{target}.zip").write_bytes(data)
        spec = dict(item=self.item, review=self.review["locator"], sha256={t: hashlib.sha256(d).hexdigest() for t, d in self.packages.items()})
        if self.project:
            spec["project"] = self.project
        (self.state/"qa.json").write_text(json.dumps(spec))
        self.app = origin.application(self.path, self.root, keys=self, **origin.staged_kit(self.state))

    def get_signing_key(self, kid):
        return self.jwk

    def token(self, person, **change):
        now = int(time.time())
        claims = dict(iss=person.issuer, aud=[person.audience], type="app", sub=person.subject, email=person.email, iat=now - 60, nbf=now - 60, exp=now + 1800)
        return jwt.encode(dict(claims, **change), self.secret, algorithm="RS256", headers={"kid": "k"})

    def request(self, method, path, person=None, headers=None, token=None, **body):
        token = self.token(person or self.person) if token is None else token
        headers = {"Cf-Access-Jwt-Assertion": token, **(headers or {})}
        return Client(self.app).open(path, method=method, base_url=origin.ORIGIN, environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
                                     headers={k: v for k, v in headers.items() if v}, **body)

    def send(self, action, person=None, **fields):
        r = self.request("POST", HERE + "device", person, json=dict(action=action, **fields))
        return r.status_code, r.json

    def pin(self, target):
        with zipfile.ZipFile(io.BytesIO(self.packages[target])) as z:
            return hashlib.sha256(z.read("setup.py")).hexdigest()

    def offer(self, target="macos"):
        status, answer = self.send("offer", platform=target, kit=self.pin(target))
        assert status == 200 and answer["state"] == "offer"
        return answer["offer"]

    def record(self, target="macos", usage="included-only", name="Studio", **change):
        return dict(dict(offer=self.offer(target), device=dict(name=name, platform=target), usage=usage,
                         proof=proof(target, usage), agreed_ms=int(time.time() * 1000)), **change)

    def register(self, target="macos", key=KEY, **change):
        record = self.record(target, **change)
        status, answer = self.send("register", record=record, key=key)
        assert status == 200, answer
        return record, answer

    @property
    def db(self):
        return self.state/"devices"/"authority.sqlite"

    def rows(self, table="registrations"):
        if not self.db.exists():
            return 0
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone():
                return 0
            return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def shown(self, person=None):
        c = Client(self.app)
        send = lambda op, **h: c.post("/owner/v1/" + op, json={}, base_url=origin.ORIGIN, environ_overrides={"REMOTE_ADDR": "127.0.0.1"},  # noqa: E731
                                      headers={"Origin": origin.ORIGIN, "Cf-Access-Jwt-Assertion": self.token(person or self.person), **h})
        return send("view", **{"X-Personal-Binding": send("start").json["binding"]}).json["assignments"]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return Lab(private_directory(tmp_path.resolve()/"p"), monkeypatch)


# The workspace side

@pytest.mark.parametrize("target", ["macos", "windows"])
@pytest.mark.parametrize("usage", ["included-only", "existing-credits"])
def test_first_registration_repeats_with_one_answer(lab, target, usage):
    offer = lab.offer(target)
    assert offer == dict(project="orchard", title="Glass Orchard é", permission="registration", kit=lab.pin(target), platform=target,
                         expires=lab.review["expires"])
    assert not (lab.state/"devices").exists()  # Looking at an offer records nothing.
    record, answer = lab.register(target, usage=usage)
    device = answer["device"]
    assert answer == dict(state="available", device=device, expires=lab.review["expires"],
                          confirmation=hash_request([device, hashlib.sha256(KEY.encode()).hexdigest(), record]))
    for _ in range(2):
        assert lab.send("register", record=record, key=KEY) == (200, answer)
        lab.start()  # The origin restarts.
    assert lab.rows() == lab.rows("enrolled_devices") == lab.rows("enrollment_invitations") == 1
    assert lab.send("register", record=dict(record, agreed_ms=5), key=KEY) == (409, {"state": "changed"})
    assert lab.rows() == 1
    assert lab.shown()[0]["devices"] == [dict(name="Studio", platform=target, state="available")]


def test_repeats_at_the_same_moment_register_once(lab):
    record, answers = lab.record(), []
    threads = [threading.Thread(target=lambda: answers.append(lab.send("register", record=record, key=KEY))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(answers) == 8 and all(a == answers[0] for a in answers) and answers[0][0] == 200 and lab.rows() == 1


@pytest.mark.parametrize("step", ["init_schema", "initialize_project", "create_invitation", "pair_device", "decide_device", "commit"])
def test_a_crash_at_any_point_is_recovered_by_the_same_request(lab, monkeypatch, step):
    record = lab.record()
    with monkeypatch.context() as m:
        if step == "commit":
            m.setattr(devices, "canonical_json", lambda record: 1 / 0)  # The last statement before the commit.
        elif step == "init_schema":
            m.setattr(devices.OwnerStore, "init_schema", lambda self: self._enable_wal() or 1 / 0)
        else:
            m.setattr(devices.OwnerStore, step, lambda *a, **k: 1 / 0)
        assert lab.send("register", record=record, key=KEY) == (503, {"state": "disconnected"})
    assert lab.db.exists() and lab.rows() == lab.rows("enrolled_devices") == lab.rows("enrollment_invitations") == lab.rows("actors") == 0
    assert lab.shown()[0]["devices"] == [] and devices.inventory(lab.state, ()) == []
    lab.start()
    status, answer = lab.send("register", record=record, key=KEY)
    assert status == 200 and lab.rows() == lab.rows("enrolled_devices") == 1
    assert lab.send("status", device=answer["device"], key=KEY)[1]["state"] == "available"


def test_an_empty_store_file_is_completed(lab):
    lab.db.parent.mkdir()
    lab.db.touch()
    assert lab.shown()[0]["devices"] == [] and lab.send("status", device="device-1", key=KEY)[0] == 410
    lab.register()
    assert lab.rows() == 1


def test_store_files_that_others_can_read_are_refused(lab):
    _, answer = lab.register()
    for path in (lab.db, lab.db.parent):
        expose(path)
        assert lab.send("status", device=answer["device"], key=KEY) == (503, {"state": "disconnected"})
        conceal(path)
        assert lab.send("status", device=answer["device"], key=KEY)[1]["state"] == "available"


def test_only_the_invited_person_may_register(lab):
    record = lab.record()
    message = dict(json=dict(action="register", record=record, key=KEY))
    for person in (lab.owner, lab.stranger, lab.identity("guest")):  # The last has the right address and another account.
        for method, path, body in (("POST", "device", message), ("GET", "kits", {}), ("GET", "kit-macos", {})):
            r = lab.request(method, HERE + path, person, **body)
            assert (r.status_code, r.json) == (403, {"state": "refused"}), path
    now = int(time.time())
    for token in ("", "x.y.z", lab.token(lab.person, exp=now - 1), lab.token(lab.person, aud=["b" * 64]), lab.token(lab.person, email="x@example.invalid")):
        assert lab.request("POST", HERE + "device", token=token, **message).status_code == 403
    assert lab.rows() == 0 and not (lab.state/"devices").exists()


def test_another_live_review_is_not_enough(lab):
    second = lab.identity("second")
    lab.invite(second)
    _, answer = lab.register()
    assert lab.send("offer", second, platform="macos", kit=lab.pin("macos"))[0] == 403
    assert lab.send("status", second, device=answer["device"], key=KEY)[0] == 403
    assert "devices" not in lab.shown(second)[0] and "devices" not in lab.shown(lab.owner)[0]


def test_request_shape(lab):
    record = lab.record()
    good = json.dumps(dict(action="register", record=record, key=KEY))
    plain = dict(content_type="application/json")

    def post(data=good, headers=None, **options):
        return lab.request("POST", HERE + "device", headers=headers, data=data, **dict(plain, **options)).status_code

    assert post(headers={"Origin": origin.ORIGIN}) == post(content_type="text/plain") == post(query_string="a=1") == 403
    assert post(good + " " * 16384) == 413
    for bad in ("", "[]", "{", '{"action":"offer","action":"offer"}', good.replace('"register"', '["register"]'), good.replace('"register"', '"approve"'),
                good.replace(KEY, "short"), json.dumps(dict(action="status", device="d", key=KEY, more=1)), json.dumps(dict(action="offer", platform=["macos"], kit="0" * 64))):
        assert post(bad) == 400, bad
    assert lab.request("GET", HERE + "device").status_code == 404
    assert lab.rows() == 0 and post() == 200


@pytest.mark.parametrize("change", [
    dict(turns=1), dict(turns=False), dict(tools=["shell"]), dict(harness="other"), dict(billing="top-up"), dict(platform="windows"),
    dict(binary_sha256="0"), dict(challenge=None), dict(model=""), dict(extra=1),
    dict(billing="ordinary-usage-with-existing-credit-consent"),  # Not the usage in the record.
])
def test_a_check_that_does_not_fit_is_refused(lab, change):
    assert lab.send("register", record=lab.record(proof=proof(**change)), key=KEY) == (400, {"state": "invalid"})
    assert lab.rows() == 0


def test_record_fields_are_exact(lab):
    for change in (dict(usage="anything"), dict(agreed_ms="1"), dict(device=dict(name=" ", platform="macos")), dict(device=dict(name="a\nb", platform="macos")),
                   dict(device=dict(name="a", platform="linux")), dict(device="a"), dict(work=True)):
        assert lab.send("register", record=lab.record(**change), key=KEY)[0] == 400, change
    for change in (dict(project="other"), dict(permission="work"), dict(expires=1), dict(title="x"), dict(kit="0" * 64), dict(more=1)):
        record = lab.record()
        assert lab.send("register", record=dict(record, offer=dict(record["offer"], **change)), key=KEY) == (409, {"state": "changed"}), change
    assert not (lab.state/"devices").exists()


def test_kits_come_from_the_pinned_files(lab):
    r = lab.request("GET", HERE + "kits")
    assert r.status_code == 200 and set(r.json) == {"macos", "windows"}
    for target, info in r.json.items():
        kit = lab.request("GET", info["download"])
        assert info == dict(filename=f"swarmarium-{target}.zip", bytes=len(kit.data), sha256=hashlib.sha256(kit.data).hexdigest(), download=HERE + "kit-" + target)
        assert kit.data == lab.packages[target] and kit.mimetype == "application/zip" and info["filename"] in kit.headers["Content-Disposition"]
        assert "no-store" in kit.headers["Cache-Control"]
    assert lab.request("GET", HERE + "kit-linux").status_code == 404


def test_old_kit_and_changed_offer(lab):
    old = lab.pin("macos")
    record, answer = lab.register()
    waiting = lab.record("windows")
    lab.packages = {t: lab.kit(t, 2) for t in lab.packages}
    lab.start()
    assert lab.send("offer", platform="macos", kit=old) == (409, {"state": "update"})
    assert lab.send("offer", platform="windows", kit=lab.pin("macos")) == (409, {"state": "update"})
    # A finished registration keeps its answer. One that never arrived has to be agreed again.
    assert lab.send("register", record=record, key=KEY) == (200, answer)
    assert lab.send("register", record=waiting, key=OTHER) == (409, {"state": "changed"})
    lab.data["rows"]["assignments"][lab.item]["project"] = "Renamed"
    assert lab.offer()["title"] == "Renamed" and lab.rows() == 1


def test_access_ends_with_its_review(lab, monkeypatch):
    _, answer = lab.register()
    mine = dict(device=answer["device"], key=KEY)
    lab.admin("review-suspend", locator=lab.review["locator"])
    assert lab.send("status", **mine) == (403, {"state": "refused"}) and lab.send("offer", platform="macos", kit=lab.pin("macos"))[0] == 403
    lab.admin("review-enable", locator=lab.review["locator"])
    assert lab.send("status", **mine)[1]["state"] == "available"
    token = lab.token(lab.person, exp=int(time.time()) + 10_000)
    with monkeypatch.context() as m:
        for module in (hosted, origin):
            m.setattr(module, "now_ms", lambda: lab.review["expires"])
        r = lab.request("POST", HERE + "device", token=token, json=dict(action="status", **mine))
        assert r.status_code == 403
    assert devices.inventory(lab.state, {lab.review["locator"]})[0]["state"] == "available"
    lab.admin("review-revoke", locator=lab.review["locator"])
    assert lab.send("status", **mine)[0] == 403
    # A later invitation of the same person starts without the earlier devices.
    lab.review = lab.invite(lab.person)
    lab.start()
    assert lab.send("status", **mine) == (410, {"state": "ended"}) and lab.shown()[0]["devices"] == []
    assert devices.inventory(lab.state, {lab.review["locator"]})[0]["state"] == "ended"
    lab.register(key=OTHER)
    assert len(lab.shown()[0]["devices"]) == 1


def test_pause_resume_and_withdraw(lab):
    record, answer = lab.register()
    mine = dict(device=answer["device"], key=KEY)

    def move(action, state):
        for _ in range(2):  # Each step is repeatable.
            assert lab.send(action, **mine) == (200, dict(state=state, device=mine["device"], expires=lab.review["expires"]))
            assert lab.send("status", **mine)[1]["state"] == state

    move("pause", "paused")
    assert lab.shown()[0]["devices"][0]["state"] == "paused"
    assert lab.send("register", record=record, key=KEY)[1]["state"] == "paused"  # A late repeat does not resume it.
    move("resume", "available")
    for wrong in (dict(mine, key=OTHER), dict(mine, device="device-" + "0" * 32)):
        for action in devices.MOVES:
            assert lab.send(action, **wrong) == (410, {"state": "ended"})
    move("withdraw", "withdrawn")
    move("resume", "withdrawn")
    assert lab.send("register", record=record, key=KEY) == (410, {"state": "ended"}) and lab.shown()[0]["devices"] == []
    assert lab.rows() == 1


def test_operator_lists_and_revokes(lab, monkeypatch, capsys):
    _, first = lab.register(name="One")
    _, second = lab.register("windows", key=OTHER, name="Two", usage="existing-credits")
    window = lab.state/"participant-window"
    window.mkdir()
    (window/"request.json").write_text(json.dumps(dict(registration=dict(device=first["device"]))))

    def operator(action, data=None):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(sys, "argv", ["origin", str(lab.state), action])
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(data).encode())))
        if os.name != "posix":  # The operator command refuses Windows before it reads anything. Its two steps still have to work.
            with pytest.raises(SystemExit, match="macOS or Linux"):
                origin.main()
            assert capsys.readouterr().out == ""
            if action == "device-revoke":
                return devices.revoke(lab.state, **data)
            with hosted.transaction(lab.path) as db:
                _, account, enabled = hosted.owner(db)
                assert enabled
                return {"devices": devices.inventory(lab.state, {r.locator for r in hosted.active_reviews(db, account)})}
        origin.main()
        return json.loads(capsys.readouterr().out)

    listed = operator("devices")["devices"]
    assert [(d["name"], d["platform"], d["usage"], d["state"]) for d in listed] == [
        ("One", "macos", "included-only", "available"), ("Two", "windows", "existing-credits", "available")]
    assert listed[0]["device"] == first["device"] and listed[0]["review"] == lab.review["locator"] and KEY not in json.dumps(listed)
    for _ in range(2):
        assert operator("device-revoke", {"device": first["device"]}) == {"device": first["device"], "state": "revoked"}
    assert (window/"stop").exists()  # Its work window ends too.
    for bad in ({"device": "device-x"}, {"device": 1}, {}):
        with pytest.raises((ValueError, TypeError)):
            operator("device-revoke", bad)
    for action in devices.MOVES:
        assert lab.send(action, device=first["device"], key=KEY) == (410, {"state": "ended"})
    assert lab.send("status", device=second["device"], key=OTHER)[1]["state"] == "available"
    assert [d["name"] for d in lab.shown()[0]["devices"]] == ["Two"]
    assert [d["state"] for d in operator("devices")["devices"]] == ["revoked", "available"]


def test_operator_list_is_empty_before_the_first_device(lab):
    assert devices.inventory(lab.state, ()) == [] and not (lab.state/"devices").exists()
    with pytest.raises(ValueError):
        devices.revoke(lab.state, "device-1")


def test_two_devices_are_independent(lab):
    lab.register(name="Laptop")
    _, second = lab.register("windows", key=OTHER, name="Desktop")
    assert lab.send("withdraw", device=second["device"], key=KEY)[0] == 410
    assert lab.send("withdraw", device=second["device"], key=OTHER)[1]["state"] == "withdrawn"
    lab.register("windows", key="n" * 43, name="Desktop again")
    assert [d["name"] for d in lab.shown()[0]["devices"]] == ["Laptop", "Desktop again"]


def test_a_registration_holds_no_work_and_no_key(lab):
    _, answer = lab.register()
    lab.send("pause", device=answer["device"], key=KEY)
    with contextlib.closing(sqlite3.connect(lab.db)) as db:
        dump = "\n".join(db.iterdump())
        assert [json.loads(p) for (p,) in db.execute("SELECT permissions_json FROM actors")] == [["work:read"]]
        assert [json.loads(p) for (p,) in db.execute("SELECT permissions_json FROM enrollment_invitations")] == [["work:read"]]
        assert db.execute("SELECT count(*) FROM work_orders").fetchone() == (0,)
        assert set(re.findall(r"work:\w+", dump)) == {"work:read"}
        assert not {n for (n,) in db.execute("SELECT name FROM sqlite_schema") if re.search("grant|launch|peer|polic|budget|standing", n)}
    # Neither the key nor any other bearer value is stored, in the database or beside it.
    for path in lab.state.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes() and is_private(path), path
    assert not re.search(r"'[\w-]{43}'", dump) and "guest@example.invalid" not in dump
    assert all(k not in json.dumps(answer) for k in ("token", "invitation", "bearer"))


def test_without_a_project_nothing_changes(lab):
    lab.project = None
    lab.start()
    for person in (lab.person, lab.owner):
        for method, path in (("GET", "kits"), ("GET", "kit-macos"), ("POST", "device")):
            r = lab.request(method, HERE + path, person, **({"json": {}} if method == "POST" else {}))
            assert (r.status_code, r.json) == (404, {"state": "unavailable"})
    (row,) = lab.shown()
    assert "devices" not in row and row["actions"] == ["setup"] and not (lab.state/"devices").exists()


def test_registration_settings_are_checked_at_start(lab):
    for project in ("Orchard", "a b", "", "../x"):
        lab.project = project
        if project:
            with pytest.raises(ValueError):
                lab.start()
    spec = json.loads((lab.state/"qa.json").read_text())
    (lab.state/"swarmarium-qa.zip").write_bytes(b"old")
    (lab.state/"qa.json").write_text(json.dumps(dict(spec, sha256=hashlib.sha256(b"old").hexdigest(), project="orchard")))
    with pytest.raises(ValueError):
        origin.staged_kit(lab.state)
    (lab.state/"qa.json").write_text(json.dumps(dict(item=spec["item"], review=spec["review"], sha256=hashlib.sha256(b"old").hexdigest())))
    assert origin.staged_kit(lab.state) == dict(qa_kits={spec["item"]: b"old"}, qa_review=spec["review"])


def test_devices_of_another_project_are_not_mixed(lab):
    _, answer = lab.register()
    lab.project = "meadow"
    lab.start()
    record = lab.record()
    assert lab.send("register", record=record, key=OTHER) == (404, {"state": "unavailable"})
    assert lab.send("status", device=answer["device"], key=KEY)[0] == 404 and lab.shown()[0]["devices"] == [] and lab.rows() == 1


def test_work_window_accepts_only_an_available_registration(lab):
    _, answer = lab.register()
    window = lab.state/"participant-window"
    window.mkdir()
    plan = dict(review=lab.review["locator"], expires=lab.review["expires"], platform="macos", model="m", effort="medium", kit=lab.pin("macos"),
                generation="6" * 64, input_sha256=None, invite="", project="orchard", installation="i", port=1, peer="", body_bytes=1)
    (window/"plan.json").write_text(json.dumps(plan))
    body = dict(action="request", device_request="7" * 64, proof=proof(challenge="8" * 64), kit=lab.pin("macos"), device=answer["device"], key=KEY)

    def ask(**change):
        r = lab.request("POST", HERE + "setup", json={k: v for k, v in dict(body, **change).items() if v is not None})
        return r.status_code, r.json

    assert ask(key=OTHER)[0] == ask(device="device-x")[0] == ask(key=None)[0] == ask(device=None)[0] == ask(device=["x"])[0] == ask(key=1)[0] == 403
    assert ask(proof=proof(usage="existing-credits"))[0] == 403  # Not the usage chosen at registration.
    lab.send("pause", device=answer["device"], key=KEY)
    assert ask()[0] == 403 and not (window/"request.json").exists()
    lab.send("resume", device=answer["device"], key=KEY)
    assert ask()[1]["state"] == "requested" and ask() == ask()
    saved = (window/"request.json").read_text()
    assert json.loads(saved)["registration"] == dict(device=answer["device"], confirmation=answer["confirmation"]) and KEY not in saved
    devices.revoke(lab.state, answer["device"])
    assert ask()[0] == 403


def test_the_package_works_under_another_name(lab, tmp_path):
    """Two origins in one process, as staging does."""
    shutil.copytree(W/"owner", tmp_path/"elsewhere"/"staged_owner")
    code = ("import sys;sys.path[:0]=%r;import owner.owner_origin,staged_owner.owner_origin as o,staged_owner.devices,staged_owner.relay,staged_owner.enroll;"
            "assert o.staged_kit.__globals__['__package__']=='staged_owner' and not hasattr(sys.modules['owner'],'devices')")
    paths = [*([RUNTIME] if RUNTIME else []), str(tmp_path/"elsewhere"), str(W)]
    r = subprocess.run([sys.executable, "-c", code % paths], capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(bool(RUNTIME), reason="This is that run")
def test_the_same_against_the_package_the_origin_has():
    folders = [os.environ.get("SWM_INSTALLED"), W/"scratch/installed", W.parent/"refs/installed"]
    found = next((str(f) for f in folders if f and os.access(Path(f)/"swarmarium"/"store.py", os.R_OK)), None)
    if not found:
        pytest.skip("Copy refs/installed/swarmarium into scratch/installed to run this")
    r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rs", __file__], cwd=W, capture_output=True, text=True,
                       env=dict(os.environ, SWM_RUNTIME=found), timeout=600)
    assert r.returncode == 0 and " passed" in r.stdout, r.stdout[-4000:]


def test_runtime_under_test():
    root = Path(RUNTIME).resolve() if RUNTIME else W
    assert Path(swarmarium.__file__).resolve().parent == root/"swarmarium"
    assert not RUNTIME or not (root/"swarmarium/text_codex.py").exists()  # Nothing here may need the newer package.


# The participant side, in this process. The browser, cloudflared and Codex are stand-ins. The workspace is the one above.

def part(name):
    """One of the kit's linked modules, shared with the other kit tests in this process."""
    full = "swarmarium." + name
    if full not in sys.modules:
        spec = importlib.util.spec_from_file_location(full, W/"guide"/f"{name}.py")
        sys.modules[full] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        setattr(swarmarium, name, module)
    return sys.modules[full]


if not RUNTIME:
    link, connect, registration = part("participant_link"), part("connect"), part("registration")

CHECK = "import json,sys\nopen('checks','a').write('x')\nprint(json.dumps(dict(state='ready',turns=0,proof=dict(%r,billing=%r[sys.argv[3]]))))\n"
STEPS = ["Step 3 of 5: Signed in", "Step 4 of 5: You agreed", "Step 5 of 5: Codex checked", "Ready. This computer is registered and available."]


class Lost(BaseException):
    """A closed window or a lost computer."""


class Computer:
    def __init__(self, lab, root, monkeypatch, capsys, target):
        self.lab, self.target, self.capsys = lab, target, capsys
        self.root, self.app = root/"private", root/"app"
        root.mkdir()
        private_directory(self.root)
        self.app.mkdir()
        (self.app/"setup.py").write_text(f"{target} 1")
        (self.app/"provision.py").write_text(CHECK % (proof(target), {v: k for k, v in enroll.USAGE.items()}))
        self.sent, self.faults, self.signed, self.typed, self.sleeps = [], [], 0, None, 0
        monkeypatch.setattr(registration, "APP", self.app)
        monkeypatch.setattr(registration, "SYSTEM", target)
        monkeypatch.setattr(registration, "device_name", lambda: "Studio")
        monkeypatch.setattr(registration, "time", SimpleNamespace(sleep=self.sleep))
        monkeypatch.setattr(connect, "interactive", lambda: self.typed is not None)
        monkeypatch.setattr("builtins.input", self.answer)
        monkeypatch.setattr(link, "site", lambda: "https://workspace.invalid/owner")
        monkeypatch.setattr(link, "missing", lambda: None)
        monkeypatch.setattr(link, "sign_in", self.sign_in)
        monkeypatch.setattr(link, "fetch", self.fetch)

    def sleep(self, seconds):
        self.sleeps += 1
        assert self.sleeps < 20

    def answer(self, prompt):
        self.asked = getattr(self, "asked", 0) + 1
        return self.typed

    def sign_in(self):
        self.signed += 1
        return self.signed > 0

    def fetch(self, path, payload, mime):
        message = json.loads(payload)
        fault = self.faults.pop(0) if self.faults else None
        if fault == "before":
            raise link.Disconnected()
        if fault == "die-before":
            raise Lost
        if message["action"] != "offer":
            assert (self.root/"registration/record.json").exists() and (self.root/"registration/key").exists()  # Saved before it is sent.
        self.sent.append(message)
        r = self.lab.request("POST", HERE + path[1:], data=payload, content_type=mime)
        if fault == "after":
            raise link.Disconnected()
        if fault == "die-after":
            raise Lost
        return link.answer(r.status_code, r.data)

    def run(self, action, *options):
        """(exit code, printed lines)"""
        code = registration.main([action, "--root", str(self.root), "--start", "sh Start.command", *options])
        return code, self.capsys.readouterr().out

    def setup(self, usage="included-only"):
        self.run("setup")
        code, out = self.run("setup", "--agree", usage)
        assert code == 0 and [line for line in out.splitlines() if line in STEPS] == STEPS, out
        return out

    def checks(self):
        return len((self.app/"checks").read_text()) if (self.app/"checks").exists() else 0

    def keys(self):
        return {m["key"] for m in self.sent if "key" in m}


@pytest.fixture(params=["macos", "windows"])
def computer(request, lab, tmp_path, monkeypatch, capsys):
    return Computer(lab, tmp_path.resolve()/"p/computer", monkeypatch, capsys, request.param)


@client_only
def test_without_a_terminal_the_person_decides_first(computer):
    c = computer
    code, out = c.run("setup")
    assert code == 0 and "Step 3 of 5: Signed in" in out and "Step 4" not in out and "Ready" not in out
    for fact in ("Studio", "Glass Orchard é", "Registration only. No task runs. Every task offer needs its own approval.", "Codex version, and fingerprints",
                 "sh Start.command setup --agree included-only", "sh Start.command setup --agree existing-credits", connect.day(c.lab.review["expires"])):
        assert fact in out, fact
    # Only the system and the installer were named. Codex was not even opened.
    assert [set(m) for m in c.sent] == [{"action", "platform", "kit"}] and c.checks() == 0 and c.lab.rows() == 0
    assert not (c.root/"registration").exists()
    code, out = c.run("setup", "--agree", "existing-credits")
    assert code == 0 and [line for line in out.splitlines() if line in STEPS] == STEPS
    record = c.sent[-1]["record"]
    assert record["usage"] == "existing-credits" and record["device"] == dict(name="Studio", platform=c.target) and c.checks() == 1
    assert c.lab.shown()[0]["devices"] == [dict(name="Studio", platform=c.target, state="available")]


@client_only
@pytest.mark.parametrize("typed,usage", [("1", "included-only"), ("2", "existing-credits")])
def test_a_terminal_asks_one_question(computer, typed, usage):
    computer.typed = typed
    code, out = computer.run("setup")
    assert code == 0 and computer.asked == 1 and [line for line in out.splitlines() if line in STEPS] == STEPS
    assert computer.sent[-1]["record"]["usage"] == usage


@client_only
@pytest.mark.parametrize("typed", ["", "no", "yes"])
def test_declining_sends_nothing(computer, typed):
    computer.typed = typed
    code, out = computer.run("setup")
    assert code == 0 and "Nothing about you or this computer was sent" in out and [m["action"] for m in computer.sent] == ["offer"]
    assert computer.checks() == 0 and not (computer.root/"registration").exists() and computer.lab.rows() == 0


@client_only
def test_agreement_counts_only_for_the_facts_that_were_shown(computer):
    c = computer
    code, out = c.run("setup", "--agree", "included-only")
    assert code == 1 and "were not shown on this computer before" in out and "Please decide" in out and "Step 4" not in out
    c.lab.data["rows"]["assignments"][c.lab.item]["project"] = "Renamed"
    code, out = c.run("setup", "--agree", "included-only")
    assert code == 1 and "Renamed" in out and c.checks() == 0 and c.lab.rows() == 0
    assert c.run("setup", "--agree", "included-only")[0] == 0 and c.lab.rows() == 1
    # The agreement was used. After a withdrawal the facts are shown again.
    c.run("withdraw")
    assert c.run("setup", "--agree", "included-only")[0] == 1


@client_only
@pytest.mark.parametrize("fault", ["before", "after", "die-before", "die-after"])
def test_an_interruption_continues_the_same_registration(computer, fault):
    c = computer
    c.run("setup")
    c.faults = [None, fault]
    if fault.startswith("die"):
        with pytest.raises(Lost):
            c.run("setup", "--agree", "included-only")
        assert c.lab.rows() == int(fault == "die-after")
        c.lab.start()
        code, out = c.run("setup")  # After a restart nothing is asked and Codex is not checked again.
        assert "Continuing the registration you already agreed to" in out
    else:
        code, out = c.run("setup", "--agree", "included-only")
        assert out.count("No connection to the workspace") == 1 and c.sleeps == 1
    assert code == 0 and STEPS[-1] in out and c.lab.rows() == 1 and len(c.keys()) == 1 and c.checks() == 1
    assert len({json.dumps(m["record"]) for m in c.sent if m["action"] == "register"}) == 1


@client_only
def test_a_crash_while_saving_sends_nothing(computer, monkeypatch):
    c = computer
    c.run("setup")
    with monkeypatch.context() as m:
        m.setattr(registration.os, "replace", lambda *a: (_ for _ in ()).throw(Lost()))
        with pytest.raises(Lost):
            c.run("setup", "--agree", "included-only")
    assert c.lab.rows() == 0 and not (c.root/"registration").exists()
    assert c.run("setup", "--agree", "included-only")[0] == 0
    assert c.lab.rows() == 1 and not (c.root/"registration.new").exists()


@client_only
def test_the_offer_changes_before_the_registration_arrives(computer):
    c = computer
    c.run("setup")
    c.faults = [None, "die-before"]
    with pytest.raises(Lost):
        c.run("setup", "--agree", "included-only")
    c.lab.data["rows"]["assignments"][c.lab.item]["project"] = "Renamed"
    code, out = c.run("setup")
    assert code == 0 and "offer changed" in out and "Renamed" in out and "Please decide" in out and c.lab.rows() == 0
    assert c.run("setup", "--agree", "included-only")[0] == 0 and c.lab.rows() == 1
    assert len(list((c.root/"previous").iterdir())) == 1


@client_only
def test_repeating_setup_never_registers_twice(computer):
    c = computer
    c.setup()
    for options in ((), ("--agree", "included-only"), ("--agree", "existing-credits")):
        code, out = c.run("setup", *options)
        assert code == 0 and out.splitlines()[-1] == STEPS[-1]
    assert "usage choice did not change" in out and c.lab.rows() == 1 and c.checks() == 1


@client_only
def test_nothing_readable_is_left_on_disk(computer):
    c = computer
    c.setup()
    (key,) = c.keys()
    for path in c.root.rglob("*"):
        assert is_private(path), path
        assert not path.is_file() or key.encode() not in path.read_bytes(), path
    code, out = c.run("status")
    assert code == 0 and key not in out and not re.search("[0-9a-f]{32}", out)


@client_only
def test_a_folder_that_others_can_read_registers_nothing(computer):
    c = computer
    expose(c.root)
    for options in ((), ("--agree", "included-only")):
        code, out = c.run("setup", *options)
        assert code == 1 and "current-user-only access" in out
    assert not c.signed and not c.sent and c.checks() == 0 and not list(c.root.iterdir())
    conceal(c.root)
    c.setup()


@client_only
@pytest.mark.parametrize("name", ["registration", "registration/key", "registration/record.json", "registration/answer.json",
                                  "registration/keys", "registration/keys/device.wrap"])
def test_a_registration_that_others_can_read_is_not_used(computer, name):
    c = computer
    c.setup()
    sent = len(c.sent)
    expose(c.root/name)
    for action in ("status", "resume", "setup"):
        code, out = c.run(action)
        assert code == 1 and "current-user-only access" in out, (action, out)
    held = json.loads(c.run("credential")[1])
    assert held["state"] == "held" and "key" not in held and len(c.sent) == sent
    conceal(c.root/name)
    assert c.run("status")[0] == 0 and c.lab.rows() == 1


@client_only
def test_a_linked_registration_is_not_used(computer):
    c = computer
    c.setup()
    sent = len(c.sent)
    os.replace(c.root/"registration", c.root/"elsewhere")
    link_directory(c.root/"registration", c.root/"elsewhere")
    assert not is_private(c.root/"registration")
    assert c.run("status")[0] == c.run("setup")[0] == 1 and len(c.sent) == sent
    assert json.loads(c.run("credential")[1])["state"] == "held"


@client_only
def test_another_project_needs_its_own_decision(computer):
    c = computer
    c.run("setup")
    c.lab.project = "meadow"
    c.lab.start()
    code, out = c.run("setup", "--agree", "included-only")
    assert code == 1 and "meadow" in out and "Nothing was agreed or sent" in out and c.checks() == 0 and c.lab.rows() == 0
    c.lab.project = "orchard"
    c.lab.start()
    c.run("setup")
    assert c.run("setup", "--agree", "existing-credits")[0] == 0 and c.lab.rows() == 1
    c.lab.project = "meadow"  # The registration is for the other project and is neither used nor lost.
    c.lab.start()
    code, out = c.run("status")
    assert code == 1 and "not registering computers right now" in out and c.lab.shown()[0]["devices"] == []
    c.lab.project = "orchard"
    c.lab.start()
    assert c.run("status")[0] == 0 and c.lab.shown()[0]["devices"][0]["state"] == "available"


@client_only
def test_pause_resume_status_and_withdraw(computer):
    c = computer
    c.setup()
    for action, state in (("pause", "paused"), ("status", "paused"), ("setup", "paused"), ("resume", "available"), ("status", "available")):
        code, out = c.run(action)
        assert code == 0 and f"registered and {state}" in out, (action, out)
    code, out = c.run("withdraw")
    assert code == 0 and "no longer registered" in out and not (c.root/"registration").exists() and c.lab.shown()[0]["devices"] == []
    assert c.run("withdraw")[0] == 0 and c.run("status")[0] == c.run("resume")[0] == 1
    c.setup()
    assert len(c.lab.shown()[0]["devices"]) == 1 and len(c.keys()) == 2


@client_only
@pytest.mark.parametrize("action,state", [("pause", "paused"), ("withdraw", "withdrawn")])
def test_an_unreached_stop_counts_here_and_is_sent_by_status(computer, action, state):
    c = computer
    c.setup()
    c.faults = ["before"]
    code, out = c.run(action)
    assert code == 1 and "on this computer" in out and "Run status" in out and connect.wanted(c.root) == action
    held = json.loads(c.run("credential")[1])  # No offer can use this computer meanwhile.
    assert held["state"] == "held" and "key" not in held
    c.faults = ["after"]  # It arrives, but the answer is lost.
    assert c.run("status")[0] == 1 and connect.wanted(c.root) == action
    assert c.run("status")[0] == 0 and connect.wanted(c.root) is None
    assert [d["state"] for d in devices.inventory(c.lab.state, {c.lab.review["locator"]})] == [state]


@client_only
def test_withdrawing_is_final_even_before_it_arrives(computer):
    c = computer
    c.setup()
    c.faults = ["before"]
    c.run("withdraw")
    assert c.run("resume")[0] == 1 and c.run("pause")[0] == 0  # The pause sends the withdrawal.
    assert not (c.root/"registration").exists() and c.lab.shown()[0]["devices"] == []


@client_only
@pytest.mark.parametrize("fault", ["die-before", "die-after"])
def test_withdraw_cancels_a_registration_without_an_answer(computer, fault):
    c = computer
    c.run("setup")
    c.faults = [None, fault]
    with pytest.raises(Lost):
        c.run("setup", "--agree", "included-only")
    assert c.run("pause")[0] == c.run("status")[0] == 1 and connect.wanted(c.root) is None
    code, out = c.run("withdraw")
    assert code == 0 and not (c.root/"registration").exists() and c.lab.shown()[0]["devices"] == []
    assert c.sent[-1]["action"] == "withdraw" and c.lab.rows() == int(fault == "die-after")  # Cancelling never registers.


@client_only
def test_an_ended_registration_makes_room_for_a_new_one(computer):
    c = computer
    c.setup()
    devices.revoke(c.lab.state, devices.inventory(c.lab.state, ())[0]["device"])
    code, out = c.run("status")
    assert code == 1 and "has ended in the workspace" in out and "run setup again" in out
    (kept,) = (c.root/"previous").iterdir()
    assert (kept/"registration/record.json").exists() and not (c.root/"registration").exists()
    c.setup()
    assert [d["state"] for d in devices.inventory(c.lab.state, {c.lab.review["locator"]})] == ["revoked", "available"]


@client_only
def test_an_expired_registration_ends_without_asking(computer, monkeypatch):
    c = computer
    c.setup()
    sent = len(c.sent)
    monkeypatch.setattr(registration, "now", lambda: c.lab.review["expires"])
    code, out = c.run("status")
    assert code == 1 and "Your registration ended on" in out and len(c.sent) == sent


@client_only
def test_plain_reasons(computer):
    c = computer
    c.lab.admin("review-suspend", locator=c.lab.review["locator"])
    code, out = c.run("setup")
    assert code == 1 and "This sign-in is not set up here, or its access has ended. Sign in with the address that was invited." in out
    c.lab.admin("review-enable", locator=c.lab.review["locator"])
    c.lab.packages = {t: c.lab.kit(t, 2) for t in c.lab.packages}
    c.lab.start()
    code, out = c.run("setup")
    assert code == 1 and "Get the current one from the workspace" in out
    c.lab.project = None
    c.lab.start()
    code, out = c.run("setup")
    assert code == 1 and "not registering computers right now" in out
    c.signed = -5
    code, out = c.run("setup")
    assert code == 1 and "sign-in did not finish" in out and "Step 3" not in out


@client_only
def test_a_wrong_confirmation_is_not_accepted(computer, monkeypatch):
    c = computer
    c.run("setup")
    real = link.fetch

    def changed(*args):
        status, data = real(*args)
        answer = json.loads(data)
        if "confirmation" in answer:
            answer["confirmation"] = "0" * 64
        return status, json.dumps(answer).encode()
    monkeypatch.setattr(link, "fetch", changed)
    code, out = c.run("setup", "--agree", "included-only")
    assert code == 1 and "something else than what you agreed to" in out and STEPS[-1] not in out
    assert not (c.root/"registration/answer.json").exists()
    monkeypatch.setattr(link, "fetch", real)
    assert c.run("setup")[0] == 0 and c.lab.rows() == 1


@client_only
def test_two_windows_do_not_overlap(computer):
    c = computer
    c.setup()
    with registration.alone(c.root):
        for action in ("setup", "status", "withdraw"):
            code, out = c.run(action)
            assert code == 1 and "Another Swarmarium window" in out
    assert c.run("status")[0] == 0


@client_only
def test_missing_programs_are_named_and_a_stop_still_counts(computer, monkeypatch):
    c = computer
    c.setup()
    monkeypatch.setattr(link, "missing", lambda: link.TOOL_HELP["cloudflared"])
    code, out = c.run("pause")
    assert code == 1 and "winget install" in out and connect.wanted(c.root) == "pause"


@client_only
def test_credential_is_never_printed_to_a_terminal(computer, monkeypatch):
    c = computer
    c.setup()
    code, out = c.run("credential")
    who = json.loads(out)
    assert who["key"] in c.keys() and who["usage"] == "included-only" and code == 0
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert who["key"] not in c.run("credential")[1]


# The same client as real processes over loopback, on every system. Only sign-in, cloudflared and Codex are stand-ins.

CLIENT = """import http.client, importlib.util, sys
from pathlib import Path
source, app, target, port, token, host, *args = sys.argv[1:]
sys.path.insert(0, source)
import swarmarium
for name in ("participant_link", "connect", "registration"):
    spec = importlib.util.spec_from_file_location("swarmarium." + name, Path(source)/"guide"/(name + ".py"))
    sys.modules[spec.name] = module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    setattr(swarmarium, name, module)
link, registration = swarmarium.participant_link, swarmarium.registration
def fetch(path, payload, mime):
    c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=60)
    try:
        c.request("POST", "/owner/v1/contributor" + path, payload, {"Host": host, "Cf-Access-Jwt-Assertion": token, "Content-Type": mime})
        r = c.getresponse()
        return link.answer(r.status, r.read())
    except OSError:
        raise link.Disconnected from None
link.fetch, link.sign_in, link.missing, link.site = fetch, lambda: True, lambda: None, lambda: "https://workspace.invalid/owner"
registration.APP, registration.SYSTEM, registration.device_name = Path(app), target, lambda: "Studio"
sys.exit(registration.main(args))
"""


@client_only
def test_a_killed_process_continues_after_a_restart(computer, tmp_path):
    from werkzeug.serving import WSGIRequestHandler, make_server
    c, hold, release = computer, threading.Event(), threading.Event()

    class Quiet(WSGIRequestHandler):
        def log(self, *args): pass

    def app(env, start):
        answer = []
        body = list(c.lab.app(env, lambda *a: answer.append(a)))
        if hold.is_set() and c.lab.rows():
            release.wait(60)  # The computer is registered, but its answer is still on the way.
        start(*answer[0])
        return body

    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=Quiet)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = tmp_path/"client.py"
    script.write_text(CLIENT)

    def begin(*args):
        return subprocess.Popen([sys.executable, "-B", str(script), str(W), str(c.app), c.target, str(server.server_port), c.lab.token(c.lab.person),
                                 origin.HOST, *args, "--root", str(c.root)], cwd=tmp_path, env=dict(os.environ, PYTHONUTF8="1"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def run(*args):
        process = begin(*args)
        out = process.communicate(timeout=60)[0].decode("utf8")
        return process.returncode, out

    try:
        code, out = run("setup")
        assert code == 0 and "Please decide" in out and c.lab.rows() == c.checks() == 0, out
        hold.set()
        process = begin("setup", "--agree", "included-only")
        end = time.monotonic() + 60
        while not c.lab.rows() and process.poll() is None and time.monotonic() < end:
            time.sleep(.05)
        assert process.poll() is None and c.lab.rows() == 1
        code, out = run("status")  # A second window, while the first still works.
        assert code == 1 and "Another Swarmarium window" in out, out
        process.kill()
        process.communicate()
        hold.clear()
        release.set()
        assert not (c.root/"registration/answer.json").exists()
        c.lab.start()
        code, out = run("setup")
        assert code == 0 and "Continuing the registration you already agreed to, with included-only" in out and STEPS[-1] in out, out
        assert c.lab.rows() == c.checks() == 1 and all(is_private(path) for path in c.root.rglob("*"))
        code, out = run("withdraw")
        assert code == 0 and "no longer registered" in out and c.lab.shown()[0]["devices"] == [], out
    finally:
        release.set()
        server.shutdown()
        thread.join(5)
        server.server_close()


# The built Mac kit, as a person or Codex runs it: real Start.command, install, processes and origin over loopback.

CLOUDFLARED = """#!%s
import http.client, sys, pathlib
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
with open(here/"calls", "a") as f: f.write(" ".join(args[:4]) + "\\n")
if args == ["--version"]: sys.exit(0)
if args[:2] == ["access", "login"]:
    print("SIGN-IN-OUTPUT")
    sys.exit(0 if (here/"signed-in").exists() else 1)
c = http.client.HTTPConnection("127.0.0.1", int((here/"port").read_text()), timeout=20)
try:
    c.request("POST", "/" + args[2].split("/", 3)[3], sys.stdin.buffer.read(),
              {"Host": "%s", "Cf-Access-Jwt-Assertion": (here/"token").read_text(), "Content-Type": args[args.index("-H") + 1].split(": ")[1]})
    r = c.getresponse()
except OSError: sys.exit(7)
sys.stdout.buffer.write(r.read() + b"\\n" + str(r.status).encode())
"""
CODEX = """#include <stdio.h>
#include <string.h>
#include <unistd.h>
int main(int c, char **v) { if (c > 2 && !strcmp(v[2], "generate-json-schema")) return execl("%(python)s", "python", "%(schema)s", v[c-1], (char*)0);
 return execl("%(python)s", "python", "-B", "%(peer)s", (char*)0); }
"""
SCHEMA = """import json, pathlib, sys
fields = dict(ThreadStartParams="isolatedDynamicTools dynamicTools selectedCapabilityRoots environments allowProviderModelFallback runtimeWorkspaceRoots ephemeral",
              ThreadStartResponse="isolatedDynamicTools instructionSources runtimeWorkspaceRoots reasoningEffort",
              TurnStartParams="clientUserMessageId effort environments model serviceTierForTurn")
out = pathlib.Path(sys.argv[1])/"v2"; out.mkdir(parents=True)
for name, text in fields.items(): (out/(name + ".json")).write_text(json.dumps(dict(properties=dict.fromkeys(text.split(), {}))))
"""


@pytest.fixture
def mac(tmp_path, monkeypatch):
    if RUNTIME or sys.platform != "darwin" or not shutil.which("cc"):
        pytest.skip("Needs macOS and a C compiler")
    if not (os.environ.get("SWARMARIUM_KIT_SITE") and os.environ.get("SWARMARIUM_KIT_WHEELHOUSE")):
        pytest.skip("Name a site file and wheelhouse. See docs/guided-setup.md.")
    from werkzeug.serving import WSGIRequestHandler, make_server
    root = tmp_path.resolve()
    spec = importlib.util.spec_from_file_location("registration_build", W/"guide/build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    build.build(root/"dist")
    (root/"workspace").mkdir()
    lab = Lab(root/"workspace", monkeypatch, packages={t: (root/f"dist/swarmarium-{t}.zip").read_bytes() for t in ("macos", "windows")})
    kit, tools = root/"Down loads"/"kit", root/"bin"
    with zipfile.ZipFile(io.BytesIO(lab.request("GET", HERE + "kit-macos").data)) as z:
        z.extractall(kit)
    tools.mkdir()
    # The test peer, with the desktop system it stands for.
    shutil.copytree(W/"swarmarium", root/"peer/swarmarium", ignore=shutil.ignore_patterns("__pycache__"))
    (root/"peer/tests").mkdir()
    peer = root/"peer/tests/text_peer.py"
    peer.write_text((W/"tests/text_peer.py").read_text().replace('"platformOs": "linux"', '"platformOs": "macos"'))
    text = peer.read_text()
    assert 'cwd="/empty"' in text
    peer.write_text(text.replace('cwd="/empty"', "cwd=str(Path.cwd())").replace('open("methods", "a"', f'open({str(root/"methods")!r}, "a"'))
    (root/"schema.py").write_text(SCHEMA)
    (root/"codex.c").write_text(CODEX % dict(python=sys.executable, schema=root/"schema.py", peer=peer))
    subprocess.run(["cc", "-o", str(tools/"codex"), str(root/"codex.c")], check=True, capture_output=True)
    (tools/"cloudflared").write_text(CLOUDFLARED % (sys.executable, origin.HOST))
    (tools/"cloudflared").chmod(0o700)
    (tools/"signed-in").touch()

    c = SimpleNamespace(lab=lab, root=root, parent=root/"private files", base=root/"private files/Swarmarium Contributor", swallow=False)
    c.parent.mkdir()

    class Quiet(WSGIRequestHandler):
        def log(self, *args): pass

    def app(env, start):
        """The network can lose an answer after the workspace has registered the computer."""
        answer = []
        body = list(lab.app(env, lambda *a: answer.append(a)))
        if c.swallow and lab.rows():
            answer, body = [("502 Bad Gateway", [("Content-Type", "text/html")])], [b"<html>"]
        start(*answer[0])
        return body

    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=Quiet)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (tools/"token").write_text(lab.token(lab.person))
    c.online = lambda yes=True: (tools/"port").write_text(str(server.server_port if yes else 1))
    c.online()

    def begin(*args, **streams):
        return subprocess.Popen(["/bin/sh", str(kit/"Start.command"), "--parent", str(c.parent), *args], cwd=root, start_new_session=True,
                                env={"PATH": f"{tools}:{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(root), "TMPDIR": str(root)},
                                **dict(dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT), **streams))

    def start(*args):
        process = begin(*args)
        out = process.communicate(timeout=300)[0].decode("utf8")
        c.seen += out
        return process.returncode, out
    c.begin, c.start, c.seen, c.tools = begin, start, "", tools
    yield c
    server.shutdown()
    thread.join(5)


def test_the_built_mac_kit_registers_over_loopback(mac):
    code, out = mac.start("setup")
    lines = out.splitlines()
    assert code == 0 and lines[0] == "Step 1 of 5: Installer verified", out
    assert lines.index("Step 2 of 5: Installed") < lines.index(STEPS[0]) and "Glass Orchard \u00e9" in out
    assert f"  sh Start.command --parent '{mac.parent}' setup --agree included-only" in lines
    assert not (mac.root/"methods").exists() and mac.lab.rows() == 0  # Codex was not opened before the person agreed.

    mac.swallow = True  # The workspace registers the computer, but no answer comes back. Then the window is closed.
    process = mac.begin("setup", "--agree", "included-only")
    end = time.monotonic() + 120
    while not mac.lab.rows() and time.monotonic() < end:
        time.sleep(.1)
    os.killpg(process.pid, 9)
    process.communicate()
    mac.swallow = False
    mac.lab.start()
    code, out = mac.start("setup")
    assert code == 0 and "Continuing the registration" in out and out.splitlines()[-1] == STEPS[-1], out
    assert mac.lab.rows() == 1 and mac.lab.shown()[0]["devices"][0]["state"] == "available"
    used = (mac.root/"methods").read_text().splitlines()
    assert used.count("thread/start") == 1 and "turn/start" not in used  # One check and no task.

    mac.online(False)
    code, out = mac.start("pause")
    assert code == 1 and "Paused on this computer." in out and mac.lab.shown()[0]["devices"][0]["state"] == "available"
    mac.online()
    for action, state in (("status", "paused"), ("resume", "available")):
        code, out = mac.start(action)
        assert code == 0 and f"registered and {state}" in out and mac.lab.shown()[0]["devices"][0]["state"] == state, out
    code, out = mac.start("work")
    assert code == 1 and "terminal window" in out
    (mac.tools/"signed-in").unlink()
    assert mac.start("status")[0] == 1
    (mac.tools/"signed-in").touch()
    code, out = mac.start("withdraw")
    assert code == 0 and "no longer registered" in out and mac.lab.shown()[0]["devices"] == []
    assert "SIGN-IN-OUTPUT" not in mac.seen and not re.search("[0-9a-f]{40}|receipt|request number|on a call", mac.seen)
    assert "access login --quiet --auto-close" in (mac.tools/"calls").read_text()


def test_the_built_mac_kit_in_a_terminal(mac):
    import pty
    try:
        for end in pty.openpty():
            os.close(end)
    except OSError:
        pytest.skip("No terminal available here")

    def talk(answers):
        """Answer each prompt as it appears, then collect the rest. Fails when it ends or waits without asking."""
        ours, theirs = pty.openpty()  # A new window each time.
        process, out, answers = mac.begin(stdin=theirs, stdout=theirs, stderr=theirs), "", list(answers)
        quiet = 0
        while quiet < 200:
            ended = process.poll() is not None
            more = os.read(ours, 4096).decode("utf8", "replace") if select.select([ours], [], [], .3)[0] else ""
            out, quiet = out + more, 0 if more else quiet + 1
            if answers and answers[0][0] in out:
                os.write(ours, answers.pop(0)[1].encode() + b"\n")
            elif ended and not more:
                break
        os.close(ours)
        os.close(theirs)
        assert process.poll() is not None and not answers, (process.poll(), answers, out)
        return process.returncode, out

    code, out = talk([("Enter to cancel: ", "2")])
    assert code == 0 and STEPS[-1] in out and out.count("Enter to cancel") == 1, out
    assert devices.inventory(mac.lab.state, ())[0]["usage"] == "existing-credits"
    code, out = talk([("Enter exits. ", "work")])  # The same double-click later.
    assert code == 0 and "There is no offer for this computer right now" in out and "Step 1" not in out, out
    code, out = talk([("Enter exits. ", "")])
    assert code == 0 and mac.lab.rows() == 1
