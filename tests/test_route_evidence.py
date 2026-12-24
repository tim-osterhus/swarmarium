"""Demonstrated tools and included usage on configured routes. The product's own listener, stores, transport and review over real
pipes to a synthetic app server. Only the program that would be Codex is replaced. Every name and address here is made up."""
import json
import sys

import pytest

from swarmarium import billing
from tests.test_removal_pickup import approve, creator_mcp, kit, l, lab, owner, q, routes, until  # noqa: F401

APP = r"""
import json, os, sys, time, uuid
path = sys.argv[1]
def load():
    with open(path) as f: return json.load(f)
def store(s):
    with open(path + ".new", "w") as f: json.dump(s, f)
    os.replace(path + ".new", path)
def send(**m): print(json.dumps(m), flush=True)
def item(i, turn): return dict(i, id=i["id"] + "-" + turn["id"][:8])
for line in sys.stdin:
    m = json.loads(line); method, p = m["method"], m.get("params", {}); s = load()
    s["calls"].append(method); store(s)
    ev = lambda name, **d: send(method=name, params=dict(d, threadId=s["tid"]))
    thread = dict(id=s["tid"], model=s["model"], modelProvider="openai", cwd="/w", projectId="p", reasoningEffort="high",
                  status=dict(type="idle"), canAcceptDirectInput=True)
    if method == "initialized": continue
    if method in s["die"]: sys.exit(0)
    if method in s["refuse"] or method in s["refuse_after"] and s["starts"]:
        send(id=m["id"], error=dict(code=-32601, message="unknown method")); continue
    if method in s.get("busy_after", []) and s["starts"]:
        send(id=m["id"], error=dict(code=-32600, message="thread has an active writer")); continue
    if method == "initialize": r = dict(codexHome="/home/.codex", userAgent=s["program"])
    elif method == "account/read":
        r = dict(userId="u", account=dict(type="chatgpt", email="e", workspaceName="n"), workspaceRouting=dict(chatgptAccountId=s["account"]))
    elif method == "account/rateLimits/read":
        r = s["later"] if s["later"] and s["starts"] else s["usage"]
    elif method == "config/read": r = dict(config=s["config_later"] if s["config_later"] and s["starts"] else s["config"], origins={})
    elif method == "thread/queue/list": r = dict(data=[], nextCursor=None)
    elif method in ("thread/read", "thread/resume"): r = dict(thread=dict(thread, turns=s["turns"] if p.get("includeTurns") else []))
    elif method == "turn/interrupt":
        s["turns"][-1]["status"] = "interrupted"; store(s); r = {}
    elif method == "turn/start":
        turn = dict(id=str(uuid.uuid4()), status="completed", completedAt=int(time.time()) + 1 if s["dated"] else None)
        first = dict(type="userMessage", id="u", clientId=p["clientUserMessageId"], content=p["input"])
        last = dict(type="agentMessage", id="a", phase="final_answer", text="Checked the entry")
        turn["items"] = [first, *(item(i, turn) for i in s["plan"]), last]
        live = [first, *(item(i, turn) for i in (s["plan"] if s["live"] is None else s["live"])), last]
        if s["hang"]: turn["status"] = "inProgress"
        s["turns"].append(turn); s["starts"].append(p["input"][0]["text"]); store(s)
        open(path + ".start" + str(len(s["starts"])), "x").close()  # Never replaced, so a test may poll it while this runs.
        if s["drop"]:
            time.sleep(1.1); sys.exit(0)
        send(id=m["id"], result=dict(turn=dict(id=turn["id"], status="inProgress")))
        for i in live[:-1]:
            ev("item/started", turnId=turn["id"], item=i); ev("item/completed", turnId=turn["id"], item=i)
        for update in s["updates"]: send(method="account/rateLimits/updated", params=dict(rateLimits=update))
        if s["reroute"]: ev("model/rerouted", turnId=turn["id"], fromModel=s["model"], toModel="other", reason="capacity")
        if s["hang"]: continue
        ev("item/started", turnId=turn["id"], item=last); ev("item/completed", turnId=turn["id"], item=last)
        ev("turn/completed", turn=dict(id=turn["id"], status="completed"))
        continue
    send(id=m["id"], result=r)
"""
SEARCH = dict(type="webSearch", id="s", query="private-query", action=dict(type="search", query="private-query"), results=[
    dict(type="text_result", url="https://news.example.invalid/a?q=private-query#private-part", title="A", snippet="private-snippet"),
    dict(type="text_result", url="https://registry.example.invalid/list", title="B", snippet="private-snippet")])
CLICK = dict(type="mcpToolCall", id="c", server="pages", tool="browser_click", status="completed", arguments=dict(element="private-element", ref="e1"), error=None,
             result=dict(content=[dict(type="text", text="### Ran Playwright code\n### Page\n- Page URL: https://registry.example.invalid/entry/7\n- Page Title: private-title\n- Page URL: https://elsewhere.example.invalid/quoted\nStatus: active")]))
