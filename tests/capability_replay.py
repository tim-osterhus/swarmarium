"""Synthetic records only. The authority, creator HTTP and reservations are real code."""

import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swarmarium import (
    budgets,
    capability,
    local_worker,
    orchestration,
    standing,
    supervised,
    t3,
)
from swarmarium import capability_proof as proof
from swarmarium.models import canonical_json, hash_request
from tests.activation_replay import Lab
from tests.policy_replay import generic, scope

URLS = ["https://east.example.invalid/notice", "https://west.example.invalid/record"]
QUESTION = "Compare the fictional park opening dates."
NOTICES = ["The east park’s opening is May 4.", "The west park opens on May 9."]


def profile(interactive=True):
    return proof.profile(URLS, interactive=interactive, max_bytes=2048, simulation=True)


def route(d, role="builder"):
    workspace = d.workspace if role == "builder" else d.workspace.parent / role
    return proof.candidate(
        d.store,
        builder=role,
        workspace=workspace,
        host="test-" + role,
        version="1",
        config_sha256=hash_request(["fixture", role]),
    )


def advertise(d, worker, spec, *, budget=True):
    name = worker["builder"]
    profile = {
        "harness": "codex",
        "version": worker["version"],
        "os": "synthetic",
        "delivery": "pull",
        "ram_mib": 1024,
        "tools": spec["required"],
        "simulators": ["offline"],
        "data": [],
        "checks": ["standing-1", hash_request(spec)],
    }
    d.store.publish_session(d.tokens[name], worker["workspace"], profile)
    if budget:
        budgets.device_action(
            d.store,
            d.devices[name],
            "offer",
            dict(
                d.window,
                pool=worker["workspace"],
                unit="requests",
                agents=[name],
                capacity=1,
                models=[t3.MODEL],
                parallel=1,
                expires_at_ms=d.until,
            ),
        )
    return profile


def records(spec, binding, stamp, prefix):
    events = []
    for i, url in enumerate(spec["urls"]):
        browser = i and proof.BROWSER in spec["required"]
        pub = f"2023-01-0{i + 1}"
        events.append(
            {
                "id": f"{prefix}-{i}",
                "url": url,
                "published": pub,
                "retrieved_ms": stamp,
                "quote": NOTICES[i],
                "binding": binding,
                "primary": True,
                "mode": "simulation",
                "outcome": "read",
                "tool": proof.BROWSER if browser else proof.SEARCH,
                "operation": "inspect_public_record" if browser else "search",
                "source_sha256": hash_request([url, pub, NOTICES[i]]),
            }
        )
    return events


def observation(d, worker, spec, revision=1, ttl=60000):
    now = d.store._now_ms()
    return {
        "route": worker,
        "profile_sha256": hash_request(spec),
        "model": t3.MODEL,
        "effort": "medium",
        "provider": "codex",
        "settings": spec["permissions"],
        "tools": spec["required"],
        "approval_pending": False,
        "mode": "simulation",
        "revision": revision,
        "observed_ms": now,
        "expires_ms": now + ttl,
        "events": records(spec, hash_request([worker, hash_request(spec), revision]), now, "probe"),
    }


def qualify(d, worker, spec, *, pin=None, revision=1, ttl=60000, opt_in=True):
    obs = observation(d, worker, spec, revision, ttl)
    key = proof.observe(d.store, d.devices["dispatcher"], worker=worker, spec=spec, observation=obs)
    if opt_in:
        proof.consent(
            d.store,
            d.devices[worker["builder"]],
            proof_sha256=key,
            policy_revision=1,
            input_sha256=pin or supervised._sha(QUESTION),
        )
    return key


def install(d, workers, spec, *, creator=None, selection=None):
    content = selection["input_sha256"] if selection else supervised._sha(QUESTION)
    return standing.install(
        d.store,
        d.devices["dispatcher"],
        project_id="sandbox",
        expected_revision=0,
        creator_grant_id=(creator or d.creator)["grant_id"],
        workspace=d.workspace,
        task=proof.TASK,
        max_input_bytes=4096 if selection else 256,
        max_requests=1,
        expires_at_ms=d.until,
        selection=selection,
        capability_plan={"profile": spec, "candidates": workers, "input_sha256": content},
    )


