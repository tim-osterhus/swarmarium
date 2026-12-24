"""Installed listener regressions. Real SQLite stores, gateway and participant; scripted Codex threads and reviewer."""
import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parents[1] / "checks"
spec = importlib.util.spec_from_file_location("pickup_lab", CHECKS / "test.py")
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)
l, q, owner, display, creator_mcp, targets, routes = kit.l, kit.q, kit.owner, kit.display, kit.creator_mcp, kit.targets, kit.routes


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(l, "GRACE_MS", 0)
    root = tmp_path / "owned"
    root.mkdir(mode=0o700)
    with kit.lab(root) as x:
        yield x


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, (l.NOTES, l.PROJECTS)
        time.sleep(0.05)


def approve(x, oid):
    x.tick()
    x.decide(oid)
    x.tick()
    assert x.status(oid)["status"] == "APPROVED"


def uncertain(x, fault="lost"):
    """A was sent, then its connection was lost."""
    a = x.add("Core: A")
    x.threads["core"].fault = fault
    x.tick()
    x.threads["core"].fault = None
    assert x.sent("core") == 1 and l.NOTES[a]["phase"] == "uncertain"
    return a


def test_uncertain_a_never_resent_b_completes_rotation_then_reconcile_and_review(lab):
    a = uncertain(lab)
    lab.threads["core"].reachable = False
    b = lab.add("Mac Build: B")
    lab.tick()
    lab.tick()
    assert lab.sent("mac") == 1 and lab.units(a) == (0, 1)
    approve(lab, b)
    # Unrelated renewal is not held back by the uncertain attempt.
    assert owner.maintain("alpha", 90000000) == "renewed"
    assert owner.inbox("alpha").get("left_behind") is None
    assert lab.status(a)["status"] == "CLAIMED" and "never sent again" in display.pickup("alpha", a)
    with pytest.raises(l.Refused, match="not reachable"):
        l.reconcile_command(l.find(a))
    lab.threads["core"].reachable = True
    with pytest.raises(l.Refused, match="still running"):
        l.reconcile_command(l.find(a))
    lab.threads["core"].finish()
    assert "Recorded" in l.reconcile_command(l.find(a))
    assert l.reconcile_command(l.find(a)) == "Already recorded."
    approve(lab, a)
    assert (lab.units(a), lab.units(b)) == ((1, 0), (1, 0))
    assert lab.sent("core") == lab.sent("mac") == 1


def test_uncertain_without_trace_stays_visible(lab):
    a = uncertain(lab, "vanish")
    b = lab.add("Core: B")
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 2  # A once, B once, on the same thread.
    with pytest.raises(l.Refused, match="does not show"):
        l.reconcile_command(l.find(a))
    approve(lab, b)
    assert l.NOTES[a]["phase"] == "uncertain" and lab.units(a) == (0, 1)


def test_automatic_readback_after_a_short_drop(lab):
    a = uncertain(lab)
    lab.threads["core"].finish()
    lab.tick()
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)
    approve(lab, a)


def test_stopped_by_tim_is_not_retired_as_a_replacement(lab):
    a = lab.add("Core: A")
    lab.threads["core"].gate.clear()
    worker = threading.Thread(target=lab.tick)
    worker.start()
    until(lambda: lab.sent("core") == 1)
    (q.STATE / "PAUSE").touch()
    worker.join(20)
    j = l.find(a)
    assert j.get("released.json")["replaced"] is False
    lab.threads["core"].finish()
    (q.STATE / "PAUSE").unlink()
    with pytest.raises(l.Refused, match="kept privately"):
        l.reconcile_command(l.find(a))
    assert j.has("recovered.json") and lab.units(a) == (0, 1)
    for _ in range(2):
        lab.tick()
    assert lab.sent("core") == 1


def test_creator_cancel_blocks_recovery(lab):
    a = uncertain(lab)
    with q.opened("alpha") as (d, s, i):
        launch = l.find(a).evidence(s)[1]["launch_id"]
    q.call("alpha", "cancel_launch", dict(launch_id=launch, idempotency_key="stop"))
    lab.threads["core"].finish()
    with pytest.raises(l.Refused, match="kept privately"):
        l.reconcile_command(l.find(a))
    assert l.find(a).get("released.json")["replaced"] is False


