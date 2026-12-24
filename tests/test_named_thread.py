"""Script only the host connection. No CLI, account, provider or machine sessions."""

from time import monotonic
from uuid import uuid4

import pytest

from swarmarium import agent_review, owner_agent, participant, supervised
from swarmarium.codex_activation import Hold
from swarmarium.models import SwarmariumError
from tests.test_owner_agent import answer, research_case


class Connection:
    def __init__(self):
        self.thread = str(uuid4())
        self.messages = []
        self.events = []
        self.interrupted = []
        self.state = "idle"
        self.fault = None

    def watch_notifications(self, hook):
        self.notify = hook

    def rpc(self, method, **params):
        assert params["threadId"] == self.thread
        if method == "thread/queue/list":
            return dict(data=["occupied"] if self.fault == "queued" else [])
        if method == "thread/read":
            if params["includeTurns"]:
                return dict(
                    thread=dict(
                        id=self.thread,
                        model="owner-model",
                        status=dict(type="idle"),
                        permissions="full",
                        instructions=["project"],
                        mcp=["configured"],
                        plugins=["owner"],
                        turns=getattr(self, "history", []),
                    )
                )
            return dict(
                thread=dict(
                    id=self.thread,
                    model="owner-model",
                    status=dict(type=self.state),
                    canAcceptDirectInput=True,
                    ephemeral=False,
                    source="vscode",
                    permissions="full",
                    instructions=["project"],
                    mcp=["configured"],
                    plugins=["owner"],
                )
            )
        if method == "turn/interrupt":
            self.interrupted.append(params["turnId"])
            return {}
        assert method == "turn/start" and set(params) == {"threadId", "input", "clientUserMessageId"}
        inputs, request = params["input"], params["clientUserMessageId"]
        text = inputs[0]["text"]
        self.messages.append((request, text))
        if self.fault == "lost":
            raise TimeoutError()
        tid = str(uuid4())
        self.run_id = tid
        self.notify("turn/started", dict(threadId=self.thread, turn=dict(id=tid, status="inProgress")))

        def event(name, **data):
            self.events.append((name, dict(threadId=self.thread, turnId=tid, **data)))

        def item(kind, key, **fields):
            event("item/started", item=dict(type=kind, id=key))
            event("item/completed", item=dict(type=kind, id=key, **fields))

        item("userMessage", "input", clientId=request, content=inputs)
        item("agentMessage", "update", phase="commentary", text="調査中")
        item("webSearch", "one")
        item("mcpToolCall", "two")
        item("commandExecution", "three")
        item("dynamicToolCall", "four")
        result = answer(text)
        event("item/started", item=dict(type="agentMessage", id="reply"))
        event("item/agentMessage/delta", itemId="reply", delta=result)
        event(
            "item/completed",
            item=dict(
                type="agentMessage",
                id="reply",
                phase="final_answer",
                text=result[:-1] if self.fault == "clip" else result,
            ),
        )
        event("turn/completed", turn=dict(id=tid, status="completed"))
        if self.fault == "lost_after":
            self.history = [
                dict(
                    id=str(uuid4()),
                    status="completed",
                    items=[
                        dict(
                            type="agentMessage",
                            id="old",
                            phase="final_answer",
                            text="unrelated prior answer",
                        )
                    ],
                ),
                dict(
                    id=tid,
                    status="completed",
                    items=[p["item"] for name, p in self.events if name == "item/completed"],
                ),
            ]
            self.events.clear()
            raise TimeoutError()
        return dict(turn=dict(id=tid, status="inProgress"))

    def pump_notification(self, deadline):
        self.notify(*self.events.pop(0))

    def verify(self, p, thread, context):
        assert "turns" not in thread and "preview" not in thread
        return (
            p["mode"] == "simulation"
            and p["context_sha256"] == self.pinned
            and thread["permissions"] == "full"
            and thread["id"] == self.thread
            and thread["instructions"]
            and thread["mcp"]
            and thread["plugins"] == ["owner"]
        )

    def evidence(self, context, turn_id, items):
        assert turn_id == self.run_id and [items[k] for k in ("one", "two", "three", "four")] == [
            "webSearch",
            "mcpToolCall",
            "commandExecution",
            "dynamicToolCall",
        ]

        def source(url):
            return dict(url=url, dated="2020-01-01", sha256=supervised._sha(url), kind="simulation")

        return [
            dict(
                id="one",
                tool="live_search",
                at_ms=participant.now(),
                source=source("https://other.invalid/c"),
                observation=dict(query_sha256=supervised._sha("調査")),
            ),
            dict(
                id="two",
                tool="playwright",
                at_ms=participant.now(),
                source=source("https://registry.invalid/a"),
                observation=dict(
                    record_sha256=supervised._sha("entry"), interaction_sha256=supervised._sha("select")
                ),
            ),
            dict(id="three", tool="shell", at_ms=participant.now(), source=None),
            dict(id="four", tool="plugin", at_ms=participant.now(), source=None),
        ]

    def adapter(self, p):
        self.pinned = p["context_sha256"]
        return agent_review.ConfiguredThread(
            self, thread_id=self.thread, verify=self.verify, observations=self.evidence
        )


