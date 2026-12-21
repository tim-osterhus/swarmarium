"""End-to-end governance with actual grants, session expiry, leases and receipts."""

import hashlib
import threading
import time

import pytest

from swarmarium import budgets
from swarmarium.http_api import create_server
from swarmarium.models import AuthorizationError, ConflictError, ValidationError
from swarmarium.store import SqliteStore
from swarmarium.workspace import build_manifest
from tests.conftest import FakeClock, run_cli_json
from tests.test_budgets import profile
from tests.test_enrollment import pair
from tests.test_sessions import CAPABILITIES


def route(name, model):
    return {"agent_id": name, "model": model}


CONTENT = b"verified input\n"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
WORKERS = [route("first", "primary"), route("second", "primary")]
REVIEW = route("final", "independent")


class Pilot:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock
        self.installation = store.initialize_project("host", "pilot")["installation_id"]
        self.devices, self.tokens = {}, {}
        budgets.configure(store, "requests", 20)
        for name in ("first", "second", "check", "final"):
            rights = ["work:create", "work:claim", "work:submit"] if name in ("first", "second") else ["work:review"]
            self.devices[name], self.tokens[name], _ = pair(store, store.create_invitation(
                agent_id=name, member_id=name, device_id="device-" + name, permissions=["work:read", *rights],
            ))
            self.online(name)

    def online(self, name):
        self.store.publish_session(self.tokens[name], name, CAPABILITIES)

    def offer(self, name, model="primary", capacity=1):
        now = self.clock()
        local = profile(now, pool=model, agents=[name], models=[model], share=capacity, unit="requests",
                        expires_at_ms=now+60000, reset_at_ms=now+60000)
        return budgets.device_action(self.store, self.devices[name], "offer",
                                     budgets.contribution(local, now) | {"installation_id": self.installation})

    def order(self, workers=WORKERS, reviewers=None):
        policy = {"workers": workers, "reviewers": [REVIEW] if reviewers is None else reviewers, "input_sha256": DIGEST}
        self.oid = self.store.create_work_order(
            self.tokens["first"], title="Fixture", payload={"resource_policy": policy},
        ).body["work_order"]["work_order_id"]

    def status(self, name):
        return self.store.get_work_order(self.tokens[name], self.oid)["resource_status"]

    def claim(self, name, v=1):
        self.store.claim_work_order(self.tokens[name], self.oid, expected_version=v, lease_seconds=5)

    def use(self, name):
        req = self.status(name)["request"] | {"operation_id": name}
        grant = budgets.reserve(self.store, self.tokens[name], req)
        assert grant["actor_id"] == name and self.clock() < grant["expires_at_ms"]
        assert budgets.reserve(self.store, self.tokens[name], req)["replayed"]
        assert self.status(name)["reason"] == "UNRECONCILED_OPERATION"
        with pytest.raises(ConflictError):
            budgets.reserve(self.store, self.tokens[name], req | {"operation_id": "try-another"})
        budgets.device_action(self.store, self.devices[name], "settle", {
            "operation_id": name, "installation_id": self.installation, "actual": 1,
        })
        return req

    def submit(self, name, version=2, fence=1, reviewer="final"):
        return self.store.submit_work_order(
            self.tokens[name], self.oid, expected_version=version, fence_token=fence, artifact_ref="local/report",
            artifact_sha256=DIGEST, test_evidence={"operation_id": name}, reviewer_actor_id=reviewer,
        )

    def review(self, name, version, verdict="APPROVE"):
        return self.store.review_work_order(
            self.tokens[name], self.oid, expected_version=version, submission_revision=1,
            artifact_sha256=DIGEST, verdict=verdict, idempotency_key="vote-" + name,
        ).body


@pytest.fixture
def pilot(tmp_path):
    clock = FakeClock()
    with SqliteStore(tmp_path / "authority.db", clock_fn=clock) as store:
        yield Pilot(store, clock)


def test_explicit_fallback_rechecked_at_claim_and_reservation(pilot):
    p = pilot
    p.offer("first", capacity=0)
    p.offer("first", "alternate")
    p.offer("second")
    p.order(workers=[WORKERS[0]])
    assert p.status("first")["reason"] == "CONTRIBUTION_EXHAUSTED"
    assert p.status("first")["retry_at_ms"] == p.clock() + 60000
    with pytest.raises(ConflictError):
        p.claim("second")
    p.order(workers=[WORKERS[0], route("first", "alternate"), WORKERS[1]])
    assert p.status("first")["model"] == "alternate"
    p.claim("first")
    assert "request" not in p.status("second")
    req = p.status("first")["request"] | {"operation_id": "test"}
    with pytest.raises(ConflictError):
        budgets.reserve(p.store, p.tokens["first"], req | {"input_sha256": "c" * 64})
    p.store.withdraw_session(p.tokens["first"], "first")
    with pytest.raises(ConflictError):
        budgets.reserve(p.store, p.tokens["first"], req)
    p.clock.advance(5000)
    p.claim("second", 2)
    assert p.status("second")["request"]["fence_token"] == 2