def test_order_created_during_work_survives_rotation(lab):
    a = lab.add("Core: A")
    lab.threads["core"].gate.clear()
    l.tick()
    until(lambda: lab.sent("core") == 1)
    b = lab.add("Core: B")
    unrouted = lab.add("No thread here")
    # A truly live launch defers renewal and keeps its access.
    assert owner.maintain("alpha", 90000000) == "deferred"
    lab.threads["core"].gate.set()
    l.LANES["alpha"].join(20)
    assert owner.maintain("alpha", 90000000) == "renewed"
    lab.tick()
    approve(lab, a)
    lab.tick()
    approve(lab, b)
    assert lab.sent("core") == 2 and lab.status(unrouted)["status"] == "OPEN"


def test_withdrawn_or_replaced_access_is_not_inherited(lab):
    a, b = lab.add("Core: A"), lab.add("Core: B")
    with q.opened("alpha", owner=True) as (d, s, i):
        w = l.scan(d, s, l.config(), "alpha", bind=True)
        assert len(w) == 2
        pin = q.bindings(d)[a]
        l.creator_access.withdraw(s, work_order_id=a, grant_id=pin["grant_id"], expected_generation=pin["generation"])
        owner.save_pins(d, [v for k, v in q.bindings(d).items() if k != a])
    c = lab.add("Core: C")
    with q.opened("alpha", owner=True) as (d, s, i), s._transaction(write=True) as db:
        # C came from other access than the one being renewed.
        old = db.execute("SELECT grant_id FROM scoped_grants LIMIT 1").fetchone()[0]
        db.execute("INSERT INTO scoped_grants SELECT 'earlier','x',parent_hash,identity_json,1 FROM scoped_grants WHERE grant_id=?", (old,))
        db.execute("UPDATE scoped_order_origin SET grant_id='earlier' WHERE work_order_id=?", (c,))
    assert owner.maintain("alpha", 90000000) == "renewed"
    lab.tick()
    assert lab.sent("core") == 1 and l.find(b)
    for oid in (a, c):
        assert not owner.attempts(oid) and "access that has since ended" in l.NOTES[oid]["reason"]


def test_reviewer_busy_does_not_stop_the_builder(lab):
    lab.reviewer = dict(eligible=True, ready=False)
    a = lab.add()
    lab.tick()
    lab.tick()
    assert lab.sent("core") == 1 and not lab.delivered
    assert l.NOTES[a] == dict(project="alpha", phase="awaiting review", reason="The reviewer is busy.")
    lab.reviewer = dict(eligible=True, ready=True)
    lab.tick()
    lab.tick()
    assert len(lab.delivered) == 1
    lab.reviewer = dict(eligible=False, ready=False)
    lab.add()
    lab.tick()
    assert lab.sent("core") == 1 and "does not match" in l.PROJECTS["alpha"]


def test_uncertain_review_delivery_is_reported_not_resent(lab):
    lab.delivery = None
    a = lab.add()
    for _ in range(4):
        lab.tick()
    assert len(lab.delivered) == 1 and l.NOTES[a]["phase"] == "review uncertain"
    b = lab.add("Mac Build: B")
    lab.tick()
    assert lab.sent("mac") == 1 and owner.maintain("alpha", 90000000) == "renewed"
    with pytest.raises(l.Refused, match="not found"):
        l.reconcile_command(l.find(a))
    lab.seen = "queued"
    assert "confirmed" in l.reconcile_command(l.find(a))
    lab.tick()
    assert l.NOTES[a]["phase"] == "awaiting review" and b
    approve(lab, a)


def test_sleeping_host_and_busy_thread_do_not_stall_others(lab):
    lab.threads["core"].reachable = False
    a, b = lab.add("Core: A"), lab.add("Mac Build: B")
    lab.tick()
    assert lab.sent("mac") == 1 and not owner.attempts(a)
    assert "not reachable" in l.NOTES[a]["reason"]
    lab.threads["core"].reachable, lab.threads["core"].busy = True, True
    c = lab.add("Mac Build: C")
    lab.tick()
    assert lab.sent("mac") == 2 and "busy" in l.NOTES[a]["reason"]
    lab.threads["core"].busy = False
    lab.tick()
    assert lab.sent("core") == 1 and all(l.find(i) for i in (a, b, c))
    assert l.allowance(l.config()) == 17


