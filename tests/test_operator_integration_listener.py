"""One pickup record for every reader, and what the owner's listener does with it. The same offline lab as test_owned_listener.py."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from swarmarium import owner_agent
from swarmarium.models import ConflictError, NotFoundError
from tests.commission_windows import executable
from tests.test_removal_pickup import approve, creator_mcp, display, kit, l, lab, owner, q, routes, targets, uncertain, until  # noqa: F401

ACTS = {
    "NOT_ROUTED": ("unrouted", "owner", "blocker"), "PICKUP_WAITING": ("waiting", "controller", "blocker"),
    "PICKUP_HELD": ("held", "owner", "blocker"), "PICKUP_PAUSED": ("paused", "owner", "blocker"),
    "LISTENER_OFFLINE": ("offline", "owner", "blocker"), "OWNER_INPUT_REQUIRED": ("awaiting approval", "owner", "approval"),
    "RECONCILE": ("uncertain", "controller", "blocker"),
}


def snapshot(oid, project="alpha"):
    return q.call(project, "project_snapshot", dict(work_order_id=oid))


def reads(oid, project="alpha"):
    """All six reads and the connector at one moment. They must tell one story."""
    ask = lambda op, **options: q.call(project, op, dict(options, work_order_id=oid))
    for _ in range(20):
        snap = ask("project_snapshot")
        ref = snap["attention"]
        try:
            item, brief, listed, activity = ask("get_attention", reference=ref), ask("get_briefing"), ask("list_attention"), ask("list_activity")
        except ConflictError:
            continue  # Live work moved on between two reads.
        said = creator_mcp.work_status(project, oid)["pickup"]
        if snapshot(oid, project) == snap:
            break
    else:
        raise AssertionError("The order never stood still")
    assert listed["items"] == [item] and item["recommendation"] in brief["summary"]
    for other in (snap, brief):
        assert all(other.get(k) == item.get(k) for k in ("reason", "waiting_on", "status", "pickup"))
    assert activity["cutoff"] == snap["cutoff"] == brief["cutoff"] == listed["cutoff"]
    with pytest.raises(NotFoundError, match="No authorized evidence"):
        ask("get_evidence", reference=ref)
    if "pickup" in item:
        assert set(item["pickup"]) == {"state", "detail"} and item["pickup"]["detail"] == said
    return item


def expect(oid, reason, words="", project="alpha"):
    item = reads(oid, project)
    state, who, kind = ACTS[reason]
    detail = item["pickup"]["detail"]
    assert item["reason"] == reason and item["pickup"]["state"] == state and words in detail, item
    assert item["status"] in ("OPEN", "CLAIMED", "CHANGES_REQUESTED")
    assert (item["waiting_on"], item["kind"], item["state"], item["recommendation"]) == (who, kind, "open", detail)
    assert (item["dependencies"], item["options"], item["actions"], item["decision_surface"]) == ([reason], [], [], None)
    return item


def unreachable(c):
    raise OSError("no daemon")


def store_time(monkeypatch, ms):
    """Move only the reader's clock."""
    monkeypatch.setattr(l.SqliteStore, "_now_ms", lambda self, real=l.SqliteStore._now_ms: real(self) + ms)


# One pickup record

def test_unrouted_order_is_listed_with_its_reason_on_the_first_pass(lab):  # noqa: F811
    a = lab.add("Please look")
    lab.tick()
    item = expect(a, "NOT_ROUTED", "Not routed. The title does not name a registered thread")
    assert '"Core: "' in item["recommendation"] and lab.sent("core") == 0


def test_project_without_any_thread_shows_its_orders(lab):  # noqa: F811
    owner.create("empty")
    a = lab.add("Core: Read it", project="empty")
    lab.tick()
    expect(a, "NOT_ROUTED", "No thread is registered for this project.", "empty")


@pytest.mark.parametrize("how", ["pause", "disable"])
def test_orders_are_readable_during_a_global_stop(lab, how):  # noqa: F811
    lab.save(enabled=how != "disable")
    if how == "pause":
        (q.STATE / "PAUSE").touch()
    a, b = lab.add(), lab.add("No name here")
    lab.tick()
    expect(a, "PICKUP_PAUSED", "On hold. The owner paused pickup.")
    expect(b, "NOT_ROUTED")
    assert not owner.attempts(a) and lab.sent("core") == 0


def test_paused_project_tells_its_creator_and_refuses_changes(lab):  # noqa: F811
    lab.save(targets=[])
    a = lab.add()
    lab.tick()
    paused = q.home("alpha") / "paused"
    paused.touch()
    lab.save(targets=[dict(r) for r in kit_rows(lab)])
    before = q.bindings(q.home("alpha"))
    lab.tick()
    expect(a, "PICKUP_PAUSED", "The owner paused pickup.")
    assert "alpha" in creator_mcp.projects() and "paused" in creator_mcp.me("alpha")["dispatch"]
    for operation, data in (("create_work_order", dict(title="Core: x", description="", idempotency_key="n")),
                            ("request_worker", {}), ("cancel_launch", {}), ("anything", {})):
        with pytest.raises(PermissionError):
            q.call("alpha", operation, data)
    assert q.bindings(q.home("alpha")) == before
    paused.unlink()
    lab.tick()
    approve(lab, a)


def kit_rows(x):
    return [dict(name="Core", project="alpha", host="desktop", role="core", thread=x.threads["core"].tid, model="gpt-test", pin="a" * 64)]


def test_no_new_binding_while_its_project_is_paused(lab):  # noqa: F811
    a = lab.add("No name")
    (q.home("alpha") / "paused").touch()
    lab.tick()
    assert a not in q.bindings(q.home("alpha")) and l.NOTES[a]["phase"] == "unrouted"


def test_a_separate_authority_project_is_never_touched(lab):  # noqa: F811
    owner.create("guest")
    a = lab.add("Core: Read it", project="guest")
    lab.tick()
    assert not q.bindings(q.home("guest")) and a not in l.NOTES
    with q.opened("guest") as (d, s, i), s._transaction() as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name IN ('pickup_view','creator_reads')").fetchone()


def test_offline_by_age_alone(lab, monkeypatch):  # noqa: F811
    a = lab.add("No name")
    lab.tick()
    before = reads(a)
    with monkeypatch.context() as m:
        store_time(m, l.FRESH_MS + 1000)
        item = expect(a, "LISTENER_OFFLINE", "The listener is offline.")
        assert before["pickup"]["detail"] in item["pickup"]["detail"] and item["revision"] != before["revision"]
    assert reads(a) == before


@pytest.mark.parametrize("named", [True, False])
def test_a_report_from_before_the_claim_never_says_not_started(lab, monkeypatch, named):  # noqa: F811
    """The listener stops after the send and before its next report. named: that last report already listed the order."""
    a, core = lab.add(), lab.threads["core"]
    if named:
        l.desk(l.config(), "alpha")
        assert expect(a, "PICKUP_WAITING", "Not started yet.")
    core.gate.clear()
    t = threading.Thread(target=l.lane, args=("alpha",), daemon=True)
    t.start()
    until(lambda: lab.sent("core") == 1)
    item = reads(a)
    said = creator_mcp.work_status("alpha", a)["pickup"]
    assert item["status"] == "CLAIMED" and item["reason"] == "IN_PROGRESS" and "Not started" not in said
    if named:
        assert item["pickup"] == dict(state="running", detail="Picked up. Whether it was sent is not confirmed yet.")
    with monkeypatch.context() as m:
        store_time(m, l.FRESH_MS + 1000)
        said = creator_mcp.work_status("alpha", a)["pickup"]
        assert "already picked up" in said and "not confirmed" in said and "Not started" not in said and "report:" not in said
        if named:
            assert expect(a, "LISTENER_OFFLINE", said)["status"] == "CLAIMED"
    core.gate.set()
    t.join(20)
    for _ in range(2):  # Finished, and still no new report.
        said = creator_mcp.work_status("alpha", a)
        assert said["status"] == "SUBMITTED" and "Not started" not in said["pickup"] and "independent review" in said["pickup"]
        store_time(monkeypatch, l.FRESH_MS + 1000)
    monkeypatch.undo()
    approve(lab, a)
    assert lab.sent("core") == 1


@pytest.mark.parametrize("state,replaced", [("waiting", True), ("held", True), ("unrouted", True), ("paused", False), ("uncertain", False), ("running", False)])
def test_only_a_report_that_the_claim_contradicts_is_replaced(lab, state, replaced):  # noqa: F811
    a = lab.add()
    with q.opened("alpha") as (d, s, i):
        l.attention.record_pickup(s, {a: dict(state=state, detail="As reported.")}, ttl_ms=60000)
        with s._transaction() as db:
            for status in ("OPEN", "CHANGES_REQUESTED", "CLAIMED"):
                seen = l.attention.pickup_view(s, db, SimpleNamespace(work_order_id=a, status=status))
                assert (seen["detail"] == "As reported.") is not (replaced and status == "CLAIMED")


