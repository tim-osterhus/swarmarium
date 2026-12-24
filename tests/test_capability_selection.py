"""Authorization and offline execution controls. No real capability is asserted."""

import json
from pathlib import Path

import pytest

from swarmarium import capability, local_worker, orchestration, standing, supervised, t3
from swarmarium import capability_proof as proof
from swarmarium import launch_authority as ledger
from swarmarium.models import SwarmariumError, canonical_json
from tests.activation_replay import Lab
from tests.capability_replay import (
    QUESTION,
    OfflineWorker,
    advertise,
    install,
    observation,
    profile,
    qualify,
    records,
    replay,
    report,
    route,
    submit,
)
from tests.policy_replay import generic, scope
from tests.test_standing import brief, revoke, row, setup


@pytest.fixture
def d(tmp_path):
    lab = setup(tmp_path, model=t3.MODEL)
    lab.tokens = lab.actors
    lab.seed("alternate", ["work:read", "work:claim", "work:submit"])
    (tmp_path / "alternate").mkdir(mode=0o700)
    yield lab
    lab.store.close()


def intake(d, spec=None, key="fresh", question=QUESTION):
    return supervised.intake(
        d.store,
        d.token,
        project_id=d.project,
        input_text=question,
        idempotency_key=key,
        research_profile=spec or profile(),
    )


def runner(d, role="builder"):
    return OfflineWorker(d.devices[role], Path(route(d, role)["path"]))


def ready(d, *, two=False, ttl=60000):
    spec = profile()
    workers = [route(d)]
    advertise(d, workers[0], spec, budget=False)
    qualify(d, workers[0], spec, ttl=ttl)
    if two:
        workers.append(route(d, "alternate"))
        advertise(d, workers[1], spec)
        qualify(d, workers[1], spec)
    install(d, workers, spec)
    return intake(d)


@pytest.mark.parametrize("interactive", [False, True])
def test_selected_original_creator_end_to_end(interactive):
    result = replay(interactive)
    assert result["cleanup"]["settlements"] == 1
    cap = result["result"]["capability"]
    assert cap["required"] == profile(interactive)["required"] == cap["unmet"]
    assert cap["demonstrated"] == ["simulation"] and cap["next"] == "none"


def test_static_input_not_a_live_proof():
    with Lab(False) as lab:
        creator, _, selected, _ = generic(lab)
        assert "sources" in selected
        with pytest.raises(SwarmariumError):
            install(lab, [route(lab)], profile(), creator=creator, selection=selected)


def test_no_policy_or_manual_approval_and_no_backlog(d):
    r = intake(d)
    assert brief(d, r)["waiting_on"] == "dispatcher" and brief(d, r)["reason"] == "NO_POLICY"
    with pytest.raises(SwarmariumError):
        d.approve(r)
    install(d, [route(d)], profile())
    assert intake(d) == r and row(d, r)["state"] == "requested"
    assert d.worker.poll(d.store) is None
    assert "No tools" not in t3.HINT and t3.HINT != proof.HINT


def test_live_never_qualifies_from_client_data(d):
    spec = proof.profile(
        ["https://one.example.org/a", "https://two.example.org/b"],
        interactive=True,
        max_bytes=2048,
        simulation=False,
    )
    w = route(d)
    advertise(d, w, spec, budget=False)
    obs = dict(observation(d, w, spec), mode="live")
    with pytest.raises(SwarmariumError) as e:
        proof.observe(d.store, d.devices["dispatcher"], worker=w, spec=spec, observation=obs)
    assert e.value.code == "LIVE_PROOF_REQUIRED"
    install(d, [w], spec)
    r = intake(d, spec)
    b = brief(d, r)
    assert b["reason"] == "LIVE_PROOF_REQUIRED" and b["waiting_on"] == "dispatcher"
    assert b["capability"]["next"] == "qualify" and not b["capability"]["demonstrated"]
    assert row(d, r)["attempt_id"] is None and runner(d).poll(d.store) is None