def test_two_jobs_one_in_review_and_any_order_addressable(lab):
    a, b = lab.add("Core: A"), lab.add("Mac Build: B")
    for _ in range(3):
        lab.tick()
    assert {l.NOTES[i]["phase"] for i in (a, b)} == {"awaiting review"}
    lab.decide(b)
    lab.decide(a, "REQUEST_CHANGES", "Shorter")
    lab.tick()
    assert lab.status(b)["status"] == "APPROVED"


def test_long_work_and_approval_in_one_project_leave_the_other_free(lab, monkeypatch):
    monkeypatch.setattr(l, "LEASE_MS", 6000)
    core = lab.threads["core"]
    core.request = "item/commandExecution/requestApproval"
    a, b = lab.add("Core: A"), lab.add("Other: B", project="beta")
    l.tick()
    until(lambda: lab.sent("core") == 1 and lab.sent("other") == 1)
    until(lambda: l.tick()["orders"].get(a, {}).get("phase") == "awaiting approval")
    assert "waiting for the owner to answer" in display.wording(l.NOTES[a])
    time.sleep(8)  # Longer than one lease. It is renewed while the request waits.
    until(lambda: l.NOTES.get(b, {}).get("phase") == "awaiting review" or l.tick() is None)
    lab.decide(b)
    until(lambda: l.tick() and lab.status(b, "beta")["status"] == "APPROVED")
    assert lab.threads["core"].turns[-1]["status"] == "inProgress"
    key, = l.find(a).get("prompts.json")
    with pytest.raises(l.Refused):
        l.answer(l.find(a), "0" * 12, "accept")
    l.answer(l.find(a), key, "decline")
    with pytest.raises(FileExistsError):
        l.answer(l.find(a), key, "accept")
    l.LANES["alpha"].join(20)
    assert core.reply == {"decision": "decline"} and lab.sent("core") == 1 and lab.units(a) == (1, 0)


STAGES = ["roles", "setup", "selected", "consenting", "waiting", "claimed", "picked", "starting", "reconciling", "return", "closed"]


@pytest.mark.parametrize("stage", STAGES)
def test_restart_at_each_durable_stage(lab, monkeypatch, stage):
    class Crash(BaseException):
        pass

    armed = [True]

    def crash(now):
        if armed[0] and now == stage:
            armed[0] = False
            raise Crash

    real_put, real_save, real_install = l.Job.put, l.participant.Participant.save, l.standing.install

    def job_put(self, name, obj):
        real_put(self, name, obj)
        crash(name.removesuffix(".json"))

    def save(self, **fields):
        real_save(self, **fields)
        crash(fields.get("stage"))

    def install(*args, **kw):
        result = real_install(*args, **kw)
        crash("selected")
        return result

    monkeypatch.setattr(l.Job, "put", job_put)
    monkeypatch.setattr(l.participant.Participant, "save", save)
    monkeypatch.setattr(l.standing, "install", install)
    a = lab.add()
    with pytest.raises(Crash):
        l.lane("alpha")  # A process death runs no recovery.
    lab.restart()
    for _ in range(3):
        lab.tick()
    sent = lab.sent("core")
    if stage == "reconciling":
        # Persisted as possibly sent. It is kept and never sent on a guess.
        assert sent == 0 and l.NOTES[a]["phase"] == "uncertain" and lab.units(a) == (0, 1)
        b = lab.add("Mac Build: B")
        lab.tick()
        lab.tick()
        assert lab.sent("mac") == 1 and lab.sent("core") == 0 and b
    else:
        assert sent == 1
        approve(lab, a)
        assert lab.units(a) == (1, 0) and l.allowance(l.config()) == 19


def test_expired_manual_request_then_one_automatic_pickup(lab):
    a = lab.add()
    launch = q.call("alpha", "request_worker", dict(work_order_id=a, expected_version=1, builder_id="someone", model="gpt-test", idempotency_key="m"))
    lab.tick()
    assert lab.sent("core") == 0 and "manual worker request" in display.pickup("alpha", a)
    with q.opened("alpha") as (d, s, i), s._transaction(write=True) as db:
        db.execute("UPDATE launches SET record=json_set(record,'$.expires_at_ms',1) WHERE launch_id=?", (launch["launch_id"],))
    assert owner.maintain("alpha", 90000000) == "renewed"
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 1
    approve(lab, a)
    assert lab.units(a) == (1, 0)


