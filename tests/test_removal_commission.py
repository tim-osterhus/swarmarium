"""Findings 20, 21, 23, 24, 30 and 31. Every provider, engine and host here is a local stand-in."""

from contextlib import contextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading

import pytest

from swarmarium import (
    billing,
    budgets,
    contribution,
    creator_access,
    orchestration,
    owner_agent as owner,
    participant,
    project_worker,
    provision,
    standing,
    supervised,
    text_codex as native,
)
from swarmarium.client import SwarmariumClient
from swarmarium.codex_activation import Hold
from swarmarium.http_api import create_server
from swarmarium.models import SwarmariumError, canonical_json, hash_request
from swarmarium.store import SqliteStore
from tests import test_provision, test_text_notifications as notifications, text_peer
from tests.activation_replay import listening, write
from tests.commission_windows import executable
from tests.contributor_cli import ROOT, TID
from tests.peer_replay import environment
from tests.test_peer_plan import invite

lab = test_provision.lab
opted_in = notifications.opted_in


# 20 and 30. Billing choice and what a finished answer survives.


@pytest.mark.parametrize(
    "fault,after,moved",
    [
        ("plan-and-credits", "included", "decreased"),  # Reported, although included-only.
        ("after", "included", "unknown"),
        ("late-spend", "spend_limit", "unknown"),
        ("late-refusal", "unknown", "unknown"),
        ("late-plan", "included", "none"),
        ("late-noise", "included", "none"),
        ("late-routing", "included", "none"),
    ],
)
def test_finished_answer_survives_later_usage(lab, fault, after, moved):
    result, order = notifications.exercise(lab, fault, True)
    assert result["state"] == "closed" and result["submission"]["work_order_id"] == order
    assert result["billing"] == dict(
        choice="included-only", before="included", after=after, credit_balance=moved
    )
    assert lab.once("receipt")["billing"] == result["billing"]
    (receipt,) = lab.events
    assert "private-value" not in json.dumps(receipt)
    if fault == "late-noise":
        from hashlib import sha256

        assert receipt["text_meter"]["ignored"] == sorted(
            [
                "error",
                "sha256:" + sha256(b"novelty/private-value").hexdigest(),
                "skills/changed",
                "thread/novelty/changed",
                "warning",
            ]
        )
    with lab.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),sum(actual),count(settled_ms) FROM budget_operations"
        ).fetchone() == (1, 1, 1)


def test_included_only_stops_an_unfinished_turn_at_the_limit(lab):
    result, _ = notifications.exercise(lab, "unauthorized-credits", False)
    assert result["reason"] == "credits_not_authorized" and result["diagnostic"]["sent"] is True


def test_credit_run_reports_what_paid(opted_in):
    result, _ = notifications.exercise(opted_in, "credit-reset", True)
    assert result["billing"]["before"] == "credits" and result["billing"]["after"] == "included"


def included(**limits):
    return dict(
        accountId="a",
        ordinaryUsageAllowed=True,
        rateLimits=dict(
            {"spendControlReached": False, "credits": dict(hasCredits=False, unlimited=False)}, **limits
        ),
    )


def test_included_only_without_credits_lets_the_provider_finish():
    state = billing.Allowance()
    state.read(included(), "a")
    state.update({"rateLimitReachedType": "rate_limit_reached"}, running=True)
    with pytest.raises(Hold, match="included_usage_exhausted"):
        state.route()  # But no further turn starts.
    state.read(included(), "a")
    assert state.route() == "included"


def test_missing_facts_are_distinct():
    for change, reason in (
        (dict(accountId="b"), "billing_account_mismatch"),
        (dict(ordinaryUsageAllowed=None), "usage_verdict_missing"),
        (dict(rateLimits=None), "usage_shape_unknown"),
        (dict(rateLimits=dict(credits=None)), "spend_control_unreported"),
    ):
        with pytest.raises(Hold, match=f"^{reason}$"):
            billing.Allowance().read(dict(included(), **change), "a")
    # Included usage is available. What Codex says about credits does not matter.
    for credits in (None, dict(hasCredits=True, unlimited=False, balance="bad")):
        state = billing.Allowance()
        state.read(included(credits=credits), "a")
        assert state.route() == "included"
    assert set(billing.MESSAGES) < set(native.MESSAGES)


def test_report_keeps_amounts_local():
    before = billing.Allowance()
    before.read(included(credits=dict(hasCredits=True, unlimited=False, balance="9.75")), "a")
    assert before.amount == Decimal("9.75")
    seen = before.report("included", lambda: included(credits=dict(hasCredits=True, unlimited=False, balance="9.5"),
                                                      rateLimitReachedType="rate_limit_reached"), "a")
    assert seen["after"] == "included_exhausted" and seen["credit_balance"] == "decreased"
    assert "9" not in json.dumps(seen) and billing.check_report(seen, billing.INCLUDED_ONLY)
    assert not billing.check_report(seen, billing.WITH_CREDITS)


