"""Commissioning regressions. The only native endpoint here is tests/text_peer.py."""

import json
from uuid import uuid4

import pytest
from tests import test_provision, text_peer
from swarmarium import billing, standing, text_codex as native
from swarmarium.codex_activation import Hold
from swarmarium.models import hash_request
from swarmarium.text_stream import TurnStream

lab = test_provision.lab
BALANCE = "SWARMARIUM_OWNER_ACCEPT_CREDIT_BALANCE"


def exercise(c, fault, success):
    with c.idle() as (proc, q):
        (c.base / "fault").write_text(fault)
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.issue(c.fields, "one")
        result = q.get(timeout=20)
        assert proc.wait(8) == int(not success), result
        assert q.get(timeout=5) == b""
    assert c.starts() == 1
    return result, order["work_order_id"]


@pytest.fixture
def opted_in(monkeypatch, request):
    # The account owner's local choice. The authority no longer needs the same
    # environment variable to accept it.
    env = test_provision.environment
    monkeypatch.setattr(
        test_provision, "environment", lambda root: {**env(root), BALANCE: "1"}
    )
    return request.getfixturevalue("lab")


@pytest.mark.parametrize(
    "fixture,fault",
    [("lab", "routine"), ("opted_in", "credit-reset"), ("opted_in", "credit-steady")],
)
def test_correlated_completion(request, fixture, fault):
    c = request.getfixturevalue(fixture)
    result, key = exercise(c, fault, True)
    assert result["state"] == "closed" and result["submission"]["work_order_id"] == key
    assert len(c.events) == 1
    meter = c.events[0]["text_meter"]
    expected = (
        "included-only"
        if fixture == "lab"
        else "ordinary-usage-with-existing-credit-consent"
    )
    assert meter["before"] == meter["after"] == expected
    assert c.once("receipt")["usage"]["totalTokens"] == 43
    assert c.once("resume", fail=True)["state"] == "held" and c.starts() == 1


@pytest.mark.parametrize(
    "fault,reason,event",
    [
        ("hold-error", "native_provider_error", "error"),
        ("hold-close-failed", "native_provider_error", "error"),
        ("hold-foreign", "native_stream_unconfirmed", "turn/moderationMetadata"),
        ("hold-interrupt", "native_turn_unsuccessful", "turn/completed"),
        ("hold-hook", "native_unexpected_event", "hook/started"),
        # An unknown but harmless event no longer loses the answer. Tool activity still holds.
        ("hold-tool-progress", "native_unexpected_event", "item/mcpToolCall/progress"),
        ("hold-spend", "spend_limit", "account/rateLimits/updated"),
        ("hold-refusal", "native_refused", None),
        ("hold-no-terminal", "native_reply_lost", None),
    ],
)
def test_hold_is_diagnostic_only(request, fault, reason, event):
    c = request.getfixturevalue("opted_in" if fault == "hold-spend" else "lab")
    result, key = exercise(c, fault, False)
    assert result["state"] == "held" and result["reason"] == reason
    journal = c.root / "state" / "journal.json"
    saved = journal.read_bytes()
    record = json.loads(saved)
    assert record["stage"] == "starting" and "provider_receipt" not in record
    assert "text" not in record and not c.events
    detail = record["diagnostic"]
    assert detail == result["diagnostic"]
    assert detail["reason"] == reason and detail["event_method"] == event
    assert detail["operation"] == "turn/start"
    assert detail["close_failed"] is (fault == "hold-close-failed")
    thread = "00000000-0000-4000-8000-000000000001"
    turn = "00000000-0000-4000-8000-000000000002"
    assert detail["correlation_sha256"] == hash_request(
        [key, 1, record["context"]["request"], thread, turn]
    )
    assert detail["sent"] is True
    # The spend stop now arrives before the answer. After it, it no longer holds.
    if fault in ("hold-refusal", "hold-spend"):
        assert detail["usage"] is None
    else:
        assert detail["usage"] == {
            "inputTokens": 40,
            "outputTokens": 3,
            "totalTokens": 43,
        }
    for raw in (
        turn,
        thread,
        key,
        record["context"]["request"],
        c.fields["payload"]["tag"],
        "private-value",
        "Checked ",
        "synthetic-only",
        "fake-billing",
    ):
        assert raw not in json.dumps(result)
    assert c.once("receipt", fail=True)["reason"] == "no_confirmed_result"
    assert c.once("resume", fail=True)["reason"] == "reconcile_before_resume"
    assert journal.read_bytes() == saved and c.starts() == 1
    with c.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),count(actual),count(settled_ms) FROM budget_operations"
        ).fetchone() == (1, 0, 0)
    assert c.once("withdraw")["state"] == "stopped"