def report(events):
    return canonical_json(
        {
            "mode": "simulation",
            "summary": "East opens five days earlier.",
            "limitations": "Two fictional records only. No live search or browsing.",
            "citations": [
                {k: event[k] for k in ("tool", "url", "published", "retrieved_ms", "quote")}
                for event in events
            ],
        }
    )


class OfflineWorker(local_worker.LocalWorker):
    """No network, arbitrary tool callback or inference. Fixtures stand in for native observations."""

    research_fixture = True

    def execute(self, store, lid):
        self._start(store, lid)
        row = self._target(store, lid)
        oid = row["request"]["work_order_id"]
        task = self._call(store, "get_work_order", work_order_id=oid)["work_order"]
        assert task["profile"] == row["supervised"]["capability"]
        for i in range(task["profile"]["operations"]):
            capability.begin_read(store, self._device, lid, self._attempt, **proof.step(task["profile"], i))
        events = records(task["profile"], proof.operation_binding(row), store._now_ms(), "result")
        capability.record_trace(store, self._device, lid, self._attempt, events)
        self.answer = report(events)
        receipt = submit(self, store, lid, self.answer)
        self._token = None
        return receipt


def submit(worker, store, lid, text):
    row = worker._target(store, lid)
    return worker._call(
        store,
        "submit_work_order",
        work_order_id=row["request"]["work_order_id"],
        expected_version=row["version"],
        fence_token=row["fence_token"],
        artifact_ref="inline:capability-report",
        artifact_sha256=supervised._sha(text),
        test_evidence={"text": text, "digest": row["choice"]["pin"]},
        idempotency_key=worker._attempt,
    )


def replay(interactive):
    with Lab(False) as d:
        creator, client, selected, sibling = generic(d)
        selected.pop("sources")
        target = {"work_order_id": selected["work_order_id"]}
        original = client.scoped_call("work_status", target)
        worker = route(d)
        spec = profile(interactive)
        advertise(d, worker, spec)
        qualify(d, worker, spec, pin=selected["input_sha256"])
        rule = install(d, [worker], spec, creator=creator, selection=selected)
        lid = rule["launch_id"]
        runner = OfflineWorker(d.devices["builder"], d.workspace)
        assert runner.poll(d.store, launch_id=lid) == "closed"
        before = client.scoped_call("work_status", target)
        assert before["evidence"] is None and before["review_state"] == "PENDING"
        d.want = runner.answer
        d.review(original)
        final = client.scoped_call("work_status", target)
        assert final["review_state"] == "APPROVED" and final["work_order_id"] == original["work_order_id"]
        assert final["evidence"]["text"].encode() == runner.answer.encode()
        assert final["evidence"]["sha256"] == supervised._sha(runner.answer)
        assert client.scoped_call("work_status", {"work_order_id": sibling["work_order_id"]}) == sibling
        other = orchestration.issue_orchestrator(d.store, "creator")
        redacted = orchestration.scoped_call(d.store, other["token"], "work_status", target)
        assert "evidence" not in redacted and "capability" not in redacted
        assert client.scoped_call("me", {}) == creator["me"]
        assert local_worker.reconcile(d.store, lid) == "closed"
        events = supervised.read_dispatcher(
            d.store, d.devices["dispatcher"], "list_activity", **scope(original)
        )
        assert [e["units"] for e in events["events"] if e["kind"] == "settled"] == [1]
        for grant in (creator, other):
            orchestration.revoke_grant(d.store, grant["grant_id"])
        d.store.withdraw_session(d.tokens["builder"], d.window["pool"])
        budgets.device_action(d.store, d.devices["builder"], "withdraw", d.window)
        cleanup = d.cleanup()
        assert cleanup == {
            "active_devices": 0,
            "active_grants": 0,
            "reservations": 0,
            "settlements": 1,
            "sessions": 0,
        }
        return {
            "mode": "simulation",
            "original": original,
            "before_review": before,
            "result": final,
            "activity": events["events"],
            "cleanup": cleanup,
        }


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    print(json.dumps([replay(False), replay(True)]))