def test_a_heartbeat_changes_no_revision_and_a_new_reason_does(lab, monkeypatch):  # noqa: F811
    a = lab.add()
    lab.threads["core"].busy = True
    lab.tick()
    first = expect(a, "PICKUP_WAITING", "busy")
    since = q.call("alpha", "project_snapshot", dict(work_order_id=a))["cutoff"]
    wrote, real = [], l.attention.record_pickup
    monkeypatch.setattr(l.attention, "record_pickup", lambda *args, **kw: (wrote.append(1), real(*args, **kw)))
    lab.tick()
    assert not wrote  # Nothing new and not yet due.
    l.VIEWS.clear()
    lab.tick()
    assert wrote and reads(a) == first
    lab.threads["core"].busy, lab.threads["core"].reachable = False, False
    lab.tick()
    assert expect(a, "PICKUP_WAITING", "not reachable")["revision"] != first["revision"]
    brief = q.call("alpha", "get_briefing", dict(work_order_id=a, since=since))
    assert brief["superseded"] is True and brief["changes"] == []
    assert q.call("alpha", "list_activity", dict(work_order_id=a, since=since))["events"] == []
    lab.threads["core"].reachable = True
    lab.tick()
    assert "pickup" in reads(a)


def test_without_a_listener_the_reads_are_as_before(lab):  # noqa: F811
    a = lab.add("No name")
    with q.opened("alpha", owner=True) as (d, s, i):
        w = l.scan(d, s, l.config(), "alpha", bind=True)
    assert w == []
    item = reads(a)
    assert (item["reason"], item["waiting_on"], item["kind"], item["recommendation"]) == ("NOT_DISPATCHED", None, "fyi", "No dispatch is recorded.")
    assert "pickup" not in item


def test_a_launch_the_view_does_not_name_is_left_alone(lab):  # noqa: F811
    a = lab.add()
    lab.tick()
    lab.tick()
    with q.opened("alpha") as (d, s, i):
        l.attention.record_pickup(s, {}, project=dict(state="held", detail="On hold."), ttl_ms=60000)
    item = reads(a)
    assert "pickup" not in item and item["reason"] == "REVIEW_REQUIRED"


def test_a_question_in_the_thread_reaches_the_owner_and_clears(lab):  # noqa: F811
    core = lab.threads["core"]
    core.request = "item/commandExecution/requestApproval"
    a = lab.add()
    l.tick()
    until(lambda: l.tick()["orders"].get(a, {}).get("phase") == "awaiting approval")
    until(lambda: l.tick() and snapshot(a)["reason"] == "OWNER_INPUT_REQUIRED")
    expect(a, "OWNER_INPUT_REQUIRED", "waiting for the owner to answer")
    core.gate.clear()  # It keeps working after the answer.
    key, = l.find(a).get("prompts.json")
    l.answer(l.find(a), key, "accept")
    until(lambda: l.tick() and snapshot(a)["reason"] == "IN_PROGRESS")
    item = reads(a)
    assert item["pickup"] == dict(state="running", detail="Running now.") and item["waiting_on"] == "contributor"
    core.gate.set()
    l.LANES["alpha"].join(20)
    approve(lab, a)
    assert "pickup" not in q.call("alpha", "project_snapshot", dict(work_order_id=a))


def test_uncertain_work_stays_uncertain_even_while_paused(lab):  # noqa: F811
    a = uncertain(lab, "vanish")
    lab.tick()
    expect(a, "RECONCILE", "never sent again")
    (q.STATE / "PAUSE").touch()
    lab.tick()
    expect(a, "RECONCILE", "never sent again")
    assert lab.sent("core") == 1


def test_an_order_created_during_long_work_is_listed_at_once(lab):  # noqa: F811
    lab.threads["core"].gate.clear()
    a = lab.add()
    l.tick()
    until(lambda: lab.sent("core") == 1)
    b, c = lab.add("Core: B"), lab.add("No name")
    until(lambda: l.tick() and {b, c} <= set(q.bindings(q.home("alpha"))))
    until(lambda: l.tick() and "pickup" in snapshot(b))
    expect(b, "PICKUP_WAITING", "Another order in this project goes first.")
    expect(c, "NOT_ROUTED")
    assert reads(a)["pickup"]["state"] == "running"
    lab.threads["core"].gate.set()


def test_one_order_that_cannot_be_bound_stops_no_other(lab, monkeypatch):  # noqa: F811
    a, b = lab.add("Core: A"), lab.add("Core: B")
    real = l.creator_access.enable

    def enable(store, **kw):
        if kw["work_order_id"] == a:
            raise ConflictError("STALE_INPUT", "refused")
        return real(store, **kw)

    monkeypatch.setattr(l.creator_access, "enable", enable)
    lab.tick()
    assert l.NOTES[a]["phase"] == "held" and "STALE_INPUT" in l.NOTES[a]["reason"] and not owner.attempts(a)
    assert l.find(b) and lab.sent("core") == 1


def test_view_and_notes_do_not_flicker(lab):  # noqa: F811
    """A reason that still holds is never taken back between two passes."""
    lab.threads["core"].reachable = False
    a, b = lab.add(), lab.add("No name")
    lab.tick()
    seen, stop, bad = {k: dict(l.NOTES[k]) for k in (a, b)}, threading.Event(), []

    def watch():
        while not stop.is_set():
            bad.extend(k for k, n in seen.items() if l.NOTES.get(k) != n)
            time.sleep(0.0005)

    t = threading.Thread(target=watch)
    t.start()
    for _ in range(3):
        lab.tick()
    stop.set()
    t.join()
    assert not bad


# Threads and hosts

@pytest.mark.parametrize("fault,words", [
    (lambda: routes.dt.Hold("native_refused"), "Codex refused that thread"),
    (lambda: routes.dt.Hold("thread_mismatch"), "no longer matches its registration"),
    (lambda: routes.Setup("The Codex program was not found on its host. Check cli in policy.json."), "program was not found"),
])
def test_a_ghost_thread_holds_only_itself(lab, fault, words):  # noqa: F811
    """Mac Build and Core share one host here. Mac Build's thread is gone."""
    lab.config["targets"][0]["host"] = "laptop"
    lab.save()
    mac, calls, real = lab.threads["mac"].tid, [], l.routes.connect

    @kit.contextmanager
    def connect(c, row):
        calls.append(row["thread"])
        if row["thread"] == mac:
            raise fault()
        with real(c, row) as thread:
            yield thread

    l.routes.connect = connect  # The lab restores it.
    ghosts = [lab.add("Mac Build: A"), lab.add("Mac Build: B")]
    c = lab.add("Core: C")
    lab.tick()
    assert lab.sent("core") == 1 and l.find(c) and calls.count(mac) == 1
    assert not l.waiting("host laptop") and l.waiting("thread " + mac)
    for oid in ghosts:
        expect(oid, "PICKUP_WAITING", words)
        assert "reachable" not in l.NOTES[oid]["reason"]


def test_a_refused_thread_is_asked_once_for_all_its_unresolved_attempts(lab, monkeypatch):  # noqa: F811
    a = uncertain(lab, "vanish")
    lab.add("Core: B")
    lab.threads["core"].fault = "vanish"
    for _ in range(3):
        lab.tick()
    open_ = list(l.jobs())
    for j in open_:
        l.release(j, replaced=True)
    assert lab.sent("core") == 2 == len(open_) and a in {j.order for j in open_} and all(j.has("released.json") for j in open_)
    calls = []

    @kit.contextmanager
    def connect(c, row):
        calls.append(row["name"])
        raise routes.dt.Hold("native_refused")
        yield

    l.routes.connect = connect
    lab.tick()
    assert calls == ["Core"] and lab.sent("core") == 2
    assert {l.NOTES[o]["phase"] for o in l.NOTES} == {"uncertain"}


def test_a_local_file_error_is_not_a_lost_host(lab, monkeypatch):  # noqa: F811
    def reserve(*args):
        raise OSError("disk full")

    monkeypatch.setattr(l, "reserve", reserve)
    a = lab.add()
    lab.tick()
    assert not l.waiting("host desktop") and l.waiting(a) and "reachable" not in l.NOTES[a]["reason"]


def test_a_missing_program_is_named(lab):  # noqa: F811
    here = dict(hosts=dict(here=dict(os="macos", cli=str(lab.root / "none" / "codex")), glob=dict(os="macos", cli=str(lab.root / "*" / "codex"))))
    for name in ("here", "glob"):
        with pytest.raises(routes.Setup, match="program was not found"):
            routes.command(here, name)
    with pytest.raises(routes.Setup, match="cannot be resolved"):
        routes.command(dict(hosts=dict(far=dict(os="linux", ssh="far", cli="/opt/*/codex"))), "far")
    assert "program was not found" in l.why(routes.Setup("The Codex program was not found on its host."))
    assert l.why(routes.dt.Hold("native_reply_lost")) == "Its host is not reachable."


# Reviewer

def test_an_unreachable_reviewer_stops_no_new_work(lab):  # noqa: F811
    asked = []

    def check(c):
        asked.append(1)
        return unreachable(c)

    real, l.ws.check = l.ws.check, check
    a = lab.add("Core: A")
    lab.tick()
    b = lab.add("Mac Build: B")
    lab.tick()
    del asked[:]
    lab.tick()
    assert len(asked) == 1  # Two finished orders, one question.
    assert lab.sent("core") == lab.sent("mac") == 1 and not lab.delivered
    for oid in (a, b):
        item = reads(oid)
        assert (item["reason"], item["waiting_on"]) == ("REVIEW_REQUIRED", "reviewer")
        assert item["recommendation"] == item["pickup"]["detail"] and "The result is kept." in item["recommendation"]
        assert lab.status(oid)["status"] == "SUBMITTED"  # Nothing settles without its review.
    l.ws.check = real
    lab.tick()
    lab.tick()
    assert len(lab.delivered) == 2 and "surface" in reads(a)["recommendation"]
    approve(lab, a)
    approve(lab, b)


