"""Normal Codex events, owner questions and settings. Disposable stdio peers, no Codex calls.

Request names and result shapes not seen in recorded fixtures are assumptions for a live check:
item/*/requestApproval with {"decision": ...} and serverRequest/resolved with requestId.
"""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from uuid import uuid4

import pytest

from swarmarium import agent_review, codex_activation as codex, codex_launch, desktop_transport as desktop
from swarmarium import owner_agent, text_codex
from swarmarium.codex_activation import Busy, Hold
from swarmarium.codex_app_server import AppServer
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, require_private
from swarmarium.models import ConflictError, SwarmariumError
from swarmarium.review_stream import TurnStream
from tests.test_codex_launch import approved  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tmp_path(tmp_path):
    """A current-user-only home, as `init` creates it. Windows does not take one from a file mode."""
    home = tmp_path / "home"
    make_private_directory(home)
    return home

PEER = r'''
import json, sys
from uuid import uuid4
tid, mode, log = sys.argv[1:]
record = open(log, "w", encoding="utf8", buffering=1)
def send(**m): print(json.dumps(m), flush=True)
def event(method, **p): send(method=method, params=dict(threadId=tid, **p))
def read():
    line = sys.stdin.buffer.readline()
    if not line: sys.exit()
    record.write(line.decode())
    return json.loads(line)
effort, state, history, turn = "low", "idle", [], None
def item(kind, **d):
    i = dict(type=kind, id=str(uuid4()), **d)
    history[-1]["items"].append(i)
    event("item/started", turnId=turn, item=dict(type=kind, id=i["id"]))
    event("item/completed", turnId=turn, item=i)
def end(status="completed", **d):
    history[-1]["status"] = status
    event("turn/completed", turn=dict(id=turn, status=status, **d))
def ask(rid, method="item/commandExecution/requestApproval"):
    send(id=rid, method=method, params=dict(threadId=tid, turnId=turn, command="make"))
while True:
    m = read()
    method, p = m["method"], m["params"]
    if method == "initialized": continue
    if method == "initialize": result = dict(codexHome="/x")
    elif method == "account/read": result = dict(account=dict(type="chatgpt", email="owner"), userId="u")
    elif method == "thread/queue/list": result = dict(data=["other"] if mode == "queued" else [])
    elif method in ("thread/read", "thread/resume"):
        t = dict(id=tid, model="m", modelProvider="openai", cwd="/x", projectId="p", reasoningEffort=effort,
                 status=dict(type=state, activeFlags=[]), canAcceptDirectInput=True,
                 turns=history if p.get("includeTurns") else [])
        if mode in ("switch_during", "switch_after") and history and (mode == "switch_during" or history[-1]["status"] == "completed"): t["model"] = "new"
        if mode == "pending": t["pendingRequestCount"] = 1
        if mode == "flag": t["status"]["activeFlags"] = ["waitingOnApproval"]
        if method == "thread/resume" and mode == "effort": effort = t["reasoningEffort"] = "high"
        result = dict(thread=t)
    elif method == "turn/interrupt": result = {}
    elif method == "turn/start":
        turn = str(uuid4())
        history.append(dict(id=turn, status="inProgress", items=[]))
        event("turn/started", turn=dict(id=turn, status="inProgress"))
        if mode == "switch_during": event("thread/settings/updated")
        item("userMessage", clientId=p["clientUserMessageId"], content=[dict(type="text", text=p["input"][0]["text"])])
        if mode == "early": ask(7)
        send(id=m["id"], result=dict(turn=dict(id=turn, status="inProgress")))
        if mode in ("ask", "cancelled", "unknown", "resolved"):
            ask("req-1", "item/future/ask" if mode == "unknown" else "item/commandExecution/requestApproval")
            ask("req-1", "item/future/ask" if mode == "unknown" else "item/commandExecution/requestApproval")
        if mode == "resolved": event("serverRequest/resolved", requestId="req-1")
        if mode == "cancelled":
            end("interrupted")
            continue
        text = "done"
        if mode in ("ask", "early", "unknown"):
            reply = read()
            event("serverRequest/resolved", requestId=reply["id"])
            text = json.dumps(reply["result"], sort_keys=True)
        if mode == "hang":
            ask("req-1")
            continue
        if mode == "reroute":
            event("model/rerouted", turnId=turn, fromModel="m", toModel="other", reason="policy")
        if mode == "lost_final":
            history[-1]["items"].append(dict(type="agentMessage", id="f", phase="final_answer", text=text))
        else:
            extra = dict(attachments=["image"], questions=["which?"]) if mode == "extras" else {}
            item("agentMessage", phase="final_answer", text=text, **extra)
        end()
        if mode == "next": state = "active"
        continue
    send(id=m["id"], result=result)
'''