SHELL = dict(type="commandExecution", id="x", status="completed", exitCode=0, command="node -e 'require(\"playwright\"); page.click()'",
             aggregatedOutput="Page URL: https://registry.example.invalid/entry/7")
CONFIG = dict(web_search="live", model="gpt-test", sandbox_mode="workspace-write",
              mcp_servers=dict(pages=dict(command="npx", args=["-y", "@playwright/mcp@latest"]), playwright=dict(command="npx", args=["other-package"])))
BOTH = ["live_search", "playwright"]


def usage(allowed=True, credits=dict(hasCredits=False, unlimited=False), account="acct", **limits):
    return dict(accountId=account, ordinaryUsageAllowed=allowed, rateLimits=dict(dict(spendControlReached=False, credits=credits), **limits))


@pytest.fixture
def apps(lab, tmp_path, monkeypatch):  # noqa: F811
    """One synthetic app server for each of Core, Mac Build and Other, behind the real transport and identity check."""
    script, made = tmp_path / "app.py", {}
    script.write_text(APP)

    class App:
        def __init__(self, name, row):
            self.path = tmp_path / (name + ".json")
            self.path.write_text(json.dumps(dict(tid=row["thread"], model="gpt-test", program="codex/1", account="acct", usage=usage(), later=None, config_later=None, config=CONFIG,
                plan=[], live=None, turns=[], starts=[], calls=[], updates=[], refuse=[], refuse_after=[], die=[], dated=True, drop=False, hang=False, reroute=False)))
            row["pin"] = routes.digest(["v2", row["role"], row["thread"], "/home/.codex", "u", "e", "n", "p", "/w", "openai"])

        def set(self, **kw):
            self.path.write_text(json.dumps(self.state | kw))

        state = property(lambda self: json.loads(self.path.read_text()))
        sent = property(lambda self: len(self.state["starts"]))

    for name, row in zip(("core", "mac", "other"), lab.config["targets"]):
        lab.config["hosts"][name] = dict(os="macos", cli="/opt/" + name)
        row["host"] = name
        made[name] = App(name, row)
    lab.save()
    routes.connect = lab.real[0]  # The lab puts its own back when it closes.
    monkeypatch.setattr(routes, "command", lambda c, host: [sys.executable, "-I", "-B", "-S", str(script), str(made[host].path)])
    return made


def ask(x, *names, title="Core: Look it up", **more):
    return x.add(title, payload=dict(required_capabilities=list(names)), **more)


def shown(x, app, *items, title="Core: Ordinary work", **more):
    """One ordinary order without requirements, whose turn happens to use these tools."""
    app.set(plan=list(items))
    oid = x.add(title, **more)
    x.tick()
    assert l.NOTES[oid]["phase"] == "awaiting review"
    return oid


def row(x, n=0):
    return x.config["targets"][n]


def held(oid, *words):
    n = l.NOTES[oid]
    assert n["phase"] == "held" and all(w in n["reason"] for w in words) and not owner.attempts(oid), n


# Capabilities

def test_an_ordinary_run_qualifies_its_thread_and_a_required_run_proves_itself(lab, apps):  # noqa: F811
    core = apps["core"]
    first = ask(lab, *BOTH)
    lab.tick()
    held(first, "Core has no way to prove", "No finished order on this thread has shown live_search yet", "shown playwright yet")
    assert core.sent == 0 and core.state["calls"] == []
    seen = shown(lab, core, SEARCH, CLICK, SHELL)
    assert routes.witnessed(row(lab)) == set(BOTH) and l.find(seen).get("worker/journal.json")["provider_receipt"]["actions"] == []
    lab.tick()
    assert core.sent == 2 and l.NOTES[first]["phase"] == "awaiting review"
    said = q.call("alpha", "project_snapshot", dict(work_order_id=first))["capability"]
    assert (said["qualification"], said["demonstrated"], said["unmet"]) == ("verified", BOTH, [])
    j = l.find(first)
    run = core.state["turns"][1]["id"]
    assert j.profile["required"] == BOTH and j.profile["research"] == {}
    r = lab.decide(first)
    assert [(a["tool"], a["source"]["url"]) for a in r["actions"]] == [
        ("live_search", "https://news.example.invalid/a"), ("live_search", "https://registry.example.invalid/list"),
        ("playwright", "https://registry.example.invalid/entry/7")]
    for a in r["actions"]:
        assert a["id"].split("/")[0] in {i["id"] for i in core.state["turns"][1]["items"]} and run[:8] in a["id"]
        assert j.record["at"] <= a["at_ms"] <= l.now() and a["source"]["dated"] == routes.evidence.day(a["at_ms"]) and a["source"]["kind"] == "live"
        assert set(a["observation"]) == ({"query_sha256"} if a["tool"] == "live_search" else {"record_sha256", "interaction_sha256"})
    lab.tick()
    s = lab.status(first)
    assert s["status"] == "APPROVED" and lab.units(first) == (1, 0)
    # The later run is now the thread's own newest proof.
    report = l.witness_command()[0]
    assert {p["capability"]: (p["order"], p["run"]) for p in report["proven"]} == {n: (first, run) for n in BOTH} and report["missing"] == []
    # Only digests, times and addresses were added to what is kept. The answer itself lives in the attempt's journal as before.
    for f in [*q.STATE.glob("*.json"), *j.path.glob("*.json"), *l.find(seen).path.glob("*.json")]:
        assert "private-" not in f.read_text(), f.name


