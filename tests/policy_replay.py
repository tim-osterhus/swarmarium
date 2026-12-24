"""Offline only. Two supervised orders and an isolated, previously created generic research order."""

import json
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swarmarium import budgets, orchestration, research, standing, supervised
from swarmarium.client import SwarmariumClient
from swarmarium.models import canonical_json, hash_request
from tests.activation_replay import Lab


def install(d, **changes):
    settings = {
        "project_id": "sandbox",
        "expected_revision": 0,
        "creator_grant_id": d.creator["grant_id"],
        "workspace": d.workspace,
        "task": supervised.RESULT,
        "max_input_bytes": 12,
        "max_requests": 2,
        "expires_at_ms": d.until,
        "parallel": 1,
    }
    device = changes.pop("key", d.devices["dispatcher"])
    return standing.install(d.store, device, **(settings | changes))


def scope(request):
    return {"project_id": "sandbox", "work_order_id": request["work_order_id"]}


def read(d, r, op="get_briefing", **options):
    return d.client.scoped_call("supervised_read", dict(scope(r), operation=op, options=options))


def parity(d, r):
    brief = read(d, r)
    ref = brief["attention"]
    item = read(d, r, "get_attention", reference=ref)
    assert read(d, r, "list_attention")["items"] == [item]
    assert (
        item["authorization"] == brief["authorization"] == read(d, r, "project_snapshot")["authorization"]
    )
    dispatcher = supervised.read_dispatcher(
        d.store, d.devices["dispatcher"], "get_attention", reference=ref, **scope(r)
    )
    assert dispatcher["authorization"] == brief["authorization"]
    assert set(brief["authorization"]) == {
        "mode",
        "decision",
        "reason",
        "next",
        "policy_revision",
        "order_version",
        "input_sha256",
        "policy_state",
    }
    return brief


def until_closed(d, r):
    stop = time.monotonic() + 15
    while time.monotonic() < stop:
        result = d.client.scoped_call("supervised_outcome", scope(r))
        if result["launch_state"] == "closed":
            return
        time.sleep(0.15)
    raise AssertionError("automatic pickup did not complete")


def two_orders(installed=False):
    with Lab(False, installed=installed) as d:
        budgets.configure(d.store, "requests", 2)
        d.units = 2
        before = d.intake("before")
        assert parity(d, before)["authorization"]["reason"] == "NO_POLICY"
        rule = install(d)
        missing = d.intake("no-offer")
        assert parity(d, missing)["authorization"]["reason"] == "SESSION_UNAVAILABLE"
        worker = d.start("--policy-revision", "1", "--max-orders", "2")
        d.input = "beyond the limit"
        off = d.intake("off")
        records = []
        for key in ("batch 41", "batch 42"):
            d.input, d.want = key, key.upper()
            r = d.intake(key.replace(" ", "-"))
            assert r == d.intake(key.replace(" ", "-"))
            until_closed(d, r)
            assert parity(d, r)["waiting_on"] == "reviewer"
            d.review(r)
            brief = parity(d, r)
            evidence = read(d, r, "get_evidence", reference=brief["evidence_ref"])["evidence"]
            events = read(d, r, "list_activity")["events"]
            assert [e["units"] for e in events if e["kind"] == "settled"] == [1]
            assert [e["policy_revision"] for e in events if e["kind"] == "approved"] == [1]
            assert evidence["text"] == key.upper()
            records.append({"request": r, "brief": brief, "events": events, "evidence": evidence})
        d.finish(worker)
        exception = parity(d, off)
        assert exception["waiting_on"] == "dispatcher" and exception["reason"] == "INPUT_OUT_OF_SCOPE"
        assert parity(d, missing)["authorization"]["reason"] == "SESSION_UNAVAILABLE"
        assert not orchestration.inspect_launch(d.store, before["launch_id"])["attempt_id"]
        exhausted = d.intake("exception")
        assert parity(d, exhausted)["authorization"]["reason"] == "POLICY_EXHAUSTED"
        d.finish(d.start("--policy-revision", "1", "--max-orders", "2", launched=False))
        cleanup = d.cleanup()
        assert cleanup == {
            "active_devices": 0,
            "active_grants": 0,
            "reservations": 0,
            "settlements": 2,
            "sessions": 0,
        }
        return {"rule": rule, "orders": records, "exception": exception, "cleanup": cleanup}