def test_checkpoint_transfer_and_mandatory_votes(pilot, tmp_path):
    p = pilot
    p.offer("first")
    p.offer("second")
    p.offer("check", "peer")
    p.offer("final", "independent")
    p.order(reviewers=[route("check", "peer"), REVIEW])
    p.claim("first")
    original = p.use("first")
    (tmp_path/"input").write_bytes(CONTENT)
    progress = dict.fromkeys(("objective", "criteria", "stage", "procedure", "completed", "next_action", "review_stop"), "Verify")
    progress["effects"] = [{"reference": "first", "status": "unknown"}]

    def checkpoint():
        p.store.publish_checkpoint(p.tokens["first"], p.oid, expected_version=2, fence_token=1,
                                   manifest=build_manifest(tmp_path, "input", [], progress),
                                   successor_actor_id="second", reviewer_actor_id="final", idempotency_key="cp")

    with pytest.raises(ConflictError, match="uncertain"):
        checkpoint()
    progress["effects"][0]["status"] = "completed"
    checkpoint()
    assert p.status("second")["reason"] == "LEASE_ACTIVE"
    p.clock.advance(5000)
    assert p.status("second")["checkpoint_version"] == 3
    p.claim("second", 3)
    with pytest.raises(ConflictError):
        budgets.reserve(p.store, p.tokens["first"], original)
    with pytest.raises(ConflictError):
        p.submit("second", 4, 2)
    p.use("second")
    with pytest.raises(AuthorizationError):
        p.submit("second", 4, 2, None)
    p.store.withdraw_session(p.tokens["final"], "final")
    p.submit("second", 4, 2)
    with pytest.raises(AuthorizationError):
        p.review("final", 5)
    p.use("check")
    assert p.review("check", 5)["work_order"]["status"] == "SUBMITTED"
    assert p.review("check", 5)["work_order"]["version"] == 6
    assert not p.store.list_inbox(p.tokens["second"])["messages"]
    status = p.status("first")
    assert status["reason"] == "OFFLINE" and status["approved"] == 1 and status["required"] == 2
    with pytest.raises(ConflictError):
        p.review("final", 6)
    p.online("final")
    assert p.status("final")["model"] == "independent"
    p.use("final")
    assert p.review("final", 6)["work_order"]["status"] == "APPROVED"
    detail = p.store.get_work_order(p.tokens["second"], p.oid)
    assert [r["reviewer_actor_id"] for r in detail["reviews"]] == ["check", "final"]
    assert len(p.store.list_inbox(p.tokens["second"])["messages"]) == 1
    assert budgets.configure(p.store, "requests", 20)["used"] == 4


def test_reviewer_quota_and_independence(pilot):
    p = pilot
    for reviewers in ([], [route("final", "primary")], [route("first", "alternate")], [REVIEW, REVIEW]):
        with pytest.raises(ValidationError):
            p.order(reviewers=reviewers)
    p.offer("first")
    p.offer("final", "wrong-model")
    p.order()
    p.claim("first")
    p.use("first")
    p.submit("first")
    assert p.status("final")["reason"] == "NO_OFFER"
    p.offer("final", "independent", 0)
    status = p.status("second")
    assert status["reason"] == "CONTRIBUTION_EXHAUSTED"
    assert status["retry_at_ms"] == p.clock() + 60000
    with pytest.raises(ConflictError):
        p.review("final", 3)
    p.clock.advance(60000)
    assert p.status("final")["reason"] == "NO_OFFER"
    p.offer("final", "independent")
    p.use("final")
    assert p.review("final", 3, "REQUEST_CHANGES")["work_order"]["status"] == "CHANGES_REQUESTED"


def test_real_cli_resumes_unsettled_local_receipt(tmp_path):
    with SqliteStore(tmp_path / "db") as store, create_server(store, host="127.0.0.1", port=0, quiet=True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            p = Pilot(store, lambda: int(time.time() * 1000))
            p.offer("first")
            p.order()
            p.claim("first")
            path, receipts = tmp_path / "input", tmp_path / "receipts"
            path.write_bytes(CONTENT)
            args = ["budget-execute", p.oid, "--file", str(path), "--receipts", str(receipts), "--operation-id", "cli"]
            env = {"SWARMARIUM_URL": server.base_url, "SWARMARIUM_TOKEN": p.tokens["first"]}
            result = run_cli_json(args, env=env)[1]
            assert result["result"]["sha256"] == DIGEST
            path.unlink()
            assert run_cli_json(args, env=env)[1] == result | {"replayed": True}
            assert budgets.configure(store, "requests", 20)["reserved"] == 1
        finally:
            server.shutdown()
            thread.join(5)


def test_grant_revoked_before_submission_visible_and_cannot_retarget(pilot):
    p = pilot
    p.order()
    p.offer("first")
    p.claim("first")
    p.use("first")
    p.store.revoke_access(agent_id="final")
    assert p.status("first")["reason"] == "GRANT_UNAVAILABLE"
    with pytest.raises(AuthorizationError):
        p.submit("first", reviewer="check")


def test_one_operation_per_stage_across_expired_claim(pilot):
    p = pilot
    p.offer("first", capacity=5)
    p.offer("second")
    p.order()
    p.claim("first")
    request = p.use("first")
    p.clock.advance(5000)
    with pytest.raises(ConflictError):
        p.claim("second", 2)
    p.claim("first", 2)
    with pytest.raises(ConflictError):
        budgets.reserve(p.store, p.tokens["first"], request | {
            "operation_id": "alias", "expected_version": 3, "fence_token": 2,
        })
    p.submit("first", 3, 2)
    assert p.status("first")["state"] == "deferred"
