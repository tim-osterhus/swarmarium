"""Private one-input acceptance. Only the Codex endpoint and owner testimony are doubles."""

from contextlib import contextmanager
from copy import deepcopy
import json
import queue
import secrets
import subprocess
import sys
import threading

import pytest

from swarmarium import (
    budgets,
    text_codex as native,
    contribution,
    creator_access,
    orchestration,
    owner_agent as owner,
    peer,
    provision,
    standing,
    supervised,
)
from swarmarium.client import SwarmariumClient
from swarmarium.codex_activation import Hold
from swarmarium.http_api import create_server
from swarmarium.models import canonical_json, hash_request, SwarmariumError
from swarmarium.store import SqliteStore
from tests.activation_replay import listening
from tests.peer_replay import environment
from tests.test_peer_plan import invite
from tests.text_cli import ROOT


class Local:
    def __init__(self, base):
        self.base = base.resolve()
        self.root = self.base / "private"
        self.opts = dict(
            cwd=self.base,
            env=environment(self.base),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.events = []

    def cmd(self, op, *args):
        return [
            sys.executable,
            "-IB",
            str(ROOT / "tests/text_cli.py"),
            op,
            *([] if op == "check" else ["--root", str(self.root)]),
            *args,
        ]

    def once(self, op, *args, stdin=None, fail=False):
        data = canonical_json(stdin).encode() if stdin else b""
        proc = subprocess.run(self.cmd(op, *args), input=data, timeout=18, **self.opts)
        assert not proc.stderr, proc.stderr
        assert proc.returncode == int(fail), proc.stdout
        assert (
            b"synthetic-only" not in proc.stdout and b"fake-billing" not in proc.stdout
        )
        if stdin:
            assert stdin["invitation"]["invitation"].encode() not in proc.stdout
        return json.loads(proc.stdout)

    def starts(self):
        return (self.base / "methods").read_text().splitlines().count("turn/start")

    @contextmanager
    def idle(self, resume=False):
        cmd = (
            self.cmd("resume") if resume else self.cmd("wait", "--consent", self.digest)
        )
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, **self.opts) as proc:
            q = queue.Queue()

            def read():
                for line in proc.stdout:
                    q.put(json.loads(line))
                q.put(proc.stderr.read())

            t = threading.Thread(target=read, daemon=True)
            t.start()
            try:
                first = q.get(timeout=15)
                assert first["state"] == "idle", first
                assert (
                    peer.waiting(self.store, peer_id=self.route["peer_id"])["state"]
                    == "observed"
                )
                yield proc, q
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(8)
                t.join(5)

    def issue(self, fields, key):
        return self.creator.scoped_call(
            "create_work_order", dict(fields, idempotency_key=key)
        )