def test_choice_is_the_owners_and_saved(lab, monkeypatch):
    assert billing.choice() == billing.INCLUDED_ONLY
    monkeypatch.setenv(billing.OPTION, "1")
    assert billing.choice() == billing.WITH_CREDITS
    assert billing.choice("included-only") == billing.INCLUDED_ONLY
    c = lab
    saved = json.loads((c.root / "state/config.json").read_text())
    assert saved["agent"]["text"]["preflight"]["billing"] == "included-only"
    wrong = c.once("wait", "--consent", c.digest, "--billing", "existing-credits", fail=True)
    assert wrong["reason"] == "billing_choice_mismatch" and wrong["message"]
    # An invitation cannot make the choice.
    c.root = c.base / "second"
    refused = c.once("pair", "--url", "http://127.0.0.1:9", "--billing", "existing-credits",
                     stdin=c.envelope, fail=True)
    assert refused["reason"] == "billing_choice_mismatch" and not c.root.exists()
    ready = c.once("check", "--billing", "existing-credits")
    assert ready["proof"]["billing"] == billing.WITH_CREDITS and ready["allowance"] == "included"


# 23. Finding the executable.


def program(path, body=b"\xcf\xfa native"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    path.chmod(0o700)
    return path


APP = "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


@pytest.fixture
def place(tmp_path, monkeypatch):
    real = native._places
    # Never look at this computer's own installations.
    monkeypatch.setattr(
        native, "_places", lambda *a: [p for p in real(*a) if str(p[0]).startswith(str(tmp_path))]
    )
    good = set()

    def schema(binary, folder):
        if binary not in good:
            raise Hold("upgrade_isolated_text_required")

    monkeypatch.setattr(native, "_schema", schema)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")

    def add(relative, body=b"\xcf\xfa native", works=True):
        path = program(tmp_path.resolve() / relative, body)
        if works:
            good.add(path)
        return path

    return add


@pytest.fixture
def posix_names(monkeypatch):
    """The Mac search rules on any system. A Windows lookup otherwise needs an extension."""
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", "codex")


def test_mac_path_then_desktop(place, tmp_path, posix_names):
    env = dict(PATH=str(tmp_path / "bin"), HOME=str(tmp_path))
    find = lambda: native._binary(tmp_path, "Darwin", env)  # noqa: E731
    with pytest.raises(Hold, match="official_codex_required"):
        find()
    desktop = place(APP)
    assert find() == desktop
    old = place("bin/codex", works=False)
    assert find() == desktop  # Too old on PATH does not hide a current desktop CLI.
    old.write_bytes(b"#!/bin/sh")
    assert find() == desktop
    desktop.unlink()
    with pytest.raises(Hold, match="native_binary_required"):
        find()
    assert place("bin/codex") == find()


def test_windows_path_shim_and_desktop(place, tmp_path, monkeypatch):
    env = dict(PATH=str(tmp_path / "bin"), LOCALAPPDATA=str(tmp_path / "Local"), APPDATA=str(tmp_path / "Roaming"))
    monkeypatch.setattr(native.platform, "machine", lambda: "AMD64")
    first = place("Local/OpenAI/Codex/bin/aaaa/codex.exe")
    second = place("Local/OpenAI/Codex/bin/bbbb/codex.exe")
    os.utime(first, (1, 1))
    assert native._binary(tmp_path, "Windows", env) == second
    vendor = "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
    npm = place("Roaming/npm/" + vendor)
    place("Roaming/npm/codex.cmd", b"@echo off", works=False)
    first.unlink(), second.unlink()
    assert native._binary(tmp_path, "Windows", env) == npm
    assert native._binary(tmp_path, "Windows", env) != place("bin/codex.exe", works=False)
    on_path = place("bin/codex.exe")
    assert native._binary(tmp_path, "Windows", env) == on_path


# Windows reports a match in the current folder as a relative path, which is refused even earlier.
HERE = "official_codex_required" if os.name == "nt" else "untrusted_executable"


def test_untrusted_places_are_refused(place, tmp_path, monkeypatch, posix_names):
    for name, reason in (("work/tools/codex", "untrusted_executable"), ("work/codex", HERE)):
        inside = place(name)
        with pytest.raises(Hold, match=f"^{reason}$"):
            native._binary(tmp_path, "Darwin", dict(PATH=str(inside.parent)))
    monkeypatch.setattr(native, "__file__", str(tmp_path.resolve() / "kit/swarmarium/text_codex.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.chdir("/")
    with pytest.raises(Hold, match="untrusted_executable"):
        native._native(place("kit/tools/codex"), "Darwin")


def test_untrusted_windows_places_are_refused(place, tmp_path, monkeypatch):
    for name, reason in (("work/tools/codex.exe", "untrusted_executable"), ("work/codex.exe", HERE)):
        inside = place(name)
        with pytest.raises(Hold, match=f"^{reason}$"):
            native._binary(tmp_path, "Windows", dict(PATH=str(inside.parent)))
        with pytest.raises(Hold, match="^untrusted_executable$"):
            native._native(inside, "Windows")
    monkeypatch.setattr(native, "__file__", str(tmp_path.resolve() / "kit/swarmarium/text_codex.py"))
    with pytest.raises(Hold, match="untrusted_executable"):
        native._native(place("kit/tools/codex.exe"), "Windows")
    # The same program is fine once it is in neither the workspace nor the kit.
    outside = place("bin/codex.exe")
    assert native._native(outside, "Windows") == outside


VENDOR = "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"


@pytest.fixture(params=["codex.exe", "codex.cmd", "Darwin", "Linux"])
def on_path(request, place, tmp_path, monkeypatch):
    """Install one same-name program per folder, then search only the given PATH."""
    windows = request.param.startswith("codex.")
    name = request.param if windows else "codex"
    monkeypatch.setattr(native.platform, "machine", lambda: "AMD64")
    if not windows and os.name == "nt":
        monkeypatch.setenv("PATHEXT", "codex")  # As in posix_names.
    monkeypatch.setattr(native, "__file__", str(tmp_path.resolve() / "kit/swarmarium/text_codex.py"))
    tried, schema = [], native._schema
    monkeypatch.setattr(native, "_schema", lambda path, folder: (tried.append(path), schema(path, folder)))

    def add(folder, works=True):
        if name == "codex.cmd":
            place(f"{folder}/{name}", b"@echo off", works=False)
            return place(f"{folder}/{VENDOR}", works=works)
        return place(f"{folder}/{name}", works=works)

    def find(*folders):
        tried.clear()
        path = os.pathsep.join(str(f) for f in folders)
        return native._binary(tmp_path, "Windows" if windows else request.param, dict(PATH=path))

    add.name, add.find, add.tried = name, find, tried
    return add


def test_a_rejected_match_never_hides_a_later_one_on_path(on_path, tmp_path):
    for folder in ("work", "work/tools", "kit/tools"):
        on_path(folder)
    old = on_path("old", works=False)
    program(tmp_path / "broken" / on_path.name, b"#!/bin/sh")
    good = on_path("bin")
    assert on_path.find(tmp_path / "bin") == good  # Even while the working folder has its own.
    rejected = [tmp_path / "work", tmp_path / "work/tools", tmp_path / "kit/tools", tmp_path / "old",
                tmp_path / "broken", ".", "", "tools", "../kit/tools", tmp_path / "absent"]
    for first in rejected:
        assert on_path.find(first, tmp_path / "bin") == good, first
        with pytest.raises(Hold):
            on_path.find(first)
    assert on_path.find(*rejected, tmp_path / "bin") == good
    assert on_path.tried == [old, good]  # Nothing from the working folder or the kit was started.
    with pytest.raises(Hold):
        on_path.find(*rejected)
    assert on_path.tried == [old]


def test_the_first_valid_match_on_path_still_wins(on_path, tmp_path):
    first, second = on_path("first"), on_path("second")
    for folders, expected in ((("first", "second"), first), (("second", "first"), second)):
        assert on_path.find(*(tmp_path / f for f in folders)) == expected
        assert on_path.tried == [expected]
    with pytest.raises(Hold, match="^official_codex_required$"):
        on_path.find()  # An empty PATH finds nothing.


def test_windows_program_still_comes_before_any_shim(place, tmp_path, monkeypatch):
    monkeypatch.setattr(native.platform, "machine", lambda: "AMD64")
    env = dict(PATH=os.pathsep.join(str(tmp_path / f) for f in ("shim", "old", "bin")))
    place("shim/codex.cmd", b"@echo off", works=False)
    shim, _, program_file = place("shim/" + VENDOR), place("old/codex.exe", works=False), place("bin/codex.exe")
    assert native._binary(tmp_path, "Windows", env) == program_file
    program_file.unlink()
    assert native._binary(tmp_path, "Windows", env) == shim


# 24. Local settings. A stand-in CLI that merges -c flags as a last layer.

CLI = """#!{python}
import json, os, re, sys
sys.dont_write_bytecode = True
sys.path.insert(0, {root!r})
os.chdir({base!r})
flags = [sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == "-c"]
open("runs", "a").write(json.dumps(flags) + "\\n")
config = json.load(open("user"))
for flag in flags:
    key, _, value = flag.partition("=")
    if key == "mcp_servers":
        for name in re.findall(r'"([^"]*)"=.enabled=false', value):
            config["mcp_servers"][name]["enabled"] = False
    if key == "service_tier" and not os.path.exists("stubborn"):
        config[key] = json.loads(value)
    if key == "notify":
        config[key] = []
json.dump(config, open("config", "w"))
from tests.text_peer import simulate
simulate()
"""


@pytest.fixture
def user_settings(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    cli = executable(base / "cli", CLI.format(python=sys.executable, root=str(ROOT), base=str(base)))
    monkeypatch.setattr(native, "_binary", lambda folder: cli)

    def check(**user):
        (base / "user").write_text(json.dumps(user))
        (base / "runs").unlink(missing_ok=True)
        try:
            return native.check_host()
        finally:
            assert json.loads((base / "user").read_text()) == user

    check.runs = lambda: [json.loads(line) for line in (base / "runs").read_text().splitlines()]
    check.base = base
    return check


def test_inactive_settings_do_not_block(user_settings):
    ready = user_settings(
        hooks={"PreToolUse": [{"command": "x"}], "Stop": []},
        model_providers={"other": {"base_url": "https://example.invalid"}},
        mcp_servers={"off": {"command": "x", "enabled": False}},
        service_tier=None,
        notify=["program"],
        features={"something_new": True},
    )
    assert ready["state"] == "ready" and len(user_settings.runs()) == 1
    # Unrelated preferences are not part of what the two people compare.
    assert ready["proof"]["settings_sha256"] == user_settings()["proof"]["settings_sha256"]


def test_active_settings_are_overridden_for_this_process(user_settings):
    ready = user_settings(mcp_servers={"docs": {"command": "x"}, "a.b": {"url": "x"}}, service_tier="priority")
    assert ready["state"] == "ready"
    first, second = user_settings.runs()
    assert second[: len(first)] == first
    assert second[len(first):] == [
        'service_tier="default"', 'mcp_servers={"a.b"={enabled=false},"docs"={enabled=false}}'
    ]
    # Listed but off and empty is fine. Anything it can still offer is not.
    (user_settings.base / "servers").write_text(json.dumps([dict(name="docs", tools={})]))
    assert user_settings(mcp_servers={"docs": {"command": "x"}})["state"] == "ready"
    for entry in (dict(name="docs", tools={"read": {}}), dict(name="other", tools={})):
        (user_settings.base / "servers").write_text(json.dumps([entry]))
        with pytest.raises(Hold, match="mcp_present"):
            user_settings(mcp_servers={"docs": {"command": "x"}})


@pytest.mark.parametrize(
    "user,reason",
    [
        (dict(service_tier="priority"), "effective_settings_unproven"),
        (dict(features={"hooks": True}), "effective_settings_unproven"),
        (dict(sandbox_mode="danger-full-access"), "effective_settings_unproven"),
        (dict(chatgpt_base_url="https://example.invalid"), "effective_settings_unproven"),
        (dict(model_providers={"openai": {"base_url": "x"}}), "provider_override_active"),
    ],
)
def test_settings_that_did_not_yield_hold(user_settings, user, reason):
    (user_settings.base / "stubborn").touch()
    with pytest.raises(Hold, match=reason):
        user_settings(**user)


# 21. Ordinary project work through the real entry point and the real guest checks.

DOCKER = """#!{python}
import json, os, subprocess, sys
base = {base!r}
args = sys.argv[1:]
assert args[0] == "--host"
if os.name == "nt":
    assert args[1] == "npipe:////./pipe/docker_engine"
else:
    assert args[1].startswith("unix://")
state = json.load(open(base + "/engine.json"))
with open(base + "/engine.log", "a") as log:
    log.write(json.dumps(args[2:]) + "\\n")
if args[3] == "inspect":
    print(json.dumps([state[args[2]]]))
    sys.exit()
assert args[2:8] == ["exec", "-i", state["container"]["Id"], "codex", "app-server", "--listen"]
os.chdir(base + "/guest")
flags = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
guest = [sys.executable, "-IBS", base + "/guest.py", *flags]
if os.name == "nt":  # There execv returns to the caller at once instead of becoming the guest.
    sys.exit(subprocess.call(guest))
os.execv(sys.executable, guest)
"""

GUEST = r"""
import json, os, subprocess, sys
from uuid import uuid4
TID = %r
flags = dict(f.split("=") for f in sys.argv[1:])
def send(**m): print(json.dumps(m), flush=True)
def event(method, **p): send(method=method, params=dict(threadId=TID, **p))
def mode(name): return os.path.exists("../" + name)
def limits():
    spent = mode("exhausted")
    return dict(spendControlReached=False, rateLimitReachedType="rate_limit_reached" if spent else None,
                credits=dict(hasCredits=True, unlimited=False, balance="5"),
                primary=dict(usedPercent=100 if spent else 1))
def now(name, usual): return open("../now-" + name).read() if mode("now-" + name) else usual
def thread(turns=False):
    saved = json.load(open("../turns")) if turns and mode("turns") else []
    return dict(id=TID, model=now("model", "example"), modelProvider="openai", cwd=now("cwd", "/work"),
                projectId="orchard", reasoningEffort=now("effort", "medium"), status=dict(type="idle"),
                canAcceptDirectInput=True, turns=saved)
for line in sys.stdin:
    msg = json.loads(line)
    method, p = msg["method"], msg["params"]
    with open("../methods", "a") as log: log.write(method + "\n")
    if method == "initialize": result = dict(codexHome="/guest")
    elif method == "initialized": continue
    elif method == "account/read":
        result = dict(account=dict(type="chatgpt", email=now("account", "owner")), workspaceRouting=dict(chatgptAccountId="b"))
    elif method == "config/read":
        result = dict(config=dict(features={k.split(".")[1]: v != "false" or mode("leaky") for k, v in flags.items()}))
    elif method == "account/rateLimits/read":
        result = dict(accountId="b", ordinaryUsageAllowed=not mode("exhausted"), rateLimits=limits())
    elif method == "thread/queue/list": result = dict(data=[])
    elif method in ("thread/read", "thread/resume"): result = dict(thread=thread(p.get("includeTurns")))
    elif method == "turn/interrupt":
        event("turn/completed", turn=dict(id=p["turnId"], status="interrupted"))
        result = {}
    elif method == "turn/start":
        turn = str(uuid4())
        send(id=msg["id"], result=dict(turn=dict(id=turn, status="inProgress")))
        event("turn/started", turn=dict(id=turn, status="inProgress"))
        for name in ("model", "cwd", "account"):
            if mode("switch-" + name): open("../now-" + name, "w").write("other")
        done = []
        def item(kind, **data):
            data.update(id=str(uuid4()), type=kind)
            done.append(data)
            event("item/started", turnId=turn, item=data)
            event("item/completed", turnId=turn, item=data)
        item("userMessage", clientId=p["clientUserMessageId"], content=p["input"])
        job = json.loads(p["input"][0]["text"])["payload"]
        if mode("mid-turn"):
            send(method="account/rateLimits/updated", params=dict(rateLimits=dict(rateLimitReachedType="rate_limit_reached")))
            continue
        if mode("reroute"):
            event("model/rerouted", turnId=turn, fromModel="example", toModel="other", reason="load")
        if job["op"] == "count":
            wc = ["/usr/bin/wc", "-l"]
            if os.name == "nt":
                wc = [sys.executable, "-IBS", "-c", "import sys; print(open(sys.argv[1], 'rb').read().count(b'\\n'))"]
            out = subprocess.run([*wc, job["file"]], capture_output=True, text=True, check=True).stdout
            answer = "Lines: " + out.split()[0]
            item("commandExecution", command="wc")
        else:
            with open(job["file"], "a") as f: f.write(job["text"] + "\n")
            item("fileChange", path=job["file"])
            item("mcpToolCall", server="project", tool="publish_draft")
            answer = "Drafted " + job["file"]
        item("agentMessage", phase="final_answer", text=answer)
        json.dump([dict(id=turn, status="completed", items=done)], open("../turns", "w"))
        if mode("crash"):
            os.remove("../crash")
            sys.exit(3)
        event("turn/completed", turn=dict(id=turn, status="completed"))
        continue
    else: raise AssertionError(method)
    send(id=msg["id"], result=result)
"""


class Orchard:
    """One contributor device under --root, with an engine stand-in on PATH."""

    def __init__(self, base):
        self.base = base.resolve()
        self.root = self.base / "device"
        python = dict(python=sys.executable, base=str(self.base))
        self.docker = executable(self.base / "bin/docker", DOCKER.format(**python))
        (self.base / "guest.py").write_text(GUEST % TID)
        (self.base / "guest").mkdir()
        (self.base / "guest/notes.txt").write_text("one\ntwo\nthree\n")
        self.env = dict(environment(self.base), PATH=str(self.base / "bin"))

    def cmd(self, action, *extra):
        # The shipped script itself, not a test wrapper.
        return [sys.executable, "-IB", str(ROOT / "contribute.py"), action, "--root", str(self.root), *map(str, extra)]

    def once(self, action, *extra, data=None, fail=False):
        run = subprocess.run(self.cmd(action, *extra), cwd=self.base, env=self.env, timeout=30, capture_output=True,
                             input=canonical_json(data).encode() if data else b"")
        assert not run.stderr and run.returncode == int(fail), (run.stdout, run.stderr)
        return json.loads(run.stdout)

    @contextmanager
    def worker(self, action="wait"):
        extra = self.approved if action == "wait" else ()
        with subprocess.Popen(self.cmd(action, *extra), cwd=self.base, env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            lines = queue.Queue()
            reader = threading.Thread(target=lambda: [lines.put(json.loads(x)) for x in proc.stdout], daemon=True)
            reader.start()
            try:
                yield proc, lines
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(8)
                reader.join(5)

    def job(self, key, **payload):
        fields = dict(title=key, description="Ordinary Orchard work", payload=payload)
        order = self.creator.scoped_call("create_work_order", dict(fields, idempotency_key=key))
        creator_access.enable(self.store, work_order_id=order["work_order_id"], grant_id=self.grant["grant_id"],
                              expected_version=1, input_sha256=hash_request(fields))
        return order["work_order_id"]

    def evidence(self, order):
        return supervised.inspect_evidence(self.store, self.reviewer, project_id="orchard", work_order_id=order,
                                           include_actions=True)

    def methods(self):
        return (self.base / "methods").read_text().splitlines()

    def execs(self):
        return [json.loads(x) for x in (self.base / "engine.log").read_text().splitlines()]


@pytest.fixture
def orchard(tmp_path, request):
    c = Orchard(tmp_path)
    with SqliteStore(tmp_path / "authority.db") as store:
        c.store = store
        installation = store.initialize_project("authority", "orchard")["installation_id"]
        keys = {}
        for role in ("creator", "dispatcher", "reviewer"):
            offer = invite(store, role)
            device, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            paired = store.pair_device(offer["invitation"], installation_id=installation, device_key=device, agent_token=token)
            store.decide_device(offer["device_id"], paired["fingerprint"], approve=True)
            keys[role] = (device, token)
        c.dispatcher, c.reviewer = keys["dispatcher"][0], keys["reviewer"][1]
        c.grant = orchestration.issue_orchestrator(store, "creator")
        budgets.configure(store, "requests", 20)
        until = store._now_ms() + 180000
        # No max_requests, sizes or seconds. The owner set none.
        p = dict(
            installation_id=installation, project_id="orchard", creator_member="member-creator",
            builder_member="member-builder", request_owner="requester", worker_owner="contributor", proof_sha256="c" * 64,
            proof_until_ms=until + 30000, model="example", harness="project-stdio", mode="configured", required=[],
        )
        # As registered while the effort was still part of the pin.
        p["context_sha256"] = hash_request(
            ["/guest", None, "chatgpt", "owner", None, "orchard", TID, "/work", "openai", "example", "medium"]
        )
        scope = project_worker.scope_label(p)
        c.pins = dict(container="1" * 64, image="2" * 64, broker="3" * 64, network="4" * 64, scope=scope,
                      proof_sha256=p["proof_sha256"], thread=TID)
        p["configuration_sha256"] = hash_request(c.pins)
        c.p = p
        labels = {"swarmarium.scope": scope}
        c.engine = dict(
            container=dict(
                Id="1" * 64, Config=dict(Labels=labels, User="1000:1000"), State={"Status": "running"},
                Image="sha256:" + "2" * 64, Mounts=[],
                HostConfig=dict(Binds=None, Devices=[], Privileged=False, CapAdd=[], CapDrop=["ALL"], PidMode="",
                                IpcMode="private", UTSMode="", PortBindings={}, SecurityOpt=["no-new-privileges"]),
                NetworkSettings=dict(Networks=dict(project=dict(NetworkID="4" * 64))),
            ),
            network=dict(
                Id="4" * 64, Driver="bridge", Internal=True, EnableIPv6=False, Labels=labels,
                Options={"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
                Containers={"1" * 64: {}, "3" * 64: {}},
            ),
        )
        (c.base / "engine.json").write_text(json.dumps(c.engine))

        def witness(profile, receipt):
            if profile != p:
                return None
            return dict(profile=owner.profile(p), scope="project", mode="configured", boundary="reciprocal",
                        receipt=hash_request(receipt) if receipt else None, project_binding=owner.project_binding(p))

        store.owner_witness = witness
        with listening(create_server(store, "127.0.0.1", 0, quiet=True)) as port:
            url = f"http://127.0.0.1:{port}"
            c.creator = SwarmariumClient(url, c.grant["token"])
            write(c.base / "runtime.json", c.pins)
            paired = c.once("pair", "--url", url, "--runtime", c.base / "runtime.json",
                            data=dict(invitation=invite(store, "builder"), profile=p))
            packet = paired["pairing"]
            contribution.approve(store, packet, fingerprint=packet["fingerprint"], confirmation=paired["confirmation"], profile=p)
            c.peer = supervised.configure(store, creator="creator", builder="builder", reviewer="reviewer",
                                          dispatcher="dispatcher", agent_profile=p, reset_at_ms=until + 5000,
                                          **packet["peer_binding"])["peer_id"]
            c.view = c.once("inspect", "--until-ms", until)
            c.approved = ("--consent", c.view["consent"], "--until-ms", until)
            c.policy = dict(project_id="orchard", expected_revision=0, creator_grant_id=c.grant["grant_id"],
                            ordinary_intake=True, workspace=packet["peer_binding"]["workspace"], task=owner.TASK,
                            expires_at_ms=until)
            yield c


def take(lines, state):
    seen = lines.get(timeout=25)
    assert seen["state"] == state, seen
    return seen


def test_two_ordinary_jobs_under_one_consent(orchard):
    c = orchard
    offer = c.view["offer"]
    assert offer["permission"] == "project_work" and offer["billing"] == "included-only"
    assert not {"max_requests", "max_seconds", "max_input_bytes", "max_output_bytes"} & set(offer["profile"])
    with c.worker() as (proc, lines):
        assert take(lines, "idle")["limit"] is None
        standing.install(c.store, c.dispatcher, **c.policy)
        first = c.job("Count", op="count", file="notes.txt")
        take(lines, "submitted")
        second = c.job("Draft", op="draft", file="reply.md", text="Hello Orchard")
        take(lines, "submitted")
        assert proc.poll() is None  # Still listening. No count ends this consent.
        assert c.once("pause")["state"] == "stopped"
        take(lines, "stopped")
    assert c.evidence(first)["text"] == "Lines: 3"
    assert [a["tool"] for a in c.evidence(first)["actions"]] == ["commandExecution"]
    assert c.evidence(second)["text"] == "Drafted reply.md"
    assert {a["tool"] for a in c.evidence(second)["actions"]} == {"fileChange", "mcpToolCall"}
    assert (c.base / "guest/reply.md").read_text() == "Hello Orchard\n"
    assert c.methods().count("turn/start") == 2
    # Withdrawal is final, whatever is still queued.
    assert c.once("resume", fail=True)["reason"] == "stopped"
    assert {x[1] for x in c.execs()} == {"inspect", "-i"}  # The engine is asked for nothing else.


def test_consent_end_is_hard(orchard, monkeypatch):
    c = orchard
    late = c.once("wait", "--consent", c.view["consent"], "--until-ms", c.p["proof_until_ms"] + 1, fail=True)
    assert late["reason"] == "consent_expired"
    monkeypatch.setattr(participant, "now", lambda: c.p["proof_until_ms"])
    with pytest.raises(Hold):
        project_worker.ProjectGuest(c.root / "keys", c.p).check()


OUTSIDE = {
    "host mount": ("container", "Mounts", [{"Type": "bind", "Source": "/Users"}]),
    "engine socket": ("container.HostConfig", "Binds", ["/var/run/docker.sock:/var/run/docker.sock"]),
    "host processes": ("container.HostConfig", "PidMode", "host"),
    "host network": ("container.NetworkSettings", "Networks", {"host": {"NetworkID": "9" * 64}}),
    "LAN route": ("network", "Internal", False),
    "LAN gateway": ("network", "Options", {}),
    "extra neighbour": ("network", "Containers", {"1" * 64: {}, "3" * 64: {}, "5" * 64: {}}),
    "other project": ("container.Config", "Labels", {"swarmarium.scope": "0" * 64}),
}


@pytest.mark.parametrize("name", OUTSIDE)
def test_outside_the_boundary_nothing_starts(orchard, name):
    c = orchard
    path, field, value = OUTSIDE[name]
    target = c.engine
    for part in path.split("."):
        target = target[part]
    target[field] = value
    (c.base / "engine.json").write_text(json.dumps(c.engine))
    held = c.once("wait", *c.approved, fail=True)
    assert held["reason"] == "project_environment_unproven" and held["message"]
    assert not (c.base / "methods").exists()
    # The engine was really asked. What it said is the reason, not a missing program.
    assert [x[:2] for x in c.execs()] == [["container", "inspect"], ["network", "inspect"]]


def test_only_a_native_engine_program_is_used(orchard, monkeypatch):
    c = orchard
    monkeypatch.setenv("PATH", str(c.docker.parent))
    monkeypatch.chdir(c.base)
    assert project_worker.ProjectGuest(c.root / "keys", c.p).check() == owner.project_binding(c.p)
    asked = len(c.execs())
    with monkeypatch.context() as m:
        m.chdir(c.docker.parent)  # A program in the current folder may belong to a project.
        with pytest.raises(Hold):
            project_worker.ProjectGuest(c.root / "keys", c.p)
    c.docker.rename(c.docker.with_name("saved"))
    if os.name == "nt":
        (c.docker.parent / "docker.cmd").write_text("@echo off\n")  # Would run through the shell.
    with pytest.raises(Hold):
        project_worker.ProjectGuest(c.root / "keys", c.p)
    assert c.once("wait", *c.approved, fail=True)["reason"] == "project_environment_unproven"
    assert len(c.execs()) == asked and not (c.base / "methods").exists()


def test_boundary_lost_while_waiting_stops_the_next_job(orchard):
    c = orchard
    with c.worker() as (proc, lines):
        take(lines, "idle")
        c.engine["network"]["Internal"] = False
        (c.base / "engine.json").write_text(json.dumps(c.engine))
        take(lines, "held")
    assert "turn/start" not in c.methods()


def test_account_wide_tools_are_off(orchard):
    """Connectors and remote control would reach past the container from inside it."""
    (orchard.base / "leaky").touch()
    assert orchard.once("wait", *orchard.approved, fail=True)["reason"] == "project_environment_unproven"
    assert "turn/start" not in orchard.methods()


def test_other_project_and_indirect_operations(orchard, monkeypatch):
    c = orchard
    monkeypatch.setenv("PATH", str(c.base / "bin"))
    other = dict(c.p, project_id="other")
    with pytest.raises(Hold):
        project_worker.ProjectGuest(c.root / "keys", other)
    bound = dict(project_id="orchard", order="wo-1")
    tool = dict(context=bound, action="tool", children=[])
    owner.project_guard(bound, dict(context=bound, action="delegate", children=[tool]))
    for child in (dict(tool, context=dict(bound, project_id="other")), dict(tool, action="host_shell")):
        nested = dict(context=bound, action="delegate", children=[child])
        with pytest.raises(SwarmariumError):
            owner.project_guard(bound, dict(context=bound, action="delegate", children=[nested]))


def test_usage_pause_and_reset_in_the_same_window(orchard, monkeypatch):
    c = orchard
    (c.base / "exhausted").touch()
    entry = "import sys;sys.path.insert(0,%r);from swarmarium import contribution as c;c.RECHECK_SECONDS=.5;sys.exit(c.main())"
    cmd = c.cmd
    c.cmd = lambda *a: [sys.executable, "-IB", "-c", entry % str(ROOT), *cmd(*a)[3:]]
    with c.worker() as (proc, lines):
        take(lines, "idle")
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.job("Count", op="count", file="notes.txt")
        assert take(lines, "usage_paused")["reason"] == "credits_not_authorized"
        assert "turn/start" not in c.methods()
        with c.store._transaction() as db:
            assert db.execute("SELECT count(actual) FROM budget_operations").fetchone() == (0,)
        (c.base / "exhausted").unlink()
        take(lines, "usage_available")
        take(lines, "submitted")
    assert c.evidence(order)["text"] == "Lines: 3"


def test_included_only_interrupts_a_project_turn_at_the_limit(orchard):
    c = orchard
    (c.base / "mid-turn").touch()
    with c.worker() as (proc, lines):
        take(lines, "idle")
        standing.install(c.store, c.dispatcher, **c.policy)
        c.job("Count", op="count", file="notes.txt")
        assert take(lines, "held")["reason"] == "credits_not_authorized"
    assert c.methods().count("turn/start") == c.methods().count("turn/interrupt") == 1


# C2. Effort is not identity, and a reroute keeps the answer.


def test_effort_change_after_registration_still_runs(orchard):
    c = orchard
    (c.base / "now-effort").write_text("xhigh")
    with c.worker() as (proc, lines):
        take(lines, "idle")
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.job("Count", op="count", file="notes.txt")
        take(lines, "submitted")
    assert c.evidence(order)["settings"] == dict(model="example", reasoning_effort="xhigh")


def start_count(c):
    with c.worker() as (proc, lines):
        take(lines, "idle")
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.job("Count", op="count", file="notes.txt")
        return order, lines.get(timeout=25)


def test_model_switched_mid_turn_returns_the_answer(orchard):
    (orchard.base / "switch-model").touch()
    order, seen = start_count(orchard)
    assert seen["state"] == "submitted", seen
    assert orchard.evidence(order)["settings"]["model"] == "example"  # What the turn began with.


def test_model_switched_before_reconcile_recovers_the_answer(orchard):
    c = orchard
    (c.base / "crash").touch()
    order, seen = start_count(c)
    assert seen["state"] == "held"
    (c.base / "now-model").write_text("other")
    with c.worker("resume") as (proc, lines):
        take(lines, "submitted")
    assert c.evidence(order)["text"] == "Lines: 3" and c.methods().count("turn/start") == 1


def test_model_switched_before_the_send_is_refused(orchard):
    c = orchard
    with c.worker() as (proc, lines):
        take(lines, "idle")
        (c.base / "now-model").write_text("other")
        standing.install(c.store, c.dispatcher, **c.policy)
        c.job("Count", op="count", file="notes.txt")
        take(lines, "held")
    assert "turn/start" not in c.methods()


@pytest.mark.parametrize("field", ["account", "cwd"])
def test_identity_changed_after_the_send_is_refused(orchard, field):
    c = orchard
    (c.base / ("switch-" + field)).touch()
    order, seen = start_count(c)
    assert seen["state"] == "held"
    assert c.once("resume", fail=True)["state"] == "held"
    assert c.creator.scoped_call("work_status", dict(work_order_id=order))["revision"] == 0
    assert c.methods().count("turn/start") == 1


def test_identity_pins():
    init, account = dict(codexHome="/h"), dict(account=dict(type="chatgpt", email="owner"))
    thread = dict(projectId="p", id=TID, cwd="/w", modelProvider="openai", model="m", reasoningEffort="high")
    pin = project_worker.identity(init, account, thread)
    old = hash_request(["/h", None, "chatgpt", "owner", None, "p", TID, "/w", "openai", "m", "low"])
    for accepted in (pin, old):
        assert project_worker.recognized(accepted, init, account, dict(thread, reasoningEffort="minimal"))
        for field in ("projectId", "cwd", "modelProvider", "model"):
            assert not project_worker.recognized(accepted, init, account, dict(thread, **{field: "x"}))
        assert not project_worker.recognized(accepted, dict(codexHome="/x"), account, thread)
        assert not project_worker.recognized(accepted, init, dict(account=dict(type="chatgpt", email="x")), thread)


def test_reroute_keeps_the_answer_and_submits_nothing(orchard):
    c = orchard
    (c.base / "reroute").touch()
    with c.worker() as (proc, lines):
        take(lines, "idle")
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.job("Count", op="count", file="notes.txt")
        assert take(lines, "held")["reason"] == "MODEL_REROUTED"
    journal = json.loads((c.root / "state/journal.json").read_text())
    assert journal["text"] == "Lines: 3" and journal["stage"] == "return"
    assert journal["provider_receipt"]["settings"]["rerouted"][0]["to"] == "other"
    assert c.creator.scoped_call("work_status", dict(work_order_id=order))["revision"] == 0
    assert c.methods().count("turn/start") == 1


# 30 and 31. The one-shot operator tools, with a local stand-in for the host.