@pytest.mark.parametrize(
    "field,bad",
    [
        ("hint", t3.HINT),
        ("hint_sha256", "0" * 64),
        ("model", "other"),
        ("effort", "low"),
        ("operations", 100),
        ("required", [proof.BROWSER]),
        ("max_bytes", 0),
        ("simulation", False),
        ("permissions", {}),
        ("urls", ["http://first.invalid/get", "https://west.invalid/info"]),
        ("urls", ["https://first.invalid/get", "https://name@first.invalid/info"]),
    ],
)
def test_reject_profile_drift(d, field, bad):
    with pytest.raises(SwarmariumError):
        intake(d, profile() | {field: bad})


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "other"),
        ("provider", "other"),
        ("effort", "high"),
        ("tools", [proof.SEARCH]),
        ("tools", [proof.SEARCH, proof.BROWSER, "files"]),
        ("approval_pending", True),
        ("mode", "cached"),
        ("settings.search", "cached"),
        ("settings.files", True),
        ("settings.browser", "default"),
        ("settings.on_prompt", "approve"),
        ("settings.billing", "metered"),
        ("settings.writes", True),
        ("route.host", "other"),
        ("route.harness", "other"),
        ("route.version", "3"),
        ("route.config_sha256", "0" * 64),
        ("profile_sha256", "0" * 64),
        ("events", []),
        ("events.1.tool", proof.SEARCH),
        ("events.0.mode", "cache"),
        ("events.1.operation", "submit"),
        ("events.0.primary", False),
        ("events.1.id", "probe-0"),
        ("events.1.published", "2099-01-01"),
        ("events.0.retrieved_ms", 100),
        ("events.0.binding", "0" * 64),
        ("events.1.source_sha256", "0" * 64),
        ("observed_ms", 1800000000000),
        ("expires_ms", 1),
    ],
)
def test_observer_rejects_unqualified_routes_and_operations(d, field, value):
    w, spec = route(d), profile()
    obs = json.loads(canonical_json(observation(d, w, spec)))
    obj = obs
    *path, leaf = field.split(".")
    for part in path:
        obj = obj[int(part) if part.isdigit() else part]
    obj[leaf] = value
    with pytest.raises(SwarmariumError):
        proof.observe(d.store, d.devices["dispatcher"], worker=w, spec=spec, observation=obs)


@pytest.mark.parametrize(
    "case,reason",
    [
        ("declared", "NO_PROOF"),
        ("config", "CONFIGURATION_MISMATCH"),
        ("host", "ROUTE_MISMATCH"),
        ("denied", "TOOL_DENIED"),
        ("stale", "STALE_PROOF"),
        ("consent", "CONTRIBUTOR_OPT_IN_REQUIRED"),
        ("mismatch", "PROFILE_MISMATCH"),
        ("input", "STALE_INPUT"),
        ("revision", "CONTRIBUTOR_OPT_IN_REQUIRED"),
    ],
)
def test_specific_holds_and_no_hidden_manual_path(d, case, reason):
    w, spec = route(d), profile()
    caps = advertise(d, w, spec, budget=False)
    if case != "declared":
        key = qualify(d, w, spec, opt_in=case not in {"consent", "revision"})
        if case == "revision":
            proof.consent(
                d.store,
                d.devices["builder"],
                proof_sha256=key,
                policy_revision=2,
                input_sha256=supervised._sha(QUESTION),
            )
    if case == "denied":
        d.store.publish_session(d.actors["builder"], d.window["pool"], caps | {"tools": [proof.SEARCH]})
    if case == "host":
        w["host"] = "other"
    if case == "config":
        w["config_sha256"] = "a" * 64
    install(d, [w], spec)
    if case == "stale":
        d.clock.advance(60001)
    r = intake(d, profile(case != "mismatch"), question="Different" if case == "input" else QUESTION)
    b = brief(d, r)
    assert b["reason"] == reason and b["waiting_on"] == "dispatcher"
    assert b["authorization"]["next"] == "renew" and not b["capability"]["demonstrated"]
    assert not row(d, r)["attempt_id"] and row(d, r)["state"] == "requested"
    assert "workspace" not in canonical_json(b["capability"])
    with pytest.raises(SwarmariumError):
        d.approve(r)


def test_separate_dispatcher_and_builder_consent(d):
    w, spec = route(d), profile()
    with pytest.raises(SwarmariumError):
        proof.observe(
            d.store, d.devices["builder"], worker=w, spec=spec, observation=observation(d, w, spec)
        )
    key = qualify(d, w, spec, opt_in=False)
    with pytest.raises(SwarmariumError):
        proof.consent(
            d.store,
            d.devices["alternate"],
            proof_sha256=key,
            policy_revision=1,
            input_sha256=supervised._sha(QUESTION),
        )
    with pytest.raises(SwarmariumError):
        install(d, [w, w], spec)
    with pytest.raises(SwarmariumError):
        install(d, [route(d) | {"builder": "reviewer"}], spec)