UNOFFICIAL = dict(CLICK, server="playwright")


@pytest.mark.parametrize("name,items,config", [
    ("live_search", [SEARCH], dict(CONFIG, web_search="cached")),
    ("live_search", [SEARCH], {k: v for k, v in CONFIG.items() if k != "web_search"}),
    ("live_search", [dict(SEARCH, results=[])], CONFIG),
    ("live_search", [{k: v for k, v in SEARCH.items() if k != "results"}], CONFIG),
    ("live_search", [dict(SEARCH, action=dict(type="openPage", url="https://news.example.invalid/a"))], CONFIG),
    ("live_search", [dict(SHELL, command="web_search live_search", aggregatedOutput="https://news.example.invalid/a")], CONFIG),
    ("playwright", [SHELL], CONFIG),
    ("playwright", [UNOFFICIAL], CONFIG),
    ("playwright", [CLICK], dict(CONFIG, mcp_servers={})),
    ("playwright", [dict(CLICK, tool="browser_navigate")], CONFIG),
    ("playwright", [dict(CLICK, status="failed")], CONFIG),
    ("playwright", [dict(CLICK, result=dict(CLICK["result"], isError=True))], CONFIG),
    ("playwright", [dict(CLICK, result=dict(content=[dict(type="text", text="- Page URL: about:blank")]))], CONFIG),
    ("playwright", [SEARCH], CONFIG),
    ("playwright", [dict(CLICK, result=dict(content=[dict(type="text", text="### Page state\n- Page URL: https://bank.example.invalid/x"), *CLICK["result"]["content"]]))], CONFIG),
    ("live_search", [CLICK], CONFIG),
    ("live_search", [dict(SEARCH, results=[dict(error="none", url="https://help.example.invalid")])], CONFIG),
    ("playwright", [CLICK], dict(CONFIG, mcp_servers=dict(pages=dict(command="npx", args=["-y", "other-package", "@playwright/mcp"])))),
    ("playwright", [CLICK], dict(CONFIG, mcp_servers=dict(pages=dict(command="node", args=["fake.js", "@playwright/mcp@latest"])))),
    ("playwright", [CLICK], dict(CONFIG, mcp_servers=dict(pages=dict(command="/x/playwright-mcp")))),
    ("browser_control", [SEARCH, CLICK, SHELL], CONFIG),
    ("playwright_interactive", [SEARCH, CLICK, SHELL], CONFIG),
])
def test_a_name_a_command_or_a_weaker_result_proves_nothing(lab, apps, name, items, config):  # noqa: F811
    core = apps["core"]
    core.set(config=config)
    shown(lab, core, *items, title="Core: verified " + name)
    a = ask(lab, name, title="Core: I can do " + name)
    lab.tick()
    lab.tick()
    held(a, name, "Nothing was sent")
    assert core.sent == 1 and name not in routes.witnessed(row(lab))


@pytest.mark.parametrize("change,reason", [
    (dict(model="gpt-next"), "Its model changed."), (dict(program="codex/2"), "Its Codex program changed."),
    (dict(config=dict(CONFIG, web_search="cached")), "Its tool settings changed."), (dict(refuse=["config/read"]), "does not report its tool settings"),
])
def test_a_changed_route_holds_before_a_send_until_it_is_shown_again(lab, apps, change, reason):  # noqa: F811
    core = apps["core"]
    seen, before = shown(lab, core, SEARCH), core.state
    core.set(**change)
    a = ask(lab, "live_search")
    lab.tick()
    held(a, reason)
    calls = len(core.state["calls"])
    lab.tick()
    held(a, reason, "It counts again once a finished order there uses live_search.")
    assert core.sent == 1 and len(core.state["calls"]) == calls  # Held, not asked again and again.
    with pytest.raises(l.Refused):
        l.main(["witness", seen])  # Still changed.
    core.set(**{k: before[k] for k in change})
    l.main(["witness", seen])
    lab.tick()
    assert core.sent == 2 and l.NOTES[a]["phase"] == "awaiting review"