def test_a_mismatched_reviewer_still_holds_new_work(lab):  # noqa: F811
    lab.reviewer = dict(eligible=False, ready=False)
    a = lab.add()
    lab.tick()
    expect(a, "PICKUP_HELD", "does not match its registration")
    lab.reviewer = dict(eligible=True, ready=True)
    lab.tick()
    assert lab.sent("core") == 1


def test_an_unconfirmed_or_paused_review_says_so(lab):  # noqa: F811
    lab.delivery = None
    a = lab.add()
    lab.tick()
    lab.tick()
    item = reads(a)
    assert item["reason"] == "REVIEW_REQUIRED" and "could not be confirmed as delivered" in item["recommendation"]
    (q.STATE / "PAUSE").touch()
    lab.tick()
    item = reads(a)
    assert item["pickup"]["state"] == "paused" and item["recommendation"] == "On hold. The owner paused pickup."
    assert item["waiting_on"] == "reviewer" and len(lab.delivered) == 1


# Limits and usage

def test_no_limit_zero_and_invalid(lab):  # noqa: F811
    del lab.config["daily_limit"]
    lab.save()
    assert l.allowance(l.config()) is None and "No daily limit." in creator_mcp.me("alpha")["dispatch"]
    assert "None" not in creator_mcp.me("alpha")["dispatch"]
    a = lab.add()
    assert lab.tick()["remaining"] is None and lab.sent("core") == 1
    approve(lab, a)
    lab.save(daily_limit=0)
    b = lab.add()
    lab.tick()
    expect(b, "PICKUP_HELD", "The daily allowance is used.")
    for bad in (-1, True, "5", None, 1.5):
        lab.save(daily_limit=bad)
        with pytest.raises(l.Refused, match="daily_limit"):
            l.config()


def test_usage_choices(lab, monkeypatch):  # noqa: F811
    lab.save(usage="included-only")
    a = lab.add()
    lab.tick()
    item = expect(a, "PICKUP_HELD", "usage policy")
    assert "existing-credits" in item["recommendation"] and "usage policy" in creator_mcp.me("alpha")["dispatch"]
    lab.save(usage="something")
    lab.tick()
    assert "usage policy" not in expect(a, "PICKUP_HELD", "unknown usage choice")["recommendation"]
    assert lab.sent("core") == 0
    lab.save(usage="included-only")
    monkeypatch.setattr(routes, "included_only_enforced", lambda c: True)
    lab.tick()
    assert lab.sent("core") == 1
    approve(lab, a)
    monkeypatch.undo()
    del lab.config["usage"]
    lab.save()
    b = lab.add()
    lab.tick()
    approve(lab, b)
    assert lab.sent("core") == 2


def test_losing_the_usage_control_during_work_stops_it(lab, monkeypatch):  # noqa: F811
    lab.save(usage="included-only")
    control = [True]
    monkeypatch.setattr(routes, "included_only_enforced", lambda c: control[0])
    lab.threads["core"].gate.clear()
    a = lab.add()
    l.tick()
    until(lambda: lab.sent("core") == 1)
    control[0] = False
    l.LANES["alpha"].join(20)
    assert l.NOTES[a]["phase"] == "uncertain" and lab.threads["core"].turns[-1]["status"] == "interrupted"
    lab.tick()
    assert lab.sent("core") == 1


def test_init_needs_neither_usage_nor_limit(lab, tmp_path):  # noqa: F811
    (q.STATE / "policy.json").unlink()
    f = tmp_path / "policy.json"
    first = {k: lab.config[k] for k in ("hosts", "reviewer")}
    f.write_text(json.dumps(dict(first, daily_limit=-1)))
    with pytest.raises(l.Refused, match="daily_limit"):
        l.main(["init", str(f)])
    f.write_text(json.dumps(first))
    l.main(["init", str(f)])
    assert not {"usage", "daily_limit"} & set(l.config()) and l.enable(True) == "Pickup is on."


# One exact older order

def old(x, *titles):
    """Orders from before their route was registered."""
    ids = [x.add(t) for t in titles]
    x.save(after_ms=l.now() + 1)
    return ids


def row_of(oid, project="alpha"):
    return next(o for o in owner.inbox(project)["orders"] if o["id"] == oid)


def test_select_runs_one_older_order_and_no_sibling(lab, capsys):  # noqa: F811
    a, b, c = old(lab, "Core: A", "Core: B", "Core: C")
    lab.tick()
    for oid in (a, b, c):
        item = expect(oid, "NOT_ROUTED", "older than its route")
        assert item["recommendation"].index("select") < item["recommendation"].index("create it again")
    seen = row_of(b)
    l.main(["select", b, str(seen["version"]), seen["sha256"]])
    assert "Selected for Core. It is picked up" in capsys.readouterr().out
    for _ in range(3):
        lab.tick()
    assert lab.sent("core") == 1 and l.find(b) and not owner.attempts(a) and not owner.attempts(c)
    lab.decide(b, "REQUEST_CHANGES", "Add the date")
    lab.tick()
    lab.tick()
    assert lab.sent("core") == 2 and "Add the date" in lab.threads["core"].sent[1]  # Its revision keeps the selection.
    approve(lab, b)
    assert lab.sent("core") == 2 and len(owner.inbox("alpha")["orders"]) == 2
    expect(a, "NOT_ROUTED", "older than its route")


def test_select_can_address_a_title_without_a_name(lab):  # noqa: F811
    a, b = old(lab, "Please look", "Please look too")
    version, sha = str(row_of(a)["version"]), row_of(a)["sha256"]
    with pytest.raises(l.Refused, match="add its NAME"):
        l.select(a, version, sha)
    with pytest.raises(l.Refused, match="exactly one thread"):
        l.select(a, version, sha, "Other")  # Registered, but for another project.
    assert "Selected for Mac Build." in l.select(a, version, sha, "builder")
    lab.tick()
    assert lab.sent("mac") == 1 and not owner.attempts(b)
    c, = old(lab, "Core: C")
    with pytest.raises(l.Refused, match="already names Core"):
        l.select(c, str(row_of(c)["version"]), row_of(c)["sha256"], "Mac Build")


def test_select_refuses_what_it_cannot_pin(lab):  # noqa: F811
    a, = old(lab, "Core: A")
    sha = row_of(a)["sha256"]
    for args, words in (((a, "2", sha), "not its current version"), ((a, "1", "0" * 64), "not its current version"),
                        ((a, "x", sha), "Give ORDER"), (("wo-" + "0" * 32, "1", sha), "No project here")):
        with pytest.raises(l.Refused, match=words):
            l.select(*args)
    owner.create("guest")
    g = lab.add("Core: G", project="guest")
    with pytest.raises(l.Refused, match="own owner approval"):
        l.select(g, "1", row_of(g, "guest")["sha256"])
    lab.save(after_ms=1)
    lab.threads["core"].fault = "lost"
    lab.tick()
    now = row_of(a)
    assert l.NOTES[a]["phase"] == "uncertain"
    with pytest.raises(l.Refused, match="not open. It is CLAIMED"):
        l.select(a, str(now["version"]), sha)
    assert not (q.STATE / "selected.json").exists()


def test_a_selection_is_for_exactly_what_the_owner_saw(lab):  # noqa: F811
    a, = old(lab, "Core: A")
    l.select(a, "1", row_of(a)["sha256"])
    with q.opened("alpha") as (d, s, i), s._transaction(write=True) as db:
        db.execute("UPDATE work_orders SET version=version+1 WHERE work_order_id=?", (a,))
    lab.tick()
    expect(a, "NOT_ROUTED", "changed after the owner selected it")
    assert lab.sent("core") == 0
    l.select(a, "2", row_of(a)["sha256"])
    lab.tick()
    assert lab.sent("core") == 1


def test_a_selection_lifts_no_other_check(lab):  # noqa: F811
    a, = old(lab, "Core: A")
    lab.save(daily_limit=0)
    l.select(a, "1", row_of(a)["sha256"])
    lab.tick()
    expect(a, "PICKUP_HELD", "The daily allowance is used.")
    lab.save(daily_limit=5, targets=lab.config["targets"][1:])
    lab.tick()
    expect(a, "NOT_ROUTED")
    assert lab.sent("core") == 0
    p, = old(lab, "Mac Build: P")
    with q.opened("alpha", owner=True) as (d, s, i), s._transaction(write=True) as db:
        first = db.execute("SELECT grant_id FROM scoped_grants LIMIT 1").fetchone()[0]
        db.execute("INSERT INTO scoped_grants SELECT 'earlier','x',parent_hash,identity_json,1 FROM scoped_grants WHERE grant_id=?", (first,))
        db.execute("UPDATE scoped_order_origin SET grant_id='earlier' WHERE work_order_id=?", (p,))
    assert "It still waits: It was created under access that has since ended." in l.select(p, "1", row_of(p)["sha256"])
    lab.tick()
    assert l.NOTES[p]["phase"] == "held" and p not in q.bindings(q.home("alpha")) and not owner.attempts(p)


