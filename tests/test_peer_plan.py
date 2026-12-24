"""A real bounded local job, installed CLI or source, no inference or external services."""

import json
import queue
import secrets
import subprocess
import threading
from types import SimpleNamespace
from pathlib import Path

import pytest

from swarmarium import agent_review, budgets, creator_access, lot_plan, orchestration, standing, supervised
from swarmarium.client import SwarmariumClient, SwarmariumAPIError
from swarmarium.models import SwarmariumError, hash_request
from swarmarium.store import SqliteStore
from tests.activation_replay import ROLES, listening, write
from tests.peer_replay import Lab, command, dropping_gateway, environment

DATA = '{"demand":11,"lots":[["X",6,15,2],["Y",4,8,2],["Z",3,5,3]]}'
EXPECTED = b"item,packs,units,cents\nY,2,8,16\nZ,1,3,5\nTOTAL,3,11,21\n"


def test_planner_bounds_and_exact_cost():
    assert lot_plan.report(DATA).encode() == EXPECTED
    assert lot_plan.report("\n" + " " * 1024 + DATA).encode() == EXPECTED
    assert lot_plan.report('{"demand":8,"lots":[["A",2,1,1]]}').endswith("SHORT,0,0,0\n")
    assert lot_plan.report('{"demand":1,"lots":[["B",1,1,1],["A",1,1,1]]}').splitlines()[1] == "B,1,1,1"
    for bad in (
        DATA.replace("11", "true"),
        DATA.replace('"Y"', '"X"'),
        DATA.replace('"Y"', '"TOTAL"'),
        DATA.replace('"X"', '"=CMD"'),
        DATA.replace("11,", '11,"demand":11,'),
        DATA.replace("5,3", "5,5"),
        "add 1 and 2",
    ):
        with pytest.raises(SwarmariumError):
            lot_plan.validate(bad)


def invite(store, role):
    return store.create_invitation(
        member_id="member-" + role, device_id="device-" + role, agent_id=role, permissions=ROLES[role]
    )


def test_restricted_approval_no_general_access():
    with SqliteStore(":memory:") as store:
        project = store.initialize_project("authority", "sandbox")
        i = invite(store, "builder")
        d, w = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        r = store.pair_device(
            i["invitation"], installation_id=project["installation_id"], device_key=d, agent_token=w
        )
        binding = dict(workspace="a" * 64, peer_token_sha256="b" * 64, peer_task=lot_plan.TASK)
        with pytest.raises(SwarmariumError):
            store.decide_device(i["device_id"], "0" * 64, approve=True, peer_binding=binding)
        store.decide_device(i["device_id"], r["fingerprint"], approve=True, peer_binding=binding)
        with pytest.raises(SwarmariumError):
            store.list_pending_inbox(w)
        with pytest.raises(SwarmariumError):
            store.renew_agent(
                d, installation_id=project["installation_id"], agent_token=secrets.token_urlsafe(32)
            )


@pytest.mark.parametrize("selected", [True, False])
def test_outbound_csv(tmp_path, selected):
    outbound(tmp_path, selected, lot_plan.TASK, DATA, EXPECTED)


