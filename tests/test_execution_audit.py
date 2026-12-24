"""Release gate for the text-only participant. All execution here is synthetic."""

import json

import pytest

from swarmarium import orchestration, participant, supervised
from swarmarium.client import SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import SwarmariumError
from tests.activation_replay import listening
from tests.test_peer_handoff import Rig

QUESTION = "Add 17 and 25. Return the number only."
ANSWER = "ADD 17 AND 25. RETURN THE NUMBER ONLY."


@pytest.fixture
def rig(tmp_path):
    d = Rig(tmp_path)
    try:
        d.offer()
        yield d
    finally:
        d.store.close()


def ask(d, **fields):
    return orchestration.scoped_call(
        d.store,
        d.creator["token"],
        "supervised_intake",
        dict(project_id=d.project, input_text=QUESTION, idempotency_key="ask") | fields,
    )


def target(d, request):
    return dict(project_id=d.project, work_order_id=request["work_order_id"])


def test_matching_kind_does_not_replace_participant_consent(tmp_path):
    d = Rig(tmp_path)
    try:
        r = ask(d, expected_result=supervised.RESULT)
        assert r["state"] == "requested" and r["blocker_code"]
        summary = supervised.read_dispatcher(
            d.store, d.devices["dispatcher"], "list_attention", **target(d, r)
        )["items"][0]
        assert not summary["options"] and summary["authorization"]["next"] == "renew"
        d.offer()
        assert d.call("poll") == {"state": "idle"}
    finally:
        d.store.close()


def test_explicit_fixture_is_literal_and_bytes_require_review(rig):
    d = rig
    with pytest.raises(SwarmariumError) as error:
        supervised.shortfalls(QUESTION)
    assert error.value.code == "INVALID_STOCK"
    creator = d.creator["token"]
    r = ask(d, expected_result="ascii-uppercase")
    assert r["state"] == "approved" and r["blocker_code"] is None
    item = target(d, r)
    key = d.pick()
    assert key["ticket"]["expected_result"] == r["expected_result"] == r["result"] == "ascii-uppercase"
    d.call("observe", **key)
    assert d.call("ack", **key)["work_order"]["description"] == QUESTION
    d.call("start", **key)
    with pytest.raises(SwarmariumError):
        d.result("42")
    receipt = d.result(QUESTION.upper())
    assert receipt["state"] == "closed" and "text" not in receipt["receipt"]
    pending = supervised.outcome(d.store, creator, **item)
    assert pending["review_state"] == "PENDING" and pending["evidence"] is None
    attention = supervised.read(d.store, creator, "list_attention", **item)["items"][0]
    assert attention["evidence_ref"] is None and attention["waiting_on"] == "reviewer"
    with pytest.raises(SwarmariumError):
        supervised.read(d.store, creator, "get_evidence", reference=receipt["receipt"], **item)
    ev = d.review(r, ANSWER.encode())
    final = supervised.outcome(d.store, creator, **item)
    assert final["review_state"] == "APPROVED" and final["settled_units"] == 1
    assert final["evidence"] == ev and ev["text"] == ANSWER and ev["ref"] != ev["text"]
    summary = supervised.read(d.store, creator, "list_attention", **item)["items"][0]
    ref = summary["evidence_ref"]
    assert ANSWER not in json.dumps(summary) and ref["sha256"] == supervised._sha(ANSWER)
    assert supervised.read(d.store, creator, "get_evidence", reference=ref, **item)["evidence"] == ev
    with pytest.raises(SwarmariumError):
        supervised.read(d.store, creator, "get_evidence", reference=ref | {"sha256": "0" * 64}, **item)


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({}, "EXPECTED_RESULT_REQUIRED"),
        ({"expected_result": "number"}, "RESULT_KIND_MISMATCH"),
        ({"expected_result": supervised.STOCK}, "RESULT_KIND_MISMATCH"),
    ],
)
def test_pre_reservation_hold_survives_restart_and_does_not_consume_offer(rig, fields, reason):
    d = rig
    with listening(create_server(d.store, "127.0.0.1", 0, quiet=True)) as port:
        client = SwarmariumClient(f"http://127.0.0.1:{port}", d.creator["token"])
        r = client.scoped_call(
            "supervised_intake",
            dict(project_id=d.project, input_text=QUESTION, idempotency_key="ask", **fields),
        )
    assert r["state"] == "requested" and r["blocker_code"] == reason
    assert r["expected_result"] == fields.get("expected_result")
    d.restart()
    assert ask(d, **fields) == r
    with pytest.raises(SwarmariumError):
        ask(d, expected_result=supervised.RESULT)
    with pytest.raises(SwarmariumError) as error:
        supervised.dispatch(d.store, d.devices["dispatcher"], r, approve=True)
    assert error.value.code == "PEER_POLICY_ONLY"
    assert d.call("poll") == {"state": "idle"}
    row = orchestration.inspect_launch(d.store, r["launch_id"])
    assert row["attempt_id"] is row["execution_id"] is None and "standing_revision" not in row
    with d.store._transaction() as conn:
        assert conn.execute("SELECT count(*) FROM budget_operations").fetchone() == (0,)
    assert not d.store.list_pending_inbox(d.actors["reviewer"])["messages"]
    info = target(d, r)
    status = supervised.outcome(d.store, d.creator["token"], **info)
    assert status["blocker_code"] == reason and status["evidence"] is None
    held = supervised.read_dispatcher(d.store, d.devices["dispatcher"], "list_attention", **info)["items"][
        0
    ]
    assert held["reason"] == reason and held["waiting_on"] == "creator" and held["kind"] == "blocker"
    assert not held["options"] and held["authorization"]["next"] == "renew"
    fresh = ask(d, expected_result=supervised.RESULT, idempotency_key="fresh")
    assert d.pick()["ticket"]["order"] == fresh["work_order_id"] != r["work_order_id"]