def started():
    stream = TurnStream()
    stream.bind(str(uuid4()))
    stream.begin(str(uuid4()), [])
    turn = dict(id=str(uuid4()), status="inProgress", items=[])
    stream("turn/started", dict(threadId=stream.thread, turn=turn))
    return stream, dict(threadId=stream.thread, turnId=stream.turn)


@pytest.mark.parametrize(
    "method,fields",
    [
        ("turn/moderationMetadata", {"metadata": {}}),
        ("model/verification", {"verifications": ["trustedAccessForCyber"]}),
        (
            "model/safetyBuffering/updated",
            dict(model=native.MODEL, reasons=[], useCases=[], showBufferingUi=False),
        ),
        ("turn/diff/updated", {"diff": ""}),
        ("turn/plan/updated", {"plan": []}),
    ],
)
def test_metadata_requires_exact_context_and_cannot_complete(method, fields):
    stream, ids = started()
    for key in ("threadId", "turnId"):
        for value in (None, str(uuid4())):
            with pytest.raises(Hold):
                stream(method, {**ids, **fields, key: value})
    stream(method, {**ids, **fields})
    assert not stream.ended and not stream.items and stream.counts is None
    with pytest.raises(Hold):
        stream.finish()


@pytest.mark.parametrize(
    "method,fields",
    [
        (
            "model/safetyBuffering/updated",
            dict(model="other", reasons=[], useCases=[], showBufferingUi=False),
        ),
        ("turn/diff/updated", {"diff": "nonempty"}),
        ("model/rerouted", {}),
        ("thread/compacted", {}),
        ("item/mcpToolCall/progress", {}),
        ("item/started", dict(item=dict(type="commandExecution", id="j"))),
        (
            "thread/status/changed",
            dict(status=dict(type="active", activeFlags=["waitingOnApproval"])),
        ),
        ("turn/moderationMetadata", {"metadata": {}, "error": {"message": "failed"}}),
    ],
)
def test_nonroutine_events_hold(method, fields):
    stream, ids = started()
    with pytest.raises(Hold):
        stream(method, {**ids, **fields})


def test_start_response_cannot_introduce_tool_or_foreign_root():
    for fields in (
        {"items": [{"type": "commandExecution"}]},
        {"rootTurnId": str(uuid4())},
    ):
        stream, ids = started()
        with pytest.raises(Hold):
            stream.accepted(
                {"turn": dict(id=ids["turnId"], status="inProgress", **fields)}
            )
        assert not stream.replied


def test_meter_is_bound_and_cannot_change():
    stream, ids = started()
    counts = dict(inputTokens=2, outputTokens=1, totalTokens=3)

    def report(binding, value):
        stream(
            "thread/tokenUsage/updated",
            dict(binding, tokenUsage=dict(total=value, last=value)),
        )

    with pytest.raises(Hold):
        report(dict(ids, turnId=str(uuid4())), counts)
    assert stream.counts is None
    report(ids, counts)
    # Totals are cumulative. They may grow during a turn, never shrink.
    more = dict(counts, outputTokens=2, totalTokens=4)
    report(ids, more)
    with pytest.raises(Hold):
        report(ids, counts)
    assert stream.counts == more


def account(snapshot):
    def rpc(method, **kwargs):
        if method == "account/read":
            return dict(
                userId="synthetic",
                account=dict(type="chatgpt"),
                requiresOpenaiAuth=True,
                workspaceRouting=dict(
                    chatgptAccountId="fixture", backendOrigin="https://chatgpt.com"
                ),
            )
        assert method == "account/rateLimits/read"
        return snapshot

    return rpc


