import time
import secrets
from uuid import uuid4

import pytest

from tests import fixture_review as review
from swarmarium.models import SwarmariumError
from tests.review_transport import Script, ANSWER, DRAFT
from tests.test_peer_plan import outbound


@pytest.mark.parametrize("fault", [None, "lost"])
def test_idle_review(tmp_path, fault):
    outbound(tmp_path, False, review.TASK, DRAFT, ANSWER.encode(), fault=fault)


@pytest.mark.parametrize(
    "fault",
    [
        "fallback",
        "ambient",
        "account",
        "credit",
        "unavailable",
        "model",
        "effort",
        "network",
        "inherited",
        "tools",
        "mcp",
        "cursor",
    ],
)
def test_denied_before_inference(tmp_path, fault):
    script = Script(tmp_path, fault)
    session = review.ReviewSession(script.native, tmp_path)
    with pytest.raises((SwarmariumError, review.Hold)):
        session.prepare()
    session.close()
    assert "turn/start" not in script.calls


@pytest.mark.parametrize(
    "fault",
    [
        "late_credit",
        "command",
        "swapped",
        "extra",
        "truncated",
        "summary",
        "paid_units",
        "auxiliary",
        "retries",
        "closure",
    ],
)
def test_unconfirmed_output_is_not_retried(tmp_path, fault):
    script = Script(tmp_path, fault)
    session = review.ReviewSession(script.native, tmp_path)
    session.prepare()
    for _ in range(2):
        with pytest.raises((SwarmariumError, review.Hold)):
            session.execute(DRAFT, str(uuid4()), lambda: None, time.monotonic() + 2)
    session.close()
    assert script.calls.count("turn/start") == script.closed == 1


def test_artifact_and_request_are_bound():
    ids = [str(uuid4()) for _ in range(3)]
    proof = review.receipt(*ids, DRAFT, ANSWER)
    row = dict(
        state="closed",
        thread_id=ids[0],
        turn_id=ids[1],
        supervised={"input": DRAFT, "result": review.TASK},
        review_receipt=proof,
    )
    assert review.verify(row, ANSWER) == ANSWER
    for text in (
        ANSWER + " ",
        ANSWER.replace("soon", "foreign"),
        ANSWER.replace("by Friday at noon", "soon"),
        ANSWER[:-1] + ',"issue":"other"}',
        ANSWER + " " * 2049,
    ):
        with pytest.raises(SwarmariumError):
            review.verify(row, text)
    for key in proof:
        with pytest.raises(SwarmariumError):
            review.verify(dict(row, review_receipt=dict(proof, **{key: None})), ANSWER)


def test_different_answer_preserves_provider_bytes(tmp_path):
    script = Script(tmp_path)
    script.draft = "Make the heading really very clear."
    script.answer = ' { "revision":"especially", "issue":"Redundant modifiers", "quote":"really very" }'
    session = review.ReviewSession(script.native, tmp_path)
    session.prepare()
    answer, proof = session.execute(script.draft, str(uuid4()), lambda: None, time.monotonic() + 2)
    assert answer == script.answer
    assert proof == review._attach_stream(script.offline_receipt(), proof["stream"])
    assert script.closed == script.calls.count("turn/start") == 1


@pytest.mark.parametrize("change", ["stop", "deadline", "tools", "credit", "fallback"])
def test_rechecks_before_only_send(tmp_path, change):
    script = Script(tmp_path)
    session = review.ReviewSession(script.native, tmp_path)
    session.prepare()

    def guard():
        if change == "stop":
            raise review.Hold("paused")

    script.fault = "ambient" if change == "tools" else change
    with pytest.raises((SwarmariumError, review.Hold)):
        session.execute(DRAFT, str(uuid4()), guard, time.monotonic() + (0 if change == "deadline" else 2))
    session.close()
    assert "turn/start" not in script.calls


def new_task():
    batch = secrets.token_hex(8)
    free, reserved = 1 + secrets.randbelow(1000), 1 + secrets.randbelow(100)
    prompt = (
        f"Stock {batch}: {free + reserved} received, {reserved} reserved. "
        "Report free units as LABEL = NUMBER, replacing LABEL with the batch code."
    )
    return prompt, f"{batch} = {free}".encode()


@pytest.mark.parametrize("fault", [None, "lost"])
def test_new_task_after_idle(tmp_path, fault):
    outbound(tmp_path, False, review.GENERAL, new_task, None, fault=fault)


def test_general_binding_and_inert_utf8():
    ids = [str(uuid4()) for _ in range(3)]
    draft = "Draft two headings for a recycling drive."
    text = "New life for old bottles\nReuse — then recycle"
    proof = review.receipt(*ids, draft, text, review.GENERAL)
    row = dict(
        state="closed",
        thread_id=ids[0],
        turn_id=ids[1],
        supervised={"input": draft, "result": review.GENERAL},
        review_receipt=proof,
    )
    assert review.verify(row, text) == text
    assert review.artifact(draft, "é" * 1024, review.GENERAL) == "é" * 1024
    assert review.profile(review.TASK) == "f78605c32c98e3668eafd87a719a0df324edac66daa229889280a56758b6c202"
    for bad in ["  ", "", "é" * 1025, "hidden\0text", "a\x1b[2J"]:
        with pytest.raises(SwarmariumError):
            review.artifact(draft, bad, review.GENERAL)
    with pytest.raises(SwarmariumError):
        review.check_probe(review.probe(ids[0]), review.GENERAL)
    for changed in ({"input": draft + " A"}, {"result": review.TASK}):
        with pytest.raises(SwarmariumError):
            review.verify(dict(row, supervised=row["supervised"] | changed), text)
    with pytest.raises(SwarmariumError):
        review.verify(dict(row, review_receipt=dict(proof, mode="live")), text)


@pytest.mark.parametrize("isolation", [None, "true", 1, False])
def test_general_needs_affirmative_isolation(tmp_path, isolation):
    script = Script(tmp_path, task=review.GENERAL)

    def reply(method, **kwargs):
        result = Script.rpc(script, method, **kwargs)
        if method == "thread/start":
            if isolation is None:
                del result["isolatedDynamicTools"]
            else:
                result["isolatedDynamicTools"] = isolation
        return result

    script.rpc = reply
    session = review.ReviewSession(script.native, tmp_path, review.GENERAL)
    with pytest.raises(SwarmariumError) as err:
        session.prepare()
    assert err.value.code == "ISOLATION_UNCONFIRMED" and "turn/start" not in script.calls
    session.close()