def generic(d):
    creator = orchestration.issue_orchestrator(d.store, "creator")
    client = SwarmariumClient(d.url, creator["token"])
    fields = {"title": "Compare opening dates", "description": "Which fictional park opens first?"}
    original = client.scoped_call("create_work_order", dict(fields, idempotency_key="question"))
    other = client.scoped_call(
        "create_work_order",
        {"title": "Other assignment", "description": "Unrelated tail", "idempotency_key": "keep"},
    )
    sources = [
        {
            "url": "https://parks.example.invalid/notice",
            "published": "2025-01-08",
            "captured_ms": d.store._now_ms(),
            "excerpt": "The east park’s opening date is May 4.",
        },
        {
            "url": "https://county.example.invalid/notice",
            "published": "2025-01-09",
            "captured_ms": d.store._now_ms(),
            "excerpt": "The west park opens on May 9.",
        },
    ]
    selection = {
        "work_order_id": original["work_order_id"],
        "version": original["version"],
        "input_sha256": hash_request(dict(fields, payload={})),
        "public_only": True,
        "sources": sources,
    }
    return creator, client, selection, other


def research_rule(d, creator, selection, **extra):
    return install(
        d,
        task=research.TASK,
        max_input_bytes=4096,
        creator_grant_id=creator["grant_id"],
        selection=selection,
        **extra,
    )


def report(selection):
    return canonical_json(
        {
            "summary": "The east park opens five days before the west park.",
            "limitations": "Two fictional notices only. Neither supplies an opening time.",
            "citations": [
                {"url": s["url"], "published": s["published"], "quote": s["excerpt"]}
                for s in selection["sources"]
            ],
        }
    )


def selected_order(installed=False):
    with Lab(True, installed=installed) as d:
        creator, client, selected, other = generic(d)
        oid = selected["work_order_id"]
        before = client.scoped_call("work_status", {"work_order_id": oid})
        assert "evidence" not in before and before["version"] == 1
        d.want = report(selected)

        def reply(payload):
            assert payload.startswith(research.PROMPT) and "fictional park" in payload
            assert all(
                k not in payload
                for k in [other["work_order_id"], "Unrelated tail", creator["token"], d.want]
            )
            return d.want

        d.sim.research_reply = reply
        worker = d.start("--policy-revision", "1", "--await-research")
        assert not d.sim.runs
        with d.store._transaction() as conn:
            assert standing.awaiting(conn, 1)
            ready_at = conn.execute("SELECT updated_at_ms FROM worker_sessions").fetchone()[0]
        rule = research_rule(d, creator, selected)
        with d.store._transaction() as conn:
            installed_at = standing._latest(conn)["installed_ms"]
            assert ready_at <= installed_at
        d.finish(worker)
        hidden = client.scoped_call("work_status", {"work_order_id": oid})
        assert hidden["evidence"] is None and hidden["review_state"] == "PENDING"
        with d.store._transaction() as conn:
            assert conn.execute("SELECT count(*) FROM work_orders").fetchone()[0] == 2
            row = supervised._launch(conn, oid)
        assert row["standing_revision"] == 1 and row["actual"] == 2
        assert row["t3_pickup"]["run"] != row["t3_submit"]["run"]
        d.review(before)
        result = client.scoped_call("work_status", {"work_order_id": oid})
        assert result["evidence"]["text"] == d.want and result["review_state"] == "APPROVED"
        assert result["work_order_id"] == oid and result["version"] == 4
        assert client.scoped_call("work_status", {"work_order_id": other["work_order_id"]}) == other
        second = orchestration.issue_orchestrator(d.store, "creator")
        same_actor = SwarmariumClient(d.url, second["token"])
        assert "evidence" not in same_actor.scoped_call("work_status", {"work_order_id": oid})
        assert client.scoped_call("me", {}) == creator["me"]
        d.finish(d.start("--policy-revision", "1", "--await-research", launched=False))
        assert len(d.sim.runs) == 2
        activity = supervised.read_dispatcher(
            d.store, d.devices["dispatcher"], "list_activity", **scope(before)
        )
        brief = supervised.read_dispatcher(
            d.store, d.devices["dispatcher"], "get_briefing", **scope(before)
        )
        assert result["authorization"] == brief["authorization"]
        assert [e["units"] for e in activity["events"] if e["kind"] == "settled"] == [2]
        for grant in (creator, second):
            orchestration.revoke_grant(d.store, grant["grant_id"])
        cleanup = d.cleanup()
        assert cleanup == {
            "active_devices": 0,
            "active_grants": 0,
            "reservations": 0,
            "settlements": 1,
            "sessions": 0,
        }
        return {
            "rule": rule,
            "ready_ms": ready_at,
            "installed_ms": installed_at,
            "original": before,
            "before_review": hidden,
            "result": result,
            "events": activity["events"],
            "transport": "simulated-t3",
            "unchanged_generic_tools": creator["me"]["tools"],
            "cleanup": cleanup,
        }


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:] not in ([], ["--installed"]):
        raise SystemExit("Use normal Python with optional --installed")
    print(
        json.dumps(
            {"standing": two_orders(bool(sys.argv[1:])), "research": selected_order(bool(sys.argv[1:]))}
        )
    )
