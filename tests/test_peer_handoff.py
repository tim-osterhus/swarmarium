"""Outbound scoped handoff. All credentials and work are disposable fixtures."""

import secrets
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from swarmarium import (
    budgets,
    local_worker,
    orchestration,
    participant,
    standing,
    supervised,
)
from swarmarium.auth import hash_token
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.http_api import create_server
from swarmarium.models import SwarmariumError, hash_request
from swarmarium.store import SqliteStore
from tests.activation_replay import listening
from tests.capability_replay import profile
from tests.conftest import FakeClock
from tests.peer_replay import Lab, replay


def test_idle_process_reconnects_from_four_real_lost_responses():
    result = replay()
    assert result["cleanup"]["settled"] == 1


class Rig(Lab):
    def __init__(self, folder):
        self.clock = FakeClock()
        self.db = folder / "synthetic.db"
        super().__init__(self.db, self.clock)
        self.key = secrets.token_urlsafe(32)
        self.workspace = folder / "local"
        self.workspace.mkdir(mode=0o700)
        self.bind(
            {
                "workspace": supervised.workspace_id(self.workspace),
                "peer_token_sha256": hash_token(self.key),
            }
        )
        self.me = orchestration.scoped_call(self.store, self.key, "me", {})
        self.proof = {
            "at_ms": self.clock(),
            "until_ms": self.until - 5000,
            "probe": self.me["window"].upper(),
            "workspace": self.me["workspace"],
            "model": supervised.MODEL,
        }

    def restart(self):
        self.store.close()
        self.store = SqliteStore(self.db, init_schema=False, clock_fn=self.clock)

    def call(self, action, **data):
        return orchestration.scoped_call(
            self.store, self.key, "peer", {"action": action, "scope": hash_request(self.me)} | data
        )

    def offer(self):
        return self.call("offer", proof=self.proof)

    def order(self, key="one", text="sort xyz"):
        self.r = supervised.intake(
            self.store,
            self.creator["token"],
            project_id=self.project,
            input_text=text,
            idempotency_key=key,
            expected_result=supervised.RESULT,
        )
        return self.r

    def row(self):
        return orchestration.inspect_launch(self.store, self.r["launch_id"])

    def pick(self):
        self.ticket = self.call("poll")["ticket"]
        (msg,) = self.call("pickup", ticket=self.ticket)["messages"]
        return {"ticket": self.ticket, "delivery": msg["message_id"]}

    def ack(self):
        key = self.pick()
        self.call("observe", **key)
        task = self.call("ack", **key)["work_order"]
        assert task["description"] == "sort xyz"
        return key

    def result(self, text="SORT XYZ", sha=None):
        return self.call("return", ticket=self.ticket, text=text, sha256=sha or supervised._sha(text))


@pytest.fixture
def d(tmp_path):
    lab = Rig(tmp_path)
    try:
        yield lab
    finally:
        lab.store.close()


