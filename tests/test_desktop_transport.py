"""Real anonymous pipes, disposable script as both local and remote stdio peer. No Codex calls."""
from hashlib import sha256
import sys
from time import monotonic
from uuid import uuid4

import pytest

from swarmarium import agent_review, desktop_transport as desktop, owner_agent
from swarmarium.codex_activation import Hold


# Only the subprocess sees this script. Log method names, not inputs or credentials.
PEER = r'''
import json, sys
from uuid import uuid4
tid, mode, log = sys.argv[1:]
with open(log, "w", encoding="ascii", buffering=1) as record:
    def send(**msg):
        print(json.dumps(msg), flush=True)
    def event(method, **data):
        send(method=method, params=dict(threadId=tid, **data))
    def item(kind, **data):
        obj = dict(type=kind, id=str(uuid4()))
        event("item/started", turnId=turn, item=obj)
        if kind == "agentMessage":
            event("item/agentMessage/delta", turnId=turn, itemId=obj["id"], delta=data["text"])
        event("item/completed", turnId=turn, item=dict(obj, **data))
    def thread():
        return dict(id=tid, model="example", modelProvider="configured", cwd="/example", projectId="project",
                    reasoningEffort="medium", status=dict(type="idle" if resumed or mode=="loaded" else "notLoaded"),
                    canAcceptDirectInput=resumed or mode=="loaded", preview="private", turns=[{"old":True}])
    resumed = False
    reads = 0
    for line in sys.stdin.buffer:
        msg = json.loads(line)
        method, params = msg["method"], msg["params"]
        print(method,file=record)
        if method.startswith(("thread/", "turn/")):
            assert params["threadId"] == tid
        if method == "initialize":
            assert params["capabilities"]["experimentalApi"] is True
            result = dict(codexHome="/example")
        elif method == "initialized":
            continue
        elif method == "account/read":
            assert params == {"refreshToken":False}
            result = dict(account=dict(type="chatgpt", email="other" if mode=="account" and resumed else "owner"))
        elif method == "thread/read":
            reads += 1
            t = thread()
            if mode == "wrong": t["id"] = str(uuid4())
            if mode == "busy": t["status"]["type"] = "active"
            if mode == "prompt": t["pendingQuestionRequestIds"] = ["pending"]
            if mode == "request": t["pendingRequestCount"] = 1
            if mode == "active_flag": t["status"]["activeFlags"] = ["waitingOnApproval"]
            if mode == "drift" and reads > 2: t["model"] = "changed"
            if mode == "blocked" and resumed: t["canAcceptDirectInput"] = False
            result = dict(thread=t)
        elif method == "thread/queue/list":
            result = dict(data=["other"] if mode=="occupied" or (mode=="late" and reads>2) else [],
                          nextCursor="more" if mode=="cursor" else None)
        elif method == "thread/resume":
            assert not resumed and params == dict(threadId=tid, excludeTurns=True)
            if mode == "conflict":
                send(id=msg["id"], error=dict(code=-32600, message="active writer"))
                continue
            resumed = True
            result = dict(thread=thread(), model="different" if mode=="settings" else "example")
            if mode == "redirect": result["thread"]["id"] = str(uuid4())
        elif method == "turn/start":
            assert resumed and set(params) == {"threadId","clientUserMessageId","input"}
            if mode == "lost": break
            if mode == "partial":
                sys.stdout.write('{"id":')
                break
            if mode == "duplicate_key":
                print('{"id":1,"id":2,"result":{}}', flush=True)
                continue
            if mode == "question":
                send(method="item/tool/requestUserInput",id=1001,params=dict(threadId=tid))
                continue
            if mode == "bad_id":
                send(id=msg["id"]+1,result={})
                continue
            turn = str(uuid4())
            result = dict(turn=dict(id=turn,status="inProgress"))
            event("turn/started",**result)
            if mode != "fast": send(id=msg["id"],result=result)
            item("userMessage",clientId="wrong" if mode=="cross" else params["clientUserMessageId"],
                 content=params["input"])
            item("agentMessage",phase="commentary",text="checking")
            item("webSearch")
            item("mcpToolCall")
            item("commandExecution")
            if mode != "missing_final":
                item("agentMessage",phase="final_answer",text="  "+params["input"][0]["text"]+"\r\n")
            event("turn/completed",turn=dict(id=turn,status="completed"))
            if mode != "fast": continue
        else:
            raise AssertionError(method)
        send(id=msg["id"],result=result)
'''