@pytest.mark.parametrize("title,name", [
    ("Core: go", "Core"), ("CORE : go", "Core"), ("core - go", "Core"), ("Core\u2014go", "Core"), ("[core] go", "Core"), ("@Core: go", "Core"),
    ("Core\uff1a go", "Core"), ("mac-build: go", "Mac Build"), ("MacBuild: go", "Mac Build"), ("mac_build | go", "Mac Build"),
    ("Builder: go", "Mac Build"), ("Core: Mac Build: go", "Core"), ("Core - fix: the bug", "Core"),
    ("go", None), ("Core", None), ("Core:", None), ("Core values matter", None), ("Fix core: go", None), ("Core/Mac Build: go", None),
    ("Core and Mac Build: go", None), ("Core - Mac Build: go", None), ("Corex: go", None),
])
def test_alias_variants(lab, title, name):
    row, why = targets.resolve(l.config(), "alpha", title)
    assert (row and row["name"]) == name and bool(why) == (name is None)


def test_shared_tag_is_ambiguous_only_for_that_tag(lab):
    lab.config["targets"][1]["aliases"] = ["CORE"]
    c = lab.config
    assert "more than one" in targets.resolve(c, "alpha", "core: go")[1]
    assert targets.resolve(c, "alpha", "Mac Build: go")[0]["name"] == "Mac Build"
    c["targets"][0]["host"] = "unapproved"
    assert targets.resolve(c, "alpha", "core: go")[0]["name"] == "Mac Build"
    assert targets.resolve(c, "guest", "core: go")[0] is None


def test_unrouted_order_tells_its_creator_at_once(lab):
    made = creator_mcp.create_work_order("alpha", "Please look", "u1")
    assert made["pickup"].startswith("Not routed.") and '"Core: "' in made["pickup"]
    assert creator_mcp.work_status("alpha", made["work_order_id"])["pickup"] == made["pickup"]
    assert "Addressed to Core" in creator_mcp.create_work_order("alpha", "core - look", "u2")["pickup"]
    lab.tick()
    assert lab.sent("core") == 1


def test_revision_loop_and_accounting(lab):
    lab.save(daily_limit=2)
    a = lab.add()
    lab.tick()
    lab.tick()
    lab.decide(a, "REQUEST_CHANGES", "Add the date")
    lab.tick()
    lab.tick()
    first, second = lab.threads["core"].sent
    assert first in second and "Add the date" in second and lab.units(a) == (2, 0)
    r = lab.decide(a, "REQUEST_CHANGES", "Once more")
    assert r["revision"] == 2 and len(lab.delivered) == 2
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 2 and l.PROJECTS["alpha"] == "The daily allowance is used."
    lab.save(daily_limit=3)
    lab.tick()
    approve(lab, a)
    assert lab.units(a) == (3, 0) and lab.status(a)["revision"] == 3 and l.allowance(l.config()) == 0


def test_payload_round_trip(lab):
    made = creator_mcp.create_work_order("alpha", "Core: Use it", "p1", payload={"rows": [1, 2], "tag": "é"})
    lab.tick()
    lab.tick()
    assert json.loads(lab.threads["core"].sent[0])["payload"] == {"rows": [1, 2], "tag": "é"}
    r = lab.decide(made["work_order_id"])
    assert r["request"]["payload"] == {"rows": [1, 2], "tag": "é"}
    for bad in ({}, {"resource_policy": {}}, {"supervised_v1": "x"}):
        with pytest.raises(creator_mcp.ToolError):
            creator_mcp.create_work_order("alpha", "Core: x", "p2", payload=bad)


def test_status_wording(lab):
    grant = dict(expires=display.now() + 10**7)
    say = lambda: display.dispatch("alpha", grant)
    assert "offline" in say()
    with (q.STATE / "listener.lock").open("a") as f:
        l.fcntl.flock(f, l.fcntl.LOCK_EX)
        lab.tick()
        assert say().startswith("Listening for new orders.")
        for phase, text in (("running", "1 running"), ("awaiting approval", "1 awaiting approval"), ("awaiting review", "1 awaiting review"),
                            ("uncertain", "1 uncertain")):
            h = q.STATE / "health.json"
            l.put(h, dict(l.get(h), at=l.now(), orders={"wo-x": dict(project="alpha", phase=phase)}))
            assert text in say()
        l.put(h, dict(l.get(h), at=1))
        assert "last report is old" in say() and "offline" not in say()
    l.put(h, dict(l.get(h), at=l.now()))
    assert "offline" in say()
    (q.home("alpha") / "paused").touch()
    assert "paused" in say()
    assert "owner must approve" in display.dispatch("guest", grant)