def test_http_exact_profile_and_sibling_denial(d):
    d.offer()
    d.order()
    sibling = d.store.create_work_order(d.actors["creator"], title="private sibling").body["work_order"][
        "work_order_id"
    ]
    with listening(create_server(d.store, "127.0.0.1", 0, quiet=True)) as port:
        url = f"http://127.0.0.1:{port}"
        client = SwarmariumClient(url, d.key)
        assert client.scoped_call("me", {})["tools"] == ["me", "peer"]
        for wrong in (
            None,
            d.actors["builder"],
            d.devices["builder"],
            d.creator["token"],
            d.devices["dispatcher"],
        ):
            with pytest.raises(SwarmariumAPIError):
                SwarmariumClient(url, wrong).scoped_call(
                    "peer", {"action": "poll", "scope": hash_request(d.me)}
                )
        with pytest.raises(SwarmariumAPIError):
            client.scoped_call("peer", {"action": "poll", "scope": "0" * 64})
        assert d.row()["attempt_id"] is None
        key = d.pick()
        for f in (
            client.list_work_orders,
            client.me,
            lambda: client.get_work_order(sibling),
            lambda: client.get_work_order(d.r["work_order_id"]),
            lambda: client.scoped_call("work_status", {"work_order_id": sibling}),
            lambda: client.scoped_call(
                "supervised_outcome", {"work_order_id": d.r["work_order_id"], "project_id": d.project}
            ),
            lambda: client.scoped_call("get_work_order", {"work_order_id": sibling}),
            lambda: client.scoped_call(
                "peer", {"action": "poll", "scope": hash_request(d.me), "id": sibling}
            ),
            lambda: client.scoped_call(
                "peer",
                {
                    "action": "pickup",
                    "scope": hash_request(d.me),
                    "ticket": key["ticket"] | {"order": sibling},
                },
            ),
            lambda: client.scoped_call("create_work_order", {"title": "no", "idempotency_key": "x"}),
            lambda: client.request("POST", "/v1/budgets/withdraw", body=d.window),
        ):
            with pytest.raises(SwarmariumAPIError) as denied:
                f()
            assert "private sibling" not in str(denied.value.body)
        assert d.store.get_work_order(d.actors["creator"], sibling)["work_order"]["version"] == 1


def test_no_policy_bypass_or_backlog(d):
    early = d.order()
    assert d.row()["state"] == "requested"
    with pytest.raises(SwarmariumError):
        supervised.dispatch(d.store, d.devices["dispatcher"], early, approve=True)
    d.offer()
    assert d.call("poll") == {"state": "idle"} and d.order() == early
    with pytest.raises(SwarmariumError):
        supervised.intake(
            d.store,
            d.creator["token"],
            project_id=d.project,
            input_text="query",
            research_profile=profile(),
            idempotency_key="research",
        )
    d.order("large", "x" * 81)
    assert d.call("poll") == {"state": "idle"}
    target = d.order("matched")
    r = d.row()
    assert r["state"] == "approved" and r["standing_revision"] == 1
    with pytest.raises(SwarmariumError):
        orchestration.admit(
            d.store,
            target["launch_id"],
            r["policy"],
            available_ram_mb=1,
            capable=True,
            contributor_key=d.devices["builder"],
        )
    assert local_worker.LocalWorker(d.devices["builder"], d.workspace).poll(d.store) is None
    with pytest.raises(SwarmariumError):
        standing.worker_rule(d.store, 1, 1)
    assert d.call("poll")["ticket"]["order"] == target["work_order_id"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("workspace", "0" * 64),
        ("model", "substitute"),
        ("probe", "failed"),
        ("at_ms", 1),
        ("until_ms", 1),
        ("tools", ["shell"]),
        ("capacity", 2),
        ("slots", 2),
        ("role", "owner"),
    ],
)
def test_proof_rejected_before_consent(d, field, value):
    with pytest.raises(SwarmariumError):
        d.call("offer", proof=d.proof | {field: value})
    with pytest.raises(SwarmariumError):
        d.call("poll")
    assert not d.store.list_sessions(d.actors["builder"])["sessions"]


def test_expiry_and_refresh_denial(d):
    d.offer()
    d.order()
    d.clock.advance(85000)
    with pytest.raises(SwarmariumError):
        d.call("poll")
    with pytest.raises(SwarmariumError):
        d.call("offer", proof=d.proof | {"until_ms": d.until})
    assert d.row()["attempt_id"] is None