def test_a_preference_or_another_effort_keeps_the_proof(lab, apps):  # noqa: F811
    shown(lab, apps["core"], SEARCH)
    apps["core"].set(config=dict(CONFIG, model_reasoning_effort="low", tui=dict(theme="x")))
    ask(lab, "live_search")
    lab.tick()
    assert apps["core"].sent == 2


def test_a_changed_host_entry_or_an_old_or_damaged_proof_holds(lab, apps):  # noqa: F811
    seen = shown(lab, apps["core"], SEARCH)
    path = routes._file("proof", row(lab))
    good = path.read_text()
    entry = json.loads(good)["live_search"]
    for at, words in ((entry["at_ms"] - routes.PROOF_MS, "is too old"), (l.now() + 60000, "is too old"), (None, "cannot be read")):
        l.put(path, dict(live_search=dict(entry, at_ms=at)))
        a = ask(lab, "live_search")
        lab.tick()
        held(a, words)
    path.write_text("damaged")
    lab.tick()
    held(a, "No finished order on this thread")
    path.write_text(good)
    lab.config["hosts"]["core"]["cli"] = "/opt/elsewhere"
    lab.save()
    lab.tick()
    held(a, "Its host entry changed.")
    with pytest.raises(l.Refused, match="host entry"):
        l.main(["witness", seen])  # That run used the earlier entry.
    assert apps["core"].sent == 1
    path.write_text(json.dumps(dict(live_search=dict(entry, at_ms=None))))
    shown(lab, apps["core"], SEARCH)  # A new run replaces a damaged record.
    assert routes.witnessed(row(lab)) == {"live_search"}


def test_proof_stays_with_its_own_project_and_thread(lab, apps):  # noqa: F811
    lab.config["targets"][2].update({k: row(lab)[k] for k in ("host", "thread", "role", "pin")})
    lab.save()
    shown(lab, apps["core"], SEARCH)
    b = ask(lab, "live_search", title="Other: B", project="beta")
    c = ask(lab, "live_search", title="Mac Build: C")
    lab.tick()
    held(b, "No finished order on this thread")
    held(c, 'start the title with "Core: "')
    assert apps["core"].sent == 1 and apps["mac"].sent == 0


@pytest.mark.parametrize("fault", ["missing", "disagree", "undated"])
def test_a_required_run_without_its_own_evidence_is_kept_and_never_recorded(lab, apps, fault):  # noqa: F811
    core = apps["core"]
    shown(lab, core, SEARCH, CLICK)
    core.set(**{"missing": dict(plan=[SEARCH, SHELL]), "undated": dict(live=[], dated=False),
                "disagree": dict(live=[SEARCH, dict(CLICK, arguments=dict(ref="e2"))])}[fault])
    a = ask(lab, *BOTH)
    b = lab.add("Mac Build: B")
    c = lab.add("Core: C")
    for _ in range(4):
        lab.tick()
    assert l.NOTES[a]["phase"] == "uncertain" and "The finished run does not show" in l.NOTES[a]["reason"] and "playwright" in l.NOTES[a]["reason"]
    assert lab.units(a) == (0, 1) and lab.status(a)["status"] == "CLAIMED" and sum(a in t or "Look it up" in t for t in core.state["starts"]) == 1
    assert apps["mac"].sent == 1 and core.sent == 3 and {l.NOTES[i]["phase"] for i in (b, c)} == {"awaiting review"}
    if fault == "missing":
        with pytest.raises(l.Refused, match="does not show playwright"):
            l.reconcile_command(l.find(a))


def test_a_lost_connection_recovers_with_the_time_codex_reports(lab, apps):  # noqa: F811
    core = apps["core"]
    shown(lab, core, SEARCH)
    core.set(drop=True)
    a = ask(lab, "live_search")
    lab.tick()
    assert l.NOTES[a]["phase"] == "uncertain"
    core.set(drop=False)
    lab.restart()
    routes._file("proof", row(lab)).unlink()  # The qualification ended meanwhile. The finished run speaks for itself.
    lab.tick()
    lab.tick()
    r = lab.decide(a)
    assert {x["at_ms"] for x in r["actions"]} == {core.state["turns"][1]["completedAt"] * 1000} and core.sent == 2
    lab.tick()
    assert lab.status(a)["status"] == "APPROVED" and lab.units(a) == (1, 0)


def test_attest_refuses_evidence_other_than_what_the_host_kept(lab, apps):  # noqa: F811
    shown(lab, apps["core"], SEARCH)
    a = ask(lab, "live_search")
    lab.tick()
    j = l.find(a)
    receipt = l.answer_of(j)["receipt"]
    assert l.attest(j, j.profile, receipt)["research_tools"] == ["live_search"]
    kept = j.get("evidence.json")
    for bad in (dict(kept, run="other"), dict(kept, actions=kept["actions"][:1]), {}):
        j.put("evidence.json", bad)
        with pytest.raises(l.Refused, match="does not prove"):
            l.attest(j, j.profile, receipt)