STOPS = [
    (dict(spendControlReached=True), "spend_limit"),
    (dict(rateLimitReachedType="workspace_owner_credits_depleted"), "workspace_credits_depleted"),
    (dict(rateLimitReachedType="workspace_member_credits_depleted"), "workspace_credits_depleted"),
    (dict(rateLimitReachedType="workspace_owner_usage_limit_reached"), "workspace_usage_limit"),
    (dict(rateLimitReachedType="workspace_member_usage_limit_reached"), "workspace_usage_limit"),
    (dict(rateLimitReachedType="unknown"), "unrecognized_limit"),
    (dict(credits=dict(hasCredits=True, unlimited=True, balance="1")), "credits_unlimited"),
    (dict(credits="unknown"), "usage_shape_unknown"),
]
EMPTY = [
    (dict(hasCredits=False, unlimited=False, balance="0"), "no_credit_balance"),
    (dict(hasCredits=True, unlimited=False, balance="0"), "credit_balance_zero"),
    (dict(hasCredits=True, unlimited=False, balance="-2"), "credit_balance_invalid"),
    (dict(hasCredits=True, unlimited=False, balance="NaN"), "credit_balance_invalid"),
    (dict(hasCredits=True, unlimited=False, balance="bad"), "credit_balance_invalid"),
    (dict(hasCredits=True, unlimited=False, balance=1), "credit_balance_invalid"),
    (dict(unlimited=False, balance="1"), "credits_unreported"),
    (dict(hasCredits="yes", unlimited=False, balance="1"), "credits_unreported"),
]


def test_explicit_credit_vs_hard_stops():
    """The confirmed 0.179.0 snapshot, read in full and as a rolling update."""
    limits = text_peer.at_included_limit()
    snapshot = dict(accountId="fixture", ordinaryUsageAllowed=False, rateLimits=limits)
    rpc = account(snapshot)
    with pytest.raises(Hold, match="^credits_not_authorized$"):
        native._account(rpc, "fixed")
    state = billing.Allowance(billing.WITH_CREDITS)
    identity = native._account(rpc, "fixed", state)
    assert state.route() == "credits"
    state.update(limits, running=True)
    state.update({"rateLimitReachedType": "rate_limit_reached", "credits": None}, running=True)
    assert state.route() == "credits"
    for delta, reason in STOPS + [(dict(credits=c), r) for c, r in EMPTY]:
        snapshot["rateLimits"] = dict(limits, **delta)
        with pytest.raises(Hold, match=f"^{reason}$"):
            native._account(rpc, "fixed", billing.Allowance(billing.WITH_CREDITS))
        fresh = billing.Allowance(billing.WITH_CREDITS)
        fresh.read(dict(snapshot, rateLimits=limits), "fixture")
        with pytest.raises(Hold, match=f"^{reason}$"):
            fresh.update(snapshot["rateLimits"], running=True)
    # A reset makes included usage available again. Only a full read can say so.
    depleted = EMPTY[0][0]
    state.update({"credits": depleted, "primary": dict(usedPercent=0)})
    with pytest.raises(Hold, match="no_credit_balance"):
        state.route()
    snapshot.update(
        ordinaryUsageAllowed=True,
        rateLimits=dict(
            spendControlReached=False, credits=depleted, primary=dict(usedPercent=0)
        ),
    )
    assert native._account(rpc, "fixed", state) == identity
    assert state.route() == "included"


