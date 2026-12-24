"""Regressions for removed checkpoint, hint listener and hosted review restrictions (18, 19, 29)."""

import copy
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import sqlite3
import sys
from threading import Thread
from uuid import uuid4

import pytest

from swarmarium import activation as wake, codex_activation as codex, workspace
from swarmarium.client import SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import ValidationError
from swarmarium.store import SqliteStore
from tests.conftest import run_cli_json
from tests.test_activation import rig  # noqa: F401
from tests.test_live_coordination import live, priority  # noqa: F401
from tests.test_checkpoints import PROGRESS


# Finding 18

def project(root):
    files = {f"src/part{i % 7}/file {i}.bin": bytes([i % 256]) * (i * 40) for i in range(1, 200)}
    files |= {"map.md": b"# Map\r\n", "empty": b"", "big.bin": bytes(range(256)) * 16384}
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    assert len(files) > 128 and sum(map(len, files.values())) > 4 * 1024 * 1024
    return files


def restored(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_large_checkpoint_restores_identical_bytes(tmp_path):
    files = project(tmp_path / "source")
    manifest = workspace.build_manifest(tmp_path / "source", "map.md", list(files), PROGRESS)
    workspace.restore_manifest(json.loads(json.dumps(manifest)), tmp_path / "out")
    assert restored(tmp_path / "out") == files


def test_large_checkpoint_through_real_http_and_cli(tmp_path):
    files = project(tmp_path / "source")
    (tmp_path / "progress.json").write_text(json.dumps(PROGRESS), encoding="utf-8")
    with SqliteStore(tmp_path / "authority.db") as store:
        tokens = {a["actor_id"]: a["token"] for a in store.seed_default_test_actors()}
        with create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                clients = {k: SwarmariumClient(server.base_url, v) for k, v in tokens.items()}
                oid = clients["creator-1"].create_work_order("Large state")["work_order"]["work_order_id"]
                clients["worker-a"].claim_work_order(oid, 1)
                env = {"SWARMARIUM_URL": server.base_url, "SWARMARIUM_TOKEN": tokens["worker-a"]}
                picked = [arg for name in files for arg in ("--file", name)]
                run_cli_json(["checkpoint", oid, "--expected-version", "2", "--fence-token", "1",
                              "--idempotency-key", "large", "--root", str(tmp_path / "source"),
                              "--entrypoint", "map.md", "--progress-file", str(tmp_path / "progress.json"), *picked], env=env)
                run_cli_json(["recover", oid, "--output", str(tmp_path / "out")], env=env)
            finally:
                server.shutdown()
                thread.join(3)
    assert restored(tmp_path / "out") == files


def test_storage_ceiling_is_explained_before_content_is_read(tmp_path, monkeypatch):
    with sqlite3.connect(":memory:") as db:
        assert workspace.MAX_MANIFEST_BYTES < db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
    (tmp_path / "map").write_bytes(b"")
    with (tmp_path / "huge").open("wb") as f:
        f.truncate(workspace.MAX_MANIFEST_BYTES)  # Sparse
    with pytest.raises(ValidationError, match="Split them"):
        workspace.build_manifest(tmp_path, "map", ["huge"], PROGRESS)
    manifest = workspace.build_manifest(tmp_path, "map", [], PROGRESS)
    monkeypatch.setattr(workspace, "MAX_MANIFEST_BYTES", 100)
    with pytest.raises(ValidationError, match="Split them"):
        workspace.validate_manifest(manifest)


# Finding 19

def finish(r):
    r.d.activity = "completed"
    assert r.run() == "activity_seen"
    r.p.clock.advance(31000)


def test_no_lifetime_cap_unless_the_owner_sets_one(rig):  # noqa: F811
    r = rig
    del r.cfg["max_hints"]
    r.update()
    for i in range(6):
        r.inbox()
        assert r.run() == "queued"
        r.inbox()
        finish(r)
        assert r.run() == "queued"
        finish(r)
    assert r.d.calls == 12
    r.inbox()
    r.update(max_hints=12)
    assert r.run() == "lifetime_cap"
    r.update(max_hints=13)
    assert r.run() == "queued"
    for bad in (0, None, True, "3"):
        r.update(max_hints=bad)
        with pytest.raises(codex.Hold, match="invalid_registration"):
            r.run()


def test_old_journal_survives_a_registration_change_without_resend(rig):  # noqa: F811
    r = rig
    r.inbox()
    assert r.run() == "queued"
    old = hashlib.sha256(json.dumps(r.cfg, sort_keys=True).encode()).hexdigest()
    with closing(sqlite3.connect(r.root / "activation.sqlite3")) as db, db:
        db.execute("UPDATE attempts SET binding=?", (old,))
    r.update(events=["review"], max_hints=9)
    finish(r)
    assert r.run() == "idle" and r.d.calls == 1
    r.inbox()
    assert r.run() == "queued" and r.d.calls == 2


def test_unconfirmed_send_holds_its_thread_only_and_is_never_resent(rig, monkeypatch):  # noqa: F811
    r = rig
    first = r.inbox()
    with monkeypatch.context() as m:
        m.setattr(r.d, "dispatch", lambda: (_ for _ in ()).throw(TimeoutError()))
        with pytest.raises(codex.Hold, match="reply_unknown"):
            r.run()
    uncertain = r.entries()[0]
    r.p.clock.advance(31000)
    r.update(expires_at_ms=r.cfg["expires_at_ms"] + 1)
    assert r.run() == "held_for_reconciliation"
    second = str(uuid4())
    r.update(target=r.cfg["target"] | {"thread": second})
    assert r.run() == "idle" and r.d.calls == 0
    later = r.inbox()
    assert r.run() == "queued"
    assert [s["order"] for s in r.entries("signals")] == [first, later]
    assert r.entries()[1]["target"]["thread"] == second
    r.p.clock.advance(31000)
    r.update(target=r.cfg["target"] | {"thread": r.thread})
    r.inbox()
    assert r.run() == "held_for_reconciliation" and r.d.calls == 1
    kept = r.entries()[0]
    assert (kept["writer"], kept["delivery"]) == (uncertain["writer"], uncertain["delivery"]) == ("unknown", "uncertain")


def test_other_scope_history_is_not_mixed(rig):  # noqa: F811
    r = rig
    r.inbox()
    assert r.run() == "queued"
    with closing(sqlite3.connect(r.root / "activation.sqlite3")) as db, db:
        db.execute("UPDATE attempts SET binding='scope:other'")
        db.execute("UPDATE signals SET details=json_set(details,'$.order','wo-elsewhere')")
    assert r.run() == "queued" and r.d.calls == 2


def test_newer_attempt_in_another_scope_does_not_hold_this_one(live, monkeypatch):  # noqa: F811
    r = live
    r.d.state = "idle"
    assert r.run() == "queued"
    with closing(sqlite3.connect(r.root / "activation.sqlite3")) as db, db:
        db.execute("INSERT INTO attempts SELECT 'foreign','scope:other',started+1,"
                   "json_set(details,'$.id','foreign') FROM attempts")
    r.p.clock.advance(31000)
    priority(r, "high")
    r.d.state = "active"
    monkeypatch.setattr(r.d, "reconcile", lambda a: a.update(turn_id="current", activity="inProgress"))
    assert r.run() == "steered"


@pytest.mark.parametrize("activity", ["failed", "interrupted"])
def test_accepted_turn_that_ended_badly_frees_the_thread(rig, activity):  # noqa: F811
    r = rig
    r.inbox()
    assert r.run() == "queued"
    r.d.activity = activity
    r.p.clock.advance(31000)
    assert r.run() == "activity_seen"
    assert r.run() == "idle" and r.d.calls == 1
    assert r.entries()[0]["activity"] == activity
    r.inbox()
    assert r.run() == "queued" and r.d.calls == 2


class Window(codex.Codex):
    """The real reconcile and prepare over a simulated thread."""
    def __init__(self, state, turns, queue=()):
        self.view = ({"status": {"type": state}, "canAcceptDirectInput": True}, list(queue), turns)

    def inspect(self):
        return self.view


def turn(name):
    return dict(id=name, status="completed",
                items=[dict(type="userMessage", content=[{"text": "Typed by the owner"}])])


@pytest.mark.parametrize("seen_running", [False, True])
def test_accepted_turn_outside_the_window_needs_an_idle_thread(rig, monkeypatch, seen_running):  # noqa: F811
    r = rig
    r.inbox()
    assert r.run() == "queued"
    r.p.clock.advance(31000)
    if seen_running:
        r.d.activity = "inProgress"
        r.run()
    later = [turn("later-2"), turn("later-1")]
    for view in (Window("active", later), Window("notLoaded", later), Window("idle", later, [{"id": "waiting"}]),
                 Window("idle", [turn("prior"), turn("older")])):
        with monkeypatch.context() as m:
            m.setattr(r.d, "reconcile", view.reconcile)
            m.setattr(r.d, "prepare", view.prepare)
            r.run()
            assert r.entries()[0].get("activity") != "unobserved" and not wake.settled(r.entries()[0])
    view = Window("idle", later)
    monkeypatch.setattr(r.d, "reconcile", view.reconcile)
    monkeypatch.setattr(r.d, "prepare", view.prepare)
    assert r.run() == "activity_seen"
    assert r.entries()[0]["activity"] == "unobserved"
    assert r.run() == "idle" and r.d.calls == 1
    r.inbox()
    assert r.run() == "queued" and r.d.calls == 2


def test_unconfirmed_delivery_outside_the_window_still_holds(rig, monkeypatch):  # noqa: F811
    r = rig
    r.inbox()
    lost = dict(writer="exited", delivery="uncertain", queue_id=None, resume="unconfirmed", exit_code=1)
    with monkeypatch.context() as m:
        m.setattr(r.d, "dispatch", lambda: lost)
        assert r.run() == "held"
    r.p.clock.advance(31000)
    r.inbox()
    view = Window("idle", [turn("later-2"), turn("later-1")])
    monkeypatch.setattr(r.d, "reconcile", view.reconcile)
    monkeypatch.setattr(r.d, "prepare", view.prepare)
    assert r.run() == r.run() == "held_for_reconciliation"
    r.d.activity = "failed"
    monkeypatch.setattr(r.d, "reconcile", lambda a: a.update(turn_id="new", activity="failed"))
    assert r.run() == "held_for_reconciliation"
    assert len(r.entries()) == 1 and r.entries()[0]["delivery"] == "uncertain" and r.d.calls == 0


def test_running_listener_waits_for_a_valid_registration(rig, monkeypatch, capsys):  # noqa: F811
    r = rig
    r.inbox()
    cap = r.cfg["max_hints"]
    r.update(max_hints=0)
    monkeypatch.setattr(sys, "argv", ["activation", str(r.root), "--seconds", "60"])
    times = iter(range(1000))
    monkeypatch.setattr(wake.time, "monotonic", lambda: next(times))

    def sleep(_):
        if r.cfg["max_hints"]:
            r.update(enabled=False)
        else:
            r.update(max_hints=cap)
    monkeypatch.setattr(wake.time, "sleep", sleep)
    wake.main()
    states = [json.loads(line)["state"] for line in capsys.readouterr().out.splitlines()]
    assert states == ["invalid_registration", "queued", "disabled"]


# Finding 29. The database call is simulated in memory. No SpacetimeDB module is available here.

pytest.importorskip("jwt", minversion="2.15.1")
pytest.importorskip("waitress")
from werkzeug.test import Client  # noqa: E402

from owner import owner_origin as origin, owner_store as hosted  # noqa: E402


class Hosted:
    def __init__(self, root, monkeypatch):
        self.path = root / "state" / "spacetime.json"
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text("{}")
        self.path.chmod(0o600)
        self.state = dict(version=1, audit=[], rows=dict(owner={}, review={}, sessions={}, assignments={}))
        self.outage = set()
        monkeypatch.setattr(hosted, "call", self.call)
        self.owner = self.person("owner")
        hosted.initialize(self.path, self.owner)
        self.admin("enable")
        for name in origin.FILES:
            (root / name).write_text(name)
        self.root = root
        monkeypatch.setattr(origin, "authenticate", self.authenticate)

    def call(self, config, op, data=None):
        if op == "read":
            return json.loads(json.dumps(dict(self.state, audit=[])))
        assert op == "commit" and data["version"] == self.state["version"]
        self.state["version"] += 1
        self.state["audit"] += data["audit"]
        for table, edits in json.loads(json.dumps(data["changes"])).items():
            for key, row in edits.items():
                if row is None:
                    del self.state["rows"][table][key]
                else:
                    self.state["rows"][table][key] = row

    def person(self, name, team="synthetic"):
        return hosted.Identity(f"https://{team}.cloudflareaccess.com", "a" * 64, name + "@example.invalid", str(uuid4()))

    def authenticate(self, identity, keys, token):
        # Signature checks are covered in test_owner_origin. Keep the exact identity match.
        if identity.issuer in self.outage:
            raise origin.jwt.PyJWKClientConnectionError("synthetic")
        return hosted.now_ms() + 1_800_000 if token == identity.subject else None

    def admin(self, action, **data):
        return hosted.administer(self.path, action, data)

    def add(self, name):
        return self.admin("add", project=name, brief="Brief", criterion="Question")["locator"]

    def stage(self, person, item, seconds=600):
        ref = self.admin("review-stage", identity=vars(person), locator=item, seconds=seconds)
        self.admin("review-enable", locator=ref["locator"])
        return ref

    def app(self, **options):
        return origin.application(self.path, self.root, keys=self, **options)

    def login(self, person, app=None):
        client = Client(app or self.app())
        binding = {}

        def send(op, **body):
            reply = client.post("/owner/v1/" + op, json=body, base_url=origin.ORIGIN,
                                headers={"Origin": origin.ORIGIN, "Cf-Access-Jwt-Assertion": person.subject, **binding},
                                environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
            if op == "start" and reply.status_code == 200:
                binding["X-Personal-Binding"] = reply.json["binding"]
            return reply.status_code, reply.json
        send.started = send("start")
        return send


def feedback(ref, text):
    return dict(locator=ref["locator"], version=ref["version"], action="feedback", text=text)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return Hosted(tmp_path, monkeypatch)


def test_reviewers_are_independent(lab, monkeypatch):
    e = lab
    one, two = e.add("One"), e.add("Two")
    a, b, c = (e.person(n) for n in "abc")
    ra, rb, rc = e.stage(a, one), e.stage(b, one, 60), e.stage(c, two)
    assert ra["version"] == rb["version"] == rc["version"] == 1
    sa, sb, sc = e.login(a), e.login(b), e.login(c)
    for send, ref, name in ((sa, ra, "One"), (sb, rb, "One"), (sc, rc, "Two")):
        (row,) = send("view")[1]["assignments"]
        assert (row["project"], row["locator"], row["expires"]) == (name, ref["locator"], ref["expires"])
        assert row["response"] is None and "responses" not in row
    assert sa("respond", **feedback(rb, "x"))[0] == 404 and sa("view", locator=rc["locator"])[0] == 404
    assert sa("respond", **feedback(ra, "From A")) == (200, {"state": "recorded"})
    assert sa("respond", **feedback(ra, "From A")) == (200, {"state": "recorded"})
    assert sa("respond", **feedback(ra, "Changed")) == (409, {"state": "duplicate"})
    assert sum(x["event"] == "feedback" for x in e.state["audit"]) == 1
    seen = json.dumps(sb("view"))
    assert "From A" not in seen and a.email not in seen and ra["locator"] not in seen
    assert sb("respond", **feedback(rb, "From B"))[0] == 200
    rows = e.login(e.owner)("view")[1]["assignments"]
    assert rows[0]["responses"] == [dict(reviewer=a.email, version=1, text="From A"),
                                    dict(reviewer=b.email, version=1, text="From B")]
    assert rows[0]["response"] is None and "responses" not in rows[1]

    e.admin("review-suspend", locator=ra["locator"])
    assert sa("view")[0] == 403 and sb("view")[0] == sc("view")[0] == 200
    e.admin("review-enable", locator=ra["locator"])
    assert sa("view")[0] == 401 and sb("view")[0] == 200
    real = hosted.now_ms
    with monkeypatch.context() as m:
        m.setattr(hosted, "now_ms", lambda: rb["expires"])
        m.setattr(origin, "now_ms", lambda: rb["expires"])
        assert sb("view")[0] == 403 and sc("view")[0] == 200
    assert hosted.now_ms is real
    e.admin("review-revoke", locator=rc["locator"])
    # The simulated later clock retired B's session. The review itself is still live.
    sb = e.login(b)
    assert sc("view")[0] == 403 and sb("view")[0] == 200
    status = {r["locator"]: r for r in e.admin("review-status")["reviews"]}
    assert set(status) == {ra["locator"], rb["locator"]} and all(r["active"] and r["responded"] for r in status.values())
    e.admin("remove", locator=one)
    assert sa("view")[0] == sb("view")[0] == 403
    assert not [r for r in e.state["rows"]["review"].values() if r["item"] == one]
    assert not [s for s in e.state["rows"]["sessions"].values() if s["owner"].startswith("review:")]


def test_identity_is_unambiguous_and_issuer_outage_is_contained(lab):
    e = lab
    one, two = e.add("One"), e.add("Two")
    a, b = e.person("a", "first"), e.person("b", "second")
    ra = e.stage(a, one)
    for person in (a, replace(a, subject=str(uuid4()), email="A@example.invalid"),
                   replace(e.owner, subject=str(uuid4()))):
        with pytest.raises(ValueError):
            e.stage(person, two)
    e.stage(b, two)
    e.outage.add(a.issuer)
    sb = e.login(b)
    assert sb.started[0] == 200 and e.login(a).started[0] == 503
    e.outage.clear()
    e.admin("review-revoke", locator=ra["locator"])
    assert e.stage(a, two)["version"] == 1 and sb("view")[0] == 200


def test_exact_old_state_loads_unchanged_then_accepts_more_reviewers(lab):
    e = lab
    one, two = e.add("One"), e.add("Two")
    a, b, c = (e.person(n) for n in "abc")
    # The exact single-mapping shape: rows keyed by item, one live and one retired.
    live = dict(item=one, version=3, feedback="Kept", locator="1" * 32, expires=hosted.now_ms() + 600_000,
                enabled=1, **vars(a))
    retired = dict(item=two, version=2, feedback="Earlier", locator=None, expires=None, enabled=0,
                   issuer=None, audience=None, email=None, subject=None)
    old = {one: live, two: retired}
    e.state["rows"]["review"] = copy.deepcopy(old)
    owner, sa = e.login(e.owner), e.login(a)
    assert [r["response"]["text"] for r in owner("view")[1]["assignments"]] == ["Kept", "Earlier"]
    assert sa("respond", **feedback(live, "Kept"))[0] == 200 and sa("respond", **feedback(live, "New"))[0] == 409
    assert e.state["rows"]["review"] == old
    rb, rc = e.stage(b, one), e.stage(c, two)
    assert (rb["version"], rc["version"]) == (1, 3)
    assert {k: e.state["rows"]["review"][k] for k in old} == old and len(e.state["rows"]["review"]) == 4
    assert e.login(b)("respond", **feedback(rb, "Second"))[0] == 200 and sa("view")[0] == 200
    rows = owner("view")[1]["assignments"]
    assert [r["text"] for r in rows[0]["responses"]] == ["Kept", "Second"]
    assert rows[1]["responses"] == [dict(reviewer="Former reviewer", version=2, text="Earlier"),
                                    dict(reviewer=c.email, version=3, text=None)]


def test_setup_kit_applies_only_to_its_own_item(lab):
    e = lab
    one, two = e.add("One"), e.add("Two")
    a, b = e.person("a"), e.person("b")
    e.stage(a, one)
    e.stage(b, two)
    app = e.app(qa_kits={one: dict(macos=b"m", windows=b"w")})
    sa, sb = e.login(a, app), e.login(b, app)
    assert sa("view")[1]["assignments"][0]["actions"] == ["setup"]
    assert sb("view")[1]["assignments"][0]["actions"] == ["feedback"]
    assert sa("qa-setup")[0] == 200 and sb("qa-setup")[0] == 404


def test_local_owner_store_accepts_only_an_identical_resubmission(tmp_path):
    from swarmarium import owner_store as local

    path = tmp_path / "new" / "owner.sqlite"
    owner = local.Identity("https://synthetic.cloudflareaccess.com", "a" * 64, "o@example.invalid", str(uuid4()))
    local.initialize(path, owner)
    local.administer(path, "enable", {})
    item = local.administer(path, "add", dict(project="P", brief="B", criterion="C"))["locator"]
    person = vars(replace(owner, email="r@example.invalid", subject=str(uuid4())))
    ref = local.administer(path, "review-stage", dict(identity=person, locator=item, seconds=60))
    local.administer(path, "review-enable", dict(locator=ref["locator"]))
    with local.transaction(path) as db:
        account = local.owner(db)[1]
        review = local.active_review(db, account)
        _, body, token = local.session(db, account, "start", {}, "", "", ref["expires"], review)

        def send(text):
            return local.session(db, account, "respond", feedback(ref, text), token, body["binding"],
                                 ref["expires"], review)[:2]
        assert send("Same") == send("Same") == (200, {"state": "recorded"})
        assert send("Other") == (409, {"state": "duplicate"})