def test_inbox_shows_what_to_select(lab):  # noqa: F811
    a = lab.add("Core: A")
    for detail in (False, True):
        o, = owner.inbox("alpha", detail)["orders"]
        with q.opened("alpha") as (d, s, i), s._transaction() as db:
            assert o["id"] == a and o["sha256"] == l.checksum(s._load_work_order(db, a)) and o["version"] == 1


# What an order asks its worker to prove

@pytest.mark.parametrize("value,words", [
    (["live_search", "browser"], 'It requires "live_search", "browser", which Core has no way to prove here.'),
    ("live_search", "must be a list"), ([""], "must be a list"), (["a", "a"], "must be a list"), ([1], "must be a list"), (None, "must be a list"),
])
def test_an_unproven_or_unclear_requirement_is_held_before_anything_is_sent(lab, value, words):  # noqa: F811
    a = lab.add("Core: verified live_search", payload=dict(required_capabilities=value))
    lab.tick()
    item = expect(a, "PICKUP_HELD", words)
    if isinstance(value, list) and len(value) == 2 and value[0] != value[1]:
        assert "No other thread registered for this project can prove it either." in item["recommendation"]
    assert lab.sent("core") == lab.sent("mac") == 0 and not owner.attempts(a)
    b = lab.add("Core: B", payload=dict(required_capabilities=[]))
    lab.tick()
    assert lab.sent("core") == 1 and l.find(b).profile["required"] == []


def test_a_requirement_reaches_the_profile_and_every_later_check(lab, monkeypatch):  # noqa: F811
    seen = [frozenset({"live_search"})]
    monkeypatch.setattr(routes, "witnessed", lambda row: seen[0] if row["name"] == "Core" else frozenset())
    b = lab.add("Mac Build: B", payload=dict(required_capabilities=["live_search"]))
    lab.tick()
    assert '"Core: "' in expect(b, "PICKUP_HELD", "Mac Build has no way")["recommendation"] and lab.sent("mac") == lab.sent("core") == 0
    a = lab.add("Core: A", payload=dict(required_capabilities=["live_search"]))
    real, l.ws.check = l.ws.check, lambda c: seen.__setitem__(0, frozenset()) or lab.reviewer
    lab.tick()  # The proof is gone by the time of the reservation.
    assert lab.sent("core") == 0 and not owner.attempts(a)
    l.ws.check = real
    seen[0] = frozenset({"live_search"})
    got = []
    monkeypatch.setattr(l, "work", lambda j, host: got.append(j) or (_ for _ in ()).throw(l.Refused("stop here")))
    lab.tick()
    j, = got
    assert j.profile["required"] == ["live_search"] and l.attest(j, j.profile, None)
    seen[0] = frozenset()
    with pytest.raises(l.Refused, match="cannot prove"):
        l.attest(j, j.profile, None)


def test_ordinary_work_is_never_shown_as_verified(lab):  # noqa: F811
    a = lab.add()
    lab.tick()
    c = reads(a)["capability"]
    assert (c["qualification"], c["reason"], c["next"]) == ("not_required", "NO_REQUIREMENT", "wait")
    assert c["required"] == c["demonstrated"] == c["unmet"] == []


@pytest.mark.parametrize("required,left,expected", [
    ([], 1, ("not_required", "NO_REQUIREMENT", "wait", [])), ([], -1, ("unavailable", "WORKER_UNAVAILABLE", "qualify", [])),
    (["live_search"], 1, ("verified", "QUALIFIED", "wait", ["live_search"])), (["live_search"], -1, ("unavailable", "WORKER_UNAVAILABLE", "qualify", [])),
])
def test_capability_projection(required, left, expected):
    class Clock:
        def _now_ms(self):
            return 1000

    p = dict(required=required, mode="configured", proof_until_ms=1000 + left, request_owner="o", worker_owner="o")
    row = dict(state="running", supervised=dict(route=dict(agent=p)), request=dict(expected_version=1))
    c = owner_agent.capability(Clock(), row, dict(blocker_code="IN_PROGRESS", listener=dict(state="observed")))
    assert (c["qualification"], c["reason"], c["next"], c["demonstrated"]) == expected
    assert c["unmet"] == (required if left < 0 else [])


# Unfinished work the listener continues itself

def test_an_attempt_that_was_never_sent_and_a_waiting_revision_stay_open(lab, monkeypatch):  # noqa: F811
    a = lab.add()
    with monkeypatch.context() as m:
        real = l.standing.install
        m.setattr(l.standing, "install", lambda *args, **kw: (real(*args, **kw), (_ for _ in ()).throw(l.Refused("The start failed."))))
        lab.tick()
    assert l.find(a).has("void.json") and lab.sent("core") == 0
    assert reads(a)["evidence_ref"] is None and expect(a, "PICKUP_WAITING", "It was not sent. Trying again.")
    lab.tick()
    lab.tick()
    assert lab.sent("core") == 1
    lab.decide(a, "REQUEST_CHANGES", "Shorter")
    lab.save(daily_limit=0)
    lab.tick()
    lab.tick()
    expect(a, "PICKUP_HELD", "The daily allowance is used.")
    lab.save(daily_limit=20)
    lab.threads["core"].busy = True
    lab.tick()
    expect(a, "PICKUP_WAITING", "busy")
    lab.threads["core"].busy = False
    lab.tick()
    approve(lab, a)
    assert lab.units(a) == (2, 0)


def test_after_a_restore_older_orders_wait_for_the_owner(lab):  # noqa: F811
    """docs/operator.md, Update and roll back: after_ms at the restore keeps every older order from starting by itself."""
    a = lab.add("Core: A")
    (q.STATE / "PAUSE").touch()
    lab.save(after_ms=l.now() + 1)
    (q.STATE / "PAUSE").unlink()
    lab.tick()
    expect(a, "NOT_ROUTED", "select")
    assert lab.sent("core") == 0


# Independent review findings. Each of these was seen to fail before its fix.

def damage(path, text="{"):
    path.write_text(text)
    path.chmod(0o600)


def test_a_restored_selection_does_not_send_again(lab, tmp_path):  # noqa: F811
    a, = old(lab, "Core: A")
    lab.save(daily_limit=0)
    l.select(a, "1", row_of(a)["sha256"])
    (q.STATE / "PAUSE").touch()
    shutil.copytree(lab.root, tmp_path / "backup")
    (q.STATE / "PAUSE").unlink()
    lab.save(daily_limit=20)
    lab.tick()
    assert lab.sent("core") == 1
    shutil.rmtree(lab.root)
    shutil.copytree(tmp_path / "backup", lab.root)
    lab.restart()
    lab.save(after_ms=l.now())
    l.main(["resume"])
    time.sleep(0.005)
    lab.tick()
    expect(a, "NOT_ROUTED", "before the start time its route has now")
    assert lab.sent("core") == 1
    l.select(a, "1", row_of(a)["sha256"])  # The owner may still decide otherwise.
    lab.tick()
    assert lab.sent("core") == 2


@pytest.mark.parametrize("title,name", [("Core: A", ()), ("Core: A", ("Core",)), ("No name", ("Core",))])
def test_a_selection_is_bound_to_one_registered_thread(lab, title, name):  # noqa: F811
    a, = old(lab, title)
    l.select(a, "1", row_of(a)["sha256"], *name)
    keep, core = lab.config["targets"], lab.config["targets"][0]
    moved = dict(keep[1], name="Core", aliases=[])
    lab.save(targets=[moved, keep[2]])
    lab.tick()
    expect(a, "NOT_ROUTED", "no longer registered as it was")
    lab.save(targets=[dict(core, name="Former"), moved, keep[2]])  # Both exist. The title now leads to the other one.
    lab.tick()
    if title != "No name":
        expect(a, "NOT_ROUTED", "leads to another thread")
        assert lab.sent("core") == 0
    assert lab.sent("mac") == 0
    lab.save(targets=[dict(core, aliases=["Kern"]), keep[2]])  # An alias is not a different worker.
    lab.tick()
    assert lab.sent("core") == 1 and lab.sent("mac") == 0


def test_a_selection_is_for_one_exact_input(lab):  # noqa: F811
    a, = old(lab, "Core: A")
    l.select(a, "1", row_of(a)["sha256"])
    with q.opened("alpha") as (d, s, i), s._transaction(write=True) as db:
        db.execute("UPDATE work_orders SET description='Something else' WHERE work_order_id=?", (a,))
    lab.tick()
    assert l.NOTES[a]["phase"] == "unrouted" and "changed after the owner selected it" in l.NOTES[a]["reason"] and lab.sent("core") == 0


def test_select_refuses_an_order_with_an_unresolved_attempt(lab, monkeypatch):  # noqa: F811
    class Crash(BaseException):
        pass

    def work(j, host):
        raise Crash

    a = lab.add()
    with monkeypatch.context() as m:
        m.setattr(l, "work", work)
        with pytest.raises(Crash):
            l.lane("alpha")
    assert row_of(a)["status"] == "OPEN" and not l.last(a).closed
    with pytest.raises(l.Refused, match="unresolved attempt"):
        l.select(a, "1", row_of(a)["sha256"])
    assert not (q.STATE / "selected.json").exists()


