"""Normal owner adapter contract. Real subprocess + scoped HTTP, synthetic host and owners."""

import json
import queue
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from swarmarium import (
    creator_access,
    peer,
    launch_authority as ledger,
    budgets,
    orchestration,
    participant,
    standing,
    supervised,
    owner_agent as own,
)
from swarmarium.client import SwarmariumClient, SwarmariumAPIError
from swarmarium.models import SwarmariumError, hash_request, canonical_json
from swarmarium.store import SqliteStore
from tests.activation_replay import listening, write
from tests.test_peer_plan import invite
from tests.peer_replay import command, dropping_gateway, environment


def answer(text):
    if "large-output" in text:
        return "長" * 418440
    return (
        "Résumé 🌱\n"
        + text
        + "\nhttps://registry.invalid/a\nhttps://registry.invalid/b\nhttps://other.invalid/c\n"
    )


class Host:
    def __init__(self, binding=None):
        self.binding = binding

    def project_binding(self):
        return self.binding

    def probe(self, p):
        assert p["mode"] == "simulation"
        return hash_request(p)

    def run(self, p, context, text, guard, progress, deadline):
        actions = []
        for i, url in enumerate(("registry.invalid/a", "registry.invalid/b", "other.invalid/c")):
            guard(dict(action="tool", context=context, children=[]))
            progress()
            actions.append(
                dict(
                    id=str(i),
                    tool="browser_control" if i == 1 else "live_search",
                    at_ms=participant.now(),
                    source=dict(
                        url="https://" + url,
                        dated="2020-01-01",
                        sha256=supervised._sha(url),
                        kind="simulation",
                    ),
                )
            )
        if "research" in p:
            # Different queries and registry records, including two records at one URL.
            actions[0]["observation"] = dict(
                query_kind="exact", query_sha256=supervised._sha("fictional")
            )
            actions[2]["observation"] = dict(
                query_kind="close", query_sha256=supervised._sha("fiction-al")
            )
            actions[1]["tool"] = next(t for t in p["required"] if t in own.INTERACTIVE)
            actions[1]["observation"] = dict(
                record_sha256=supervised._sha("entry-1"),
                interaction_sha256=supervised._sha("select first entry"),
            )
            guard(dict(action="tool", context=context, children=[]))
            actions.append(
                dict(
                    actions[1],
                    id="3",
                    at_ms=participant.now(),
                    source=dict(actions[1]["source"], sha256=supervised._sha("record detail")),
                    observation=dict(
                        record_sha256=supervised._sha("entry-2"),
                        interaction_sha256=supervised._sha("select second entry"),
                    ),
                )
            )
        out = answer(text)
        return out, dict(
            context=context,
            mode="simulation",
            complete=True,
            run=secrets.token_hex(8),
            output_sha256=supervised._sha(out),
            actions=actions,
        )


def host_main():
    if "run" not in sys.argv:
        return participant.main()
    config = Path(sys.argv[sys.argv.index("--state")+1]) / "config.json"
    p = json.loads(config.read_text(encoding="utf8"))["agent"]
    if own.scope(p) == "project":
        host = Host(own.project_binding(p))
    elif "research" in p:
        from tests.test_named_thread import Connection
        host = Connection().adapter(p)
    else:
        host = Host()
    return participant.main(owner_host=host)


def spawn(root, *args):
    c = command(root, *args)
    paths = [str(Path(own.__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1])]
    c[4] = (
        f"import sys;sys.path[:0]={paths!r};from tests.test_owner_agent import host_main;sys.exit(host_main())"
    )
    return c