def sample():
    p, row, _ = research_case()
    p.update(
        model="owner-model",
        required=["live_search", "playwright"],
        research=dict(min_hosts=2),
        max_output_bytes=1000000,
        max_input_bytes=1000000,
    )
    c = Connection()
    host = c.adapter(p)
    text = "日本語\n  Résumé 🌱\r\n" * 900
    row["supervised"]["input_sha256"] = supervised._sha(text)
    row["turn_id"] = uuid4().hex
    return c, host, p, owner_agent.context(row), text


@pytest.mark.parametrize("fault", ["lost", "clip", "stop", "busy", "queued", "project", "wrong_context"])
def test_existing_thread_holds(fault):
    c, host, p, ctx, text = sample()
    c.fault = fault

    def guard():
        if fault == "stop" and c.messages:
            raise Hold("withdrawn")

    if fault == "busy":
        c.state = "active"
    if fault == "project":
        p["worker_owner"] = "outside"
    if fault == "wrong_context":
        p["context_sha256"] = "f" * 64
    for _ in range(2):
        with pytest.raises((Hold, SwarmariumError, TimeoutError)):
            host.run(p, ctx, text, guard, lambda: None, monotonic() + 2)
    assert len(c.messages) == (0 if fault in {"busy", "queued", "project", "wrong_context"} else 1)
    # A clipped answer is judged once the turn has ended, so there is nothing left to interrupt.
    assert c.interrupted == ([c.run_id] if fault == "stop" else [])


def test_two_correlated_runs_one_normal_thread():
    c, host, p, ctx, text = sample()
    events = []
    for _ in range(2):
        ctx = dict(ctx, request=uuid4().hex)
        result, r = host.run(p, ctx, text, lambda: None, lambda: events.append(1), monotonic() + 2)
        assert result == answer(text) and r["run"] == c.run_id and r["context"] == ctx
        assert len(result.encode()) > 8192 and len(r["actions"]) == 4
    assert len(events) == 10 and len(c.messages) == 2 and len(set(c.messages)) == 2


def test_both_project_directions_deny_foreign_targets_and_nested_requests():
    _, _, p, ctx, _ = sample()
    for left, right in (("a", "b"), ("b", "a")):
        p.update(request_owner=left, worker_owner=right)
        binding = owner_agent.project_binding(p)
        assert binding["project_id"] == p["project_id"] and binding["request_owner"] == left
        ctx = dict(ctx, profile=owner_agent.profile(p))
        for verb in ("tool", "return_result", "delegate", "read_assignment"):
            op = dict(action=verb, context=ctx, children=[])
            owner_agent.project_guard(ctx, op)
            for key in (
                "project_id",
                "installation_id",
                "order",
                "request",
                "profile",
                "context_sha256",
            ):
                escaped = dict(op, context=dict(ctx, **{key: "foreign"}))
                for operation in (escaped, dict(op, children=[dict(op, children=[escaped])])):
                    with pytest.raises(SwarmariumError):
                        owner_agent.project_guard(ctx, operation)