def connect(tmp_path, mode):
    tid, log, script = str(uuid4()), tmp_path / "log", tmp_path / "peer.py"
    script.write_text(PEER, encoding="utf8")
    argv = [sys.executable, "-I", "-B", "-S", str(script), tid, mode, str(log)]
    return desktop.connected(argv, thread_id=tid, verify_identity=lambda *a: True), tid, log


def sent(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def ask(transport, **kw):
    return desktop.review(transport, "input", deadline=monotonic() + 10, **kw)


@pytest.mark.parametrize("mode", ["ask", "early"])
@pytest.mark.parametrize("accept", [True, False])
def test_owner_decision_continues_the_turn_once(tmp_path, mode, accept):
    ctx, _, log = connect(tmp_path, mode)
    seen = []
    with ctx as t:
        def owner(key, record):
            seen.append(key)
            assert record["method"] == "item/commandExecution/requestApproval" and record["at_ms"] > 0
            return desktop.decision(record, accept) if len(seen) == 3 else None

        t.on_interaction = owner
        answer, _ = ask(t)
        assert json.loads(answer) == {"decision": "accept" if accept else "decline"}
        assert len(seen) == 3 and not t.interactions and not t.failed
        with pytest.raises(Hold, match="request_not_pending"):
            t.answer(seen[0], {"decision": "accept"})
    replies = [m for m in sent(log) if "result" in m]
    assert [r["id"] for r in replies] == [7 if mode == "early" else "req-1"]


def test_unanswered_request_stays_pending_and_is_never_answered(tmp_path):
    ctx, tid, log = connect(tmp_path, "unknown")
    with ctx as t:
        stream = TurnStream(tid, str(uuid4()), [dict(type="text", text="x", text_elements=[])], lambda: None)
        t.watch_notifications(stream)
        stream.accepted(t.rpc("turn/start", threadId=tid, clientUserMessageId=stream.request, input=stream.inputs))
        for _ in range(6):
            t.pump_notification(monotonic() + 2)
        (record,) = t.interactions.values()
        assert record["method"] == "item/future/ask" and desktop.decision(record, True) is None
        assert not t.failed and not stream.ended
        assert not [m for m in sent(log) if "result" in m]
        with pytest.raises(Hold, match="invalid_answer"):
            t.answer("req-1", "yes")
        t.answer("req-1", {"any": "owner value"})
        while not stream.ended:
            t.pump_notification(monotonic() + 2)
        assert json.loads(stream.finish()[0]) == {"any": "owner value"}


def test_resolution_and_cancellation_clear_state(tmp_path):
    ctx, _, log = connect(tmp_path, "resolved")
    with ctx as t:
        assert ask(t)[0] == "done" and not t.interactions
    (tmp_path / "b").mkdir()
    ctx, _, log = connect(tmp_path / "b", "cancelled")
    with ctx as t:
        with pytest.raises(Hold, match="native_turn_interrupted"):
            ask(t)
        assert not t.interactions and not t.failed
    assert not [m for m in sent(log) if "result" in m]


def test_changed_request_under_one_id_is_refused():
    class Pipe(codex.Interactions):
        _send = staticmethod(lambda frame: pytest.fail("sent"))

    p = Pipe()
    p._track_interactions()
    p._request(dict(id=1, method="a", params={"command": "ls"}))
    with pytest.raises(Hold, match="native_invalid_frame"):
        p._request(dict(id=1, method="a", params={"command": "rm"}))
    for bad in (True, None, 1.5):
        with pytest.raises(Hold):
            p._request(dict(id=bad, method="a", params={}))


def test_failed_answer_write_is_not_repeated():
    writes = []

    class Pipe(codex.Interactions):
        def _send(self, frame):
            writes.append(frame)
            raise Hold("native_writer_lost")

    p = Pipe()
    p._track_interactions()
    p._request(dict(id=1, method="a", params={}))
    p.on_interaction = lambda key, record: {"decision": "accept"}
    with pytest.raises(Hold, match="native_writer_lost"):
        p._ask()
    p._ask(quiet=True)
    assert len(writes) == 1 and not p.interactions


def test_decision_needs_an_offered_choice():
    record = dict(method="item/fileChange/requestApproval", params={"availableDecisions": ["decline"]})
    assert desktop.decision(record, True) is None and desktop.decision(record, False) == {"decision": "decline"}
    assert desktop.decision(record, "yes") is None


@pytest.mark.parametrize("mode", ["pending", "flag", "queued"])
def test_busy_is_not_failure(tmp_path, mode):
    ctx, _, log = connect(tmp_path, mode)
    with pytest.raises(Busy) as exc, ctx:
        pytest.fail("subscribed while busy")
    assert exc.value.code == "WRITER_BUSY"
    assert not {"thread/resume", "turn/start"} & {m["method"] for m in sent(log)}


def test_isolated_text_path_still_refuses_requests():
    pipe = object.__new__(text_codex._Pipe)
    pipe.stream = None
    with pytest.raises(Hold, match="unexpected_host_request"):
        pipe._notify(dict(id=1, method="item/commandExecution/requestApproval", params={}))


def profile():
    return dict(
        project_id="p", installation_id="i", creator_member="a", builder_member="b", request_owner="o",
        worker_owner="o", harness="codex", model="m", mode="simulation", required=[], context_sha256="a" * 64,
        configuration_sha256="b" * 64, proof_sha256="c" * 64, proof_until_ms=2**40, max_input_bytes=1000,
        max_output_bytes=1000, max_seconds=60, max_requests=2,
    )


def work(t, tid, p, guard=lambda: None):
    ctx = dict(project_id="p", installation_id="i", context_sha256="a" * 64, profile=owner_agent.profile(p),
               request=uuid4().hex, input_sha256=sha256(b"input").hexdigest())
    host = agent_review.ConfiguredThread(t, thread_id=tid, verify=lambda *a: True, observations=lambda *a: [])
    return host, ctx, lambda: host.run(p, ctx, "input", guard, lambda: None, monotonic() + 10)


@pytest.mark.parametrize("mode,settings", [
    ("plain", dict(model="m", reasoning_effort="low")),
    ("effort", dict(model="m", reasoning_effort="high")),
    ("next", dict(model="m", reasoning_effort="low")),
    ("lost_final", dict(model=None, reasoning_effort="low")),
    ("reroute", dict(model="other", reasoning_effort="low",
                     rerouted=[{"from": "m", "to": "other", "reason": "policy"}])),
])
def test_receipt_reports_observed_settings(tmp_path, mode, settings):
    ctx, tid, log = connect(tmp_path, mode)
    p = profile()
    with ctx as t:
        host, context, run = work(t, tid, p)
        answer, receipt = run()
        assert answer == "done" and receipt["complete"] is True and receipt["settings"] == settings
        # A later process knows only the request, so it must not claim an effort.
        assert host.reconcile(p, context, lambda: None, monotonic() + 5)[1]["settings"] == dict(
            model=None, reasoning_effort=None)
    methods = [m.get("method") for m in sent(log)]
    assert methods.count("turn/start") == 1 and "turn/interrupt" not in methods


@pytest.mark.parametrize("mode", ["switch_during", "switch_after"])
def test_model_switch_after_send_keeps_the_answer(tmp_path, mode):
    ctx, tid, log = connect(tmp_path, mode)
    with ctx as t:
        host, context, run = work(t, tid, profile())
        answer, receipt = run()
        assert answer == "done" and receipt["settings"] == dict(model="m", reasoning_effort="low")
        assert host.reconcile(profile(), context, lambda: None, monotonic() + 5)[0] == "done"
        # The new model is not the approved route for another send.
        with pytest.raises(SwarmariumError) as exc:
            host.run(profile(), dict(context, request=uuid4().hex), "input", lambda: None, lambda: None, monotonic() + 5)
        assert exc.value.code == "HOST_CONTROL_UNPROVEN"
        with pytest.raises(Hold, match="model_changed"):
            t.rpc("turn/start", threadId=tid, clientUserMessageId=str(uuid4()), input=[])
    assert [m["method"] for m in sent(log)].count("turn/start") == 1


def test_model_changed_before_send_is_refused(tmp_path):
    ctx, tid, log = connect(tmp_path, "plain")
    with ctx as t:
        with pytest.raises(SwarmariumError) as exc:
            work(t, tid, profile() | dict(model="approved"))[2]()
        assert exc.value.code == "HOST_CONTROL_UNPROVEN"
    assert "turn/start" not in [m["method"] for m in sent(log)]


def test_unreturned_parts_are_reported_live_and_on_readback(tmp_path):
    ctx, tid, _ = connect(tmp_path, "extras")
    with ctx as t:
        host, context, run = work(t, tid, profile())
        for answer, receipt in (run(), host.reconcile(profile(), context, lambda: None, monotonic() + 5)):
            assert answer == "done" and receipt["unreturned"] == ["attachments", "questions"]


def test_withdrawal_while_pending_interrupts_only_our_turn(tmp_path):
    ctx, tid, log = connect(tmp_path, "hang")
    with ctx as t:
        def guard():
            if t.interactions:
                raise Hold("withdrawn")

        host, context, run = work(t, tid, profile(), guard)
        with pytest.raises(Hold, match="withdrawn"):
            run()
        assert not t.interactions
        with pytest.raises(SwarmariumError) as exc:
            host.reconcile(profile(), context, lambda: None, monotonic() + 5)
        assert exc.value.code == "TURN_IN_PROGRESS"
    assert [m["method"] for m in sent(log)].count("turn/interrupt") == 1


# TurnStream shapes, without a process.
TID, TURN, REQ = (str(uuid4()) for _ in range(3))


def item(kind, key, **fields):
    whole = dict(type=kind, id=key, **fields)
    return [("item/started", dict(turnId=TURN, item=dict(type=kind, id=key))),
            ("item/completed", dict(turnId=TURN, item=whole))]


def user(key="u", client=REQ, text="input", **fields):
    return item("userMessage", key, clientId=client, content=[dict(type="text", text=text)], **fields)


def final(key="f", text="answer", **fields):
    return item("agentMessage", key, phase="final_answer", text=text, **fields)


def done(status="completed", **fields):
    return [("turn/completed", dict(turn=dict(id=TURN, status=status, **fields)))]


def play(events, at=0):
    s = TurnStream(TID, REQ, [dict(type="text", text="input", text_elements=[])], lambda: None)
    for n, (method, params) in enumerate(events):
        if n == at:
            s.accepted(dict(turn=dict(id=TURN, status="inProgress")))
        s(method, dict(dict(threadId=TID), **deepcopy(params)))
    if s.turn is None:
        s.accepted(dict(turn=dict(id=TURN, status="inProgress")))
    return s


@pytest.mark.parametrize("at", [0, 2, 99])
def test_normal_turn_shapes(at):
    other = str(uuid4())
    events = [
        ("turn/started", dict(turn=dict(id=other, status="inProgress"))),
        *user(), *item("reasoning", "r"), *item("plan", "p", text="steps"),
        *item("agentMessage", "c", phase="commentary", text="checking"),
        ("item/completed", dict(turnId=other, item=dict(type="agentMessage", id="x", phase="final_answer", text="no"))),
        ("turn/completed", dict(turn=dict(id=other, status="failed"))),
        ("item/started", dict(turnId=TURN, item=dict(type="commandExecution", id="background"))),
        *item("contextCompaction", "k"), *item("imageView", "i"), *item("somethingNew", "n"),
        *final("f1", "first"), *user("steer", None, "also this", attachments=["image"]),
        ("item/agentMessage/delta", dict(turnId=TURN, itemId="f", delta="ans")),
        *final(), ("item/agentMessage/delta", dict(turnId=TURN, itemId="f", delta="wer")),
        final()[1], ("error", dict(turnId=TURN, willRetry=True)), *done(),
        ("item/agentMessage/delta", dict(turnId=TURN, itemId="f", delta="late")),
    ]
    s = play(events, at)
    text, items = s.finish()
    assert text == "answer" and "x" not in items
    assert items["n"] == "somethingNew" and items["background"] == "commandExecution"


@pytest.mark.parametrize("events,reason", [
    (user() + final(), "unconfirmed"),
    (user() + done(), "final_answer_missing"),
    (user() + item("agentMessage", "c", phase="commentary", text="x") + done(), "final_answer_missing"),
    (user() + item("agentMessage", "c", text="unknown phase") + done(), "final_answer_missing"),
    (final() + user() + done(), "final_answer_missing"),
    (user() + final() + done("failed"), "turn_failed"),
    (user() + final() + done("interrupted"), "turn_interrupted"),
    (user() + final() + done(error={"message": "x"}), "turn_failed"),
    (user() + final() + done(truncated=True), "unconfirmed"),
    (user() + final(truncated=True) + done(), "unconfirmed"),
    (user() + final(text=" ") + done(), "unconfirmed"),
    (user() + final() + final(text="different") + done(), "unconfirmed"),
    (user() + final() + final("g")[:1] + done(), "unconfirmed"),
    (user() + [("item/agentMessage/delta", dict(turnId=TURN, itemId="f", delta="answer and more"))]
     + final() + done(), "unconfirmed"),
    (user(text="changed") + final() + done(), "unconfirmed"),
    (user(attachments=["extra"]) + final() + done(), "unconfirmed"),
    (user(client=str(uuid4())) + final() + done(), "unconfirmed"),
    (user() + user("u2") + final() + done(), "unconfirmed"),
])
def test_missing_evidence_is_never_completion(events, reason):
    with pytest.raises(Hold, match=reason):
        play(events).finish()


class History:
    def __init__(self, turn, model="m"):
        self.turn, self.model = turn, model

    def watch_notifications(self, hook):
        pass

    def rpc(self, method, **params):
        assert method == "thread/read"
        return dict(thread=dict(id=TID, model=self.model, status=dict(type="active"), turns=[
            dict(id=str(uuid4()), status="completed", items=[]), self.turn]))


def readback(status="completed", items=None, **fields):
    items = items or [e[1]["item"] for e in item("reasoning", "r")[1:] + user()[1:] + final("a", "early")[1:]
                      + user("steer", None, "more")[1:] + item("plan", "p")[1:] + final()[1:] + item("later", "z")[1:]]
    host, ctx, _ = work(History(dict(id=TURN, status=status, items=items, **fields)), TID, profile())
    return host.reconcile(profile(), dict(ctx, request=REQ.replace("-", "")), lambda: None, monotonic() + 5)


def test_readback_accepts_normal_shapes_while_thread_is_in_use():
    text, receipt = readback()
    assert text == "answer" and receipt["run"] == TURN and "unreturned" not in receipt


def test_readback_in_a_new_session_ignores_the_current_model():
    items = [user()[1][1]["item"], final(questions=["which?"])[1][1]["item"]]
    host, ctx, _ = work(History(dict(id=TURN, status="completed", items=items), model="new"), TID, profile())
    text, receipt = host.reconcile(profile(), dict(ctx, request=REQ.replace("-", "")), lambda: None, monotonic() + 5)
    assert text == "answer" and receipt["unreturned"] == ["questions"]
    assert receipt["settings"] == dict(model=None, reasoning_effort=None)


@pytest.mark.parametrize("code,kw", [
    ("TURN_IN_PROGRESS", dict(status="inProgress")),
    ("TURN_UNSUCCESSFUL", dict(status="failed")),
    ("TURN_UNSUCCESSFUL", dict(status="interrupted")),
    ("UNCONFIRMED_DELIVERY", dict(truncated=True)),
    ("UNCONFIRMED_DELIVERY", dict(itemsView="summary")),
    ("UNCONFIRMED_DELIVERY", dict(items=[user()[1][1]["item"]])),
    ("STALE_INPUT", dict(items=[user(text="other")[1][1]["item"], final()[1][1]["item"]])),
])
def test_readback_stays_exact(code, kw):
    with pytest.raises(ConflictError) as exc:
        readback(**kw)
    assert exc.value.code == code


def test_websocket_requests_stay_pending(monkeypatch):
    frames = [dict(id=3, method="item/tool/requestUserInput", params=dict(threadId=TID, turnId=TURN)),
              dict(id=4, method="item/tool/requestUserInput", params=dict(threadId=str(uuid4()))),
              dict(method="serverRequest/resolved", params=dict(threadId=TID, requestId=3))]
    out = []

    class Socket:
        def recv(self, timeout):
            return json.dumps(frames.pop(0))

        def send(self, frame):
            out.append(frame)

    c = codex.Codex(dict(thread=TID), Socket(), persistent=True)
    for _ in range(2):
        c.pump_notification(monotonic() + 1)
    assert list(c.interactions) == [3] and not out
    c.pump_notification(monotonic() + 1)
    assert not c.interactions and not out


def test_transport_copies_are_identical():
    assert (ROOT / "swarmarium/desktop_transport.py").read_bytes() == (
        ROOT / "owned/activation/desktop_transport.py").read_bytes()


def on_host(monkeypatch, name, platform):
    """Only the launcher sees this host. Everything else, including its private files, stays on the real one."""
    def view(module, **facts):
        return type("Host", (), {"__getattr__": lambda self, key: getattr(module, key)} | facts)()

    monkeypatch.setattr(codex_launch, "os", view(os, name=name))
    monkeypatch.setattr(codex_launch, "sys", view(sys, platform=platform))


def test_native_launcher_says_unavailable_before_approval(approved, monkeypatch, capsys):  # noqa: F811
    _, _, _, path, _, _ = approved
    monkeypatch.setattr(AppServer, "__init__", lambda *a, **k: pytest.fail("started"))
    on_host(monkeypatch, "posix", "darwin")
    assert codex_launch.preflight(path) == {
        "zero_turn": "available", "run": "native_builtin_tool_isolation_unproven"}
    assert codex_launch.main(["--registration", str(path), "--preflight"]) == 1
    assert json.loads(capsys.readouterr().out)["run"] == "native_builtin_tool_isolation_unproven"


@pytest.mark.parametrize("registered", ["macos", "linux"])
@pytest.mark.parametrize("name,host", [
    ("nt", "win32"), ("nt", "darwin"), ("nt", "linux"), ("posix", "cygwin"), ("posix", "darwin"), ("posix", "linux")])
def test_native_launcher_is_available_only_on_its_own_platform(approved, monkeypatch, name, host, registered):  # noqa: F811
    _, _, _, path, _, _ = approved
    monkeypatch.setattr(AppServer, "__init__", lambda *a, **k: pytest.fail("started"))
    path.write_text(json.dumps(json.loads(path.read_text()) | {"platform": registered}))
    on_host(monkeypatch, name, host)
    match = (name, host, registered) in {("posix", "darwin", "macos"), ("posix", "linux", "linux")}
    assert codex_launch.preflight(path)["zero_turn"] == ("available" if match else "isolated_stdio_unsupported")


@pytest.mark.skipif(os.name != "nt", reason="the real Windows refusal")
@pytest.mark.parametrize("registered", ["macos", "linux"])
def test_native_launcher_refuses_this_windows_host(approved, monkeypatch, registered):  # noqa: F811
    _, _, _, path, _, _ = approved
    monkeypatch.setattr(AppServer, "__init__", lambda *a, **k: pytest.fail("started"))
    path.write_text(json.dumps(json.loads(path.read_text()) | {"platform": registered}))
    assert codex_launch.preflight(path)["zero_turn"] == "isolated_stdio_unsupported"


@pytest.mark.parametrize("name", ["windows", "win32"])
def test_registration_cannot_name_an_unsupported_platform(approved, name):  # noqa: F811
    _, _, _, path, _, _ = approved
    path.write_text(json.dumps(json.loads(path.read_text()) | {"platform": name}))
    with pytest.raises(Hold):
        codex_launch.preflight(path)


def test_approval_and_run_share_one_gate(approved):  # noqa: F811
    from types import SimpleNamespace

    store, _, launch_id, path, _, _ = approved
    policy, proven = {"daemon": "dedicated-stdio"}, SimpleNamespace(inference_surface_proven=True)
    hold = codex_launch.approval_hold
    assert hold(policy, path) == "native_builtin_tool_isolation_unproven" and hold({"daemon": "other"}) is None
    assert hold(policy, path, transport_factory=proven) is None
    assert hold(policy, transport_factory=proven) == "launcher_registration_required"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"allow_inference": False}))
    assert hold(policy, path, transport_factory=proven) == "inference_not_allowed_by_owner"
    with pytest.raises(Hold, match="inference_not_allowed_by_owner"):
        codex_launch.run(store, path, launch_id, zero_turn=False, transport_factory=proven)