@pytest.fixture
def lab(tmp_path, monkeypatch):
    c = Local(tmp_path)
    monkeypatch.setattr(provision, "MODE", "simulation")
    with SqliteStore(tmp_path / "project.db") as store:
        c.store = store
        proj = store.initialize_project("authority", "synthetic")
        actors = {}
        for role in ("creator", "dispatcher", "reviewer"):
            invitation = invite(store, role)
            device, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            req = store.pair_device(
                invitation["invitation"],
                installation_id=proj["installation_id"],
                device_key=device,
                agent_token=token,
            )
            store.decide_device(
                invitation["device_id"], req["fingerprint"], approve=True
            )
            actors[role] = (device, token)
        c.reviewer = actors["reviewer"][1]
        c.dispatcher = actors["dispatcher"][0]
        grant = orchestration.issue_orchestrator(store, "creator")
        budgets.configure(store, "requests", 1)
        end = store._now_ms() + 180000
        with listening(create_server(store, "127.0.0.1", 0, quiet=True)) as port:
            url = f"http://127.0.0.1:{port}"
            c.creator = SwarmariumClient(url, grant["token"])
            c.fields = dict(
                title="Review",
                description="Verify the supplied label.\n" + ("Résumé " * 300),
                payload={"tag": secrets.token_hex(8)},
            )
            c.old = c.issue(c.fields, "prior")
            dry = c.once("check")
            assert dry["state"] == "ready" and dry["turns"] == 0 and c.starts() == 0
            c.envelope = provision.commission(
                invitation=invite(store, "builder"),
                proof=dry["proof"],
                verified_sha256="e" * 64,
                fields=c.fields,
                creator_member="member-creator",
                creator_grant_id=grant["grant_id"],
                request_owner="one",
                worker_owner="two",
                until_ms=end,
                max_seconds=45,
                max_output_bytes=500,
            )
            p = c.profile = c.envelope["profile"]
            request = c.once("pair", "--url", url, stdin=c.envelope)
            packet = request["pairing"]
            assert c.once("inspect", fail=True)["state"] == "held"
            params = dict(
                fingerprint=packet["fingerprint"],
                confirmation=request["confirmation"],
                profile=p,
            )
            with pytest.raises(SwarmariumError, match=".*"):
                contribution.approve(store, packet, **params)

            def witness(profile, receipt):
                if profile != p or p["mode"] != "simulation":
                    return None
                if receipt is not None:
                    if receipt["text_meter"]["stream"]["usage"]["totalTokens"] != 43:
                        return None
                    c.events.append(receipt)
                return dict(
                    profile=owner.profile(p),
                    scope="project",
                    mode="simulation",
                    boundary="reciprocal",
                    receipt=hash_request(receipt) if receipt is not None else None,
                    project_binding=owner.project_binding(p),
                )

            store.owner_witness = witness
            with pytest.raises(Hold):
                contribution.approve(
                    store, packet, **dict(params, confirmation="d" * 64)
                )
            contribution.approve(store, packet, **params)
            binding = packet["peer_binding"]
            c.route = supervised.configure(
                store,
                creator="creator",
                dispatcher="dispatcher",
                builder="builder",
                reviewer="reviewer",
                agent_profile=p,
                reset_at_ms=end + 10000,
                **binding,
            )
            c.policy = dict(
                project_id="synthetic",
                expected_revision=0,
                creator_grant_id=grant["grant_id"],
                workspace=binding["workspace"],
                task=owner.TASK,
                max_input_bytes=p["max_input_bytes"],
                max_requests=1,
                expires_at_ms=end,
                ordinary_intake=True,
            )
            view = c.once("inspect")
            assert (
                view["offer"]["profile"] == p
                and view["offer"]["permission"] == "one_exact_text_input"
            )
            c.digest = view["consent"]
            yield c