@pytest.mark.parametrize("shared,one,ordinary", [
    (False, True, False), (False, False, False), (True, False, True), (False, False, True),
])
def test_normal_worker(tmp_path, shared, one, ordinary):
    root = tmp_path.resolve()
    existing = ordinary and not shared
    opts = dict(
        cwd=root,
        env=environment(root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    db_path = root.parent / (root.name + "-authority.db")
    with SqliteStore(db_path) as store:
        project = store.initialize_project("authority", "sandbox")
        devices, actors = {}, {}
        for role in ("creator", "dispatcher", "reviewer"):
            inv = invite(store, role)
            d = devices[role] = secrets.token_urlsafe(32)
            w = actors[role] = secrets.token_urlsafe(32)
            paired = store.pair_device(
                inv["invitation"],
                installation_id=project["installation_id"],
                device_key=d,
                agent_token=w,
            )
            store.decide_device(inv["device_id"], paired["fingerprint"], approve=True)
        grant = orchestration.issue_orchestrator(store, "creator")
        follow = (
            None
            if one or ordinary
            else orchestration.issue_orchestrator(store, "creator", supervised_only=True)
        )
        budgets.configure(store, "requests", 2)
        drops = []
        gateway = dropping_gateway(store, drops, owner_body_bytes=18 * 1024 * 1024)
        observed, release = threading.Event(), threading.Event()

        busy, finish = threading.Event(), threading.Event()

        class Observations(gateway.RequestHandlerClass):
            def _send_json(self, status_code, payload, *args, **kwargs):
                if (
                    self.path == "/v1/scoped/peer"
                    and payload.get("state") == "available"
                    and not observed.is_set()
                ):
                    observed.set()
                    release.wait(4)
                if ordinary and payload.get("state") == "running" and not busy.is_set():
                    with store._transaction() as conn:
                        count = conn.execute(
                            "SELECT json_extract(record,'$.progress_count') FROM launches"
                        ).fetchone()[0]
                    if count:
                        busy.set()
                        finish.wait(12)
                return super()._send_json(status_code, payload, *args, **kwargs)

        gateway.RequestHandlerClass = Observations
        with listening(gateway) as port:
            url = f"http://127.0.0.1:{port}"
            creator = SwarmariumClient(url, grant["token"])
            intake = None if not follow else SwarmariumClient(url, follow["token"])
            fields = dict(title="Title " * 102, description="  例 🌱 something\n" * 1100)
            if one:
                fields["description"] += "large-output"
            if ordinary:
                fields["payload"] = {"labels": ["fictional", "研究"], "details": {"level": 3}}
            old = creator.scoped_call("create_work_order", dict(fields, idempotency_key="prior"))
            target = dict(work_order_id=old["work_order_id"])
            other = creator.scoped_call("create_work_order", dict(fields, idempotency_key="unrelated"))
            version = 1
            if ordinary:
                # Existing amended but never claimed order, seeded solely for this migration test.
                version = 3
                with store._transaction(write=True) as db:
                    db.execute(
                        "UPDATE work_orders SET version=? WHERE work_order_id=?",
                        (version, target["work_order_id"]),
                    )
            selection = dict(
                target,
                version=version,
                input_sha256=hash_request({"payload": {}} | fields),
                expected_result=own.TASK,
            )
            creator_access.enable(
                store,
                **target,
                grant_id=grant["grant_id"],
                expected_version=version,
                input_sha256=selection["input_sha256"],
            )
            inv = invite(store, "builder")
            p = dict(
                installation_id=project["installation_id"],
                project_id="sandbox",
                creator_member="member-creator",
                builder_member="member-builder",
                request_owner="alpha",
                worker_owner="beta" if shared else "alpha",
                context_sha256="a" * 64,
                configuration_sha256="b" * 64,
                proof_sha256="c" * 64,
                proof_until_ms=store._now_ms() + 800000,
                model="owner-model",
                harness="normal-agent",
                mode="simulation",
                required=["live_search", "browser_control"],
                max_input_bytes=150000,
                max_output_bytes=16 * 1024 * 1024,
                max_requests=1 if one else 2,
                max_seconds=600,
            )

            if ordinary:
                p["required"] = ["live_search", "playwright"]
                p["research"] = dict(min_hosts=2) if existing else dict(
                    min_hosts=2, min_records_same_host=2, query_kinds=["exact", "close"]
                )

            def witness(profile, receipt):
                assert p == profile and profile["mode"] == "simulation"
                return dict(
                    profile=hash_request(p),
                    scope="project" if shared else "owner",
                    mode="simulation",
                    boundary="reciprocal" if shared else "owner",
                    receipt=hash_request(receipt) if receipt else None,
                    **({"project_binding": own.project_binding(p)} if shared else {}),
                    **({"research_tools": ["live_search", "playwright"]} if ordinary else {}),
                )

            store.owner_witness = witness
            write(root / "invite", inv)
            write(root / "profile", p)
            (root / "work").mkdir()
            (root / "work" / "existing.txt").write_text("unrelated")
            prep = subprocess.run(
                spawn(
                    root,
                    "prepare",
                    "--agent-invite",
                    str(root / "invite"),
                    "--profile",
                    str(root / "profile"),
                    "--url",
                    url,
                    "--installation",
                    project["installation_id"],
                    "--project",
                    "sandbox",
                    "--workspace",
                    str(root / "work"),
                ),
                timeout=15,
                **opts,
            )
            assert prep.returncode == 0, prep
            approval = json.loads(prep.stdout)
            store.decide_device(**approval, approve=True)
            until = store._now_ms() + 700000
            setup = dict(
                creator="creator",
                builder="builder",
                reviewer="reviewer",
                dispatcher="dispatcher",
                agent_profile=p,
                reset_at_ms=until + 5000,
            )
            binding = approval["peer_binding"]
            handle = supervised.configure(store, **setup, **binding)["peer_id"]
            assert handle == supervised.current_peer(store)
            policy = dict(
                project_id="sandbox",
                expected_revision=0,
                creator_grant_id=grant["grant_id"],
                ordinary_intake=ordinary,
                parallel=1 if ordinary else 2,
                followup_grant_id=follow["grant_id"] if follow else None,
                workspace=binding["workspace"],
                task=own.TASK,
                max_input_bytes=150000,
                max_requests=p["max_requests"],
                expires_at_ms=until,
                selection=selection,
            )
            args = spawn(root, "run", "--consent", "--task", own.TASK, "--until-ms", str(until))
            assert peer.waiting(store, peer_id=handle) == {"state": "unknown"}
            if one:
                from unittest.mock import patch

                with subprocess.Popen(args, **opts) as prior:
                    line = queue.Queue()
                    waiter = threading.Thread(
                        target=lambda: line.put(prior.stdout.readline()), daemon=True
                    )
                    waiter.start()
                    try:
                        assert json.loads(line.get(timeout=12))["state"] == "idle"
                        assert peer.waiting(store, peer_id=handle)["state"] == "observed"
                    finally:
                        prior.kill()  # Only the unassigned disposable child, to test a lost controller.
                        prior.wait(8)
                        waiter.join(4)
                with patch.object(store, "_now_ms", return_value=store._now_ms() + peer.CHECKIN_MS + 1):
                    assert peer.waiting(store, peer_id=handle) == {"state": "unknown"}
                assert json.loads((root / "state" / "journal.json").read_text())["stage"] == "waiting"
            with subprocess.Popen(args, **opts) as child:
                lines = queue.Queue()

                def read():
                    for line in child.stdout:
                        lines.put(json.loads(line))
                    lines.put({"state": "exit", "error": child.stderr.read()})

                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                try:
                    assert lines.get(timeout=12)["state"] == "idle"
                    pulse = peer.waiting(store, peer_id=handle)
                    assert pulse["state"] == "observed" and pulse["policy_revision"] == 1
                    assert peer.waiting(store, peer_id="other") == {"state": "unknown"}
                    with pytest.raises(SwarmariumError):
                        standing.install(
                            store,
                            devices["dispatcher"],
                            **dict(policy, selection=dict(selection, input_sha256="f" * 64)),
                        )
                    try:
                        standing.install(store, devices["dispatcher"], **policy)
                    except SwarmariumError as err:
                        pytest.fail(err.code)
                    assert observed.wait(5)
                    assert peer.waiting(store, peer_id=handle) == {"state": "unknown"}
                    active = creator.scoped_call("project_snapshot", target)
                    checkin = active["listener"]
                    assert (
                        checkin["state"] == "observed"
                        and checkin["expires_at_ms"] > checkin["observed_at_ms"]
                    )
                    assert active["status"] == "OPEN"
                    assert active["listener"] == creator.scoped_call("get_briefing", target)["listener"]
                    assert active["listener"] == creator.scoped_call("work_status", target)["listener"]
                    assert (
                        active["listener"]
                        == creator.scoped_call(
                            "get_attention", dict(target, reference=active["attention"])
                        )["listener"]
                    )
                    with store._transaction(write=True) as conn:
                        assert conn.execute("SELECT COUNT(*) FROM budget_operations").fetchone() == (0,)
                        conn.execute("UPDATE peer_listener SET until_ms=0")
                    stale = creator.scoped_call("project_snapshot", target)
                    assert stale["attention"] != active["attention"] and stale["listener"] == {
                        "state": "unknown"
                    }
                    with pytest.raises(SwarmariumAPIError):
                        creator.scoped_call("get_attention", dict(target, reference=active["attention"]))
                    release.set()
                    second = "Follow-up\n  新しい質問 " + ("second\n" * 2100)
                    if ordinary:
                        assert busy.wait(12)
                        with SqliteStore(db_path, init_schema=False) as reader_db:
                            running = orchestration.scoped_call(
                                reader_db, grant["token"], "work_status", target
                            )
                            assert running == creator.scoped_call("work_status", target)
                            assert (
                                running["status"] == "CLAIMED"
                                and running["blocker_code"] == "IN_PROGRESS"
                            )
                            assert running["listener"]["state"] == "observed"
                            assert running["execution"]["progress_count"] == 1
                            assert not running["execution"]["provider_verified"]
                            snapshot = orchestration.scoped_call(
                                reader_db, grant["token"], "project_snapshot", target
                            )
                            assert (
                                snapshot["cutoff"]
                                == creator.scoped_call("project_snapshot", target)["cutoff"]
                            )
                            with reader_db._transaction() as conn:
                                row = supervised._launch(conn, target["work_order_id"])
                                with pytest.raises(SwarmariumError) as held:
                                    ledger._runtime(reader_db, conn, row)
                                assert held.value.code == "NO_PROOF"
                            with reader_db._transaction(write=True) as conn:
                                conn.execute("UPDATE peer_listener SET until_ms=0")
                            stale = orchestration.scoped_call(
                                reader_db, grant["token"], "work_status", target
                            )
                            assert (
                                stale["listener"] == {"state": "unknown"}
                                and stale["blocker_code"] == "IN_PROGRESS"
                            )
                        follow_fields = dict(
                            title="Second", description=second, payload={"kind": "text"}
                        )
                        request = dict(follow_fields, idempotency_key="next")
                        new = creator.scoped_call("create_work_order", request)
                        assert new == creator.scoped_call("create_work_order", request)
                        next_target = {"work_order_id": new["work_order_id"]}
                        waiting = creator.scoped_call("work_status", next_target)
                        assert (
                            waiting["blocker_code"] == "QUEUED"
                            and waiting["authorization"]["next"] == "wait"
                        ), waiting
                        assert waiting["status"] == "OPEN" and waiting["listener"] == {
                            "state": "unknown"
                        }
                        with store._transaction() as conn:
                            assert conn.execute("SELECT count(*) FROM budget_operations").fetchone() == (
                                1,
                            )
                        creator_access.enable(
                            store,
                            **next_target,
                            grant_id=grant["grant_id"],
                            expected_version=new["version"],
                            input_sha256=hash_request(follow_fields),
                        )
                        second = canonical_json(follow_fields)
                        finish.set()
                    first = lines.get(timeout=18)
                    originals = [(old, canonical_json({"payload": {}} | fields))]
                    if one:
                        assert first["state"] == "closed", first
                    else:
                        assert first["state"] == "submitted", first
                        assert creator.scoped_call("work_status", target)["evidence"] is None
                        if not ordinary:
                            request = dict(
                                project_id="sandbox",
                                input_text=second,
                                idempotency_key="next",
                                expected_result=own.TASK,
                            )
                            new = intake.scoped_call("supervised_intake", request)
                            assert new == intake.scoped_call("supervised_intake", request)
                            assert new["state"] == "approved", new
                        last = lines.get(timeout=16)
                        assert last["state"] == "closed", last
                        originals.append((new, second))
                    assert child.wait(8) == 0
                finally:
                    release.set()
                    finish.set()
                    if child.poll() is None:
                        child.terminate()
                        child.wait(8)
                    reader.join(5)
            assert (root / "work" / "existing.txt").read_text() == "unrelated"
            assert set(drops) == {"assigned", "pickup", "ack", "closed"}
            assert peer.waiting(store, peer_id=handle) == {"state": "unknown"}
            for i, (record, text) in enumerate(originals):
                oid = record["work_order_id"]
                token = actors["reviewer"]
                result = supervised.inspect_evidence(
                    store, token, project_id="sandbox", work_order_id=oid, include_actions=True
                )
                actions = result.pop("actions")
                settings = result.pop("settings", None)
                assert settings == ({"model": "owner-model", "reasoning_effort": None} if existing else None)
                if existing:
                    assert {a["tool"] for a in actions} == {"live_search", "playwright", "shell", "plugin"}
                elif ordinary:
                    assert {a["tool"] for a in actions} == {"live_search", "playwright"}
                assert len(actions) == (4 if ordinary else 3) and all(
                    a["source"] is None or a["source"]["kind"] == "simulation" for a in actions
                )
                assert result["text"] == answer(text) and len(result["text"].encode()) > 8192
                store.review_work_order(
                    token,
                    oid,
                    expected_version=(3 if i else version + 2),
                    submission_revision=1,
                    artifact_sha256=result["sha256"],
                    idempotency_key=f"review-{i}",
                    verdict="APPROVE",
                    notes="長" * 11000,
                )
                status = (
                    creator.scoped_call("work_status", dict(work_order_id=oid))
                    if not i or ordinary
                    else intake.scoped_call(
                        "supervised_outcome", dict(project_id="sandbox", work_order_id=oid)
                    )
                )
                assert status["evidence"] == result and status["execution"]["progress_count"] == (5 if existing else 3)
                if ordinary:
                    from tests.test_creator_access import adapter

                    a = adapter(creator, grant)
                    assert len(a.initial["read_orders"]) == 2
                    t = dict(work_order_id=oid)
                    view = a.call("project_snapshot", t)
                    assert a.call("get_briefing", t)["cutoff"] == view["cutoff"]
                    assert a.call("list_attention", t)["cutoff"] == view["cutoff"]
                    assert a.call("list_activity", t)["cutoff"] == view["cutoff"]
                    assert (
                        a.call("get_attention", dict(t, reference=view["attention"]))["work_order_id"]
                        == oid
                    )
                    assert (
                        a.call("get_evidence", dict(t, reference=view["evidence_ref"]))["evidence"]
                        == result
                    )
                assert (
                    status["listener"] == {"state": "unknown"}
                    and not status["execution"]["provider_verified"]
                )
                print(
                    json.dumps(
                        dict(
                            scope=status["execution"]["scope"],
                            mode=status["execution"]["mode"],
                            ordinal=i + 1,
                            bytes=len(answer(text).encode()),
                            progress=3,
                            digest=result["sha256"],
                            review=status["review_state"],
                            drops=drops,
                        )
                    )
                )
            snap = creator.scoped_call("project_snapshot", target)
            assert snap["execution"]["scope"] == ("project" if shared else "owner")
            assert snap["listener"] == {"state": "unknown"}
            assert creator.scoped_call("get_evidence", dict(target, reference=snap["evidence_ref"]))[
                "evidence"
            ]["text"] == answer(canonical_json({"payload": {}} | fields))
            with pytest.raises(SwarmariumAPIError):
                creator.scoped_call("project_snapshot", {"work_order_id": other["work_order_id"]})
            assert creator.scoped_call("work_status", {"work_order_id": other["work_order_id"]}) == other
            if one:
                assert len(result["text"].encode()) == 1255320
                again = subprocess.run(args, **opts, timeout=10)
                assert again.returncode == 0 and json.loads(again.stdout)["state"] == "closed"
                # A completed and withdrawn peer still needs its standing rule retired.
                with pytest.raises(SwarmariumError) as active_policy:
                    supervised.configure(store, **setup, **binding, replace_peer_id=handle)
                assert active_policy.value.code == "POLICY_ACTIVE"
                standing.revoke(store, devices["dispatcher"], project_id="sandbox", revision=1)
                from tests.activation_replay import ROLES

                next_root = root / "other"
                next_root.mkdir()
                next_opts = opts | dict(cwd=next_root, env=environment(next_root))
                ticket = store.create_invitation(
                    member_id="member-other",
                    device_id="device-other",
                    agent_id="other",
                    permissions=ROLES["builder"],
                )
                p = dict(p, builder_member="member-other", context_sha256="e" * 64)
                write(next_root / "invite", ticket)
                write(next_root / "profile", p)
                prepare = spawn(
                    next_root,
                    "prepare",
                    "--agent-invite",
                    str(next_root / "invite"),
                    "--profile",
                    str(next_root / "profile"),
                    "--url",
                    url,
                    "--installation",
                    project["installation_id"],
                    "--project",
                    "sandbox",
                    "--workspace",
                    str(next_root / "work"),
                )
                installed = subprocess.run(prepare, timeout=15, **next_opts)
                assert installed.returncode == 0, installed
                fresh = json.loads(installed.stdout)
                store.decide_device(**fresh, approve=True)
                replacement = setup | dict(agent_profile=p, builder="other") | fresh["peer_binding"]
                with pytest.raises(SwarmariumError):
                    supervised.configure(store, **replacement, replace_peer_id="wrong")
                new_handle = supervised.configure(store, **replacement, replace_peer_id=handle)[
                    "peer_id"
                ]
                assert handle != new_handle
                standing.install(
                    store,
                    devices["dispatcher"],
                    **dict(
                        policy,
                        expected_revision=1,
                        selection=None,
                        ordinary_intake=True,
                        workspace=fresh["peer_binding"]["workspace"],
                    ),
                )
                run = spawn(next_root, "run", "--consent", "--task", own.TASK, "--until-ms", str(until))
                with subprocess.Popen(run, **next_opts) as next_child:
                    try:
                        ready = queue.Queue()
                        start = threading.Thread(
                            target=lambda: ready.put(next_child.stdout.readline()), daemon=True
                        )
                        start.start()
                        assert json.loads(ready.get(timeout=12))["state"] == "idle"
                        start.join(3)
                        assert (
                            creator.scoped_call(
                                "create_work_order", dict(fields, idempotency_key="prior")
                            )
                            == old
                        )
                        # New admission is separate. No sweep of the existing sibling.
                        final_order = creator.scoped_call(
                            "create_work_order", dict(title="New task", idempotency_key="fresh")
                        )
                        out, err = next_child.communicate(timeout=16)
                        assert next_child.returncode == 0 and json.loads(out)["state"] == "closed", (
                            out,
                            err,
                        )
                    finally:
                        if next_child.poll() is None:
                            next_child.terminate()
                            next_child.wait(8)
                final_id = final_order["work_order_id"]
                new_ev = supervised.inspect_evidence(
                    store, actors["reviewer"], project_id="sandbox", work_order_id=final_id
                )
                store.review_work_order(
                    actors["reviewer"],
                    final_id,
                    expected_version=3,
                    submission_revision=1,
                    artifact_sha256=new_ev["sha256"],
                    idempotency_key="last-review",
                    verdict="APPROVE",
                )
                current = creator.scoped_call("work_status", dict(work_order_id=final_id))
                assert current["authorization"]["policy_revision"] == 2 and current["evidence"] == new_ev
                assert current["execution"]["intake"] == "create_work_order"
                assert creator.scoped_call("work_status", target)["evidence"] == result
                assert (
                    creator.scoped_call("work_status", dict(work_order_id=other["work_order_id"]))
                    == other
                )
                originals.append((final_order, None))
                standing.revoke(store, devices["dispatcher"], project_id="sandbox", revision=2)
                store.revoke_access(device_id="device-other")
            for g in filter(None, (grant, follow)):
                orchestration.revoke_grant(store, g["grant_id"])
            for role in (*devices, "builder"):
                store.revoke_access(device_id="device-" + role)
            with store._transaction() as conn:
                assert conn.execute("SELECT count(*),sum(actual) FROM budget_operations").fetchone() == (
                    len(originals),
                    len(originals),
                )
                assert conn.execute(
                    "SELECT count(*) FROM scoped_grants WHERE revoked_ms IS NULL"
                ).fetchone() == (0,)


def test_nested_boundary_and_missing_witness():
    for a, b in (("one", "two"), ("two", "one")):
        context = dict(project_id=a, order="order", profile="x")
        child = dict(context=context, action="tool", children=[])
        outer = dict(context=context, action="delegate", children=[child])
        own.project_guard(context, outer)
        for key, value in (("project_id", b), ("profile", "other"), ("order", "other")):
            with pytest.raises(SwarmariumError):
                own.project_guard(
                    context, dict(outer, children=[dict(child, context=dict(context, **{key: value}))])
                )
    with SqliteStore(":memory:") as store:
        with pytest.raises(SwarmariumError):
            own.authorize(store, {"proof_until_ms": store._now_ms() + 900})


def research_case():
    now = participant.now()
    p = dict(
        installation_id="install",
        project_id="sandbox",
        creator_member="a",
        builder_member="b",
        request_owner="owner",
        worker_owner="owner",
        context_sha256="a" * 64,
        configuration_sha256="b" * 64,
        proof_sha256="c" * 64,
        proof_until_ms=now + 60000,
        model="normal",
        harness="host",
        mode="simulation",
        required=["live_search", "browser_control"],
        max_input_bytes=200,
        max_output_bytes=8000,
        max_requests=3,
        max_seconds=450,
        research=dict(min_hosts=2, min_records_same_host=2, query_kinds=["exact", "close"]),
    )
    row = dict(
        project_id="sandbox",
        installation_id="install",
        request=dict(work_order_id="original", expected_version=1),
        digest="d" * 64,
        standing_revision=3,
        attempt_id="try",
        turn_id="run",
        execution_ms=now,
        supervised=dict(route=dict(agent=p), input_sha256="f" * 64),
    )
    output, receipt = Host().run(
        p, own.context(row), "query", lambda action: None, lambda: None, None
    )
    row.update(owner_receipt=receipt, return_ms=participant.now())
    return p, row, output


def test_research_requires_independent_coverage_and_identical_receipts():
    from copy import deepcopy

    p, row, output = research_case()
    now = row["execution_ms"]
    receipt = row["owner_receipt"]
    assert own.validate_receipt(row, output) == output
    for problem in (
        "same_record",
        "missing_query",
        "same_query",
        "single_host",
        "separate_registries",
        "cached",
        "undated",
        "earlier",
        "missing_action",
        "changed_context",
    ):
        wrong = deepcopy(receipt)
        a, b, c, d = wrong["actions"]
        if problem == "same_record":
            d["observation"] = b["observation"]
        elif problem == "missing_query":
            del c["observation"]
        elif problem == "same_query":
            c["observation"]["query_sha256"] = a["observation"]["query_sha256"]
        elif problem == "single_host":
            c["source"]["url"] = "https://registry.invalid./c"
        elif problem == "separate_registries":
            d["source"]["url"] = "https://other.invalid/b"
        elif problem == "cached":
            b["source"]["kind"] = "cached"
        elif problem == "undated":
            c["source"]["dated"] = ""
        elif problem == "earlier":
            d["at_ms"] = now - 1
        elif problem == "missing_action":
            wrong["actions"].pop()
        else:
            wrong["context"]["order"] = "sibling"
        with pytest.raises(SwarmariumError):
            own.validate_receipt(dict(row, owner_receipt=wrong), output)
    with pytest.raises(SwarmariumError):
        own.profile(dict(p, required=["live_search"]))
    with SqliteStore(":memory:") as store:

        def unavailable(profile, receipt):
            raise TimeoutError("local host unavailable")

        store.owner_witness = unavailable
        with pytest.raises(SwarmariumError) as held:
            own.authorize(store, p)
        assert held.value.code == "HOST_CONTROL_UNPROVEN"


@pytest.mark.parametrize(
    "tools",
    [
        ["live_search"],
        ["playwright"],
        ["browser_control"],
        ["live_search", "playwright"],
        ["live_search", "playwright_interactive"],
        ["live_search", "browser_control"],
    ],
)
def test_task_selected_research_evidence_and_witness(tools):
    from copy import deepcopy

    p, row, output = research_case()
    p.update(required=tools, research={})
    if "live_search" in tools:
        p["research"]["query_kinds"] = ["exact", "close"]
    interactive = next((tool for tool in tools if tool in own.INTERACTIVE), None)
    if interactive:
        p["research"]["min_records_same_host"] = 2
    if len(tools) > 1:
        p["research"]["min_hosts"] = 2
    receipt = row["owner_receipt"]
    actions = []
    for action in receipt["actions"]:
        if action["tool"] == "browser_control" and interactive:
            action["tool"] = interactive
        if action["tool"] in tools:
            actions.append(action)
    receipt.update(context=own.context(row), actions=actions)
    assert own.validate_receipt(row, output) == output
    with SqliteStore(":memory:") as store:
        evidence = dict(
            profile=own.profile(p),
            scope="owner",
            mode="simulation",
            boundary="owner",
            receipt=None,
            research_tools=sorted(tools),
        )
        store.owner_witness = lambda profile, result: deepcopy(evidence)
        own.authorize(store, p)
        with pytest.raises(SwarmariumError):
            own.authorize(store, p, receipt=receipt)
        evidence["receipt"] = hash_request(receipt)
        own.authorize(store, p, receipt=receipt)
        with pytest.raises(SwarmariumError):
            own.authorize(store, p, receipt=dict(receipt, run="other"))
        evidence.pop("research_tools")
        with pytest.raises(SwarmariumError):
            own.authorize(store, p, receipt=receipt)
        evidence["research_tools"] = [
            "playwright" if interactive == "browser_control" else "browser_control"
        ]
        with pytest.raises(SwarmariumError):
            own.authorize(store, p, receipt=receipt)
        capability = own.capability(
            store,
            dict(row, state="running"),
            dict(blocker_code="IN_PROGRESS", listener=dict(state="observed")),
        )
        assert capability["required"] == tools
        assert capability["demonstrated"] == ["simulation"]
    for problem in ("no_proof", "wrong_origin", "no_action", "bad_source"):
        bad = deepcopy(receipt)
        for a in bad["actions"]:
            if problem == "no_proof":
                del a["observation"]
            elif problem == "bad_source":
                a["source"]["kind"] = "live"
            elif a["tool"] == interactive:
                if problem == "no_action":
                    del a["observation"]["interaction_sha256"]
                else:
                    a["tool"] = (
                        "playwright" if interactive == "browser_control" else "browser_control"
                    )
            elif not interactive:
                if problem == "no_action":
                    del a["observation"]["query_sha256"]
                else:
                    a["tool"] = "cached_search"
        with pytest.raises(SwarmariumError):
            own.validate_receipt(dict(row, owner_receipt=bad), output)


def test_search_alone_without_named_queries_and_minimal_research_requirements():
    p, row, output = research_case()
    p.update(required=["live_search"], research={})
    r = row["owner_receipt"]
    r.update(context=own.context(row), actions=r["actions"][:1])
    del r["actions"][0]["observation"]["query_kind"]
    assert own.validate_receipt(row, output) == output
    for invalid in (
        dict(required=["ordinary"]),
        dict(research=dict(min_records_same_host=1)),
        dict(required=["playwright"], research=dict(query_kinds=["exact"])),
    ):
        with pytest.raises(SwarmariumError):
            own.profile(dict(p, **invalid))