@pytest.mark.parametrize("state", ["review", "uncertain", "missing"])
def test_legacy_active_file(lab, state):
    if state == "missing":
        a = "wo-" + "0" * 32
    else:
        a = uncertain(lab, "vanish") if state == "uncertain" else lab.add()
        lab.tick()
        j = l.last(a)
        old = j.record
        for key in ("revision",):
            old.pop(key)
        j.put("reservation.json", old)
        for name in ("released.json", "uncertain.json", "prompts.json"):
            (j.path / name).unlink(missing_ok=True)
    l.put(q.STATE / "active.json", dict(order=a, project="alpha"))
    lab.restart()
    lab.tick()
    assert not (q.STATE / "active.json").exists()
    b = lab.add("Mac Build: B")
    lab.tick()
    lab.tick()
    assert lab.sent("mac") == 1 and b
    if state == "review":
        approve(lab, a)
    if state != "missing":
        assert lab.sent("core") == 1


def test_migrate_adds_owner_config_without_overwriting(lab, tmp_path):
    new = {k: lab.config[k] for k in ("hosts", "reviewer", "targets", "separate_authority")}
    old = dict(usage="existing-credits", enabled=True, daily_limit=20, after_ms=5, seconds=1800, input_bytes=1, output_bytes=1)
    l.put(q.STATE / "policy.json", old)
    with pytest.raises(l.Refused, match="migrate"):
        l.config()
    f = tmp_path / "add.json"
    f.write_text(json.dumps(dict(new, daily_limit=99)))
    l.migrate(f)
    c = l.config()
    assert c["daily_limit"] == 20 and c["hosts"] == new["hosts"] and "seconds" not in c
    assert len(list(q.STATE.glob("policy.before-*.json"))) == 1


def test_pins_and_hosts(monkeypatch):
    t = dict(id="t", projectId="p", cwd="/w", modelProvider="openai", model="m", reasoningEffort="high")
    init, a = dict(codexHome="/home/.codex"), dict(userId="u", account=dict(type="chatgpt", email="e", workspaceName="n"))
    fields = ["core", "t", "/home/.codex", "u", "e", "n", "p", "/w", "openai", "m", "high"]
    row = dict(role="core", thread="t", model="m", pin=routes.digest(fields))
    for effort in ("high", "low", "xhigh", None):
        assert routes.registered(row, init, a, dict(t, reasoningEffort=effort), "macos")
    new = dict(row, pin=routes.identity("core", "t", init, a, t, "macos"))
    assert routes.registered(new, init, a, dict(t, reasoningEffort="low"), "macos")
    for changed in (dict(cwd="/x"), dict(projectId="q")):
        assert not routes.registered(row, init, a, dict(t, **changed), "macos")
        assert not routes.registered(new, init, a, dict(t, **changed), "macos")
    assert not routes.registered(new, init, dict(a, userId="v"), t, "macos")

    c = dict(hosts=dict(desktop=dict(os="windows", ssh="box", cli="C:/Codex/bin/*/codex.exe")))
    with pytest.raises(ValueError, match="not enrolled"):
        routes.command(c, "elsewhere")
    out = ["C:\\Codex\\bin\\ab12\\codex.exe\r\n"]
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return routes.subprocess.CompletedProcess(cmd, 0, out[0], "")

    monkeypatch.setattr(routes.subprocess, "run", run)
    assert routes.command(c, "desktop")[-2:] == ["box", "C:/Codex/bin/ab12/codex.exe app-server --stdio"]
    assert calls[0][-2] == "box"
    for bad in ("", "C:\\Other\\codex.exe", "C:/Codex/bin/a&b/codex.exe", out[0] * 2):
        out[0] = bad
        with pytest.raises(ValueError):
            routes.command(c, "desktop")


def test_no_customer_values_in_code():
    text = "".join(p.read_text("utf8") for p in (CHECKS.parent / "owned" / "activation").glob("*.py"))
    for value in ("@gmail", "gpt-6", "Users/", "/home/"):
        assert value not in text


def test_one_broken_job_or_route_does_not_stop_the_rest(lab):
    bad = q.STATE / ("wo-" + "1" * 32)
    bad.mkdir(mode=0o700)
    l.put(bad / "reservation.json", ["damaged"])
    lab.config["targets"].insert(0, dict(name="Half", project="alpha"))
    lab.save()
    a = lab.add()
    report = lab.tick()
    assert lab.sent("core") == 1 and bad.name in report["orders"] and a
    assert l.allowance(l.config()) == 18