@pytest.mark.parametrize("text", ["[]", "null", "{", "entry", "mixed"])
def test_only_whole_selections_count(lab, text):  # noqa: F811
    a, b = old(lab, "Core: A", "Mac Build: B")
    if text in ("entry", "mixed"):
        l.select(b, "1", row_of(b)["sha256"])
        whole = l.get(q.STATE / "selected.json")[b]
        text = json.dumps({a: dict(project="alpha"), "x": None, **({b: whole} if text == "mixed" else {})})
    damage(q.STATE / "selected.json", text)
    c = lab.add("Other: C", project="beta")
    lab.save(targets=[dict(r, after_ms=1) for r in lab.config["targets"]], after_ms=1 if text == "null" else lab.config["after_ms"])
    lab.tick()
    ran = {o for o in (a, b, c) if owner.attempts(o)}
    assert c in ran and (a in ran) == (text == "null")
    assert (b in ran) == (text.count("sha256") == 1) and "selected" not in str(l.PROJECTS)


def cli(lab, tmp_path, body):  # noqa: F811
    """The reviewer's Codex command as a real program. It leaves one mark for every start."""
    log = tmp_path / "started"
    log.write_text("")
    # On Windows executable() puts one pair of quotes around the whole "#!" command, so close and reopen them before the flags.
    python = f'{sys.executable}" "-IS' if os.name == "nt" else f"{sys.executable} -IS"
    path = executable(tmp_path / "codex", f"#!{python}\nimport os,sys,time\nopen({str(log)!r},'a').write('x')\n{body}\n")
    lab.config["hosts"]["laptop"]["cli"] = str(path)
    lab.save()
    l.ws.deliver = lab.real[2]
    return path, log


@pytest.mark.parametrize("body", [
    "sys.stdout.buffer.write(b'Queued \\xff')", "sys.exit(3)", "os.kill(os.getpid(), 9)", "print('something else')",
])
def test_a_review_request_that_started_is_never_repeated(lab, tmp_path, body):  # noqa: F811
    path, log = cli(lab, tmp_path, body)
    a = lab.add()
    for _ in range(4):
        lab.tick()
    assert log.read_text() == "x" and l.NOTES[a]["phase"] == "review uncertain"


def test_any_failure_after_the_start_is_unconfirmed(lab, tmp_path, monkeypatch):  # noqa: F811
    path, log = cli(lab, tmp_path, "")
    for exc in (OSError("pipe"), ValueError("frame"), subprocess.TimeoutExpired("codex", 20)):
        with monkeypatch.context() as m:
            m.setattr(subprocess.Popen, "communicate", lambda self, *a, **kw: (_ for _ in ()).throw(exc))
            assert l.ws.deliver(l.config(), "hello") is None
    path.unlink()
    with pytest.raises(routes.Setup):
        l.ws.deliver(l.config(), "hello")


@pytest.mark.parametrize("code", ["native_reply_lost", "native_timeout", "native_invalid_frame"])
def test_one_thread_that_stops_codex_leaves_its_host_to_the_others(lab, code):  # noqa: F811
    lab.config["targets"][0]["host"] = "laptop"
    lab.save()
    mac, calls, real = lab.threads["mac"].tid, [], l.routes.connect

    @kit.contextmanager
    def connect(c, row):
        calls.append(row["name"])
        if row["thread"] == mac:
            raise routes.dt.Hold(code)
        with real(c, row) as thread:
            yield thread

    l.routes.connect = connect
    a, b = lab.add("Mac Build: A"), lab.add("Core: B")
    l.tick(wait=True)
    assert lab.sent("core") == 1 and l.find(b) and calls == ["Mac Build", "Core"]
    assert not l.waiting("host laptop") and l.waiting("thread " + mac)
    expect(a, "PICKUP_WAITING", "stops answering when this thread is opened")
    lab.add("Other: C", project="beta")
    lab.add("Core: D")
    for _ in range(3):  # With retry delays in force it is not tried first again.
        l.tick(wait=True)
    assert lab.sent("core") == 2 and lab.sent("other") == 1 and calls.count("Mac Build") == 1
    lab.config["targets"] = [r for r in lab.config["targets"] if r["thread"] != mac]
    lab.save()
    lab.tick()
    assert l.NOTES[a]["phase"] == "unrouted"


def test_a_lost_host_costs_two_tries_for_many_threads(lab):  # noqa: F811
    template, calls = lab.config["targets"][0], []
    many = [dict(template, name=f"Worker {n}", role="worker", thread=f"00000000-0000-4000-8000-00000000000{n}") for n in range(6)]
    lab.save(targets=many)

    @kit.contextmanager
    def connect(c, row):
        calls.append(row["name"])
        raise routes.dt.Hold("native_timeout")
        yield

    l.routes.connect = connect
    ids = [lab.add(f"Worker {n}: go") for n in range(6)]
    l.tick(wait=True)
    assert len(calls) == 2 and all("not reachable" in l.NOTES[o]["reason"] for o in ids)
    l.tick(wait=True)
    assert len(calls) == 2
    l.RETRY["host desktop"] = (0, 15000)  # Its delay is over. One try is enough to see that nothing changed.
    l.tick(wait=True)
    assert len(calls) == 3


def passing(monkeypatch):
    """Passes every five seconds on a simulated clock, with the real retry delays."""
    t, real = [0], l.now
    monkeypatch.setattr(l, "now", lambda: real() + t[0] * 1000)

    def run(seconds, done=lambda: False):
        end = t[0] + seconds
        while t[0] < end and not done():
            l.tick(wait=True)
            t[0] += 5
        return t[0]
    return run


@pytest.mark.parametrize("away", [60, 3600])
def test_a_host_that_was_away_is_used_soon_after_it_returns(lab, monkeypatch, away):  # noqa: F811
    run, bad = passing(monkeypatch), {"Core"}
    calls = failing(lab, bad)
    a = lab.add()
    run(away)
    assert len(calls) <= away / 15 + 1 and "not reachable" in l.NOTES[a]["reason"]  # One try for each delay, no more.
    seen = len(calls)
    back = run(60, lambda: len(calls) > seen)  # The worst moment to return is right after a failed try.
    bad.clear()
    assert run(60, lambda: lab.sent("core")) - back <= 20
    run(60)
    assert lab.sent("core") == 1 == len(owner.attempts(a))


def sent_then_lost(lab, bad, *titles):  # noqa: F811
    """Each order is sent once, then its connection is lost and its thread is out of reach. The answers are ready there."""
    found = []
    for title, name in titles:
        lab.threads[name].fault = "lost"
        found.append(lab.add(title))
        for _ in found:  # The attempt before it first gives up the route.
            lab.tick()
        lab.threads[name].fault = None
        assert lab.sent(name) == 1 and l.NOTES[found[-1]]["phase"] == "uncertain"
        bad.add(title.split(":")[0])
    for _, name in titles:
        lab.threads[name].finish()
    l.RETRY.clear()
    return found


@pytest.mark.parametrize("released", [True, False])
@pytest.mark.parametrize("away", [60, 3600])
def test_a_sent_order_is_read_back_soon_after_its_host_returns(lab, monkeypatch, away, released):  # noqa: F811
    run, bad = passing(monkeypatch), set()
    calls = failing(lab, bad)
    a, = sent_then_lost(lab, bad, ("Core: A", "core"))
    if released:
        l.release(l.last(a), replaced=True)
    del calls[:]
    run(away)
    assert away / 30 <= len(calls) <= away / 15 + 2 and l.NOTES[a]["phase"] == "uncertain"
    seen = len(calls)
    back = run(60, lambda: len(calls) > seen)  # The worst moment to return is right after a failed try.
    bad.clear()
    assert run(60, lambda: lab.status(a)["status"] == "SUBMITTED") - back <= 20
    approve(lab, a)
    assert lab.sent("core") == 1 == len(owner.attempts(a)) and lab.units(a) == (1, 0)


def test_readbacks_share_the_tries_at_an_absent_host(lab, monkeypatch):  # noqa: F811
    """One try for each host delay, in turns, so one thread that never opens cannot keep another answer waiting."""
    run, bad = passing(monkeypatch), set()
    calls = failing(lab, bad)
    a, b = sent_then_lost(lab, bad, ("Core: A", "core"), ("Mac Build: B", "mac"))
    del calls[:]
    run(1800)
    assert len(calls) <= 1800 / 15 + 2 and min(calls.count(n) for n in bad) >= 50
    for name, oid in (("Core", a), ("Mac Build", b)):
        start = run(5)
        bad.discard(name)
        assert run(120, lambda: lab.status(oid)["status"] == "SUBMITTED") - start <= 50
    assert lab.sent("core") == lab.sent("mac") == 1