def test_exact_turn_reconciliation_with_old_and_newer_results():
    c, host, p, ctx, text = sample()
    c.fault = "lost_after"
    result, receipt = host.run(p, ctx, text, lambda: None, lambda: None, monotonic() + 3)
    assert result == answer(text) and receipt["run"] == c.run_id and len(c.messages) == 1
    c.history.append(
        dict(
            id=str(uuid4()),
            status="completed",
            items=[dict(type="agentMessage", text="later answer", id="later", phase="final_answer")],
        )
    )
    # New control process knows only the persisted request, not the RPC response.
    restored = c.adapter(p)
    assert restored.reconcile(p, ctx, lambda: None, monotonic() + 2)[0] == result
    with pytest.raises(SwarmariumError):
        restored.run(p, ctx, text, lambda: None, lambda: None, monotonic() + 2)
    c.history.append(c.history[1])
    with pytest.raises(SwarmariumError):
        restored.reconcile(p, ctx, lambda: None, monotonic() + 2)
    c.history.pop()
    c.history[1]["items"][-1]["truncated"] = True
    with pytest.raises(SwarmariumError):
        restored.reconcile(p, ctx, lambda: None, monotonic() + 2)
    assert len(c.messages) == 1


def test_authority_and_thread_identity_fail_before_send():
    c, host, p, ctx, text = sample()

    def revoked():
        raise Hold("revoked")

    with pytest.raises(Hold):
        host.run(p, ctx, text, revoked, lambda: None, monotonic() + 5)
    with pytest.raises(SwarmariumError):
        host.run(p, dict(ctx, project_id="other"), text, lambda: None, lambda: None, monotonic() + 5)
    c.verify = lambda *_: False
    ordinary = c.adapter(p)
    with pytest.raises(SwarmariumError):
        ordinary.run(p, ctx, text, lambda: None, lambda: None, monotonic() + 5)
    read = c.rpc

    def changed(method, **params):
        r = read(method, **params)
        if method == "thread/read":
            r["thread"]["id"] = str(uuid4())
        return r

    c.rpc = changed
    with pytest.raises(SwarmariumError):
        host.run(p, ctx, text, lambda: None, lambda: None, monotonic() + 5)
    assert not c.messages


def test_durable_restart_after_acceptance_without_delivery_reply(tmp_path):
    import json

    c, host, p, ctx, text = sample()
    from swarmarium.enrollment_cli import make_private_directory

    tmp_path = tmp_path / "journal"
    make_private_directory(tmp_path)
    ticket = {k: ctx[k] for k in ("attempt", "order", "version", "input_sha256")}
    ticket.update(approval=ctx["digest"], until_ms=participant.now() + 30000)

    def worker(adapter):
        w = participant.Participant.__new__(participant.Participant)
        w.profile = p
        w.normal = True
        w.config = p
        w.revision = ctx["policy"]
        w.deadline = monotonic() + 15
        w.host = adapter
        w.journal = tmp_path / "local.json"
        w.record = (
            json.loads(w.journal.read_text(encoding="utf8"))
            if w.journal.exists()
            else dict(ticket=ticket)
        )
        w.guard = lambda: None

        def call(op, **fields):
            if op == "check":
                assert fields == dict(ticket=ticket)
                return {"state": "running"}
            if op == "return":
                assert fields["text"] == answer(text) and fields["receipt"]["context"] == ctx
                return dict(
                    receipt=dict(
                        work_order_id=ticket["order"], revision=1, artifact_sha256=fields["sha256"]
                    ),
                    limit=1,
                )
            assert op == "withdraw"
            return dict(state="stopped")

        w.call = call
        return w

    c.fault = "lost_after"
    host.reconcile = lambda *args: (_ for _ in ()).throw(Hold("disconnect"))
    with pytest.raises(Hold):
        worker(host).run_owner(ticket, ctx, text)
    restarted = worker(c.adapter(p))
    assert restarted.record["stage"] == "reconciling"
    assert restarted.step() == "closed" and restarted.record["text"] == answer(text)
    assert len(c.messages) == 1


