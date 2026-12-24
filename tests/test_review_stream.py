"""Reported 0.179.0 ephemeral shape in memory only. No executable, account or model."""

from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
import json
import time
from uuid import uuid4

import pytest

from tests import fixture_review as review
from swarmarium.codex_app_server import AppServer
from swarmarium.models import SwarmariumError
from tests.fixture_stream import TurnStream
from tests.review_transport import DRAFT, ANSWER, Script


def example(tmp_path):
    s = Script(tmp_path)
    s.request = str(uuid4())
    s.inputs = review.prompt(DRAFT)
    return s, s.events()


def read(s, events):
    stream = TurnStream(review.MAX_BYTES)
    stream.bind(s.thread)
    stream.begin(s.request, s.inputs)
    stream.accepted(dict(turn=dict(id=s.turn, status="inProgress")))
    for method, params in events:
        stream(method, params)
    return stream.finish()


def test_ephemeral_reported_shape(tmp_path):
    s = Script(tmp_path)
    session = review.ReviewSession(s.native, tmp_path)
    assert session.prepare() == review.probe(s.thread)
    assert "turn/start" not in s.calls
    for method, params in [("thread/read", {"includeTurns": True}), ("thread/turns/list", {})]:
        with pytest.raises(RuntimeError) as exc:
            s.rpc(method, threadId=s.thread, **params)
        assert exc.value.args == (-32600,)
    # A metadata reply is never substituted for past turns.
    original = s.view
    s.view = lambda: {k: v for k, v in original().items() if k != "turns"}
    session.ready()
    assert "turn/start" not in s.calls
    s.view = lambda: dict(original(), status={"type": "active"})
    with pytest.raises(SwarmariumError):
        session.ready()
    session.close()


@pytest.mark.parametrize("index", range(9))
@pytest.mark.parametrize("duplicate", [False, True])
def test_missing_and_duplicate(tmp_path, index, duplicate):
    s, events = example(tmp_path)
    if duplicate:
        events.insert(index, deepcopy(events[index]))
    else:
        del events[index]
    with pytest.raises(review.Hold):
        read(s, events)


@pytest.mark.parametrize(
    "change",
    [
        "thread",
        "turn",
        "request",
        "terminal",
        "error",
        "before",
        "usage",
        "negative",
        "boolean",
        "total",
        "cross",
        "unknown",
        "tool",
        "question",
        "truncated",
        "elements",
        "phase",
        "second",
        "extra",
        "reroute",
        "wrong_delta",
        "late",
        "snapshot",
        "retry",
        "start_content",
    ],
)
def test_crossed_incomplete_or_ambiguous(tmp_path, change):
    s, e = example(tmp_path)
    user = e[2][1]["item"]
    agent = e[6][1]["item"]
    usage = e[7][1]["tokenUsage"]
    end = e[-1][1]["turn"]
    if change == "thread":
        e[5][1]["threadId"] = "foreign"
    if change == "turn":
        e[6][1]["turnId"] = "foreign"
    if change == "terminal":
        end["id"] = str(uuid4())
    if change == "request":
        user["clientId"] = str(uuid4())
    if change == "elements":
        user["content"][0]["text_elements"] = [1]
    if change == "start_content":
        e[1][1]["item"]["content"][0]["text"] = "changed"
    if change == "phase":
        agent.pop("phase")
    if change == "error":
        end["error"] = {"message": "failed"}
    if change == "before":
        e.insert(0, e.pop(-2))
    if change == "usage":
        usage["total"]["inputTokens"] += 1
    if change in {"negative", "boolean", "total"}:
        for target in usage.values():
            target["totalTokens"] = {"negative": -1, "boolean": True, "total": 123}[change]
    if change == "cross":
        agent["id"] = "r"
    if change == "unknown":
        agent["type"] = "other"
    if change == "tool":
        e[3][1]["item"]["type"] = "commandExecution"
    if change == "question":
        agent["questions"] = [1]
    if change == "truncated":
        agent["truncated"] = True
    if change == "second":
        extra = deepcopy(e[5:7])
        for _, p in extra:
            p["item"]["id"] = "b"
        e[7:7] = extra
    if change == "extra":
        e.append(e[0])
    if change == "reroute":
        e.insert(5, ("model/rerouted", dict(threadId=s.thread, turnId=s.turn)))
    if change == "wrong_delta":
        e.insert(
            6,
            ("item/agentMessage/delta", dict(threadId=s.thread, turnId=s.turn, itemId="a", delta="other")),
        )
    if change == "late":
        e.append(e[3])
    if change == "snapshot":
        end["items"] = [agent]
    if change == "retry":
        e.insert(5, ("error", dict(threadId=s.thread, turnId=s.turn, willRetry=True)))
    with pytest.raises(review.Hold):
        read(s, e)