def test_idle_resume_one_exact_return(lab):
    c = lab
    assert c.once("wait", "--consent", "0" * 64, fail=True)["state"] == "held"
    with c.idle():
        assert c.starts() == 0
    with c.idle(resume=True) as (proc, q):
        with pytest.raises(SwarmariumError):
            standing.install(c.store, c.dispatcher, **dict(c.policy, parallel=2))
        alternate = orchestration.issue_orchestrator(c.store, "creator")
        with pytest.raises(SwarmariumError):
            standing.install(
                c.store,
                c.dispatcher,
                **dict(c.policy, creator_grant_id=alternate["grant_id"]),
            )
        with pytest.raises(SwarmariumError):
            standing.install(c.store, c.dispatcher, **dict(c.policy, max_requests=2))
        standing.install(c.store, c.dispatcher, **c.policy)
        other = c.issue(dict(c.fields, payload={"tag": "other"}), "other")
        order = c.issue(c.fields, "approved")
        assert order == c.issue(c.fields, "approved")
        oid = order["work_order_id"]
        target = {"work_order_id": oid}
        creator_access.enable(
            c.store,
            **target,
            grant_id=c.policy["creator_grant_id"],
            expected_version=1,
            input_sha256=hash_request(c.fields),
        )
        result = q.get(timeout=20)
        assert result["state"] == "closed", result
        assert proc.wait(5) == 0 and q.get(timeout=5) == b""
        assert result["submission"]["work_order_id"] == oid and c.starts() == 1
    assert c.events and result["receipt_sha256"] == hash_request(c.events[-1])
    pins = c.once("receipt")
    assert (
        pins["receipt_sha256"] == result["receipt_sha256"] and pins["stage"] == "closed"
    )
    assert pins["usage"]["totalTokens"] == 43 and c.fields["payload"]["tag"] not in str(
        pins
    )
    from swarmarium import text_policy

    for change in ("thread", "usage", "digest", "tools", "missing"):
        modified = deepcopy(c.events[-1])
        if change == "thread":
            modified["text_meter"]["thread"] = "00000000-0000-0000-0000-000000000000"
        elif change == "usage":
            modified["text_meter"]["stream"]["usage"]["inputTokens"] += 1
        elif change == "digest":
            modified["context"]["input_sha256"] = "0" * 64
        elif change == "tools":
            modified["actions"] = [{"tool": "commandExecution"}]
        else:
            del modified["text_meter"]["stream"]
        with pytest.raises(SwarmariumError):
            text_policy.verify(
                c.profile, modified, "Checked " + c.fields["payload"]["tag"]
            )
    assert c.creator.scoped_call("work_status", target)["evidence"] is None
    evidence = supervised.inspect_evidence(
        c.store, c.reviewer, project_id="synthetic", include_actions=True, **target
    )
    assert evidence["text"] == "Checked " + c.fields["payload"]["tag"]
    c.store.review_work_order(
        c.reviewer,
        **target,
        expected_version=3,
        submission_revision=1,
        artifact_sha256=evidence["sha256"],
        verdict="APPROVE",
        notes="verified",
        idempotency_key="check",
    )
    readback = c.creator.scoped_call("work_status", target)
    assert (
        readback["evidence"]["text"] == evidence["text"]
        and not readback["execution"]["provider_verified"]
    )
    extra = c.issue(c.fields, "fresh-key-same-content")
    for untouched in (c.old, other, extra):
        assert (
            c.creator.scoped_call(
                "work_status", {"work_order_id": untouched["work_order_id"]}
            )
            == untouched
        )
    assert c.once("resume", fail=True)["state"] == "held" and c.starts() == 1
    with c.store._transaction() as conn:
        assert conn.execute(
            "SELECT count(*),sum(actual),count(settled_ms) FROM budget_operations"
        ).fetchone() == (1, 1, 1)


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "network",
        "shell",
        "roots",
        "instructions",
        "effort",
        "dirty",
        "mcp",
        "api",
        # "credit" left this list: having credits does not disqualify included usage.
        "limit",
    ],
)
def test_preflight_held(tmp_path, fault):
    c = Local(tmp_path)
    (tmp_path / "fault").write_text(fault)
    assert c.once("check", fail=True)["state"] == "held"
    assert not c.root.exists() and c.starts() == 0


def test_identity_drift_and_pause(lab):
    c = lab
    fault = c.base / "fault"
    fault.write_text("different")
    assert (
        c.once("wait", "--consent", c.digest, fail=True)["reason"]
        == "preflight_changed"
    )
    fault.unlink()
    with c.idle() as (proc, q):
        assert c.once("pause")["state"] == "stopped"
        assert q.get(timeout=10)["state"] == "stopped" and proc.wait(6) == 0
    assert c.once("resume", fail=True)["state"] == "held" and c.starts() == 0


