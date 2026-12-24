"""Private offline policy qualification. No real participants, providers or research."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarmarium import (
    budgets,
    local_worker,
    orchestration,
    research,
    standing,
    supervised,
)
from swarmarium.models import SwarmariumError
from tests.activation_replay import Lab
from tests.conftest import FakeClock
from tests.policy_replay import (
    generic,
    install,
    report,
    research_rule,
    scope,
    selected_order,
    two_orders,
)
from tests.supervised_replay import Fixture


def setup(folder, **kwargs):
    d = Fixture(folder, clock=FakeClock(), **kwargs)
    d.creator = orchestration.issue_orchestrator(d.store, "creator", supervised_only=True)
    d.token = d.creator["token"]
    d.until = d.clock() + 90000
    return d


@pytest.fixture
def d(tmp_path):
    lab = setup(tmp_path, capacity=2)
    yield lab
    lab.store.close()


def consent(d, revision=1):
    d.profile["checks"] = [f"standing-{revision}"]
    d.publish()


def brief(d, r):
    return supervised.read(d.store, d.token, "get_briefing", **scope(r))


def row(d, r):
    return orchestration.inspect_launch(d.store, r["launch_id"])


def revoke(d, revision=1):
    return standing.revoke(d.store, d.devices["dispatcher"], project_id=d.project, revision=revision)


def test_standing_replay():
    assert two_orders()["cleanup"]["settlements"] == 2


def test_research_replay():
    assert selected_order()["cleanup"]["settlements"] == 1


def test_owner_and_contributor_are_distinct(d):
    for role in ("creator", "builder", "reviewer"):
        with pytest.raises(SwarmariumError):
            install(d, key=d.devices[role])
    with pytest.raises(SwarmariumError):
        orchestration.scoped_call(d.store, d.token, "install", {})
    for change in (
        {"parallel": 0},
        {"project_id": "other"},
        {"task": "anything"},
        {"max_requests": 0},
        {"expires_at_ms": d.clock()},
        {"max_input_bytes": 0},
        {"expected_revision": 1},
    ):
        with pytest.raises(SwarmariumError):
            install(d, **change)
    r = d.request()
    install(d)
    consent(d)
    assert r == d.request()
    assert row(d, r)["state"] == "requested"
    assert brief(d, r)["authorization"]["reason"] == "NO_POLICY"
    with pytest.raises(SwarmariumError):
        supervised.dispatch(d.store, d.devices["creator"], r, approve=True)
    with pytest.raises(SwarmariumError):
        d.approve(r)
    with pytest.raises(SwarmariumError):
        standing.revoke(d.store, d.devices["creator"], project_id="sandbox", revision=1)
    assert not d.worker.poll(d.store)


def test_specific_grant_no_account_substitution(d):
    install(d)
    consent(d)
    d.token = orchestration.issue_orchestrator(d.store, "creator", supervised_only=True)["token"]
    r = d.request()
    assert brief(d, r)["authorization"]["reason"] == "CREATOR_OUT_OF_SCOPE"
    assert row(d, r)["state"] == "requested"


@pytest.mark.parametrize(
    "case,reason",
    [
        ("consent", "CONTRIBUTOR_OPT_IN_REQUIRED"),
        ("wrong_revision", "CONTRIBUTOR_OPT_IN_REQUIRED"),
        ("budget", "PROJECT_EXHAUSTED"),
        ("workspace", "WRONG_WORKSPACE"),
        ("capability", "CAPABILITY_UNAVAILABLE"),
        ("pause", "SESSION_UNAVAILABLE"),
        ("revoked", "POLICY_REVOKED"),
        ("expired", "POLICY_EXPIRED"),
        ("withdraw", "OFFER_EXPIRED"),
    ],
)
def test_needs_you_is_not_a_queue(d, case, reason):
    install(d)
    if case != "consent":
        consent(d, 2 if case == "wrong_revision" else 1)
    if case == "budget":
        budgets.configure(d.store, "requests", 0)
    if case == "workspace":
        from swarmarium.enrollment_cli import make_private_directory
        d.workspace.rename(d.workspace.with_suffix(".previous"))
        make_private_directory(d.workspace)
    if case == "capability":
        d.profile["tools"] = []
        d.publish()
    if case == "pause":
        d.store.withdraw_session(d.actors["builder"], d.window["pool"])
    if case == "revoked":
        assert revoke(d) == revoke(d)
    if case == "expired":
        d.clock.advance(90000)
    if case == "withdraw":
        d.device("withdraw")
    r = d.request()
    assert row(d, r)["state"] == "requested"
    b = brief(d, r)
    assert b["authorization"]["decision"] == "exception"
    assert b["reason"] == reason and b["waiting_on"] == "dispatcher"
    d.restart()
    assert d.request() == r
    assert d.worker.poll(d.store) is None


@pytest.mark.parametrize("case", ["model", "capacity", "smaller_offer"])
def test_offer_limits_at_evaluation(tmp_path, case):
    d = setup(
        tmp_path, model="other" if case == "model" else supervised.MODEL, capacity=int(case != "capacity")
    )
    try:
        install(d)
        consent(d)
        if case == "smaller_offer":
            assert row(d, d.request("first", "first"))["state"] == "approved"
        r = d.request()
        assert brief(d, r)["reason"] == ("ROUTE_DENIED" if case == "model" else "CONTRIBUTION_EXHAUSTED")
        assert row(d, r)["state"] == "requested"
    finally:
        d.store.close()


@pytest.mark.parametrize(
    "case",
    [
        "pause",
        "withdraw",
        "revocation",
        "device",
        "supersede",
        "capability",
        "stale",
        "version",
        "expires",
        "project",
        "workspace",
        "grant",
    ],
)
def test_recheck_after_restart_before_pickup(d, case):
    install(d)
    consent(d)
    r = d.request()
    old = brief(d, r)
    assert old["authorization"]["decision"] == "authorized"
    d.restart()
    if case == "pause":
        d.store.withdraw_session(d.actors["builder"], d.window["pool"])
        consent(d)
    if case == "withdraw":
        d.device("withdraw")
    if case == "revocation":
        revoke(d)
    if case == "device":
        d.store.revoke_access(device_id="device-builder")
    if case == "supersede":
        assert install(d, expected_revision=1)["revision"] == 2
        with pytest.raises(SwarmariumError):
            revoke(d)
        assert brief(d, d.request("next", "next"))["reason"] == "CONTRIBUTOR_OPT_IN_REQUIRED"
    if case == "capability":
        d.profile["tools"] = []
        d.publish()
    if case in {"stale", "version"}:
        with d.store._transaction(write=True) as conn:
            if case == "stale":
                conn.execute("UPDATE work_orders SET payload_json='{}'")
            else:
                conn.execute("UPDATE work_orders SET version=version+1")
    if case == "expires":
        d.clock.advance(90000)
    if case == "project":
        budgets.configure(d.store, "requests", 0)
    if case == "workspace":
        from swarmarium.enrollment_cli import make_private_directory
        d.workspace.rename(d.workspace.with_suffix(".previous"))
        make_private_directory(d.workspace)
    if case == "grant":
        orchestration.revoke_grant(d.store, d.creator["grant_id"])
    with pytest.raises(SwarmariumError):
        d.worker.claim(d.store, r["launch_id"])
    assert not row(d, r)["attempt_id"]
    if case == "grant":
        with pytest.raises(SwarmariumError):
            brief(d, r)
        return
    now = brief(d, r)
    assert now["authorization"]["decision"] == "invalidated"
    assert now["attention"] != old["attention"]
    with pytest.raises(SwarmariumError):
        supervised.read(d.store, d.token, "get_attention", reference=old["attention"], **scope(r))
    if case == "stale":
        assert now["reason"] == "STALE_INPUT"
    if case == "expires":
        assert now["reason"] == "POLICY_EXPIRED"


def test_no_simultaneous_dispatch_or_double_settlement(d):
    install(d)
    consent(d)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(lambda _: d.request(), (0, 1)))
    assert a == b
    d.worker.claim(d.store, a["launch_id"])
    blocked = d.request("second", "second")
    assert brief(d, blocked)["reason"] == "CONCURRENCY_LIMIT"
    d.worker.pickup(d.store, a["launch_id"])
    d.worker.execute(d.store, a["launch_id"])
    d.restart()
    for _ in range(2):
        assert local_worker.reconcile(d.store, a["launch_id"]) == "closed"
    assert d.request("second", "second") == blocked and not d.worker.poll(d.store)
    assert d.outcome(a)["evidence"] is None
    d.review(a)
    assert d.outcome(a)["evidence"]["text"] == "LOT 17"
    with d.store._transaction() as c:
        assert c.execute("SELECT actual FROM budget_operations").fetchall() == [(1,)]


@pytest.mark.parametrize("case", ["withdraw", "policy", "expired", "capability"])
def test_authority_rechecked_after_observation(d, case):
    install(d)
    consent(d)
    lid = d.request()["launch_id"]
    d.worker.claim(d.store, lid)
    d.worker.pickup(d.store, lid)
    if case == "withdraw":
        d.device("withdraw")
    if case == "policy":
        revoke(d)
    if case == "expired":
        d.clock.advance(90000)
    if case == "capability":
        d.profile["tools"] = []
        d.publish()
    with pytest.raises(SwarmariumError):
        d.worker._start(d.store, lid)
    assert local_worker.reconcile(d.store, lid) == "cancelled"
    assert orchestration.inspect_launch(d.store, lid)["actual"] == 0


def test_lost_result_does_not_release_a_slot(d):
    install(d)
    consent(d)
    r = d.request()
    lid = r["launch_id"]
    d.worker.claim(d.store, lid)
    d.worker.pickup(d.store, lid)
    d.worker._start(d.store, lid)
    revoke(d)
    d.restart()
    assert local_worker.reconcile(d.store, lid) == "held"
    assert d.worker.poll(d.store) == "reconcile_required"
    assert brief(d, r)["authorization"]["next"] == "reconcile"
    with d.store._transaction() as c:
        assert c.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


def test_generic_selection_denials_and_legacy_receipt():
    with Lab(True) as lab:
        creator, client, selection, other = generic(lab)
        for change in (
            {"version": 2},
            {"input_sha256": "0" * 64},
            {"work_order_id": other["work_order_id"]},
            {"public_only": False},
            {"sources": []},
            {"all": True},
        ):
            with pytest.raises(SwarmariumError):
                research_rule(lab, creator, selection | change)
        second = orchestration.issue_orchestrator(lab.store, "creator")
        with pytest.raises(SwarmariumError) as e:
            research_rule(lab, second, selection)
        assert e.value.code == "WRONG_CREATOR_GRANT"
        with pytest.raises(SwarmariumError) as e:
            research_rule(lab, creator, selection)
        assert e.value.code == "SESSION_UNAVAILABLE"
        with lab.store._transaction(write=True) as c:
            assert standing._latest(c) is None
            c.execute(
                "DELETE FROM scoped_order_origin WHERE work_order_id=?", (selection["work_order_id"],)
            )
        for key, verified in (("question", False), ("missing", True), ("keep", True)):
            with pytest.raises(SwarmariumError):
                research_rule(
                    lab, creator, selection, legacy_creation_key=key, legacy_grant_verified=verified
                )
        assert "evidence" not in client.scoped_call(
            "work_status", {"work_order_id": selection["work_order_id"]}
        )
        lab.want = report(selection)
        lab.sim.research_reply = lambda data: lab.want
        worker = lab.start("--policy-revision", "1", "--await-research")
        research_rule(lab, creator, selection, legacy_creation_key="question", legacy_grant_verified=True)
        lab.finish(worker)
        with lab.store._transaction() as c:
            assert standing._latest(c)["selection"]["origin"] == "operator-attested"
        with pytest.raises(SwarmariumError):
            research_rule(lab, creator, selection, expected_revision=1)
        assert len(lab.sim.runs) == 2


def test_source_freshness_and_review():
    now = 1736553600000
    item = {
        "url": "https://a.example.invalid/day",
        "published": "2025-01-08",
        "captured_ms": now,
        "excerpt": "A fictional dated notice.",
    }
    other = item | {"url": "https://b.example.invalid/day"}
    sources = [item, other]
    selection = {"sources": sources}
    for change in (
        {"captured_ms": 0},
        {"captured_ms": now + 1},
        {"published": "2025-01-15"},
        {"url": "file:///day"},
        {"url": other["url"]},
        {"url": "https://user@a.invalid/"},
    ):
        with pytest.raises(SwarmariumError):
            research.check_sources([item | change, other], now)
    research.check_sources(sources, now)
    research.check_sources([dict(item,url=item["url"]+"?record=é"+str(i),excerpt="文"*4096) for i in range(8)],now)
    row = {"supervised": {"selection": selection}}
    expected = report(selection)
    assert research.validate_result(row, expected) == expected
    long = json.dumps(dict(json.loads(expected),summary="説明"*5000),ensure_ascii=False)
    assert research.validate_result(row,long)==long
    for bad in (
        "{}",
        expected.replace("dated", "missing"),
        expected.replace("2025-01-08", "2024-01-08"),
        json.dumps(json.loads(expected) | {"citations": []}),
        "not json",
    ):
        with pytest.raises(SwarmariumError):
            research.validate_result(row, bad)


def test_one_waiting_slot_and_changed_parameters(d):
    install(d)
    consent(d)
    first = d.request()
    second = d.request("second", "second")
    assert brief(d, second)["reason"] == "CONCURRENCY_LIMIT"
    with pytest.raises(SwarmariumError):
        d.request("changed")
    assert d.worker.poll(d.store) == "closed"
    assert d.request("second", "second") == second and d.worker.poll(d.store) is None
    d.review(first)
    assert d.outcome(first)["evidence"]["text"] == "LOT 17"


def test_near_deadline_is_manual(d):
    install(d, expires_at_ms=d.clock() + 999)
    consent(d)
    assert brief(d, d.request())["reason"] == "LAUNCH_EXPIRED"


def test_automatic_stock_reuses_the_bounded_bridge():
    with Lab(True) as lab:
        install(lab, task=supervised.STOCK, max_input_bytes=256)
        proc = lab.start("--policy-revision", "1")
        r = lab.intake()
        lab.finish(proc)
        assert row(lab, r)["actual"] == 2 and len(lab.sim.runs) == 2
        lab.review(r)
        assert lab.cleanup()["settlements"] == 1


def test_claimed_generic_order_cannot_be_imported():
    with Lab(True) as lab:
        creator, client, selection, _ = generic(lab)
        oid = selection["work_order_id"]
        lab.store.claim_work_order(
            lab.tokens["builder"], oid, expected_version=1, idempotency_key="prior-claim"
        )
        target = {"work_order_id": oid}
        current = client.scoped_call("work_status", target)
        assert current["version"] == 2
        with pytest.raises(SwarmariumError) as e:
            research_rule(lab, creator, selection | {"version": 2})
        assert e.value.code == "PRIOR_WORK"
        assert client.scoped_call("work_status", target) == current
        with lab.store._transaction() as c:
            assert standing._latest(c) is None


def test_exception_needs_explicit_manual_decision(d):
    install(d)
    consent(d)
    r = d.request("too many characters")
    assert brief(d, r)["authorization"]["decision"] == "exception"
    with pytest.raises(SwarmariumError):
        d.approve(r)
    supervised.dispatch(d.store, d.devices["dispatcher"], r, approve=False)
    d.restart()
    view = brief(d, r)
    assert view["authorization"]["decision"] == "denied"
    assert view["waiting_on"] is None
    assert d.worker.poll(d.store) is None
    assert [x["kind"] for x in view["changes"]] == ["created", "requested", "policy_exception", "declined"]