def outbound(tmp_path, selected, task, data, expected, *, fault=None):
    root = tmp_path.resolve()
    # In-memory authority never has a path accessible to the participant process.
    with SqliteStore(":memory:") as store:
        project = store.initialize_project("authority", "sandbox")
        devices, actors = {}, {}
        for role in ("creator", "dispatcher", "reviewer"):
            inv = invite(store, role)
            d = devices[role] = secrets.token_urlsafe(32)
            w = actors[role] = secrets.token_urlsafe(32)
            p = store.pair_device(
                inv["invitation"], installation_id=project["installation_id"], device_key=d, agent_token=w
            )
            store.decide_device(inv["device_id"], p["fingerprint"], approve=True)
        grant = orchestration.issue_orchestrator(store, "creator", supervised_only=not selected)
        budgets.configure(store, "requests", 1)
        drops = []
        with listening(dropping_gateway(store, drops)) as port:
            url = f"http://127.0.0.1:{port}"
            creator = SwarmariumClient(url, grant["token"])
            inv = invite(store, "builder")
            path = root / "ticket.json"
            write(path, inv)
            opts = dict(
                cwd=root,
                env=environment(root),
                text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
            )

            def cmd(*args):
                c = command(root, *args)
                source = Path(supervised.__file__).resolve().parents[1]
                if source.name == "site-packages":
                    c[3:5] = ["-m", "swarmarium.participant"]
                else:
                    c[4] = c[4].replace("os.getcwd()", repr(str(source)))
                return c

            result = subprocess.run(
                cmd(
                    "prepare",
                    {
                        agent_review.TASK: "--review-invite",
                        agent_review.GENERAL: "--text-invite",
                        lot_plan.TASK: "--lot-invite",
                    }[task],
                    str(path),
                    "--workspace",
                    str(root / "work"),
                    "--url",
                    url,
                    "--installation",
                    inv["installation_id"],
                    "--project",
                    "sandbox",
                ),
                timeout=15,
                **opts,
            )
            assert result.returncode == 0 and not result.stderr, result.stdout
            path.unlink()
            approval = json.loads(result.stdout)
            binding = approval["peer_binding"]
            assert binding["peer_task"] == task and "invitation" not in result.stdout
            store.decide_device(**approval, approve=True)
            until = store._now_ms() + 60000
            setup = dict(
                creator="creator",
                builder="builder",
                reviewer="reviewer",
                dispatcher="dispatcher",
                reset_at_ms=until + 5000,
            )
            with pytest.raises(SwarmariumError):
                supervised.configure(store, **setup, **dict(binding, workspace="f" * 64))
            if task == agent_review.GENERAL:
                with pytest.raises(SwarmariumError):
                    supervised.configure(store, **setup, **dict(binding, peer_task=agent_review.TASK))
            supervised.configure(store, **setup, **binding)
            policy = dict(
                project_id="sandbox",
                expected_revision=0,
                creator_grant_id=grant["grant_id"],
                workspace=binding["workspace"],
                task=task,
                max_input_bytes=256,
                max_requests=1,
                expires_at_ms=until,
            )
            args = ("run", "--consent", "--until-ms", str(until))
            assert subprocess.run(cmd(*args), **opts, timeout=10).returncode == 1
            worker = cmd(*args, "--task", task)
            if task in agent_review.PROFILES:
                # Plain CLI cannot send or offer a native job without proof.
                hold = subprocess.run(worker, **opts, timeout=10)
                assert hold.returncode == 1 and not hold.stderr
                assert json.loads(hold.stdout) == dict(
                    state="held", reason="missing_executor"
                )
                with pytest.raises(SwarmariumError):
                    standing.install(store, devices["dispatcher"], **dict(policy, task=lot_plan.TASK))
                standing.install(store, devices["dispatcher"], **policy)
                worker = command(root, *args, "--task", task)
                tests = str(Path(__file__).resolve().parents[1])
                worker[4] = (
                    f"import sys;sys.path.insert(0,{tests!r});from tests.review_transport import run;"
                    f"sys.exit(run({fault!r}, {task!r}))"
                )
            with subprocess.Popen(worker, **opts) as child:
                try:
                    seen = queue.Queue()
                    thread = threading.Thread(target=lambda: seen.put(child.stdout.readline()), daemon=True)
                    thread.start()
                    idle = json.loads(seen.get(timeout=15))
                    thread.join(2)
                    assert idle["state"] == "idle" and idle["model"] == supervised.local_model(
                        {"peer_task": task}
                    )
                    with store._transaction() as conn:
                        assert conn.execute("SELECT COUNT(*) FROM work_orders").fetchone() == (0,)
                    if task == agent_review.GENERAL:
                        # The worker is already running. Neither the prompt nor the answer existed at startup.
                        data, expected = data()
                    if selected:
                        fields = dict(title=task, description=data)
                        r = creator.scoped_call("create_work_order", dict(fields, idempotency_key="job"))
                        t = {"work_order_id": r["work_order_id"]}
                        pin = hash_request(dict(fields, payload={}))
                        creator_access.enable(
                            store, **t, grant_id=grant["grant_id"], expected_version=1, input_sha256=pin
                        )
                        selection = dict(t, version=1, input_sha256=pin, expected_result=task)
                        with pytest.raises(SwarmariumError):
                            standing.install(
                                store,
                                devices["dispatcher"],
                                **policy,
                                selection=dict(selection, expected_result=supervised.RESULT),
                            )
                        standing.install(store, devices["dispatcher"], **policy, selection=selection)
                        status = lambda: creator.scoped_call("work_status", t)
                    else:
                        if task == lot_plan.TASK:
                            standing.install(store, devices["dispatcher"], **policy)
                        fields = dict(
                            project_id="sandbox",
                            input_text=data,
                            idempotency_key="job",
                            expected_result=task,
                        )
                        bad = creator.scoped_call(
                            "supervised_intake",
                            dict(
                                fields,
                                expected_result=agent_review.TASK
                                if task == agent_review.GENERAL
                                else supervised.RESULT,
                                idempotency_key="wrong",
                            ),
                        )
                        assert bad["blocker_code"] == "RESULT_KIND_MISMATCH"
                        r = creator.scoped_call("supervised_intake", fields)
                        assert r == creator.scoped_call("supervised_intake", fields)
                        t = dict(project_id="sandbox", work_order_id=r["work_order_id"])
                        status = lambda: creator.scoped_call("supervised_outcome", t)
                    out, err = child.communicate(timeout=18)
                    if task in agent_review.PROFILES:
                        trace = root / "trace.jsonl"
                        first = json.loads(trace.read_text())
                        assert (
                            first["calls"].count("turn/start")
                            == first["calls"].count("thread/start")
                            == first["closed"]
                            == 1
                        )
                        assert status()["evidence"] is None
                        if fault:
                            assert child.returncode == 1 and not err and json.loads(out)["state"] == "held"
                            second = subprocess.run(worker, **opts, timeout=10)
                            assert second.returncode == 1 and json.loads(second.stdout)["state"] == "held"
                            assert json.loads(trace.read_text().splitlines()[1])["calls"] == []
                            with store._transaction() as conn:
                                assert conn.execute(
                                    "SELECT count(*) FROM budget_operations WHERE actual IS NULL"
                                ).fetchone() == (1,)
                                assert conn.execute(
                                    "SELECT count(*) FROM launches WHERE json_extract(record,'$.state')='cancel_requested'"
                                ).fetchone() == (1,)
                            assert not store.list_pending_inbox(actors["reviewer"])["messages"]
                            assert status()["launch_state"] == "cancel_requested"
                            print(
                                json.dumps(
                                    dict(
                                        mode="simulation",
                                        task=task,
                                        fault=fault,
                                        turns=first["calls"].count("turn/start"),
                                        restart_rpc=0,
                                        launch=status()["launch_state"],
                                        reserved=1,
                                        submitted=False,
                                    )
                                )
                            )
                            return
                    assert not err and child.returncode == 0 and json.loads(out)["state"] == "closed", (
                        out,
                        err,
                        drops,
                        status(),
                    )
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
            assert drops == ["assigned", "pickup", "ack", "closed"]
            pending = status()
            assert pending["evidence"] is None
            if task in agent_review.PROFILES:
                assert pending["settled_units"] == 1 and pending["review_state"] != "APPROVED"
            lab = SimpleNamespace(
                store=store,
                actors=actors,
                devices=dict(devices, builder=None),
                creator=grant,
                project="sandbox",
            )
            if task in agent_review.PROFILES:

                def read(operation, **options):
                    return creator.scoped_call(
                        "supervised_read", dict(t, operation=operation, options=options)
                    )

                assert read("project_snapshot")["evidence_ref"] is None
            ev = Lab.review(lab, r, expected)
            if task in agent_review.PROFILES:
                ref = read("project_snapshot")["evidence_ref"]
                assert read("get_evidence", reference=ref)["evidence"] == ev
                with pytest.raises(SwarmariumAPIError):
                    read("get_evidence", reference=dict(ref, sha256="0" * 64))
                journal = json.loads((root / "state" / "journal.json").read_text(encoding="utf-8"))
                assert journal["stage"] == "closed"
                proof = journal["provider_receipt"]
                assert proof["request"] == journal["request_id"]
                assert proof["artifact_sha256"] == ev["sha256"]
                assert proof["stream"]["usage"]["totalTokens"] == 32
            final = status()
            assert final["execution"] == dict(
                task=task, mode="local" if task == lot_plan.TASK else "simulation",
                provider_verified=False, intake="exact_selection" if selected else "supervised_intake"
            )
            if not selected:
                assert final["execution"] == r["execution"]
            assert (
                final["evidence"] == ev
                and ev["ref"]
                == (
                    {
                        agent_review.TASK: "inline:offline-text-review.json",
                        agent_review.GENERAL: "inline:offline-answer.txt",
                        lot_plan.TASK: "inline:lot-plan.csv",
                    }[task]
                )
            )
            if selected:
                snap = creator.scoped_call("project_snapshot", t)
                data = creator.scoped_call("get_evidence", dict(t, reference=snap["evidence_ref"]))
                assert data["evidence"]["text"].encode("ascii") == expected
                creator_access.withdraw(store, **coordinates_for(grant, t))
                with pytest.raises(SwarmariumAPIError):
                    status()
                with pytest.raises(SwarmariumAPIError):
                    creator.scoped_call("get_evidence", dict(t, reference=snap["evidence_ref"]))
            counts = Lab.cleanup(lab)
            assert counts["settled"] == 1
            if task in agent_review.PROFILES:
                assert final["review_state"] == "APPROVED" and final["settled_units"] == 1
                print(
                    json.dumps(
                        dict(
                            mode="simulation",
                            task=task,
                            idle=idle["state"],
                            model=idle["model"],
                            input_sha256=supervised._sha(data),
                            artifact_sha256=ev["sha256"],
                            revision=ev["revision"],
                            artifact_bytes=len(expected),
                            turns=first["calls"].count("turn/start"),
                            dropped=drops,
                            stream_sha256=proof["stream_sha256"],
                            synthetic_tokens=proof["stream"]["usage"]["totalTokens"],
                            settled_before_review=pending["settled_units"],
                            review=final["review_state"],
                            cleanup=counts,
                        )
                    )
                )


def coordinates_for(g, t):
    return dict(t, grant_id=g["grant_id"], expected_generation=1)