@pytest.fixture
def requested(request, tmp_path, monkeypatch):
    """The native launch fixture, stopped at the owner's decision, with the real owner CLI."""
    from functools import partial
    from swarmarium import orchestration as auth, orchestration_cli
    from tests import test_codex_launch as native, test_orchestration as base

    policies = []

    def ask(store, token, policy):
        policies.append(policy)
        return auth.scoped_call(store, token, "request_worker", base._request(store, token))["launch_id"]

    monkeypatch.setattr(native, "_approve", ask)
    db = tmp_path / "authority.db"
    with open_new_private_file(db):  # As `init` does, before SQLite opens it.
        pass
    case = request.getfixturevalue("approved")
    store, clock, launch_id, *_ = case
    require_private(tmp_path, directory=True)
    require_private(db)
    monkeypatch.setattr(orchestration_cli, "SqliteStore", partial(orchestration_cli.SqliteStore, clock_fn=clock))
    digest = auth.inspect_launch(store, launch_id)["digest"]

    def cli(action, *extra, daemon="dedicated-stdio"):
        if action == "approve":
            policy = tmp_path / f"policy-{uuid4().hex}.json"
            native.private_file(policy, json.dumps(policies[0] | {"daemon": daemon}).encode())
            extra = ("--policy", str(policy), *extra)
        return orchestration_cli.main(["--db", str(db), action, launch_id, digest, *extra])

    return case, cli, lambda: auth.inspect_launch(store, launch_id)