@pytest.mark.parametrize("condition", ["declared", "expired", "budget", "config", "approval", "tools"])
def test_competing_workers_select_eligible_at_intake(d, condition):
    spec = profile()
    first, second = route(d), route(d, "alternate")
    caps = advertise(d, first, spec, budget=False)
    if condition != "declared":
        qualify(
            d, first, spec, opt_in=condition != "approval", ttl=100 if condition == "expired" else 60000
        )
    if condition == "config":
        first["config_sha256"] = "b" * 64
    if condition == "budget":
        d.device("withdraw")
    if condition == "tools":
        d.store.publish_session(d.actors["builder"], first["workspace"], caps | {"tools": []})
    advertise(d, second, spec)
    qualify(d, second, spec)
    install(d, [first, second], spec)
    r = intake(d)
    assert ledger.builder_id(row(d, r)) == "alternate"
    assert runner(d, "alternate").poll(d.store, launch_id=r["launch_id"]) == "closed"
    assert row(d, r)["actual"] == 1


@pytest.mark.parametrize("change", ["stale", "withdraw", "republish", "changed_proof", "tools"])
def test_reselect_before_claim_only_and_replay_once(d, change):
    r = ready(d, two=True, ttl=1500)
    lid = r["launch_id"]
    assert ledger.builder_id(row(d, r)) == "builder"
    if change == "stale":
        d.clock.advance(1501)
        assert brief(d, r)["capability"]["qualification"] == "stale"
    if change == "withdraw":
        d.device("withdraw")
    if change == "republish":
        d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
        advertise(d, route(d), profile(), budget=False)
    if change == "changed_proof":
        qualify(d, route(d), profile(), revision=2, opt_in=False)
    if change == "tools":
        d.publish()
    d.restart()
    assert intake(d) == r
    assert runner(d, "alternate").poll(d.store, launch_id=lid) == "closed"
    res = row(d, r)
    assert ledger.builder_id(res) == "alternate" and res["actual"] == 1
    assert [x["state"] for x in res["history"]].count("admitted") == 1
    assert runner(d).poll(d.store, launch_id=lid) is None
    assert local_worker.reconcile(d.store, lid) == "closed"
    token = d.actors["reviewer"]
    evidence = supervised.inspect_evidence(d.store, token, **scope(r))
    d.store.review_work_order(
        token,
        r["work_order_id"],
        expected_version=3,
        submission_revision=1,
        artifact_sha256=evidence["sha256"],
        verdict="APPROVE",
        idempotency_key="review",
    )
    assert d.outcome(r)["evidence"] == evidence
    assert brief(d, r)["capability"]["next"] == "none"
    assert brief(d, intake(d, key="extra"))["reason"] == "POLICY_EXHAUSTED"


def test_ordinary_worker_cannot_execute_and_stale_selection_stops(d):
    r = ready(d, ttl=1200)
    assert d.worker.poll(d.store) is None
    with pytest.raises(SwarmariumError):
        d.worker.claim(d.store, r["launch_id"])
    d.clock.advance(1201)
    with pytest.raises(SwarmariumError):
        runner(d).claim(d.store, r["launch_id"])
    assert not row(d, r)["attempt_id"] and brief(d, r)["reason"] == "STALE_PROOF"


def test_policy_withdrawal_before_claim(d):
    r = ready(d, two=True)
    revoke(d)
    assert brief(d, r)["capability"]["reason"] == "POLICY_CHANGED"
    assert runner(d, "alternate").poll(d.store, launch_id=r["launch_id"]) is None
    assert not row(d, r)["attempt_id"]


def started(d):
    r = ready(d, two=True)
    w = runner(d)
    lid = r["launch_id"]
    attempt = w.claim(d.store, lid)
    w.pickup(d.store, lid)
    w._start(d.store, lid)
    return r, w, (d.store, w._device, lid, attempt)


def test_restart_after_uncertain_start_never_replaces_attempt(d):
    r, w, args = started(d)
    capability.begin_read(*args, **proof.step(profile(), 0))
    d.restart()
    lid = r["launch_id"]
    assert local_worker.reconcile(d.store, lid) == "held"
    with pytest.raises(SwarmariumError):
        runner(d, "alternate").claim(d.store, lid)
    assert runner(d).poll(d.store, launch_id=lid) == "reconcile_required"
    assert row(d, r)["attempt_id"] == w._attempt and brief(d, r)["capability"]["next"] == "reconcile"