def test_large_answer_is_kept(lab):
    text = "ü" * 1_500_000
    lab.threads["core"].respond = lambda _: text
    a = lab.add("Core: Large")
    lab.tick()
    lab.tick()
    assert lab.decide(a)["text"] == text


def test_failed_turn_is_kept_and_not_repeated(lab):
    a = uncertain(lab)
    lab.threads["core"].turns[-1]["status"] = "failed"
    with pytest.raises(l.Refused, match="without a result"):
        l.reconcile_command(l.find(a))
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 1 and lab.units(a) == (0, 1)


def test_uncertain_attempt_alone_does_not_defer_renewal(lab):
    a = uncertain(lab)
    lab.threads["core"].reachable = False
    assert not l.find(a).has("released.json")
    assert owner.maintain("alpha", 90000000) == "renewed"
    assert lab.status(a)["status"] == "CLAIMED"
    lab.threads["core"].reachable = True
    lab.threads["core"].finish()
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)
    approve(lab, a)


def test_rotation_refusal_leaves_no_partial_write(lab, monkeypatch):
    a, b = lab.add("Core: A"), lab.add("Core: B")
    with q.opened("alpha", owner=True) as (d, s, i):
        l.scan(d, s, l.config(), "alpha", bind=True)
    real = l.creator_access.rotate

    def rotate(store, **kw):
        result = real(store, **kw)
        if kw["work_order_id"] == a:
            raise owner.ConflictError("ACTIVE_ASSIGNMENT", "late refusal")
        return result

    monkeypatch.setattr(l.creator_access, "rotate", rotate)
    before = q.bindings(q.home("alpha"))
    assert owner.maintain("alpha", 90000000) == "renewed"
    after = q.bindings(q.home("alpha"))
    assert list(after) == [b] and owner.inbox("alpha")["left_behind"] == {a: "ACTIVE_ASSIGNMENT"}
    with q.opened("alpha") as (d, s, i), s._transaction() as db:
        assert l.creator_access._binding(db, a)["generation"] == before[a]["generation"]


APP = r"""
import json, sys, uuid
path = sys.argv[1]
def load():
    with open(path) as f: return json.load(f)
def store(s):
    with open(path, "w") as f: json.dump(s, f)
def send(**m): print(json.dumps(m), flush=True)
for line in sys.stdin:
    m = json.loads(line); method, p = m["method"], m.get("params", {}); s = load()
    thread = dict(id=s["tid"], model=s["model"], modelProvider="openai", cwd="/w", projectId="p", reasoningEffort="high",
                  status=dict(type="idle"), canAcceptDirectInput=True)
    if method == "initialized": continue
    if method == "initialize": r = dict(codexHome="/home/.codex")
    elif method == "account/read": r = dict(userId="u", account=dict(type="chatgpt", email="e", workspaceName="n"))
    elif method == "thread/queue/list": r = dict(data=[], nextCursor=None)
    elif method in ("thread/read", "thread/resume"): r = dict(thread=dict(thread, turns=s["turns"] if p.get("includeTurns") else []))
    elif method == "turn/start":
        turn = dict(id=str(uuid.uuid4()), status="completed", items=[
            dict(type="userMessage", id="u", clientId=p["clientUserMessageId"], content=p["input"]),
            dict(type="agentMessage", id="a", phase="final_answer", text="Real path", attachments=[dict(name="chart.png")])])
        s["turns"].append(turn); s["starts"] += 1
        if s["switch"]: s["model"] = "gpt-other"
        store(s)
        if s["drop"]: sys.exit(0)
        ev = lambda name, **d: send(method=name, params=dict(threadId=s["tid"], **d))
        send(id=m["id"], result=dict(turn=dict(id=turn["id"], status="inProgress")))
        ev("turn/started", turn=dict(id=turn["id"], status="inProgress"))
        for i in turn["items"]:
            ev("item/started", turnId=turn["id"], item=i); ev("item/completed", turnId=turn["id"], item=i)
        ev("turn/completed", turn=dict(id=turn["id"], status="completed"))
        continue
    send(id=m["id"], result=r)
"""