def test_loopback_wire_identity_and_interleaved_notifications(tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext
    import websockets.sync.client as client

    c, _, p, ctx, text = sample()
    target = dict(
        thread=c.thread,
        user_id="same",
        home=str(tmp_path),
        cwd=str(tmp_path),
        model=p["model"],
        daemon="ws://127.0.0.1:1",
        **{k: p[k] for k in ("project_id", "installation_id", "context_sha256")},
    )
    subscriptions = []

    class Socket:
        def __init__(self):
            self.replies = []
            c.watch_notifications(
                lambda name, params: self.replies.append(dict(method=name, params=params))
            )

        def send(self, frame):
            msg = json.loads(frame)
            method = msg["method"]
            if method == "initialized":
                return
            if method == "initialize":
                result = dict(codexHome=str(tmp_path))
            elif method == "thread/resume":
                assert msg["params"] == dict(threadId=c.thread, excludeTurns=True)
                subscriptions.append(c.thread)
                result = dict(thread=dict(id=c.thread))
            elif method == "account/read":
                result = dict(account=dict(type="chatgpt"), userId="same")
            else:
                result = c.rpc(method, **msg["params"])
                if method == "thread/read":
                    result["thread"].update(cwd=str(tmp_path), modelProvider="openai", preview="private")
                if method == "turn/start":
                    for name, params in c.events:
                        self.replies.append(dict(method=name, params=params))
                    c.events.clear()
            self.replies.append(dict(id=msg["id"], result=result))

        def recv(self, timeout):
            return json.dumps(self.replies.pop(0))

    monkeypatch.setattr(client, "connect", lambda uri, **opts: nullcontext(Socket()))
    with agent_review.connected(
        dict(target, user_id="other"), verify=c.verify, observations=c.evidence
    ) as host:
        with pytest.raises(Hold):
            host.probe(p)
    assert not c.messages and not subscriptions
    with agent_review.connected(target, verify=c.verify, observations=c.evidence) as host:
        for _ in range(2):
            ctx = dict(ctx, request=uuid4().hex)
            assert host.run(p, ctx, text, lambda: None, lambda: None, monotonic() + 4)[0] == answer(text)
    assert len(c.messages) == 2 and subscriptions == [c.thread]


@pytest.mark.parametrize("fault", ["wrong", "refused", "busy", "queued", "authority", "thread"])
def test_fresh_socket_subscribe_requires_exact_target_and_recheck(fault):
    c, _, p, ctx, text = sample()
    c.persistent = True
    original = c.rpc
    subscriptions = []

    def rpc(method, **params):
        if method == "thread/resume":
            assert params == dict(threadId=c.thread, excludeTurns=True)
            subscriptions.append(method)
            if fault == "refused":
                raise Hold("unsaved")
            if fault == "busy":
                c.state = "active"
            if fault == "queued":
                c.fault = fault
            return dict(thread=dict(id=str(uuid4()) if fault == "wrong" else c.thread))
        result = original(method, **params)
        if fault == "thread" and method == "thread/read":
            result["thread"]["id"] = str(uuid4())
        return result

    c.rpc = rpc

    def guard():
        if fault == "authority" and subscriptions:
            raise Hold("revoked")

    host = c.adapter(p)
    with pytest.raises((Hold, SwarmariumError)):
        host.run(p, ctx, text, guard, lambda: None, monotonic() + 2)
    assert not c.messages and len(subscriptions) == int(fault != "thread")
    with pytest.raises((Hold, SwarmariumError)):
        c.adapter(p).reconcile(p, ctx, lambda: None, monotonic() + 2)
    assert not c.messages and len(subscriptions) == int(fault != "thread")