def test_parallel_claim_replay_and_original_return(d):
    d.offer()
    d.offer()
    r = d.order()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(d.call, ["poll", "poll"])
    assert a == b and a["state"] == "assigned"
    d.restart()
    key = d.pick()
    assert key["ticket"] == a["ticket"] and d.pick() == key
    with pytest.raises(SwarmariumError):
        d.call("ack", **key)
    d.call("observe", **key)
    d.restart()
    assert d.ack() == key
    d.call("start", **key)
    with pytest.raises(SwarmariumError):
        d.call("start", **key)
    assert d.call("poll") == {"state": "held"}
    for text, sha in (("bad", None), ("a" * 257, None), ("SORT XYZ", "0" * 64)):
        with pytest.raises(SwarmariumError):
            d.result(text, sha)
    reply = d.result()
    d.restart()
    assert d.result() == reply and d.call("poll") == reply
    with pytest.raises(SwarmariumError):
        d.result("changed")
    assert d.order() == r
    ev = d.review(r, b"SORT XYZ")
    assert (
        supervised.outcome(
            d.store, d.creator["token"], project_id=d.project, work_order_id=r["work_order_id"]
        )["evidence"]
        == ev
    )
    other = orchestration.issue_orchestrator(d.store, "creator", supervised_only=True)
    with pytest.raises(SwarmariumError):
        supervised.outcome(d.store, other["token"], project_id=d.project, work_order_id=r["work_order_id"])
    d.order("next")
    assert d.row()["evaluation"]["reason"] == "POLICY_EXHAUSTED"
    with d.store._transaction() as conn:
        assert conn.execute("SELECT amount,actual FROM budget_operations").fetchall() == [(1, 1)]
    d.call("withdraw")
    with pytest.raises(SwarmariumError):
        d.result()


@pytest.mark.parametrize(
    "field", ["order", "version", "input_sha256", "approval", "attempt", "until_ms", "expected_result"]
)
def test_ticket_substitution(d, field):
    d.offer()
    d.order()
    key = d.ack()
    key["ticket"][field] = "other"
    with pytest.raises(SwarmariumError):
        d.call("start", **key)
    assert not d.row()["turn_id"]


@pytest.mark.parametrize("point", ["before", "picked", "started"])
@pytest.mark.parametrize(
    "change", ["pause", "withdraw", "device", "scope", "grant", "policy", "expiry", "budget"]
)
def test_current_eligibility_on_every_transition(d, point, change):
    d.offer()
    d.order()
    if point != "before":
        key = d.ack()
        if point == "started":
            d.call("start", **key)
    if change in {"pause", "withdraw"}:
        d.call(change)
    elif change == "device":
        d.store.revoke_access(device_id=d.me["device_id"])
    elif change == "grant":
        orchestration.revoke_grant(d.store, d.me["window"])
    elif change == "policy":
        standing.revoke(d.store, d.devices["dispatcher"], project_id=d.project, revision=1)
    elif change == "expiry":
        d.clock.advance(85000)
    elif change == "budget":
        budgets.configure(d.store, "requests", 0)
    else:
        with d.store._transaction(write=True) as conn:
            conn.execute(
                "UPDATE worker_sessions SET capabilities_json=json_set(capabilities_json,'$.tools[0]','other')"
            )
    with pytest.raises(SwarmariumError):
        if point == "before":
            d.call("poll")
        elif point == "picked":
            d.call("start", **key)
        else:
            d.result()
    current = d.row()
    assert not current.get("submission")
    if point == "before":
        assert not current["attempt_id"]
    if point == "picked":
        assert not current["turn_id"]
    if point == "started":
        assert local_worker.reconcile(d.store, current["launch_id"]) == "held"
        with d.store._transaction() as conn:
            assert conn.execute("SELECT actual FROM budget_operations").fetchall() == [(None,)]