@pytest.mark.parametrize("problem", ["refused", "reading"])
def test_a_sent_order_whose_own_thread_fails_still_backs_off(lab, monkeypatch, problem):  # noqa: F811
    """Codex refuses the thread, or opens it and then breaks on its history. Neither is an absent host."""
    run, bad = passing(monkeypatch), set()
    calls = failing(lab, bad)
    a, = sent_then_lost(lab, bad, ("Core: A", "core"))
    l.release(l.last(a), replaced=True)
    bad.clear()
    real = l.routes.connect

    @kit.contextmanager
    def connect(c, row):
        with real(c, row) as thread:
            if problem == "refused":
                raise l.routes.dt.Hold("native_refused")
            yield thread

    def reconcile(*_):
        raise l.routes.dt.Hold("native_reply_lost")

    l.routes.connect = connect
    if problem == "reading":
        monkeypatch.setattr(l.routes.Worker, "reconcile", reconcile)
    del calls[:]
    run(3600)
    assert 5 <= len(calls) <= 10 and l.RETRY[a][1] == 900000 and l.NOTES[a]["phase"] == "uncertain"
    assert lab.sent("core") == 1


def test_a_sent_order_backs_off_when_another_thread_there_answers(lab, monkeypatch):  # noqa: F811
    """Its host works, so the thread itself is at fault. The wait grows each time that is seen."""
    run, bad = passing(monkeypatch), set()
    calls = failing(lab, bad)
    a, = sent_then_lost(lab, bad, ("Core: A", "core"))
    l.release(l.last(a), replaced=True)
    key, waits = "thread " + lab.threads["core"].tid, []
    for _ in range(4):
        seen = calls.count("Core")
        run(1000, lambda: calls.count("Core") > seen)
        l.answered(next(r for r in lab.config["targets"] if r["name"] == "Mac Build"), True)
        waits.append(l.RETRY[key][0] - l.now())
    assert [round(w / 15000) for w in waits] == [1, 2, 4, 8]
    assert lab.sent("core") == 1


def test_a_turn_that_still_runs_is_read_back_soon_after_it_ends(lab, monkeypatch):  # noqa: F811
    run = passing(monkeypatch)
    a = lab.add("Core: A")
    lab.threads["core"].fault = "lost"
    lab.tick()
    lab.threads["core"].fault = None
    l.release(l.last(a), replaced=True)
    run(1800)
    assert l.NOTES[a]["phase"] == "uncertain" and "still running" in l.NOTES[a]["reason"]
    lab.threads["core"].finish()
    start = run(5)
    assert run(60, lambda: lab.status(a)["status"] == "SUBMITTED") - start <= 20
    assert lab.sent("core") == 1


def test_two_failing_threads_never_add_up_to_a_long_wait(lab, monkeypatch):  # noqa: F811
    run, bad = passing(monkeypatch), ["Mac Build", "Bad B"]
    calls = failing(lab, set(bad))
    for name in bad:
        lab.add(name + ": x")
    run(3600)
    seen = len(calls)
    start = run(60, lambda: len(calls) > seen)
    a = lab.add("Core: healthy")
    assert run(60, lambda: lab.sent("core")) - start <= 20
    del calls[:]
    run(1800)
    assert lab.sent("core") == 1 == len(owner.attempts(a)) and len(calls) <= 1800 / 15 + 2  # Together they cost what one absent host costs.


@pytest.mark.parametrize("text", ["", "[]"])
@pytest.mark.parametrize("name", ["uncertain.json", "roles.json"])
def test_a_damaged_attempt_holds_only_itself(lab, name, text):  # noqa: F811
    a = uncertain(lab, "vanish")
    paused = q.home("alpha") / "paused"
    paused.touch()
    damage(l.last(a).path / name, text)
    b, c = lab.add("Other: B", project="beta"), None
    lab.tick()  # One paused project with a damaged file is no reason to stop the others.
    assert lab.sent("other") == 1 and owner.attempts(b)
    assert l.NOTES[a]["phase"] == "uncertain"
    paused.unlink()
    c = lab.add("Mac Build: C")
    for _ in range(4):
        lab.tick()
    assert lab.sent("mac") == 1 and owner.attempts(c) and lab.sent("core") == 1 and len(owner.attempts(a)) == 1
    expect(a, "RECONCILE", "never sent again" if name == "uncertain.json" else "roles.json cannot be read")
    approve(lab, c)
    assert owner.maintain("alpha", 90000000) == "renewed"


def test_a_damaged_review_record_holds_only_its_revision(lab):  # noqa: F811
    a = lab.add()
    lab.tick()
    lab.tick()
    lab.decide(a, "REQUEST_CHANGES", "Shorter")
    lab.save(daily_limit=0)
    lab.tick()
    damage(l.last(a).path / "done.json")
    lab.save(daily_limit=20)
    b = lab.add("Mac Build: B")
    lab.tick()
    lab.tick()
    expect(a, "PICKUP_HELD", "done.json cannot be read")
    assert lab.sent("mac") == 1 and owner.attempts(b) and lab.sent("core") == 1


def reviewer_session(monkeypatch, lab, tmp_path, answer):  # noqa: F811
    @kit.contextmanager
    def session(c):
        call = lambda method, **p: answer(method)
        call.init = dict(codexHome=str(tmp_path))
        yield call

    monkeypatch.setattr(l.ws, "session", session)
    l.ws.check = lab.real[1]


def test_a_refused_reviewer_thread_holds_new_work(lab, tmp_path, monkeypatch):  # noqa: F811
    def answer(method):
        if method == "account/read":
            return dict(account=dict(type="chatgpt", email="reviewer@example.invalid"))
        raise ValueError((method, -32600))  # What ws.session() makes of a refusal by Codex.

    reviewer_session(monkeypatch, lab, tmp_path, answer)
    a = lab.add()
    lab.tick()
    expect(a, "PICKUP_HELD", "Codex refused the reviewer thread")
    assert lab.sent("core") == 0 and "refused the reviewer" in l.PROJECTS["alpha"]


def test_a_reviewer_setup_error_holds_new_work(lab):  # noqa: F811
    l.ws.check = lab.real[1]
    lab.config["hosts"]["laptop"]["cli"] = str(lab.root / "gone")
    lab.save()
    a = lab.add()
    lab.tick()
    expect(a, "PICKUP_HELD", "The reviewer cannot be used. The Codex program was not found")
    assert lab.sent("core") == 0


@pytest.mark.parametrize("exc", [ConnectionError("x"), TimeoutError("x"), subprocess.TimeoutExpired("codex", 10), subprocess.CalledProcessError(1, "codex")])
def test_a_connection_failure_neither_holds_nor_clears(lab, exc):  # noqa: F811
    def away(c):
        raise exc

    good, l.ws.check = l.ws.check, away
    a = lab.add()
    lab.tick()
    assert lab.sent("core") == 1 and l.find(a)
    lab.reviewer, l.ws.check = dict(eligible=False, ready=False), good
    b = lab.add("Mac Build: B")
    lab.tick()
    l.ws.check = away
    lab.tick()
    lab.restart()  # Not even a restart takes back what was confirmed.
    lab.tick()
    expect(b, "PICKUP_HELD", "does not match its registration")
    assert lab.sent("mac") == 0
    lab.reviewer, l.ws.check = dict(eligible=True, ready=True), good
    lab.tick()
    assert lab.sent("mac") == 1 and not (q.STATE / "reviewer-hold.json").exists()


def test_a_project_that_needs_its_own_approval_is_let_go_once(lab, monkeypatch):  # noqa: F811
    a, touched, real = lab.add("No name"), [], l.attention.clear_pickup
    lab.tick()
    assert "pickup" in reads(a)
    monkeypatch.setattr(l.attention, "clear_pickup", lambda s: (touched.append(1), real(s)))
    lab.save(separate_authority=["guest", "alpha"])
    lab.tick()
    lab.tick()
    assert touched == [1] and a not in l.NOTES
    store_time(monkeypatch, l.FRESH_MS + 1000)
    item = reads(a)
    assert "pickup" not in item and item["reason"] == "NOT_DISPATCHED"
    lab.save(separate_authority=["guest"])
    lab.tick()
    expect(a, "NOT_ROUTED")


def test_reasons_are_renewed_while_the_lane_is_busy(lab, monkeypatch):  # noqa: F811
    core = lab.threads["core"]
    core.gate.clear()
    b = lab.add("Mac Build: B")
    launch = q.call("alpha", "request_worker", dict(work_order_id=b, expected_version=1, builder_id="someone", model="gpt-test", idempotency_key="m"))
    lab.add("Core: A")
    l.tick()
    until(lambda: lab.sent("core") == 1)
    until(lambda: l.tick() and "manual worker" in l.NOTES.get(b, {}).get("reason", ""))
    with q.opened("alpha") as (d, s, i), s._transaction(write=True) as db:
        db.execute("UPDATE launches SET record=json_set(record,'$.expires_at_ms',1) WHERE launch_id=?", (launch["launch_id"],))
    l.LANES["desk alpha"].join(20)
    with monkeypatch.context() as m:
        m.setattr(l.attention, "record_pickup", lambda *args, **kw: (_ for _ in ()).throw(OSError("locked")))
        l.VIEWS.clear()
        l.desk(l.config(), "alpha")
        assert "on this computer" in l.PROJECTS["alpha"] and "host" not in l.PROJECTS["alpha"]
    l.desk(l.config(), "alpha")
    assert l.NOTES[b]["reason"] == l.NEXT and "alpha" not in l.PROJECTS and l.LANES["alpha"].is_alive()
    core.gate.set()