def pipe(tmp_path, mode, verify=None):
    tid = str(uuid4())
    log = tmp_path / "methods"
    script = tmp_path / "peer.py"
    script.write_text(PEER, encoding="utf8")
    args = [sys.executable, "-I", "-B", "-S", str(script), tid, mode, str(log)]

    def check(init, account, thread):
        assert "preview" not in thread and "turns" not in thread
        return (init["codexHome"] == "/example" and account["account"]["email"] == "owner"
                and thread["id"] == tid and thread["model"] == "example")

    return desktop.connected(args, thread_id=tid, verify_identity=verify or check), tid, log


@pytest.mark.parametrize("mode", ["loaded", "unloaded", "fast"])
def test_reviewer(tmp_path, mode):
    ctx, tid, log = pipe(tmp_path, mode)
    prompt = "Résumé 🌍\n日本語\r\n" * 6000
    with ctx as transport:
        answer, run = desktop.review(transport, prompt, deadline=monotonic()+10)
        assert answer == "  "+prompt+"\r\n" and run != tid
    calls = log.read_text().splitlines()
    assert calls.count("turn/start") == calls.count("thread/resume") == 1
    assert calls.index("account/read") < calls.index("thread/resume")
    assert calls.index("thread/queue/list") < calls.index("thread/resume")
    assert transport.process.poll() == 0 and not transport.reader.is_alive()


def test_configured_worker_twice(tmp_path):
    ctx, tid, log = pipe(tmp_path, "unloaded")
    profile = dict(
        project_id="p", installation_id="i", creator_member="a", builder_member="b",
        request_owner="owner", worker_owner="owner", harness="codex", model="example",
        mode="simulation", required=[], context_sha256="a"*64, configuration_sha256="b"*64,
        proof_sha256="c"*64, proof_until_ms=2**40, max_input_bytes=1000000, max_output_bytes=1000000,
        max_seconds=60, max_requests=2,
    )
    actions, progress, runs = [], [], set()

    def observations(context, turn, items):
        actions.append(list(items.values()))
        return []

    with ctx as transport:
        worker = agent_review.ConfiguredThread(
            transport, thread_id=tid, verify=lambda p, t, c: t["projectId"]=="project",
            observations=observations,
        )
        assert worker.probe(profile) == owner_agent.profile(profile)
        for text in ("日本語\n🌍" * 7000, "new"):
            context = dict(
                project_id="p", installation_id="i", context_sha256="a"*64,
                profile=owner_agent.profile(profile), request=uuid4().hex,
                input_sha256=sha256(text.encode()).hexdigest(),
            )
            answer, receipt = worker.run(profile, context, text, lambda: None, lambda: progress.append(1),
                                         monotonic()+10)
            assert answer == "  "+text+"\r\n"
            runs.add(receipt["run"])
        assert len(runs) == 2 and len(progress) == 8
        assert actions == [["userMessage","agentMessage","webSearch","mcpToolCall","commandExecution","agentMessage"]]*2
    calls = log.read_text().splitlines()
    assert calls.count("turn/start") == 2 and calls.count("thread/resume") == 1