@pytest.mark.parametrize("change", ["policy", "proof", "withdraw", "expiry", "tools"])
def test_permission_checked_again_between_operations(d, change):
    r, _, args = started(d)
    capability.begin_read(*args, **proof.step(profile(), 0))
    if change == "policy":
        revoke(d)
    elif change == "proof":
        qualify(d, route(d), profile(), revision=2)
    elif change == "withdraw":
        d.device("withdraw")
    elif change == "expiry":
        d.clock.advance(60001)
    else:
        d.publish()
    with pytest.raises(SwarmariumError):
        capability.begin_read(*args, **proof.step(profile(), 1))
    assert len(row(d, r)["read_intents"]) == 1
    with pytest.raises(SwarmariumError):
        runner(d, "alternate").claim(d.store, r["launch_id"])


def test_step_permits_only_exact_authorized_sequence(d):
    r, _, args = started(d)
    step = proof.step(profile(), 0)
    for bad in (
        {"url": "https://other.invalid/read"},
        {"tool": "file"},
        {"operation": "post"},
        proof.step(profile(), 1),
    ):
        with pytest.raises(SwarmariumError):
            capability.begin_read(*args, **(step | bad))
    with pytest.raises(SwarmariumError):
        capability.begin_read(d.store, d.devices["alternate"], *args[2:], **step)
    events = records(profile(), proof.operation_binding(row(d, r)), d.clock(), "result")
    with pytest.raises(SwarmariumError):
        capability.record_trace(*args, events)
    capability.begin_read(*args, **step)
    with pytest.raises(SwarmariumError):
        capability.begin_read(*args, **step)
    capability.begin_read(*args, **proof.step(profile(), 1))
    with pytest.raises(SwarmariumError):
        capability.begin_read(*args, **step)
    for fields in (
        {"id": "probe-1"},
        {"mode": "cache"},
        {"retrieved_ms": d.clock() - 1},
        {"binding": "0" * 64},
    ):
        with pytest.raises(SwarmariumError):
            capability.record_trace(*args, [events[0], events[1] | fields])
    capability.record_trace(*args, events)
    with pytest.raises(SwarmariumError):
        capability.record_trace(*args, events)


def test_report_bound_to_proof_and_bytes(d):
    r, w, args = started(d)
    lid = r["launch_id"]
    events = records(profile(), proof.operation_binding(row(d, r)), d.clock(), "result")
    answer = report(events)
    with pytest.raises(SwarmariumError):
        submit(w, d.store, lid, answer)
    for i in range(2):
        capability.begin_read(*args, **proof.step(profile(), i))
    capability.record_trace(*args, events)
    for update in (
        {"published": "2020-01-01"},
        {"quote": "wrong quote"},
        {"tool": "cached"},
        {"retrieved_ms": 0},
    ):
        data = json.loads(answer)
        data["citations"][1].update(update)
        with pytest.raises(SwarmariumError):
            submit(w, d.store, lid, canonical_json(data))
    for data in ({"summary": "é" * 1024}, {"citations": []}, {"mode": "live"}, {"limitations": ""}):
        with pytest.raises(SwarmariumError):
            submit(w, d.store, lid, canonical_json(json.loads(answer) | data))
    submit(w, d.store, lid, answer)
    assert local_worker.reconcile(d.store, lid) == "closed"
    d.review(r)
    assert d.outcome(r)["evidence"]["text"] == answer
    with d.store._transaction(write=True) as conn:
        conn.execute(
            "UPDATE launches SET record=json_set(record,'$.tool_trace.events[1].quote','other') WHERE launch_id=?",
            (lid,),
        )
    with pytest.raises(SwarmariumError):
        d.outcome(r)


@pytest.mark.parametrize("when", ["intake", "pickup"])
def test_busy_contributor_or_unavailable_workspace(d, when):
    workers = [route(d), route(d, "alternate")]
    for w in workers:
        advertise(d, w, profile(), budget=w["builder"] != "builder")
        qualify(d, w, profile())
    install(d, workers, profile())
    if when == "intake":
        oid = d.store.create_work_order(d.actors["creator"], title="Unrelated fixture").body["work_order"][
            "work_order_id"
        ]
        d.store.claim_work_order(d.actors["builder"], oid, expected_version=1, idempotency_key="busy")
    r = intake(d)
    if when == "pickup":
        assert ledger.builder_id(row(d, r)) == "builder"
        from swarmarium.enrollment_cli import make_private_directory
        d.workspace.rename(d.workspace.with_suffix(".previous"))
        make_private_directory(d.workspace)
    assert runner(d, "alternate").poll(d.store, launch_id=r["launch_id"]) == "closed"
    assert ledger.builder_id(row(d, r)) == "alternate"