def test_settings_changed_during_a_run_leave_its_proof_open(lab, apps):  # noqa: F811
    apps["core"].set(config=dict(CONFIG, web_search="cached"), config_later=CONFIG)
    shown(lab, apps["core"], SEARCH)
    assert not routes.witnessed(row(lab))


def test_an_unknown_item_shape_never_disturbs_an_ordinary_run(lab, apps):  # noqa: F811
    a = shown(lab, apps["core"], dict(SEARCH, action="search"), dict(CLICK, tool=["browser_click"]))
    assert not l.find(a).has("uncertain.json")
    approve(lab, a)


@pytest.mark.parametrize("change", [dict(config=dict(CONFIG, mcp_servers=["x"])), dict(config="x"), dict(die=["config/read"])])
def test_unreadable_settings_never_hold_ordinary_work(lab, apps, change):  # noqa: F811
    apps["core"].set(**change)
    a = lab.add()
    lab.tick()
    lab.tick()
    approve(lab, a)
    assert apps["core"].sent == 1
    routes.Worker.silent.clear()


def test_a_check_that_fails_last_never_sends_and_frees_its_order(lab, apps, monkeypatch):  # noqa: F811
    core = apps["core"]
    shown(lab, core, SEARCH)
    real, armed = routes.Worker.run, [True]

    def late(self, *args):
        if self.p["required"] and armed:
            armed.clear()
            routes._file("proof", row(lab)).unlink()
        return real(self, *args)

    monkeypatch.setattr(routes.Worker, "run", late)
    a = ask(lab, "live_search")
    lab.tick()
    assert l.NOTES[a]["phase"] == "held" and "No finished order on this thread has shown live_search" in l.NOTES[a]["reason"]
    assert "saved proof is gone" in l.last(a).get("void.json")["reason"]
    unsent(lab, a)
    b = lab.add("Core: B")  # Arrives afterwards and does not wait. Its search qualifies the thread again.
    lab.tick()
    lab.restart()
    lab.tick()
    lab.tick()
    assert l.NOTES[a]["phase"] == l.NOTES[b]["phase"] == "awaiting review" and core.sent == 3
    assert lab.units(a) == (1, 0) and [l.Job(p).has("void.json") for p in owner.attempts(a)] == [True, False]


def unsent(x, oid):
    """The attempt ended without a send: no unit, no claim, no answer, and its request is still on record."""
    j = l.last(oid)
    with q.opened("alpha") as (d, s, i):
        w, launch = j.evidence(s)
    assert j.has("void.json") and j.get("unsent.json")["request"] == launch["unsent_request"] and x.units(oid) == (0, 0)
    assert (launch["state"], launch["actual"], launch["turn_id"], w.status, w.latest_submission_rev) == ("cancelled", 0, None, "OPEN", 0)


@pytest.mark.parametrize("fault", ["usage", "guard", "lost"])
def test_a_turn_that_never_left_does_not_keep_its_order_or_unit(lab, apps, monkeypatch, fault):  # noqa: F811
    lab.save(usage="included-only", daily_limit=1)
    core, armed = apps["core"], [True]
    real, ready = routes.Worker._send, routes.Worker._ready

    def last(self, *args):
        if armed and fault == "usage":
            armed.clear()
            core.set(usage=usage(allowed=False))  # Used up between the pickup and the send.
        return real(self, *args)

    def check(self, p, context):
        if armed and context is not None and fault != "usage":
            armed.clear()
            raise OSError("lost") if fault == "lost" else routes.Held("The guard refused.")
        return ready(self, p, context)

    monkeypatch.setattr(routes.Worker, "_send", last)
    monkeypatch.setattr(routes.Worker, "_ready", check)
    a = lab.add()
    lab.tick()
    assert not armed and core.sent == 0 and l.NOTES[a]["phase"] == ("held" if fault == "usage" else "waiting")
    assert ("used up" if fault == "usage" else "It was not sent. Trying again.") in l.NOTES[a]["reason"]
    unsent(lab, a)
    assert l.allowance(l.config()) == 1  # The day's one attempt is still there.
    core.set(usage=usage())
    routes._file("usage", row(lab)).unlink(missing_ok=True)
    l.RETRY.clear()
    lab.tick()
    lab.tick()
    assert core.sent == 1 and lab.units(a) == (1, 0) and len(owner.attempts(a)) == 2 and l.allowance(l.config()) == 0
    approve(lab, a)
    lab.tick()
    assert core.sent == 1


def test_a_crash_while_freeing_an_unsent_turn_is_finished_later(lab, apps, monkeypatch):  # noqa: F811
    class Crash(BaseException):
        pass

    def gone(self, *args):
        raise routes.Held("Too late.")

    def crash(*args):
        raise Crash

    a = lab.add()
    with monkeypatch.context() as m:
        m.setattr(routes.Worker, "_send", gone)
        m.setattr(l.ledger, "unsent", crash)
        with pytest.raises(Crash):
            l.lane("alpha")
    assert l.find(a).has("unsent.json") and lab.units(a) == (0, 1)
    lab.restart()
    lab.tick()
    unsent(lab, a)
    assert apps["core"].sent == 0
    l.RETRY.clear()
    lab.tick()
    assert apps["core"].sent == 1


