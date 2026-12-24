"""Offline, ordered records. No live qualification is accepted."""

import json
from unittest.mock import patch

import pytest
from swarmarium import capability, capability_proof as proof, creator_access, supervised, t3
from swarmarium.models import SwarmariumError, canonical_json
from tests.activation_replay import Lab
from tests.capability_replay import OfflineWorker, advertise, install, qualify, route, submit
from tests.policy_replay import generic
from tests.test_supervised_activation import arm, snapshot


def registry(count=2, size=8192, simulation=True):
    host = "registry.example.invalid" if simulation else "registry.example.org"
    return proof.profile(
        [f"https://{host}/records/{i}" for i in range(count)],
        registry=True,
        interactive=True,
        simulation=simulation,
        max_bytes=size,
    )


def event(spec, binding, stamp, index, call_id, tag="result"):
    op = proof.step(spec, index)
    quote = f"Entry {index // 2} has a published date."
    body = f"{op['operation']} – {quote}\nEnd {index}\n"
    return dict(
        op,
        id=f"{tag}-{index}",
        binding=binding,
        retrieved_ms=stamp,
        primary=True,
        mode="simulation",
        outcome="read",
        call_id=call_id,
        text=body,
        bytes=len(body.encode()),
        source_sha256=supervised._sha(body),
        published="2023-01-01",
        quote=quote,
        truncated=False,
    )


def probe(spec, binding, stamp, prefix):
    return [event(spec, binding, stamp, i, f"probe-id-{i}", prefix) for i in range(spec["operations"])]


def report(records):
    return canonical_json(
        dict(
            mode="simulation",
            summary="A comparison of public records.",
            limitations="Simulated only.",
            citations=[
                {
                    k: r[k]
                    for k in ("tool", "url", "published", "retrieved_ms", "quote", "text", "source_sha256")
                }
                for r in records
            ],
        )
    )


def start(d, spec):
    g, c, s, _ = generic(d)
    s.pop("sources")
    t = dict(work_order_id=s["work_order_id"])
    creator_access.enable(
        d.store, **t, expected_version=1, input_sha256=s["input_sha256"], grant_id=g["grant_id"]
    )
    w = route(d)
    advertise(d, w, spec)
    with patch("tests.capability_replay.records", probe):
        qualify(d, w, spec, pin=s["input_sha256"])
    lid = install(d, [w], spec, creator=g, selection=s)["launch_id"]
    worker = OfflineWorker(d.devices["builder"], d.workspace)
    attempt = worker.claim(d.store, lid)
    worker.pickup(d.store, lid)
    worker._start(d.store, lid)
    row = worker._target(d.store, lid)
    assert worker._call(d.store, "get_work_order", **t)["work_order"]["profile"] == spec
    return c, t, worker, (d.store, worker._device, lid, attempt), proof.operation_binding(row)


def collect(args, spec, binding, negative=False):
    receipts = []
    for i in range(spec["operations"]):
        step = proof.step(spec, i)
        key = capability.begin_read(*args, **step)
        entry = event(spec, binding, args[0]._now_ms(), i, key)
        if negative and i == 0:
            with pytest.raises(SwarmariumError):
                capability.begin_read(*args, **proof.step(spec, 1))
            for fields in (
                dict(call_id="alien"),
                dict(url=spec["urls"][1]),
                dict(operation="post"),
                dict(bytes=1),
                dict(truncated=True),
                dict(text=entry["text"][:-1]),
                dict(quote="A fabricated citation."),
                dict(primary=False),
                dict(binding="stale"),
                dict(mode="cached"),
                dict(published="9999-01-01"),
                dict(id="probe-0"),
            ):
                with pytest.raises(SwarmariumError):
                    capability.finish_read(*args, entry | fields)
            with pytest.raises(SwarmariumError):
                capability.record_trace(*args, [entry])
        capability.finish_read(*args, entry)
        receipts.append(entry)
        if negative:
            with pytest.raises(SwarmariumError):
                capability.finish_read(*args, entry)
    return receipts