@pytest.mark.parametrize("lost_at", ["poll", "pickup", "ack", "start", "return"])
def test_controller_restart_resumes_only_safe_work(tmp_path, monkeypatch, lost_at):
    monkeypatch.setenv("SWARMARIUM_DEVICE_WRAP_FILE", "")
    monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", "")
    lab = Lab()
    try:
        with listening(create_server(lab.store, "127.0.0.1", 0, quiet=True)) as port:
            state, keys, workspace = (tmp_path / k for k in ("state", "keys", "space"))
            public = participant.prepare(
                state, keys, workspace, f"http://127.0.0.1:{port}", lab.installation, lab.project
            )
            lab.bind(public)
            p = participant.Participant(state, keys)
            p.until = lab.until
            p.deadline = time.monotonic() + 30
            me = p.identity()
            proof = {
                "at_ms": participant.now(),
                "until_ms": lab.until,
                "model": supervised.MODEL,
                "workspace": me["workspace"],
                "probe": me["window"].upper(),
            }
            p.record = {}
            p.save(stage="waiting", scope=p.scope, proof=proof)
            p.call("offer", proof=proof)
            r = supervised.intake(
                lab.store,
                lab.creator["token"],
                project_id=lab.project,
                input_text="abc",
                expected_result=supervised.RESULT,
                idempotency_key="one",
            )
            call = p.call

            def lost(action, **fields):
                response = call(action, **fields)
                if action == lost_at:
                    raise SwarmariumAPIError(0, "CONNECTION_ERROR", "fixture")
                return response

            monkeypatch.setattr(p, "call", lost)
            calls = []

            def counting(text, workspace):
                calls.append(text)
                return text.upper()

            monkeypatch.setattr(p, "fixture", counting)
            with pytest.raises(SwarmariumAPIError):
                p.step()
            resumed = participant.Participant(state, keys)
            resumed.fixture = counting
            status = resumed.serve(lab.until)
            row = orchestration.inspect_launch(lab.store, r["launch_id"])
            assert row["turn_id"]
            if lost_at == "start":
                assert status == "held" and not calls and row["state"] == "running"
                assert local_worker.reconcile(lab.store, r["launch_id"]) == "held"
            else:
                assert calls == ["abc"] and status == "closed" and row["state"] == "closed"
                assert row["actual"] == 1
                assert participant.Participant(state, keys).serve(lab.until) == "closed"
                assert calls == ["abc"]
    finally:
        lab.store.close()


@pytest.mark.parametrize("mode", ["pause", "withdraw", "workspace", "model", "clock"])
def test_local_controls_block_before_model(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("SWARMARIUM_DEVICE_WRAP_FILE", "")
    monkeypatch.setenv("SWARMARIUM_WORKER_WRAP_FILE", "")
    lab = Lab()
    try:
        with listening(create_server(lab.store, "127.0.0.1", 0, quiet=True)) as port:
            state, keys, workspace = (tmp_path / k for k in ("state", "keys", "space"))
            public = participant.prepare(
                state, keys, workspace, f"http://127.0.0.1:{port}", lab.installation, lab.project
            )
            lab.bind(public)
            client = participant.Participant(state, keys)
            monkeypatch.setattr(client, "fixture", lambda *_: pytest.fail("unexpected provider"))
            if mode in ("pause", "withdraw"):
                assert client.stop(mode) == "stopped"
                assert participant.Participant(state, keys).serve(lab.until) == "stopped"
                with pytest.raises(SwarmariumAPIError):
                    client.identity()
            elif mode == "workspace":
                from swarmarium.enrollment_cli import make_private_directory
                workspace.rename(workspace.with_suffix(".previous"))
                make_private_directory(workspace)
                with pytest.raises(ValueError, match="Peer boundary not satisfied"):
                    client.serve(lab.until)
            elif mode == "model":
                original = client.client.scoped_call
                monkeypatch.setattr(
                    client.client,
                    "scoped_call",
                    lambda op, fields: original(op, fields) | {"model": "different"},
                )
                with pytest.raises(ValueError):
                    client.serve(lab.until)
            else:
                with pytest.raises(ValueError):
                    client.serve(lab.until + 1000000)
    finally:
        lab.store.close()


def test_closed_transport_and_no_research(d):
    for url in ("http://example.invalid:80", "http://127.0.0.1:81/other", "https://127.0.0.1:81"):
        with pytest.raises(ValueError):
            participant._endpoint(url)
    assert d.me["model"] == supervised.MODEL and d.me["task"] == supervised.RESULT
    assert d.me["slots"] == d.me["limit"] == 1
    assert "directory" not in d.me
    with pytest.raises(SwarmariumError):
        orchestration.scoped_call(d.store, d.key, "request_worker", {})