@pytest.mark.parametrize("fault,phase", [("vanish", "uncertain"), (None, "awaiting review")])
def test_a_slow_desk_does_not_overwrite_what_the_lane_recorded(lab, monkeypatch, fault, phase):  # noqa: F811
    a, real, hold, inside = lab.add(), l.on_hold, threading.Event(), threading.Event()

    def on_hold(c, project):
        if threading.current_thread().name == "slow desk":
            inside.set()
            hold.wait(20)
        return real(c, project)

    monkeypatch.setattr(l, "on_hold", on_hold)
    t = threading.Thread(target=l.desk, args=(l.config(), "alpha"), name="slow desk")
    t.start()
    assert inside.wait(20)
    lab.threads["core"].fault = fault
    l.lane("alpha")
    hold.set()
    t.join(20)
    assert l.NOTES[a]["phase"] == phase and snapshot(a)["pickup"]["state"] == phase


def test_the_connector_falls_back_to_the_view_the_reads_give(lab):  # noqa: F811
    lab.add("Core: first")
    lab.tick()
    lab.tick()
    a = lab.add("No name here")
    assert display.pickup("alpha", a).startswith("Not routed.")  # Nobody can read it yet, so its title is all there is.
    for _ in range(2):
        owner.maintain("alpha", 90000000)
    assert a in q.bindings(q.home("alpha")) and "pickup" in reads(a)  # reads() compares it with the connector.


@pytest.mark.parametrize("record", ["x", "null", "[]", "{}", '{"orders":[],"project":null,"until_ms":1}',
                                    '{"orders":{"a":{"state":"held"}},"project":null,"until_ms":9999999999999}',
                                    '{"orders":{},"project":{"state":"held","detail":""},"until_ms":9999999999999}'])
def test_a_damaged_view_is_no_view(lab, record):  # noqa: F811
    a = lab.add("No name")
    lab.tick()
    with q.opened("alpha") as (d, s, i), s._transaction(write=True) as db:
        db.execute("UPDATE pickup_view SET record=?", (record,))
    item = reads(a)
    assert "pickup" not in item and item["reason"] == "NOT_DISPATCHED" and "Not routed" in display.pickup("alpha", a)


def test_an_order_with_another_binding_is_not_started(lab):  # noqa: F811
    a, b = lab.add("Core: A"), lab.add("Core: B")
    (q.STATE / "PAUSE").touch()
    lab.tick()
    d = q.home("alpha")
    pins = q.bindings(d)
    owner.save_pins(d, [dict(p, generation=p["generation"] + (oid == a)) for oid, p in pins.items()])
    (q.STATE / "PAUSE").unlink()
    lab.tick()
    assert l.NOTES[a]["phase"] == "held" and "ANOTHER_BINDING" in l.NOTES[a]["reason"]
    assert not owner.attempts(a) and owner.attempts(b) and q.bindings(d)[a]["generation"] == pins[a]["generation"] + 1


# Lost files, failing threads and an unreachable reviewer

def failing(lab, bad):  # noqa: F811
    """Every thread on one host. Opening one named in bad ends its connection."""
    for r in lab.config["targets"]:
        r["host"] = "laptop"
    for name in ("Bad B", "Bad C"):
        lab.threads[name] = kit.Thread(str(kit.uuid.uuid4()))
        lab.config["targets"].append(dict(lab.config["targets"][1], name=name, aliases=[], thread=lab.threads[name].tid))
    lab.save()
    calls, real = [], l.routes.connect

    @kit.contextmanager
    def connect(c, row):
        calls.append(row["name"])
        if row["name"] in bad:
            raise routes.dt.Hold("native_reply_lost")
        with real(c, row) as thread:
            yield thread

    l.routes.connect = connect
    return calls


@pytest.mark.parametrize("bad", [["Mac Build", "Bad B"], ["Mac Build", "Bad B", "Bad C"]])
@pytest.mark.parametrize("all_down_first", [False, True])
def test_a_healthy_thread_gets_its_turn_beside_failing_ones(lab, bad, all_down_first):  # noqa: F811
    names = set(bad) | ({"Core"} if all_down_first else set())
    calls = failing(lab, names)
    for name in bad:
        lab.add(name + ": x")
    lab.add("Core: healthy")
    if all_down_first:
        for _ in range(5):  # The whole host is away long enough for every thread to have failed.
            lab.tick()
        assert set(calls) == names and lab.sent("core") == 0
        names.discard("Core")
    for _ in range(5):  # Each pass is one expiry of every delay.
        del calls[:]
        lab.tick()
        assert len(calls) <= 3
    assert lab.sent("core") == 1


def test_only_the_places_of_one_host_change(lab):  # noqa: F811
    rows = [dict(host=h, thread=t) for h, t in (("a", "1"), ("b", "2"), ("a", "3"), ("b", "4"), ("a", "5"), ("a", "1"))]
    ready = [(n, r) for n, r in enumerate(rows)]
    l.FAILED.clear()
    assert l.fair(ready) == ready
    l.FAILED.update(a={"3": True, "1": True}, c={"2": True})
    assert [n for n, _ in l.fair(ready)] == [4, 1, 2, 3, 0, 5]
    l.FAILED.clear()


@pytest.mark.parametrize("how", ["{}", "no builder", "another builder", "missing", "missing with its setup"])
def test_a_sent_attempt_is_never_voided_for_want_of_its_roles(lab, how):  # noqa: F811
    a = uncertain(lab, "vanish")
    j = l.last(a)
    roles, was = j.path / "roles.json", j.get("roles.json")
    if how.startswith("missing"):
        roles.unlink()
        if "setup" in how:
            (j.path / "setup.json").unlink()
    else:
        damage(roles, json.dumps({"{}": {}, "no builder": dict(was, builder=""), "another builder": dict(was, builder="owner-builder-0")}[how]))
    b = lab.add("Mac Build: B")
    for _ in range(4):
        lab.tick()
    assert not j.closed and len(owner.attempts(a)) == 1 and lab.sent("core") == 1 and l.allowance(l.config()) == 18
    assert lab.sent("mac") == 1 == len(owner.attempts(b)) and lab.units(a) == (0, 1)
    expect(a, "RECONCILE", "roles.json cannot be read")
    l.put(roles, was)  # Once the owner puts it back, the answer can still be read.
    with pytest.raises(l.Refused, match="does not show"):
        l.reconcile_command(l.find(a))


def test_an_attempt_set_up_without_known_roles_is_held(lab, monkeypatch):  # noqa: F811
    """Its worker was enrolled and nothing says as whom, so it is not simply started again."""
    class Crash(BaseException):
        pass

    def install(*args, **kw):
        raise Crash

    a = lab.add()
    with monkeypatch.context() as m:
        m.setattr(l.standing, "install", install)
        with pytest.raises(Crash):
            l.lane("alpha")
    j = l.last(a)
    assert j.has("setup.json")
    damage(j.path / "roles.json", "{}")
    lab.restart()
    for _ in range(3):
        lab.tick()
    assert not j.closed and len(owner.attempts(a)) == 1 and lab.sent("core") == 0 and l.NOTES[a]["phase"] == "uncertain"


@pytest.mark.parametrize("text", ["", "{}", None])
@pytest.mark.parametrize("name", ["reservation.json", "dispatcher.private"])
def test_a_lost_reservation_or_key_frees_the_route(lab, monkeypatch, name, text):  # noqa: F811
    monkeypatch.setattr(l, "GRACE_MS", 10**9)
    a = uncertain(lab)
    path = l.last(a).path / name
    was = path.read_text()
    assert not l.last(a).has("released.json")
    path.unlink() if text is None else damage(path, text)
    b = lab.add("Mac Build: B")
    monkeypatch.setattr(l, "GRACE_MS", 0)
    lab.threads["core"].reachable = False
    for _ in range(4):
        lab.tick()
    assert lab.sent("mac") == 1 == len(owner.attempts(b)) and lab.sent("core") == 1
    assert not (path.parent / "void.json").exists() and lab.units(a) == (0, 1)
    damage(path, was)
    lab.threads["core"].reachable = True
    lab.threads["core"].finish()
    lab.tick()
    lab.tick()
    approve(lab, a)  # The route was replaced, not withdrawn, so its answer still counts.
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)


def test_only_a_route_the_listener_made_is_freed(lab):  # noqa: F811
    uncertain(lab, "vanish")
    with q.opened("alpha", owner=True) as (d, s, i):
        def live():
            with s._transaction() as db:
                return db.execute("SELECT count(*) FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL", (route["peer_id"],)).fetchone()[0]

        route, _ = owner.route_of(s)
        with s._transaction(write=True) as db:
            db.execute("UPDATE supervised_route SET route=?", (json.dumps(dict(route, builder="someone")),))
        owner.free(s)
        assert live() == 1
        with s._transaction(write=True) as db:
            db.execute("UPDATE supervised_route SET route=?", (json.dumps(route),))
        owner.free(s)
        assert live() == 0


@pytest.mark.parametrize("said", ["", "not json", "{}", "[]", '{"socketPath": null}', '{"socketPath": ""}'])
def test_a_reviewer_daemon_that_is_not_running_is_out_of_reach(lab, tmp_path, said):  # noqa: F811
    cli(lab, tmp_path, f"print({said!r})")
    l.ws.check = lab.real[1]
    a = lab.add()
    lab.tick()
    assert lab.sent("core") == 1 and l.find(a) and not (q.STATE / "reviewer-hold.json").exists()