@pytest.mark.parametrize("value", [None, 42, False, [], "", "ascii-uppercase ", "x" * 65])
def test_malformed_kind_is_not_an_implicit_request(rig, value):
    with pytest.raises(SwarmariumError) as error:
        ask(rig, expected_result=value)
    assert error.value.code == "INVALID_EXPECTED_RESULT"
    assert not rig.store.list_work_orders(rig.actors["creator"])["work_orders"]


@pytest.mark.parametrize("point", ["poll", "start"])
@pytest.mark.parametrize("kind", [None, "number"])
def test_pre_upgrade_or_changed_kind_cannot_run(rig, point, kind):
    d = rig
    r = d.order()
    args = d.ack() if point == "start" else {}
    with d.store._transaction(write=True) as conn:
        row = json.loads(conn.execute("SELECT record FROM launches").fetchone()[0])
        if kind is None:
            del row["supervised"]["expected_result"]
        else:
            row["supervised"]["expected_result"] = kind
        conn.execute("UPDATE launches SET record=?", (json.dumps(row),))
    d.restart()
    with pytest.raises(SwarmariumError) as error:
        d.call(point, **args)
    assert error.value.code == "PEER_SCOPE"
    row = orchestration.inspect_launch(d.store, r["launch_id"])
    assert not row["turn_id"] and (point == "start" or row["attempt_id"] is None)


@pytest.mark.parametrize("value", [None, "number"])
@pytest.mark.parametrize("task", [supervised.RESULT, participant.lot_plan.TASK])
def test_participant_denies_wrong_ticket_before_pickup(value, task):
    calls = []
    p = object.__new__(participant.Participant)
    p.task = task
    p.normal = False
    p.record = {"stage": "waiting"}
    p.until = participant.now() + 10000
    ticket = {"version": 1, "until_ms": p.until}
    if value:
        ticket["expected_result"] = value

    def poll(action):
        calls.append(action)
        return {"state": "assigned", "ticket": ticket}

    p.call = poll
    with pytest.raises(ValueError, match="Peer boundary"):
        p.step()
    assert calls == ["poll"]


def test_ordinary_discovery_is_not_a_review_delivery(rig):
    d = rig
    held = ask(d, expected_result="number")
    assert held["blocker_code"] == "RESULT_KIND_MISMATCH"
    order = d.store.create_work_order(d.actors["creator"], title="ordinary").body["work_order"]
    oid = order["work_order_id"]
    builder, reviewer = d.actors["builder"], d.actors["reviewer"]
    assert [
        x["work_order_id"] for x in d.store.list_work_orders(builder, available=True)["work_orders"]
    ] == [oid]
    assert [
        x["work_order_id"] for x in d.store.list_work_orders(builder, available=False)["work_orders"]
    ] == [held["work_order_id"]]
    with pytest.raises(SwarmariumError) as error:
        d.store.claim_work_order(builder, held["work_order_id"], expected_version=1)
    assert error.value.code == "SUPERVISED_ONLY"
    assert not d.store.list_pending_inbox(reviewer)["messages"]
    assert d.call("poll") == {"state": "idle"}
    claim = d.store.claim_work_order(builder, oid, expected_version=1).body["work_order"]
    d.store.submit_work_order(
        builder,
        oid,
        expected_version=2,
        fence_token=claim["fence_token"],
        artifact_ref="artifact:sample",
        artifact_sha256=supervised._sha("example bytes"),
        test_evidence={"synthetic": True},
        reviewer_actor_id="reviewer",
    )
    assert not d.store.list_work_orders(builder, available=True)["work_orders"]
    (review,) = d.store.list_pending_inbox(reviewer)["messages"]
    assert review["work_order_id"] == oid and "example bytes" not in json.dumps(review)
    assert d.call("poll") == {"state": "idle"}
