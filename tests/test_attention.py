"""Read parity from one authority, without client-specific inboxes or replies."""

import json

import pytest

from swarmarium import orchestration as auth
from swarmarium import supervised
from swarmarium.models import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from tests.conftest import FakeClock
from tests.supervised_replay import Fixture


@pytest.fixture
def case(tmp_path):
    d = Fixture(tmp_path, clock=FakeClock())
    r = d.request()

    def read(op, **kw):
        return supervised.read(
            d.store, d.token, op, project_id=d.project, work_order_id=r["work_order_id"], **kw
        )

    yield d, r, read
    d.store.close()


def test_same_item_no_read_changes_and_scoped_owner(case):
    d, r, read = case
    history = auth.inspect_launch(d.store, r["launch_id"])
    page = read("list_attention", kind="approval", state="open", workstream="controlled")
    (item,) = page["items"]
    brief = read("get_briefing")
    assert item == read("get_attention", reference=brief["attention"])
    assert item["waiting_on"] == "dispatcher" and item["actions"] == item["options"] == []
    assert brief["cutoff"] == page["cutoff"] == read("project_snapshot")["cutoff"]
    assert brief["independent_work"] == [{"action": "verify_input", "sha256": r["input_sha256"]}]
    assert (
        brief["coverage"]["knowledge_exchange"] == "off"
        and "team_reports" in brief["coverage"]["unknown"]
    )
    assert read("list_attention", state="resolved")["items"] == []
    assert read("list_attention", workstream="unknown")["items"] == []
    assert read("list_attention", kind="blocker")["items"] == []
    target = {"project_id": d.project, "work_order_id": r["work_order_id"]}
    dispatcher = supervised.read_dispatcher(
        d.store, d.devices["dispatcher"], "get_attention", reference=brief["attention"], **target
    )
    assert dispatcher["options"] == ["approve", "decline"] and not dispatcher["actions"]
    with pytest.raises((AuthenticationError, AuthorizationError)):
        supervised.read_dispatcher(d.store, d.devices["creator"], "list_attention", **target)
    with pytest.raises(ValidationError):
        read("respond_attention")
    assert history == auth.inspect_launch(d.store, r["launch_id"])
    assert d.worker.poll(d.store) is None


def test_scope_cursor_reconnect_and_stale_decision(case):
    d, r, read = case
    before = read("get_briefing")
    d.approve(r)
    d.restart()
    with pytest.raises(ConflictError):
        read("get_attention", reference=before["attention"])
    changed = read("get_briefing", since=before["cutoff"])
    assert changed["superseded"] and [e["kind"] for e in changed["changes"]] == ["approved"]
    assert changed["waiting_on"] == "contributor"
    assert d.worker.poll(d.store) == "closed"
    waiting = read("get_briefing", since=changed["cutoff"])
    assert waiting["waiting_on"] == "reviewer" and waiting["evidence_ref"] is None
    with pytest.raises(NotFoundError):
        read("get_evidence")
    d.review(r)
    d.restart()
    done = read("get_briefing", since=waiting["cutoff"])
    assert done["waiting_on"] is None and [v["kind"] for v in done["changes"]] == ["reviewed"]
    assert read("list_attention", state="open")["items"] == []
    assert read("get_briefing", since=done["cutoff"])["changes"] == []
    pointer = done["evidence_ref"]
    assert read("get_evidence", reference=pointer)["evidence"] == d.outcome(r)["evidence"]
    for bad in (
        {"item_id": "other"},
        {"sha256": "1" * 64},
        {"submission_revision": True},
        {"revision": "0" * 64},
    ):
        with pytest.raises(NotFoundError):
            read("get_evidence", reference=pointer | bad)
    with pytest.raises(NotFoundError):
        supervised.read_dispatcher(
            d.store,
            d.devices["dispatcher"],
            "get_evidence",
            reference=pointer,
            project_id=d.project,
            work_order_id=r["work_order_id"],
        )
    page = read("list_activity", limit=5)
    assert page["more"]
    seen = page["events"]
    while page["more"]:
        page = read("list_activity", limit=5, since=page["cursor"])
        seen.extend(page["events"])
    assert seen == read("list_activity")["events"] and page["cursor"] == done["cutoff"]
    auth.revoke_grant(d.store, d.creator["grant_id"])
    for op, fields in [
        ("get_evidence", {"reference": pointer}),
        ("list_activity", {"since": page["cursor"]}),
        ("project_snapshot", {}),
        ("list_attention", {}),
        ("get_attention", {"reference": done["attention"]}),
        ("get_briefing", {}),
    ]:
        with pytest.raises(AuthenticationError):
            read(op, **fields)


def test_no_other_order_or_project_at_drilldown(case):
    d, r, read = case
    other = d.request("different input", "different")
    brief = read("get_briefing")
    assert other["work_order_id"] not in json.dumps(brief)
    with pytest.raises(ConflictError):
        supervised.read(
            d.store,
            d.token,
            "list_activity",
            since=brief["cutoff"],
            project_id=d.project,
            work_order_id=other["work_order_id"],
        )
    with pytest.raises(AuthorizationError):
        supervised.read(
            d.store, d.token, "get_briefing", project_id="wrong", work_order_id=r["work_order_id"]
        )
    with pytest.raises(ValidationError):
        read("list_activity", limit=0)
    with pytest.raises(ConflictError):
        read("list_activity", since=brief["cutoff"] | {"prefix": "wrong"})
    with pytest.raises(ValidationError):
        read("list_activity", since=brief["cutoff"] | {"seq": True})
    d.clock.advance(3600001)
    with pytest.raises(AuthenticationError):
        read("get_briefing")


def test_pause_and_time_change_supersede_without_fabricated_events(case):
    d, r, read = case
    d.approve(r)
    before = read("get_briefing")
    d.clock.advance(240001)
    expired = read("get_briefing", since=before["cutoff"])
    assert expired["changes"] == [] and expired["superseded"] and expired["reason"] == "OFFER_EXPIRED"
    d.device("withdraw")
    after = read("get_briefing", since=expired["cutoff"])
    assert after["changes"][-1]["kind"] == "cancelled" and after["reason"] == "WITHDRAWN"
    assert read("list_attention", state="open")["items"] == []