def test_stream_only_and_sanitized_receipt(tmp_path):
    s, events = example(tmp_path)
    events[4][1]["item"]["content"] = ["do not retain"]
    events.insert(
        6, ("item/agentMessage/delta", dict(threadId=s.thread, turnId=s.turn, itemId="a", delta=ANSWER))
    )
    events[-1], events[-2] = events[-2], events[-1]
    text, facts = read(s, events)
    assert text == ANSWER and "do not retain" not in json.dumps(facts)
    proof = review.receipt(s.thread, s.request, s.turn, DRAFT, ANSWER)
    row = dict(
        state="running",
        thread_id=s.thread,
        turn_id=s.request,
        supervised={"input": DRAFT, "result": review.TASK},
        review_receipt=proof,
    )
    with pytest.raises(SwarmariumError):
        review.verify(row, ANSWER)
    row["review_receipt"] = review._attach_stream(proof, facts)
    assert review.verify(row, ANSWER) == ANSWER
    row["review_receipt"]["stream"]["items"][0][1] = "crossed"
    with pytest.raises(SwarmariumError):
        review.verify(row, ANSWER)


def wire(frames, stream):
    # Exercise the actual JSON-RPC response loop without creating any child.
    server = AppServer.__new__(AppServer)
    server.serial = 0
    server.deadline = time.monotonic() + 2
    server._send = lambda *_: None
    source = iter(frames)
    server._receive = lambda *_: next(source)
    server.watch_notifications(stream)
    return server


@pytest.mark.parametrize("early", [0, 3, 9])
def test_real_rpc_mux_in_memory(tmp_path, early):
    s, events = example(tmp_path)
    stream = TurnStream(review.MAX_BYTES)
    stream.bind(s.thread)
    stream.begin(s.request, s.inputs)
    frames = [dict(method=method, params=p) for method, p in events]
    frames.insert(early, dict(id=1, result=dict(turn=dict(id=s.turn, status="inProgress"))))
    frames.append(dict(id=2, result={}))
    server = wire(frames, stream)
    stream.accepted(server.rpc("turn/start"))
    while not stream.ended:
        server.pump_notification(server.deadline)
    server.rpc("config/read")
    assert stream.finish()[0] == ANSWER


@pytest.mark.parametrize(
    "frame",
    [
        {"id": 4, "method": "approval", "params": {}},
        {"id": 8, "result": {}},
        {"method": "turn/started", "params": {"threadId": "other"}},
    ],
)
def test_server_request_or_unsolicited_turn(frame):
    s = wire([frame], TurnStream(2048))
    with pytest.raises(review.Hold):
        s.pump_notification(s.deadline)


@pytest.mark.parametrize(
    "pending,tail,ok", [(b"", b"", True), (b"unread", b"", False), (b"", b"partial", False)]
)
def test_writer_cannot_certify_unread_tail(monkeypatch, pending, tail, ok):
    from swarmarium import codex_app_server as native

    s = wire([], TurnStream(2048))
    s.stopped = False
    s.pending = pending
    s.process = SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(tail), poll=lambda: 0, pid=1)
    s.watchdog = SimpleNamespace(cancel=lambda: None)

    def gone(*args):
        raise ProcessLookupError()

    monkeypatch.setattr(native.os, "killpg", gone, raising=False)
    monkeypatch.setattr(native.signal, "SIGKILL", 9, raising=False)
    assert s.stop() is ok
    assert s.stop() is ok


def test_early_terminal_does_not_replace_acceptance(tmp_path):
    s, events = example(tmp_path)
    stream = TurnStream(2048)
    stream.bind(s.thread)
    stream.begin(s.request, s.inputs)
    for event in events:
        stream(*event)
    with pytest.raises(review.Hold):
        stream.finish()
    with pytest.raises(review.Hold):
        stream.accepted(dict(turn=dict(id=str(uuid4()), status="completed")))


def test_prior_metadata_cannot_satisfy_a_turn(tmp_path):
    s = Script(tmp_path)
    session = review.ReviewSession(s.native, tmp_path)
    session.prepare()
    with pytest.raises(review.Hold):
        s.listener("turn/started", {"threadId": s.thread, "turn": {"id": s.turn, "status": "inProgress"}})
    session.close()
    assert "turn/start" not in s.calls