def test_only_an_exact_proof_frees_a_started_turn(lab, apps, monkeypatch):  # noqa: F811
    core = apps["core"]
    core.set(hang=True, drop=True)
    a = lab.add()
    lab.tick()
    assert core.sent == 1 and l.NOTES[a]["phase"] == "uncertain" and not l.find(a).has("unsent.json")
    j = l.find(a)
    with q.opened("alpha", owner=True) as (d, s, i):
        launch = j.evidence(s)[1]
        key = launch["launch_id"], launch["attempt_id"]
        for wrong in (None, "", "0" * 32):
            with pytest.raises(l.SwarmariumError):
                l.ledger.unsent(s, *key, wrong)
        l.ledger.cancel_local(s, launch["launch_id"])
        with pytest.raises(l.SwarmariumError):  # A cancellation is a later decision and stands.
            l.ledger.unsent(s, *key, launch["turn_id"])
    assert lab.units(a) == (0, 1)
    l.RETRY.clear()
    lab.tick()
    assert core.sent == 1


def test_damaged_observations_cost_no_ordinary_answer(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(plan=[SEARCH], drop=True)
    a = lab.add()
    lab.tick()
    assert core.sent == 1 and l.NOTES[a]["phase"] == "uncertain"
    l.find(a).put("observed.json", [])
    l.find(a).put("usage.json", [])
    core.set(drop=False)
    l.RETRY.clear()
    lab.tick()
    lab.tick()
    assert l.NOTES[a]["phase"] == "awaiting review" and "usage.json cannot be read" in lab.decide(a)["usage"] and core.sent == 1


def test_ordinary_work_needs_no_settings_and_no_history(lab, apps):  # noqa: F811
    core = apps["core"]
    core.set(refuse=["config/read", "account/rateLimits/read"])
    a = lab.add()
    lab.tick()
    approve(lab, a)
    assert "account/rateLimits/read" not in core.state["calls"]
    b = shown(lab, core, SEARCH, CLICK)  # Used tools, but this server cannot say what its settings are.
    approve(lab, b)
    assert not routes.witnessed(row(lab)) and lab.units(b) == (1, 0)
    for oid in (a, b):
        with pytest.raises(l.Refused, match="Finish a new order"):
            l.main(["witness", oid])


# Included usage

def test_included_only_runs_while_the_account_has_nothing_else_to_spend(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    a = lab.add()
    lab.tick()
    lab.tick()
    assert core.sent == 1
    r = lab.decide(a)
    assert r["usage"] == dict(choice="included-only", before="included", after="included", credit_balance="none")
    lab.tick()
    assert lab.status(a)["status"] == "APPROVED"
    calls = core.state["calls"]
    start = calls.index("turn/start")
    assert calls[:start].count("account/rateLimits/read") >= 2 and calls[start:].count("account/rateLimits/read") == 1
    assert not {m for m in calls if m.startswith("account/")} - {"account/read", "account/rateLimits/read"}  # Nothing is ever changed there.


CREDITS = dict(hasCredits=True, unlimited=False, balance="12")


@pytest.mark.parametrize("reading,words", [
    (usage(credits=CREDITS), "Your account has credits"), (usage(credits=None), "did not clearly report"),
    (usage(credits=dict(hasCredits=None)), "did not clearly report"),
    (usage(credits=dict(hasCredits=False, unlimited=False, balance="12")), "did not clearly report"),
    (usage(credits=dict(hasCredits=False)), "did not clearly report"), (usage(credits=dict(hasCredits=False, unlimited=True)), "unlimited credits"),
    (usage(allowed=False), "included usage is used up"), (usage(primary=dict(usedPercent=100)), "included usage is used up"),
    (usage(allowed=None), "did not say whether included usage is available"), (usage(spendControlReached=True), "spending limit"),
    (usage(spendControlReached=None), "did not report whether your spending limit"), (usage(account="another"), "different billing account"),
    (dict(), "different billing account"),
])
def test_included_only_holds_on_anything_else(lab, apps, reading, words):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(usage=reading)
    a, b = lab.add(), lab.add("Core: B")
    lab.tick()
    calls = len(core.state["calls"])
    lab.tick()
    for oid in (a, b):
        held(oid, "Pickup is on hold for the usage policy.", words, "existing-credits")
    assert core.sent == 0 and len(core.state["calls"]) == calls and "usage policy" in creator_mcp.me("alpha")["dispatch"]
    assert "12" not in l.NOTES[a]["reason"] and "12" not in routes._file("usage", row(lab)).read_text().split('"reason"')[1]


def test_included_only_holds_when_usage_or_the_billing_account_cannot_be_read(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    apps["core"].set(refuse=["account/rateLimits/read"])
    apps["mac"].set(account=None)
    a, b = lab.add(), lab.add("Mac Build: B")
    lab.tick()
    held(a, "usage could not be read")
    held(b, "different billing account")
    assert apps["core"].sent == apps["mac"].sent == 0


def test_an_old_reading_is_not_shown_as_a_hold(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    assert "on hold" not in creator_mcp.me("alpha")["dispatch"] and l.enable(True) == "Pickup is on."
    apps["core"].set(usage=usage(credits=CREDITS))
    apps["mac"].set(usage=usage(credits=CREDITS))
    a, b = lab.add(), lab.add("Mac Build: B")
    lab.tick()
    held(a, "has credits")
    held(b, "has credits")
    assert "has credits" in creator_mcp.me("alpha")["dispatch"]
    for n in (0, 1):
        f = routes._file("usage", row(lab, n))
        f.write_text(json.dumps(json.loads(f.read_text()) | dict(at_ms=l.now() - routes.USAGE_MS)))
    assert "on hold" not in creator_mcp.me("alpha")["dispatch"]  # The next pickup reads again.


def test_one_account_on_hold_does_not_stop_another(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    apps["core"].set(usage=usage(credits=CREDITS))
    a, b = lab.add(), lab.add("Mac Build: B")
    lab.tick()
    held(a, "Your account has credits")
    assert apps["mac"].sent == 1 and l.NOTES[b]["phase"] == "awaiting review"
    # A reading counts only for a while. Then pickup reads again.
    path = routes._file("usage", row(lab))
    l.put(path, dict(l.get(path), at_ms=l.now() - routes.USAGE_MS))
    apps["core"].set(usage=usage())
    lab.tick()
    assert apps["core"].sent == 1


@pytest.mark.parametrize("change,words", [
    (dict(updates=[dict(credits=CREDITS)]), "Your account has credits"),
    (dict(updates=[dict(rateLimitReachedType="rate_limit_reached")]), "included usage is used up"),
    (dict(updates=[dict(spendControlReached=True)]), "spending limit"),
    (dict(reroute=True), "moved it to another model"),
])
def test_included_only_stops_a_running_turn(lab, apps, change, words):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(hang=True, **change)
    a = lab.add()
    lab.tick()
    assert l.NOTES[a]["phase"] == "uncertain" and words in l.NOTES[a]["reason"]
    assert core.state["turns"][0]["status"] == "interrupted"
    core.set(hang=False, updates=[], reroute=False)
    lab.tick()
    assert core.sent == 1


def test_a_quiet_running_turn_is_read_again(lab, apps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes, "USAGE_AGAIN_MS", 1)
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(hang=True, later=usage(credits=CREDITS))
    a = lab.add()
    lab.tick()
    assert "Your account has credits" in l.NOTES[a]["reason"] and core.state["turns"][0]["status"] == "interrupted" and core.sent == 1


def test_an_answer_that_used_the_last_of_it_is_still_returned(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    a = lab.add()
    core.set(later=usage(allowed=False))
    lab.tick()
    lab.tick()
    assert lab.decide(a)["usage"]["after"] == "included_exhausted"
    lab.tick()
    assert lab.status(a)["status"] == "APPROVED"


def test_a_lost_connection_and_an_old_reading_do_not_cost_the_answer(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(drop=True, later=usage(allowed=False))
    a = lab.add()
    lab.tick()
    path = routes._file("usage", row(lab))
    l.put(path, dict(l.get(path), at_ms=1))
    core.set(drop=False, refuse=["thread/read"])
    lab.tick()
    core.set(refuse=[])
    lab.restart()
    lab.tick()
    lab.tick()
    lab.decide(a)
    lab.tick()
    assert lab.status(a)["status"] == "APPROVED" and lab.units(a) == (1, 0) and core.sent == 1


def test_a_choice_changed_while_disconnected_does_not_cost_the_answer(lab, apps):  # noqa: F811
    core = apps["core"]
    core.set(drop=True)
    a = lab.add()
    lab.tick()
    lab.save(usage="included-only")
    core.set(drop=False, refuse=["thread/read"])
    lab.tick()
    lab.save(usage="existing-credits")
    core.set(refuse=[])
    lab.tick()
    lab.tick()
    lab.decide(a)
    assert core.sent == 1 and lab.units(a) == (1, 0)


def test_a_refused_report_stops_the_running_turn(lab, apps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes, "USAGE_AGAIN_MS", 1)
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(hang=True, refuse_after=["account/rateLimits/read"])
    a = lab.add()
    lab.tick()
    assert "could not be read" in l.NOTES[a]["reason"] and core.state["turns"][0]["status"] == "interrupted"


@pytest.mark.parametrize("choice", ["included-only", "existing-credits"])
def test_a_busy_reply_after_the_send_is_never_taken_for_unsent(lab, apps, monkeypatch, choice):  # noqa: F811
    monkeypatch.setattr(routes, "USAGE_AGAIN_MS", 1)
    lab.save(usage=choice)
    core = apps["core"]
    # Included-only asks for usage while the turn runs. Otherwise the thread is read once the turn has ended.
    core.set(hang=choice == "included-only", busy_after=["account/rateLimits/read", "thread/read"])
    a = lab.add()
    for _ in range(3):
        lab.tick()
        l.RETRY.clear()
    assert core.sent == 1 and len(owner.attempts(a)) == 1 and not l.find(a).has("unsent.json") and lab.units(a) == (0, 1)
    done = [dict(t, status="completed") for t in core.state["turns"]]
    core.set(busy_after=[], turns=done)
    lab.tick()
    l.RETRY.clear()
    lab.tick()
    assert core.sent == 1 and l.NOTES[a]["phase"] == "awaiting review" and lab.units(a) == (1, 0)


def test_a_turn_still_running_after_a_reconnect_is_watched_too(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    core.set(hang=True, drop=True, later=usage(credits=CREDITS))
    a = lab.add()
    lab.tick()
    core.set(drop=False)
    lab.tick()
    assert "Your account has credits" in l.NOTES[a]["reason"] and core.state["turns"][0]["status"] == "interrupted" and core.sent == 1


def test_a_lost_connection_while_reading_usage_is_a_host_matter(lab, apps, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes, "USAGE_AGAIN_MS", 0)
    lab.save(usage="included-only")
    real, core = routes.command, apps["core"]
    script = core.path.with_suffix(".py")
    script.write_text(APP.replace('elif method == "account/rateLimits/read":', 'elif method == "account/rateLimits/read" and s["later"] is None: sys.exit(0)\n    elif method == "account/rateLimits/read":'))
    monkeypatch.setattr(routes, "command", lambda c, host: [*real(c, host)[:-2], str(script), str(core.path)])
    a = lab.add()
    lab.tick()
    assert l.NOTES[a]["phase"] == "waiting" and "not reachable" in l.NOTES[a]["reason"] and not routes._file("usage", row(lab)).exists()


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_choice_changed_to_included_only_needs_its_own_connection(lab, apps, monkeypatch, when):  # noqa: F811
    """A recent good reading does not cover a connection made under the other choice."""
    core = apps["core"]
    lab.save(usage="included-only")
    lab.add()
    lab.tick()
    lab.save(usage="existing-credits")
    core.set(usage=usage(credits=CREDITS), hang=True)
    reserve = l.reserve

    def switch(*args):
        if when == "before":
            lab.save(usage="included-only")
        return reserve(*args)

    monkeypatch.setattr(l, "reserve", switch)
    a = lab.add()
    l.tick()
    if when == "during":
        until(core.path.with_name("core.json.start2").exists)  # Reading core.json here would block its replacement on Windows.
        lab.save(usage="included-only")
    l.LANES["alpha"].join(20)
    assert core.sent == (1 if when == "before" else 2) and "usage choice changed" in l.NOTES[a]["reason"]


def test_the_owner_choice_is_honored_and_never_widened(lab, apps):  # noqa: F811
    core = apps["core"]
    core.set(usage=usage(credits=CREDITS))
    for choice in ("included", None, "", "none", ["included-only"]):
        lab.save(usage=choice)
        a = lab.add()
        lab.tick()
        held(a, "unknown usage choice")
    del lab.config["usage"]
    for key in ("Usage", "usage_policy", "useage", "usge"):
        lab.save(**{key: "included-only"})
        lab.tick()
        held(a, "unknown usage choice")
        del lab.config[key]
    assert core.sent == 0
    lab.save(usage="existing-credits")
    lab.tick()
    assert core.sent == 1 and "account/rateLimits/read" not in core.state["calls"]


def test_bounded_is_stricter_than_route():
    ready = billing.Allowance()
    ready.read(usage(credits=CREDITS), "acct")
    assert ready.route() == "included"
    with pytest.raises(billing.Hold, match="credits_available"):
        ready.bounded()
    ready.read(usage(), "acct")
    assert ready.bounded() == "included"
    ready.update(dict(rateLimitReachedType="rate_limit_reached"))
    with pytest.raises(billing.Hold, match="exhausted"):
        ready.bounded()


def test_required_work_under_included_only_checks_both(lab, apps):  # noqa: F811
    lab.save(usage="included-only")
    core = apps["core"]
    shown(lab, core, SEARCH, CLICK)
    a = ask(lab, *BOTH)
    lab.tick()
    lab.tick()
    r = lab.decide(a)
    assert r["usage"]["before"] == "included" and {x["tool"] for x in r["actions"]} == set(BOTH) and core.sent == 2