def test_complete_sequential_trace_and_exact_creator_artifact():
    spec = registry(4)
    with Lab(False) as d:
        c, t, w, args, binding = start(d, spec)
        with pytest.raises(SwarmariumError):
            capability.begin_read(*args, **dict(proof.step(spec, 0), url=spec["urls"][0] + "/extra"))
        records = collect(args, spec, binding, True)
        assert [r["tool"] for r in records] == [proof.SEARCH, proof.BROWSER] * 4
        assert [r["url"] for r in records] == [u for u in spec["urls"] for _ in range(2)]
        lid = args[2]
        for bad in (
            records[:-1],
            list(reversed(records)),
            [dict(records[0], text="clipped"), *records[1:]],
        ):
            with pytest.raises(SwarmariumError):
                submit(w, d.store, lid, report(bad))
        d.want = report(records)
        submit(w, d.store, lid, d.want)
        from swarmarium.local_worker import reconcile

        assert reconcile(d.store, lid) == "closed"
        assert c.scoped_call("work_status", t)["evidence"] is None
        d.review(t)
        snap = c.scoped_call("project_snapshot", t)
        assert snap["capability"]["demonstrated"] == ["simulation"]
        ev = c.scoped_call("get_evidence", dict(t, reference=snap["evidence_ref"]))["evidence"]
        assert ev["text"].encode() == d.want.encode() and ev == c.scoped_call("work_status", t)["evidence"]
        assert len(json.loads(ev["text"])["citations"]) == 8


def test_reject_entire_overflow():
    with Lab(False) as d:
        spec = registry(size=512)
        c, t, w, args, binding = start(d, spec)
        records = collect(args, spec, binding)
        with pytest.raises(SwarmariumError) as exc:
            submit(w, d.store, args[2], report(records))
        assert exc.value.code == "SUBMISSION_LIMIT"
        assert c.scoped_call("work_status", t)["revision"] in (None, 0)


def test_combined_selected_records_and_domains():
    urls = registry(6)["urls"] + ["https://another.invalid/path?q=情報"]
    spec = proof.profile(urls,registry=True,simulation=True,interactive=True,max_bytes=1_000_000)
    proof.validate_profile(spec)
    assert [proof.step(spec,i)["url"] for i in range(14)] == [u for u in urls for _ in range(2)]


def test_registry_cannot_widen_to_an_origin_or_claim_live():
    s = registry()
    for bad in (
        [s["urls"][0]] * 2,
        [s["urls"][0], "https://other@another.invalid/records/2"],
        [s["urls"][0], "file:///tmp/data"],
        [s["urls"][0], s["urls"][1] + "/*"],
    ):
        with pytest.raises(SwarmariumError):
            proof.profile(bad, registry=True, simulation=True, interactive=True, max_bytes=8192)
    with Lab(False) as d:
        spec = registry(simulation=False)
        g, c, s, _ = generic(d)
        s.pop("sources")
        worker = route(d)
        advertise(d, worker, spec)
        with patch("tests.capability_replay.records", probe), pytest.raises(SwarmariumError) as e:
            qualify(d, worker, spec, pin=s["input_sha256"])
        assert e.value.code == "LIVE_PROOF_REQUIRED"
        install(d, [worker], spec, creator=g, selection=s)
        status = c.scoped_call("work_status", dict(work_order_id=s["work_order_id"]))
        assert status["blocker_code"] == "LIVE_PROOF_REQUIRED" and not status["capability"]["demonstrated"]
        assert OfflineWorker(d.devices["builder"], d.workspace).poll(d.store) is None


@pytest.mark.parametrize("bad", ["attachment", "tool", "model"])
def test_unverified_supervised_pickup_never_releases_task(bad):
    with Lab() as d:
        original = d.sim.call

        def call(name, **fields):
            answer = original(name, **fields)
            if name == "t3_thread_read" and answer["items"]:
                if bad == "attachment":
                    answer["items"][0]["attachments"] = ["not-empty"]
                elif bad == "tool":
                    answer["items"][0]["type"] = "tool_call"
                else:
                    answer["recentRuns"][0].pop("executedModel", None)
            return answer

        with patch.object(d.sim, "call", call):
            proc, r = arm(d)
            d.finish(proc, "held", 1)
        row = snapshot(d, r)
        assert not row.get("t3_pickup") and len(row["t3_sends"]) == 1 and not row.get("submission")