def rows(store):
    with store._transaction() as conn:
        return [conn.execute("SELECT * FROM " + t).fetchall() for t in ("launches", "budget_operations", "work_orders")]


@pytest.mark.parametrize("registered", [False, True])
def test_unrunnable_approval_is_refused_before_anything_is_written(requested, capsys, registered):
    case, cli, inspect = requested
    before = rows(case[0])
    assert cli("approve", *(("--registration", str(case[3])) if registered else ())) == 1
    err = capsys.readouterr().err
    assert "native_builtin_tool_isolation_unproven" in err and "standing dispatch" in err
    assert rows(case[0]) == before and inspect()["state"] == "requested"
    assert cli("decline") == 0 and inspect()["state"] == "declined"


def test_zero_turn_approval_allows_only_the_probe(requested, monkeypatch, capsys):
    from tests.test_codex_launch import execute

    case, cli, inspect = requested
    assert cli("approve", "--zero-turn") == 0 and inspect()["state"] == "approved"
    out = capsys.readouterr()
    assert json.loads(out.out)["state"] == "approved" and "No work will be done" in out.err
    with pytest.raises(Hold, match="native_builtin_tool_isolation_unproven"):
        codex_launch.run(case[0], case[3], case[2], zero_turn=False)
    result, transcript = execute(case, monkeypatch, "zero")
    assert result == {"state": "cancelled", "reason": "zero_turn_proven"} and "turn/start" not in transcript.calls


def test_other_policies_approve_as_before(requested, capsys):
    _, cli, inspect = requested
    assert cli("approve", daemon="test-daemon") == 0
    assert inspect()["state"] == "approved" and not capsys.readouterr().err


@pytest.mark.parametrize("exposed", ["home", "database"])
def test_approval_refuses_an_authority_others_can_read(requested, tmp_path, capsys, exposed):
    case, cli, inspect = requested
    path = tmp_path if exposed == "home" else tmp_path / "authority.db"
    before = rows(case[0])
    if os.name == "nt":
        icacls = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
        subprocess.run([icacls, path, "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    else:
        path.chmod(0o755 if exposed == "home" else 0o644)
    assert cli("approve", daemon="test-daemon") == 1
    assert "current-user-only" in capsys.readouterr().err
    assert rows(case[0]) == before and inspect()["state"] == "requested"