@pytest.mark.parametrize(
    "opt,ordinary,credit,percent,route",
    [
        (False, True, False, 7, "included"),
        (False, False, True, 100, "credits_not_authorized"),
        # Changed: a balance alone no longer disqualifies available included usage.
        (False, True, True, 0, "included"),
        (True, True, False, 5, "included"),
        (True, True, True, 5, "included"),
        (True, False, True, 23, "credits"),
        (True, False, True, 100, "credits"),
        (True, False, False, 0, "no_credit_balance"),
        (True, None, True, 0, "usage_verdict_missing"),
        (True, False, True, 101, "usage_shape_unknown"),
    ],
)
def test_eligibility(opt, ordinary, credit, percent, route):
    limits = dict(
        spendControlReached=False,
        primary=dict(usedPercent=percent),
        credits=dict(hasCredits=credit, unlimited=False),
    )
    choice = billing.WITH_CREDITS if opt else billing.INCLUDED_ONLY

    def check(limits):
        state = billing.Allowance(choice)
        native._account(
            account(dict(accountId="fixture", ordinaryUsageAllowed=ordinary, rateLimits=limits)),
            "fixed",
            state,
        )
        return state.route()

    if route in ("included", "credits"):
        assert check(limits) == route
    else:
        with pytest.raises(Hold, match=f"^{route}$"):
            check(limits)
    for blocked, reason in STOPS:
        with pytest.raises(Hold, match=f"^{reason}$"):
            billing.Allowance(choice).update(blocked)
        with pytest.raises(Hold, match=f"^{reason}$"):
            check(dict(limits, **blocked))


# The owner's capacity table (check_capacity.py), written out. Each outcome is the route
# for a full read, or the reason nothing can start.
# name, ordinary, hasCredits, spend stop, limit reached, balance, with opt-in, included-only
REACHED = "rate_limit_reached"
UNPAID = "credits_not_authorized"
CAPACITY = [
    ("eligible-after-exhaustion", False, True, False, REACHED, "1", "credits", UNPAID),
    # The one difference: the table refused this without opt-in, only because credits exist.
    ("reset", True, True, False, None, "1", "included", "included"),
    ("included", True, False, False, None, "0", "included", "included"),
    ("spend control", False, True, True, REACHED, "1", "spend_limit", "spend_limit"),
    ("zero credits", False, False, False, REACHED, "0", "no_credit_balance", "included_usage_exhausted"),
    ("workspace depleted", False, True, False, "workspace_member_credits_depleted", "1",
     "workspace_credits_depleted", "workspace_credits_depleted"),
    ("flag without amount", False, True, False, REACHED, None, "credits", UNPAID),
    ("balance 0", False, True, False, REACHED, "0", "credit_balance_zero", "included_usage_exhausted"),
    ("balance -1", False, True, False, REACHED, "-1", "credit_balance_invalid", UNPAID),
    ("balance NaN", False, True, False, REACHED, "NaN", "credit_balance_invalid", UNPAID),
    ("balance Infinity", False, True, False, REACHED, "Infinity", "credit_balance_invalid", UNPAID),
]


@pytest.mark.parametrize("opt", [True, False])
@pytest.mark.parametrize("case", CAPACITY, ids=lambda c: c[0])
def test_capacity_table(case, opt):
    name, ordinary, has, stop, reached, balance, with_credits, included_only = case
    expected = with_credits if opt else included_only
    choice = billing.WITH_CREDITS if opt else billing.INCLUDED_ONLY
    limits = dict(
        spendControlReached=stop,
        rateLimitReachedType=reached,
        credits=dict(balance=balance, hasCredits=has, unlimited=False),
        primary=dict(usedPercent=15 if ordinary else 100),
        secondary=dict(usedPercent=84),
    )

    def outcome(run):
        try:
            return run()
        except Hold as exc:
            return str(exc)

    def full():
        state = billing.Allowance(choice)
        usage = dict(accountId="fixture", ordinaryUsageAllowed=ordinary, rateLimits=limits)
        native._account(account(usage), "check", state)
        return state.route()

    def rolling(running):
        # A session that began on included usage, before anything was known about credits.
        state = billing.Allowance(choice)
        fresh = dict(spendControlReached=False, primary=dict(usedPercent=1))
        state.read(dict(accountId="fixture", ordinaryUsageAllowed=True, rateLimits=fresh), "fixture")
        state.update(limits, running=running)
        return "continues" if running else state.route()

    assert outcome(full) == outcome(lambda: rolling(False)) == expected
    # An unfinished turn stops for the same reason. Included-only with no credits to spend
    # is left for the provider to end, and nothing further starts.
    continues = expected in ("included", "credits", "included_usage_exhausted")
    assert outcome(lambda: rolling(True)) == ("continues" if continues else expected)