@pytest.mark.parametrize("approve", [False, None, 1, "yes"])
def test_unverified_identity_never_resumes(tmp_path, approve):
    seen = []
    def verify(init, account, metadata):
        seen.append(metadata)
        return approve

    ctx, tid, log = pipe(tmp_path, "unloaded", verify)
    with pytest.raises(Hold, match="owner_mismatch"), ctx:
        pytest.fail("entered before approval")
    assert len(seen) == 1 and seen[0]["id"] == tid
    assert "turns" not in seen[0] and "preview" not in seen[0]
    assert "thread/resume" not in log.read_text()


@pytest.mark.parametrize("mode", ["wrong", "busy", "prompt", "request", "active_flag", "occupied", "cursor"])
def test_holds_before_resume(tmp_path, mode):
    ctx, _, log = pipe(tmp_path, mode)
    with pytest.raises(Hold), ctx:
        pytest.fail("unsafe subscription")
    calls = log.read_text().splitlines()
    assert "thread/resume" not in calls and "turn/start" not in calls


@pytest.mark.parametrize("mode", ["account", "settings", "redirect", "conflict", "blocked", "drift", "late"])
def test_recheck_before_send(tmp_path, mode):
    ctx, _, log = pipe(tmp_path, mode)
    with pytest.raises(Hold), ctx as transport:
        desktop.review(transport, "test", deadline=monotonic()+10)
    calls = log.read_text().splitlines()
    assert calls.count("thread/resume") == 1 and "turn/start" not in calls


# A question is no longer a lost turn. See test_removal_events for its pending and answered paths.
@pytest.mark.parametrize("mode", ["lost", "partial", "duplicate_key", "bad_id", "cross", "missing_final"])
def test_unconfirmed_never_retries(tmp_path, mode):
    ctx, tid, log = pipe(tmp_path, mode)
    with ctx as transport:
        request = str(uuid4())
        with pytest.raises(Hold):
            desktop.review(transport, "once", request_id=request, deadline=monotonic()+10)
        with pytest.raises(Hold):
            transport.rpc("turn/start", threadId=tid, clientUserMessageId=request, input=[])
        if mode in ("cross", "missing_final"):
            # This turn ended. Its result is unconfirmed, but the connection itself is healthy.
            assert not transport.failed and transport.active is None
        else:
            with pytest.raises(Hold):
                transport.rpc("turn/start", threadId=tid, clientUserMessageId=str(uuid4()), input=[])
    calls = log.read_text().splitlines()
    assert calls.count("turn/start") == calls.count("thread/resume") == 1


def test_no_overrides_no_other_thread_no_expired_start(tmp_path):
    ctx, tid, log = pipe(tmp_path, "unloaded")
    with ctx as transport:
        with pytest.raises(Hold):
            desktop.review(transport, "late", deadline=monotonic()-1)
        for method, params in [
            ("thread/read", dict(threadId=str(uuid4()), includeTurns=True)),
            ("thread/start", dict(threadId=tid)),
            ("thread/resume", dict(threadId=tid)),
            ("turn/start", dict(threadId=tid, input=[], clientUserMessageId=str(uuid4()), model="other")),
            ("turn/interrupt", dict(threadId=tid, turnId=str(uuid4()))),
        ]:
            with pytest.raises(Hold):
                transport.rpc(method, **params)
    calls = log.read_text().splitlines()
    assert not any(name.startswith("turn/") for name in calls) and calls.count("thread/resume") == 1


def test_expiry_during_last_identity_check_prevents_review_send(tmp_path, monkeypatch):
    ctx, _, log = pipe(tmp_path, "unloaded")
    with ctx as transport:
        clock = [100.0]
        monkeypatch.setattr(desktop, "monotonic", lambda: clock[0])
        verify = transport.verify_identity

        def elapsed(*args):
            clock[0] += 2
            return verify(*args)

        transport.verify_identity = elapsed
        with pytest.raises(Hold, match="window_expired"):
            desktop.review(transport, "late", deadline=101.0)
    assert "turn/start" not in log.read_text()