def test_projection_change_invalidates_detail_without_events(d):
    r = ready(d, ttl=1500)
    current = brief(d, r)

    def read(op, **kwargs):
        return supervised.read(d.store, d.token, op, **scope(r), **kwargs)

    detail = read("get_attention", reference=current["attention"])
    assert detail["capability"] == read("list_attention")["items"][0]["capability"] == current["capability"]
    assert current["capability"] == read("project_snapshot")["capability"]
    assert (
        current["capability"]
        == supervised.read_dispatcher(d.store, d.devices["dispatcher"], "get_briefing", **scope(r))[
            "capability"
        ]
    )
    d.clock.advance(1501)
    updated = read("get_briefing", since=current["cutoff"])
    assert updated["superseded"] and updated["changes"] == []
    assert updated["waiting_on"] == "dispatcher" and updated["capability"]["expires_at_ms"] is None
    with pytest.raises(SwarmariumError):
        read("get_attention", reference=current["attention"])


def test_scoped_intake_cannot_downgrade_or_replay_different_profile(d):
    fields = {
        "project_id": d.project,
        "input_text": QUESTION,
        "idempotency_key": "fresh",
        "research_profile": profile(),
    }
    for bad in (None, {}, profile() | {"max_bytes": 0}):
        with pytest.raises(SwarmariumError):
            orchestration.scoped_call(
                d.store, d.token, "supervised_intake", fields | {"research_profile": bad}
            )
    r = ready(d)
    assert orchestration.scoped_call(d.store, d.token, "supervised_intake", fields) == r
    with pytest.raises(SwarmariumError):
        orchestration.scoped_call(
            d.store, d.token, "supervised_intake", fields | {"research_profile": profile(False)}
        )
    with pytest.raises(SwarmariumError):
        standing.worker_rule(d.store, 1, 1)


def test_no_execution_if_policy_lost_between_pickup_and_start(d):
    r = ready(d, two=True)
    w = runner(d)
    lid = r["launch_id"]
    w.claim(d.store, lid)
    w.pickup(d.store, lid)
    revoke(d)
    with pytest.raises(SwarmariumError):
        w._start(d.store, lid)
    assert not row(d, r)["turn_id"]
    with pytest.raises(SwarmariumError):
        runner(d, "alternate").claim(d.store, lid)


def test_existing_generic_order_missing_live_proof_stays_pending(d):
    with Lab(False) as lab:
        creator, client, selected, sibling = generic(lab)
        selected.pop("sources")
        spec = proof.profile(
            ["https://first.example.org/x", "https://second.example.org/y"],
            interactive=False,
            max_bytes=4096,
            simulation=False,
        )
        result = install(lab, [route(lab)], spec, creator=creator, selection=selected)
        status = client.scoped_call("work_status", {"work_order_id": selected["work_order_id"]})
        assert (
            status["capability"]["required"] == [proof.SEARCH] and status["capability"]["next"] == "qualify"
        )
        assert status["evidence"] is None and status["version"] == selected["version"]
        assert row(lab, result)["state"] == "requested" and not row(lab, result)["attempt_id"]
        assert client.scoped_call("work_status", {"work_order_id": sibling["work_order_id"]}) == sibling


def test_secondary_discovers_only_eligible_work_after_primary_goes_offline(d):
    r = ready(d, two=True)
    alternate = runner(d, "alternate")
    assert alternate.poll(d.store) is None and row(d, r)["attempt_id"] is None
    d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
    assert alternate.poll(d.store) == "closed"
    assert ledger.builder_id(row(d, r)) == "alternate"
    assert alternate.poll(d.store) is None
    assert runner(d).poll(d.store) is None


def test_duplicate_controllers_one_reservation(d):
    from concurrent.futures import ThreadPoolExecutor

    r = ready(d)

    def claim():
        try:
            return runner(d).claim(d.store, r["launch_id"])
        except SwarmariumError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(claim) for _ in range(2)]
    assert [x.result() for x in attempts if x.result()] == [row(d, r)["attempt_id"]]
    with d.store._transaction() as conn:
        assert conn.execute("SELECT count(*) FROM budget_operations").fetchone()[0] == 1
