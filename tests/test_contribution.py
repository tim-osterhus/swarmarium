"""Two synthetic operators, real private pairing, separate CLI, SQLite, HTTP and stdio."""

from contextlib import contextmanager
from hashlib import sha256
import json
import queue
import secrets
import subprocess
import sys
import threading

import pytest

from swarmarium import (
    budgets,
    contribution,
    creator_access,
    orchestration,
    owner_agent as owner,
    participant,
    peer,
    project_worker,
    standing,
    supervised,
)
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.codex_activation import Hold
from swarmarium.http_api import create_server
from swarmarium.models import SwarmariumError, canonical_json, hash_request
from swarmarium.store import SqliteStore
from tests.activation_replay import listening, write
from tests.contributor_cli import ROOT, TID, context_pin
from tests.peer_replay import environment
from tests.test_peer_plan import invite


class Local:
    def __init__(self, root):
        self.root = root.resolve()
        self.options = dict(
            cwd=self.root,
            env=environment(self.root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def cmd(self, action, *extra, fixture=False):
        script = ROOT / ("tests/contributor_cli.py" if fixture else "contribute.py")
        return [
            sys.executable,
            "-IB",
            str(script),
            action,
            "--state",
            str(self.root / "state"),
            "--keys",
            str(self.root / "keys"),
            *map(str, extra),
        ]

    def once(self, action, *extra, fail=False, fixture=False):
        result = subprocess.run(
            self.cmd(action, *extra, fixture=fixture), timeout=20, **self.options
        )
        assert result.stderr == ""
        assert result.returncode == int(fail), result.stdout
        return json.loads(result.stdout)

    @contextmanager
    def worker(self, resume=False):
        cmd = (
            self.cmd("resume", fixture=True)
            if resume
            else self.cmd("wait", *self.approved, fixture=True)
        )
        with subprocess.Popen(cmd, **self.options) as proc:
            states = queue.Queue()

            def read():
                for line in proc.stdout:
                    states.put(json.loads(line))
                states.put({"state": "exit", "error": proc.stderr.read()})

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                first = states.get(timeout=15)
                assert first["state"] == "idle", first
                yield proc, states
            finally:
                if proc.poll() is None:
                    # Simulate an abrupt loss. On POSIX terminate() sends SIGTERM,
                    # which intentionally withdraws participation.
                    proc.kill()
                proc.wait(8)
                reader.join(5)

    def starts(self):
        f = self.root / "methods"
        return f.read_text().splitlines().count("turn/start") if f.exists() else 0


@pytest.fixture
def lab(tmp_path):
    c = Local(tmp_path)
    with SqliteStore(tmp_path.parent / (tmp_path.name + ".db")) as store:
        c.store = store
        project = store.initialize_project("authority", "sandbox")
        devices, actors = {}, {}
        for role in ("creator", "dispatcher", "reviewer"):
            invitation = invite(store, role)
            d, w = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            devices[role], actors[role] = d, w
            paired = store.pair_device(
                invitation["invitation"],
                installation_id=project["installation_id"],
                device_key=d,
                agent_token=w,
            )
            store.decide_device(
                invitation["device_id"], paired["fingerprint"], approve=True
            )
        c.reviewer = actors["reviewer"]
        c.dispatcher = devices["dispatcher"]
        c.grant = orchestration.issue_orchestrator(store, "creator")
        budgets.configure(store, "requests", 2)
        until = store._now_ms() + 180000
        p = c.p = dict(
            installation_id=project["installation_id"],
            project_id="sandbox",
            creator_member="member-creator",
            builder_member="member-builder",
            request_owner="alpha",
            worker_owner="beta",
            context_sha256=context_pin(),
            configuration_sha256="b" * 64,
            proof_sha256="c" * 64,
            proof_until_ms=until + 30000,
            model="example",
            harness="project-stdio",
            mode="simulation",
            required=["commandExecution"],
            max_input_bytes=150000,
            max_output_bytes=180000,
            max_requests=2,
            max_seconds=90,
        )

        def witness(profile, receipt):
            if profile != p or profile["mode"] != "simulation":
                return None
            return dict(
                profile=owner.profile(p),
                scope="project",
                mode="simulation",
                boundary="reciprocal",
                receipt=hash_request(receipt) if receipt else None,
                project_binding=owner.project_binding(p),
            )

        store.owner_witness = witness
        with listening(create_server(store, "127.0.0.1", 0, quiet=True)) as port:
            url = f"http://127.0.0.1:{port}"
            c.creator = SwarmariumClient(url, c.grant["token"])
            c.old = c.creator.scoped_call(
                "create_work_order",
                dict(title="Other", description="private", idempotency_key="earlier"),
            )
            invitation = invite(store, "builder")
            write(c.root / "invite", invitation)
            write(c.root / "profile", p)
            paired = c.once(
                "pair",
                "--invite",
                c.root / "invite",
                "--profile",
                c.root / "profile",
                "--workspace",
                c.root / "work",
                "--url",
                url,
            )
            packet = paired["pairing"]
            assert paired["state"] == "pending" and invitation["invitation"] not in str(
                paired
            )
            assert c.once("inspect", fail=True)["state"] == "held"
            approve = dict(
                fingerprint=packet["fingerprint"],
                confirmation=paired["confirmation"],
                profile=p,
            )
            with pytest.raises(Hold):
                contribution.approve(
                    store, packet, **dict(approve, fingerprint="0" * 64)
                )
            with pytest.raises(Hold):
                contribution.approve(
                    store,
                    dict(
                        packet,
                        peer_binding=dict(
                            packet["peer_binding"], peer_token_sha256="d" * 64
                        ),
                    ),
                    **approve,
                )
            store.owner_witness = None
            with pytest.raises(SwarmariumError):
                contribution.approve(store, packet, **approve)
            store.owner_witness = witness
            contribution.approve(store, packet, **approve)
            with pytest.raises(Hold, match="pending_device_mismatch"):
                contribution.approve(store, packet, **approve)
            c.binding = packet["peer_binding"]
            c.handle = supervised.configure(
                store,
                creator="creator",
                builder="builder",
                reviewer="reviewer",
                dispatcher="dispatcher",
                agent_profile=p,
                reset_at_ms=until + 5000,
                **c.binding,
            )["peer_id"]
            view = c.once("inspect", "--until-ms", until)
            assert (
                view["offer"]["profile"] == p and view["offer"]["policy_revision"] == 1
            )
            c.approved = ["--consent", view["consent"], "--until-ms", until]
            c.policy = dict(
                project_id="sandbox",
                expected_revision=0,
                creator_grant_id=c.grant["grant_id"],
                ordinary_intake=True,
                workspace=c.binding["workspace"],
                task=owner.TASK,
                max_input_bytes=p["max_input_bytes"],
                max_requests=2,
                expires_at_ms=until,
            )
            yield c


def issue(c, key):
    fields = dict(
        title="Draft", description="引き継ぎ 🌱\n" * 900 + key, payload={"version": key}
    )
    args = dict(fields, idempotency_key=key)
    result = c.creator.scoped_call("create_work_order", args)
    assert result == c.creator.scoped_call("create_work_order", args)
    oid = result["work_order_id"]
    creator_access.enable(
        c.store,
        work_order_id=oid,
        grant_id=c.grant["grant_id"],
        expected_version=result["version"],
        input_sha256=hash_request(fields),
    )
    return oid, "  " + canonical_json(fields) + "\r\n"


def test_contribute_wait_restart_and_review(lab):
    c = lab
    # Simulate a lost controller while still idle, no second consent and no new grant.
    with c.worker():
        assert peer.waiting(c.store, peer_id=c.handle)["state"] == "observed"
        assert c.starts() == 0
    with c.worker(resume=True) as (proc, states):
        assert c.starts() == 0
        standing.install(c.store, c.dispatcher, **c.policy)
        for i in range(2):
            oid, expected = issue(c, str(i))
            msg = states.get(timeout=18)
            assert msg["state"] == ("submitted" if i == 0 else "closed"), msg
            assert c.starts() == i + 1
            target = {"work_order_id": oid}
            assert c.creator.scoped_call("work_status", target)["evidence"] is None
            evidence = supervised.inspect_evidence(
                c.store,
                c.reviewer,
                project_id="sandbox",
                include_actions=True,
                **target,
            )
            assert (
                evidence["text"] == expected
                and evidence["sha256"] == sha256(expected.encode()).hexdigest()
            )
            assert {a["tool"] for a in evidence["actions"]} == {
                "commandExecution",
                "mcpToolCall",
                "webSearch",
            }
            c.store.review_work_order(
                c.reviewer,
                **target,
                expected_version=3,
                submission_revision=1,
                artifact_sha256=evidence["sha256"],
                verdict="APPROVE",
                notes="checked",
                idempotency_key="review-" + str(i),
            )
            readback = c.creator.scoped_call("work_status", target)
            assert readback["evidence"]["text"] == expected
            assert (
                readback["execution"]["scope"] == "project"
                and not readback["execution"]["provider_verified"]
            )
        assert proc.wait(6) == 0
    with c.store._transaction() as conn:
        assert conn.execute(
            "SELECT count(*),sum(actual),count(settled_ms) FROM budget_operations"
        ).fetchone() == (2, 2, 2)
    assert (
        c.creator.scoped_call("work_status", {"work_order_id": c.old["work_order_id"]})
        == c.old
    )
    assert (
        c.once("resume", fixture=True, fail=True)["state"] == "held" and c.starts() == 2
    )


@pytest.mark.parametrize("operation", ["pause", "withdraw"])
def test_stop(lab, operation):
    with lab.worker() as (proc, states):
        assert lab.once(operation)["state"] == "stopped"
        assert states.get(timeout=10)["state"] == "stopped"
        assert proc.wait(10) == 0
    assert lab.once("resume", fixture=True, fail=True)["state"] == "held"
    assert lab.starts() == 0


def test_bad_consent_and_no_host(lab):
    c = lab
    for digest, until in [
        ("0" * 64, c.approved[-1]),
        (c.approved[1], c.approved[-1] - 1),
    ]:
        result = c.once(
            "wait", "--consent", digest, "--until-ms", until, fixture=True, fail=True
        )
        assert result["reason"] == "consent_mismatch"
    assert c.once("wait", *c.approved, fail=True)["state"] == "held"
    assert not (c.root / "consent.json").exists()
    assert c.starts() == 0


def test_lost_provider_reply_no_second_start(lab):
    c = lab
    (c.root / "lost").touch()
    with c.worker() as (proc, states):
        standing.install(c.store, c.dispatcher, **c.policy)
        oid, _ = issue(c, "lost")
        assert states.get(timeout=15)["state"] == "held"
        assert proc.wait(5) == 1
    assert c.starts() == 1
    journal = json.loads((c.root / "state/journal.json").read_text())
    assert journal["stage"] == "reconciling" and journal["ticket"]["order"] == oid
    # The fresh synthetic connection has no matching saved turn. It must stay held.
    assert (
        c.once("resume", fixture=True, fail=True)["state"] == "held" and c.starts() == 1
    )
    with c.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),count(actual) FROM budget_operations"
        ).fetchone() == (1, 0)
    assert c.once("withdraw")["state"] == "stopped"