def test_our_own_lock_says_nothing_about_a_host(lab):  # noqa: F811
    failing(lab, {"Mac Build"})
    a = lab.add("Mac Build: A")
    lab.add("Core: B")
    with l.writer(lab.config["targets"][0]):
        lab.tick()
    assert "not reachable" in l.NOTES[a]["reason"] and l.waiting("host laptop") and not l.waiting("thread " + lab.threads["mac"].tid)


def test_a_hold_cleared_while_it_is_read_is_no_hold(lab, monkeypatch):  # noqa: F811
    path, real = q.STATE / "reviewer-hold.json", l.get
    damage(path, json.dumps(dict(reviewer="x", reason="y")))

    def get(p):
        if p == path:
            p.unlink(missing_ok=True)
        return real(p)

    monkeypatch.setattr(l, "get", get)
    assert l.reviewer_hold(l.config()) is None


def test_a_hold_is_for_the_reviewer_it_was_recorded_for(lab):  # noqa: F811
    good = l.ws.check
    lab.reviewer = dict(eligible=False, ready=False)
    a = lab.add()
    lab.tick()
    expect(a, "PICKUP_HELD", "does not match its registration")
    l.ws.check = unreachable
    lab.tick()
    assert lab.sent("core") == 0
    lab.save(reviewer=dict(lab.config["reviewer"], account="another@example.invalid"))  # Nothing is known about this one.
    lab.tick()
    assert lab.sent("core") == 1
    l.ws.check = good


def test_every_wait_for_a_refused_thread_has_its_reason(lab):  # noqa: F811
    a = uncertain(lab, "vanish")
    lab.add("Mac Build: x")
    lab.tick()
    lab.tick()
    assert l.last(a).has("released.json")
    b = lab.add("Core: B")

    @kit.contextmanager
    def connect(c, row):
        raise routes.dt.Hold("native_refused")
        yield

    l.routes.connect = connect
    lab.tick()
    expect(b, "PICKUP_WAITING", "Core: Codex refused that thread.")


def test_a_review_request_that_may_have_gone_out_is_not_called_waiting(lab, monkeypatch):  # noqa: F811
    real = l.put_once

    def put_once(path, obj):
        if path.name == "review-queue.json":
            raise OSError("disk full")
        real(path, obj)

    monkeypatch.setattr(l, "put_once", put_once)
    a = lab.add()
    lab.tick()
    for _ in range(3):
        lab.tick()
        assert l.NOTES[a] == dict(project="alpha", phase="review uncertain")
    assert len(lab.delivered) == 1


def test_lanes_and_desks_together(lab, monkeypatch):  # noqa: F811
    """No pass waits for another here. Everything is sent once, reviewed once, and always readable with its reason."""
    monkeypatch.setattr(l, "later", lambda key: l.RETRY.__setitem__(key, (l.now() + 50, 50)))
    names = [("Core", "alpha"), ("Mac Build", "alpha"), ("Other", "beta")]
    ids, stop, wrong = [], threading.Event(), []
    states = {s for s, _, _ in ACTS.values()} | {"running", "awaiting review"}

    def reader():
        while not stop.is_set():
            for oid, project in list(ids):
                try:
                    seen = snapshot(oid, project)
                except PermissionError:
                    continue  # Not bound yet.
                except Exception as exc:
                    wrong.append(repr(exc))
                else:
                    if seen.get("pickup", {}).get("state", "waiting") not in states:
                        wrong.append(seen["pickup"])

    readers = threading.Thread(target=reader)
    readers.start()
    try:
        for n in range(9):
            name, project = names[n % 3]
            ids.append((lab.add(f"{name}: job {n}", project=project), project))
            lab.threads["mac"].busy, lab.threads["other"].reachable = n % 4 == 1, n % 5 != 2
            l.tick()
        lab.threads["mac"].busy, lab.threads["other"].reachable = False, True

        def settled():
            l.tick()
            for oid, _ in ids:
                j = l.last(oid)
                if j and j.has("review-queue.json") and not j.closed and lab.status(oid, j.project)["status"] == "SUBMITTED":
                    lab.decide(oid)
            return all(lab.status(*o)["status"] == "APPROVED" for o in ids)

        until(settled, 40)
    finally:
        stop.set()
        readers.join(20)
    titles = [json.loads(text)["title"] for t in lab.threads.values() for text in t.sent]
    assert not wrong and len(titles) == len(set(titles)) == len(ids) == len(lab.delivered)
    assert all(lab.units(*o) == (1, 0) for o in ids)


# Setup

IDENTITY = r"""
import json, sys
log, thread = sys.argv[1], json.loads(sys.argv[2])
for line in sys.stdin:
    m = json.loads(line)
    with open(log, "a") as f: f.write(m["method"] + "\n")
    if "id" not in m: continue
    if m["method"] == "initialize": r = dict(codexHome="/home/.codex")
    elif m["method"] == "account/read": r = dict(userId="u", account=dict(type="chatgpt", email="e", workspaceName="n"))
    elif thread: r = dict(thread=thread)
    else:
        print(json.dumps(dict(id=m["id"], error=dict(code=-1, message="no such thread"))), flush=True)
        continue
    print(json.dumps(dict(id=m["id"], result=r)), flush=True)
"""


@pytest.mark.parametrize("change,words", [
    ({}, None), (dict(cwd="/other"), "That thread works in /other, not in /w."), (dict(attachedToThreadId="x"), "attached to another thread"),
    ("missing", "Codex refused that thread"), ("away", "That host is not reachable"), ("reviewer", "That is the reviewer thread"),
    ("host", "not enrolled"), ("cli", "program was not found"), ("id", "full thread ID"),
])
def test_identify_answers_in_one_plain_line(lab, tmp_path, monkeypatch, capsys, change, words):  # noqa: F811
    monkeypatch.setattr(sys, "path", sys.path[:])
    for name, module in dict(queues=q, routes=routes, targets=targets).items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = kit_spec("identify")
    script, log, tid = tmp_path / "app.py", tmp_path / "log", lab.threads["core"].tid
    script.write_text(IDENTITY)
    thread = dict(id=tid, model="m", modelProvider="openai", cwd="/w", projectId="p")
    if isinstance(change, dict):
        thread.update(change)
    if change not in ("host", "cli"):
        args = ["-c", "pass"] if change == "away" else [str(script), str(log), json.dumps({} if change == "missing" else thread)]
        monkeypatch.setattr(routes, "command", lambda c, host: [sys.executable, "-I", *args])
    if change == "cli":
        lab.config["hosts"]["laptop"]["cli"] = str(tmp_path / "gone")
        lab.save()
    given = ["alpha", "New", "elsewhere" if change == "host" else "laptop", tid, "core", "/w"]
    if change == "reviewer":
        given[3] = lab.config["reviewer"]["thread"]
    if change == "id":
        given[3] = "not-an-id"
    if words is None:
        spec.main(given)
        row = json.loads(capsys.readouterr().out)
        assert row["thread"] == tid and not targets.problem(lab.config, row)
    else:
        with pytest.raises(SystemExit) as stopped:
            spec.main(given)
        assert words in str(stopped.value) and "\n" not in str(stopped.value) and not capsys.readouterr().out
    if log.exists():
        assert not {"thread/resume", "turn/start"} & set(log.read_text().split())


def kit_spec(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location("checked_" + name, kit.OWNED / "activation" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_identify_as_a_command_never_shows_a_traceback(lab, tmp_path):  # noqa: F811
    _, started = cli(lab, tmp_path, "")
    env = dict(SWARMARIUM_OWNER_HOME=str(lab.root), PYTHONPATH=str(kit.OWNED.parent), PYTHONDONTWRITEBYTECODE="1", PATH="/usr/bin:/bin")
    command = [sys.executable, str(kit.OWNED / "activation" / "identify.py")]
    given = ("alpha", "New", "laptop", lab.threads["core"].tid, "core", "/w")
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]  # Python cannot load sockets without it.
        # The command as the owner runs it. It refuses before it starts the host's program and changes nothing.
        before = {p: p.read_bytes() for p in lab.root.rglob("*") if p.is_file()}
        done = subprocess.run([*command, *given], env=env, capture_output=True, text=True, timeout=60)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", "Owner services need macOS or Linux. Run identify.py there.\n")
        assert not started.read_text() and before == {p: p.read_bytes() for p in lab.root.rglob("*") if p.is_file()}
        # Real owner services refuse Windows. Set the switch for offline checks in the child too, as the lab does here, then run the same file.
        command[1:1] = ["-c", "import runpy,sys; sys.path.insert(0,sys.argv[1]); import queues; queues.DISPOSABLE=True; "
                        "del sys.argv[:2]; runpy.run_path(sys.argv[0],run_name='__main__')", str(kit.OWNED)]
    lab.config["hosts"]["laptop"]["cli"] = str(lab.root / "gone")
    lab.save()
    for args in ((), given):
        done = subprocess.run([*command, *args], env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode and not done.stdout and len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert "program was not found" in done.stderr