@pytest.fixture
def app(lab, tmp_path, monkeypatch):
    """The real transport, identity check and pin over a real pipe for Core. Other threads stay scripted."""
    script, state = tmp_path / "app.py", tmp_path / "app.json"
    script.write_text(APP)
    row = lab.config["targets"][0]
    fields = [row["thread"], "/home/.codex", "u", "e", "n", "p", "/w", "openai"]
    row["pin"] = routes.digest([row["role"], *fields, row["model"], "medium"])  # An existing registration at another effort.
    lab.config["hosts"]["desktop"]["os"] = "macos"
    lab.save()
    fake, real = routes.connect, lab.real[0]
    monkeypatch.setattr(routes, "command", lambda c, host: [sys.executable, "-I", "-B", "-S", str(script), str(state)])
    routes.connect = lambda c, t: (real if t["thread"] == row["thread"] else fake)(c, t)  # The lab restores it.

    def change(**kw):
        now = json.loads(state.read_text()) if state.exists() else dict(tid=row["thread"], model="gpt-test", turns=[], starts=0, switch=False, drop=False)
        state.write_text(json.dumps(now | kw))
        return now | kw

    change()
    return change


def test_model_switched_during_the_turn_still_returns_the_answer(lab, app):
    app(switch=True)
    a = lab.add()
    lab.tick()
    lab.tick()
    assert app()["model"] == "gpt-other" and app()["starts"] == 1
    r = lab.decide(a)
    assert r["text"] == "Real path" and r["unreturned"] == ["attachments"]
    assert r["settings"] == {"model": "gpt-test", "reasoning_effort": "high"}
    assert l.find(a).profile["model"] == lab.config["targets"][0]["model"] == l.Job(l.find(a).path).profile["model"]


@pytest.mark.parametrize("replaced", [False, True])
def test_model_switched_before_reconcile_still_recovers(lab, app, replaced):
    app(drop=True)
    a = lab.add()
    lab.tick()
    assert l.NOTES[a]["phase"] == "uncertain"
    app(model="gpt-other", drop=False)
    if replaced:
        l.release(l.find(a), replaced=True)
    lab.restart()
    assert "Recorded" in l.reconcile_command(l.find(a))
    approve(lab, a)
    assert app()["starts"] == 1 and lab.units(a) == (1, 0)


def test_new_order_uses_the_threads_current_model(lab, app):
    app(model="gpt-other")
    a = lab.add("Core: A")
    lab.tick()
    assert app()["starts"] == 1
    assert l.find(a).profile["model"] == "gpt-other"
    approve(lab, a)
    assert app()["starts"] == 1 and lab.units(a) == (1, 0)


def test_model_switched_after_reservation_uses_the_saved_model(lab, app, monkeypatch):
    real = l.work

    def crash(*a):
        raise SystemExit

    monkeypatch.setattr(l, "work", crash)
    a = lab.add()
    with pytest.raises(SystemExit):
        l.lane("alpha")
    monkeypatch.setattr(l, "work", real)
    lab.restart()
    app(model="gpt-other")
    lab.tick()
    assert app()["starts"] == 0 and "model" in l.NOTES[a]["reason"] and l.allowance(l.config()) == 20
    app(model="gpt-test")
    lab.tick()
    approve(lab, a)
    assert app()["starts"] == 1


def test_reviewer_identity_is_separate_from_its_state_and_settings(monkeypatch, tmp_path):
    ws = kit.ws
    thread = dict(id="r", status=dict(type="idle"), model="any", reasoningEffort="low", cwd="/elsewhere", attachedToThreadId="x")
    account, queue = dict(type="chatgpt", email="Owner@example.invalid"), dict(data=[])

    def call(method, **p):
        return {"account/read": dict(account=account), "thread/read": dict(thread=thread), "thread/queue/list": queue}[method]

    call.init = dict(codexHome=str(tmp_path))

    @kit.contextmanager
    def session(c):
        yield call

    monkeypatch.setattr(ws, "session", session)
    c = dict(reviewer=dict(thread="r", account="owner@example.invalid", home=str(tmp_path)))
    assert ws.check(c) == dict(eligible=True, ready=True)
    thread["status"] = dict(type="active")
    assert ws.check(c) == dict(eligible=True, ready=False)
    thread["status"], queue["data"] = dict(type="idle"), [dict(id="q", text="about wo-1 abc")]
    assert ws.check(c)["ready"] is False and ws.find(c, "wo-1", "abc") == "q" and ws.find(c, "wo-2", "abc") is None
    account["email"] = "other@example.invalid"
    assert ws.check(c) == dict(eligible=False, ready=False)