def test_stale_boundary_and_unrelated_reads(lab):
    c = lab
    with lab_scope(c) as client:
        for tool, data in [
            ("work_status", {"work_order_id": c.old["work_order_id"]}),
            ("list_work_orders", {}),
            ("peer", {"scope": client.scope, "action": "approve"}),
            ("peer", {"scope": "d" * 64, "action": "poll"}),
        ]:
            with pytest.raises(SwarmariumAPIError):
                client.client.scoped_call(tool, data)
    with c.worker() as (proc, states):
        standing.install(c.store, c.dispatcher, **c.policy)
        (c.root / "drift").touch()
        assert states.get(timeout=10)["state"] == "held"
        assert proc.wait(5) == 1
    assert c.once("resume", fixture=True, fail=True)["state"] == "held"
    assert c.starts() == 0


@contextmanager
def lab_scope(c):
    import os
    from unittest.mock import patch

    with patch.dict(os.environ):
        client = participant.Participant(c.root / "state", c.root / "keys")
        assert client.identity()["tools"] == ["me", "peer"]
        yield client


def test_policy_owner_and_scope(lab):
    c = lab
    with c.worker() as (proc, states):
        for wrong in (
            dict(max_requests=3),
            dict(workspace="x" * 64),
            dict(expected_revision=1),
        ):
            with pytest.raises(SwarmariumError):
                standing.install(c.store, c.dispatcher, **(c.policy | wrong))
        c.store.owner_witness = None
        assert states.get(timeout=10)["state"] == "held"
        assert proc.wait(5) == 1
    assert c.starts() == 0