@pytest.mark.parametrize("fault", ["lost", "unmetered", "swapped", "tool", "late-identity"])
def test_no_retry_after_uncertainty(lab, fault):
    # "after" (a balance that appears once the turn has finished) is now recorded, not held.
    # A different account after the turn still is: nobody can say which one ran it.
    c = lab
    with c.idle() as (proc, q):
        (c.base / "fault").write_text(fault)
        standing.install(c.store, c.dispatcher, **c.policy)
        c.issue(c.fields, "one")
        assert q.get(timeout=18)["state"] == "held" and proc.wait(6) == 1
    assert c.starts() == 1
    assert c.once("resume", fail=True)["state"] == "held" and c.starts() == 1
    assert not c.events
    with c.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),count(actual) FROM budget_operations"
        ).fetchone() == (1, 0)
    assert c.once("withdraw")["state"] == "stopped"


def test_proof_and_last_guard(lab, monkeypatch):
    from time import monotonic
    from uuid import uuid4
    from tests.text_cli import opened

    c = lab
    p = c.profile
    for changed in (
        dict(model="other"),
        dict(max_requests=2),
        dict(required=["shell"]),
        dict(worker_owner=p["request_owner"]),
        dict(harness="project-stdio"),
        dict(context_sha256="b" * 64),
    ):
        with pytest.raises(SwarmariumError):
            owner.profile(dict(p, **changed))
    monkeypatch.chdir(c.base)
    monkeypatch.setattr(native, "opened", opened)
    host = provision.TextWorker(p)
    ctx = dict(
        profile=owner.profile(p),
        request=uuid4().hex,
        input_sha256=hash_request(c.fields),
        project_id=p["project_id"],
        installation_id=p["installation_id"],
        context_sha256=p["context_sha256"],
    )

    def revoked(action=None):
        if action is None:
            raise Hold("withdrawn")

    with pytest.raises(Hold, match="withdrawn"):
        host.run(
            p, ctx, canonical_json(c.fields), revoked, lambda: None, monotonic() + 10
        )
    with pytest.raises(Hold, match="changed_or_spent"):
        host.probe(p)
    assert c.starts() == 0


def test_owner_can_block_return_without_a_second_send(lab):
    c = lab
    real_check = c.store.owner_witness
    observed = []

    def witness(p, receipt):
        if receipt:
            observed.append((hash_request(receipt), c.once("receipt")))
            return None
        return real_check(p, None)

    c.store.owner_witness = witness
    with c.idle() as (proc, q):
        standing.install(c.store, c.dispatcher, **c.policy)
        order = c.issue(c.fields, "one")
        assert q.get(timeout=20)["state"] == "held" and proc.wait(5) == 1
    assert (
        observed[0][0] == observed[0][1]["receipt_sha256"]
        and observed[0][1]["stage"] == "return"
    )
    assert c.starts() == 1
    with c.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),count(actual) FROM budget_operations"
        ).fetchone() == (1, 0)
    c.store.owner_witness = real_check
    reply = c.once("resume")
    assert (
        reply["state"] == "closed"
        and reply["submission"]["work_order_id"] == order["work_order_id"]
    )
    assert c.starts() == 1 and reply["receipt_sha256"] == observed[0][0]
    with c.store._transaction() as db:
        assert db.execute(
            "SELECT count(*),sum(actual) FROM budget_operations"
        ).fetchone() == (1, 1)


def test_unsupported_schema_rejected(tmp_path, monkeypatch):
    def partial(cmd, **opts):
        out = tmp_path / "schema" / "v2"
        out.mkdir(parents=True)
        (out / "ThreadStartParams.json").write_text('{"properties":{"ephemeral":{}}}')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", partial)
    with pytest.raises(Hold, match="upgrade_isolated_text_required"):
        native._schema("synthetic", tmp_path)


def test_cli_never_inherits_api_or_role_data(monkeypatch):
    for k in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "SWARMARIUM_TOKEN_FILE",
        "SWARMARIUM_DEVICE_WRAP_FILE",
        "SWARMARIUM_WORKER_WRAP_FILE",
        "HTTP_PROXY",
        "NODE_OPTIONS",
    ):
        monkeypatch.setenv(k, "dummy")
        assert k not in native._env()