def test_locked_project_guest(tmp_path, monkeypatch):
    # No Docker process. The production preflight sees synthetic inspect results.
    p = dict(
        installation_id="i",
        project_id="p",
        request_owner="a",
        worker_owner="b",
        creator_member="aa",
        builder_member="bb",
        proof_sha256="f" * 64,
        proof_until_ms=participant.now() + 120000,
        context_sha256=context_pin(),
        model="example",
        mode="configured",
        required=[],
        harness="project-stdio",
        max_requests=1,
        max_seconds=60,
        max_input_bytes=999,
        max_output_bytes=999,
    )
    scope = project_worker.scope_label(p)
    r = dict(
        container="1" * 64,
        image="2" * 64,
        broker="3" * 64,
        network="4" * 64,
        scope=scope,
        proof_sha256=p["proof_sha256"],
        thread=TID,
    )
    p["configuration_sha256"] = hash_request(r)
    keys = tmp_path.resolve()
    write(keys / "runtime.json", r)
    monkeypatch.setattr(
        project_worker.shutil, "which", lambda _: str(keys / "bin/docker.exe")
    )
    guest = project_worker.ProjectGuest(keys, p)
    labels = {"swarmarium.scope": scope}
    net = dict(
        Driver="bridge",
        Internal=True,
        EnableIPv6=False,
        Options={"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
        Containers={r["container"]: {}, r["broker"]: {}},
        Labels=labels,
    )
    host = dict(
        Binds=None,
        Devices=[],
        Privileged=False,
        CapAdd=[],
        CapDrop=["ALL"],
        PidMode="",
        IpcMode="private",
        UTSMode="",
        PortBindings={},
        SecurityOpt=["no-new-privileges"],
    )
    worker = dict(
        Config=dict(Labels=labels, User="1000:1000"),
        State={"Status": "running"},
        Image="sha256:" + r["image"],
        HostConfig=host,
        Mounts=[],
        NetworkSettings=dict(Networks=dict(project=dict(NetworkID=r["network"]))),
    )
    monkeypatch.setattr(
        guest, "_inspect", lambda kind, key: worker if kind == "container" else net
    )
    assert guest.check() == owner.project_binding(p)
    # The guest also turns off features that reach the contributor's account or devices.
    command = guest.command()
    assert command[-6:] == [
        part for name in project_worker.OUTSIDE for part in ("-c", f"features.{name}=false")
    ]
    assert command[-13:-6] == [
        "exec",
        "-i",
        r["container"],
        "codex",
        "app-server",
        "--listen",
        "stdio://",
    ]
    for obj, field, val in [
        (host, "Binds", ["/tmp:/host"]),
        (host, "Devices", ["device"]),
        (host, "CapAdd", ["SYS_ADMIN"]),
        (host, "PidMode", "host"),
        (host, "Privileged", True),
        (host, "IpcMode", "host"),
        (host, "SecurityOpt", []),
        (host, "PortBindings", {"1/tcp": [{}]}),
        (worker, "Mounts", [{"Type": "bind"}]),
        (worker, "Image", "other"),
        (worker["Config"], "User", "root"),
        (labels, "swarmarium.scope", "other"),
        (net, "Internal", False),
        (net, "Options", {}),
        (net, "EnableIPv6", True),
        (net, "Containers", net["Containers"] | {"third": {}}),
        (p, "proof_until_ms", 1),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(obj, field, val)
            with pytest.raises(Hold):
                guest.check()
    with pytest.raises(Hold):
        project_worker.ProjectGuest(keys, dict(p, project_id="other"))
    with pytest.raises(Hold):
        project_worker.ProjectGuest(keys, dict(p, mode="simulation"))
    (keys / "runtime.json").write_text(json.dumps(dict(r, container="0" * 64)))
    with pytest.raises(Hold):
        guest.check()


def test_final_guard_owns_worker_window(tmp_path, monkeypatch):
    """A change after the last queue RPC cannot start an assignment."""
    from tests.test_desktop_transport import pipe
    from uuid import uuid4
    from types import SimpleNamespace

    ctx, tid, log = pipe(tmp_path, "fast")
    p = dict(
        installation_id="i",
        project_id="p",
        request_owner="a",
        worker_owner="b",
        creator_member="aa",
        builder_member="bb",
        proof_sha256="f" * 64,
        configuration_sha256="1" * 64,
        proof_until_ms=participant.now() + 120000,
        context_sha256=context_pin(),
        model="example",
        mode="simulation",
        required=[],
        harness="project-stdio",
        max_requests=1,
        max_seconds=60,
        max_input_bytes=999,
        max_output_bytes=999,
    )
    guest = SimpleNamespace(
        profile=p, thread=tid, check=lambda: owner.project_binding(p)
    )
    text = "example"
    context = dict(
        project_id="p",
        installation_id="i",
        context_sha256=p["context_sha256"],
        request=uuid4().hex,
        profile=owner.profile(p),
        input_sha256=supervised._sha(text),
    )
    calls = []
    with ctx as tr:
        worker = project_worker.ProjectThread(tr, guest)
        rpc = tr._call

        def observe(method, **args):
            result = rpc(method, **args)
            if method == "thread/queue/list" and worker.stream is not None:
                calls.append("withdraw")
            return result

        def guard(operation=None):
            if operation:
                owner.project_guard(context, operation)
            if calls:
                raise Hold("withdrawn")

        monkeypatch.setattr(tr, "_call", observe)
        with pytest.raises(Hold, match="withdrawn"):
            worker.run(
                p, context, text, guard, lambda: None, participant.time.monotonic() + 10
            )
        assert tr.worker_window is None and calls == ["withdraw"]
    assert "turn/start" not in log.read_text()


def test_handled_stop_is_durable(lab, monkeypatch):
    # Drive only this test's registered handler. No OS signal or real provider.
    import os
    from unittest.mock import patch

    handlers = {}
    monkeypatch.setattr(contribution.signal, "signal", handlers.__setitem__)

    def stopped(args, client):
        handlers[contribution.signal.SIGINT]()
        return "stopped"

    monkeypatch.setattr(contribution, "_run", stopped)
    with patch.dict(os.environ):
        assert (
            contribution.main(
                [
                    "resume",
                    "--state",
                    str(lab.root / "state"),
                    "--keys",
                    str(lab.root / "keys"),
                ]
            )
            == 0
        )
    assert (lab.root / "state" / "STOP").read_bytes() == b"withdraw"
    assert lab.once("resume", fixture=True, fail=True)["state"] == "held"
    assert not lab.starts()


def test_stop_while_idle_guard_runs(tmp_path, monkeypatch):
    client = object.__new__(contribution._ConsentedParticipant)
    client.stop_file = tmp_path / "STOP"
    client.stopped = False

    def racing_guard(self, until):
        self.stop_file.write_bytes(b"pause")
        self.guard()

    monkeypatch.setattr(participant.Participant, "serve", racing_guard)
    client.record = {"stage": "waiting"}
    assert client.serve(1) == "stopped"
    client.record = {"stage": "reconciling", "ticket": {}}
    with pytest.raises(ValueError, match="Peer boundary"):
        client.serve(1)


@pytest.mark.skipif(sys.platform == 'win32', reason='TerminateProcess is abrupt')
def test_real_termination_withdraws(lab):
    c = lab
    with c.worker() as (proc, states):
        proc.terminate()
        proc.wait(timeout=10)
    assert (c.root / 'state/STOP').read_bytes() == b'withdraw'
    assert c.once('resume', fixture=True, fail=True)['state'] == 'held'
    assert c.starts() == 0
