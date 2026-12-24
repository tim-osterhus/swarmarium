"""Disposable creator adapter and authority. No external clients or tool invocation."""

import asyncio
from secrets import token_urlsafe
from unittest.mock import patch

import pytest
from swarmarium import creator_access as access, orchestration, supervised
from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.mcp_server import _ScopedProfile, _create_server
from swarmarium.models import SwarmariumError, hash_request
from swarmarium.store import SqliteStore
from tests.activation_replay import Lab
from tests.capability_replay import OfflineWorker, advertise, install, profile, qualify, route
from tests.policy_replay import generic, scope


def bind(d, g, s, **options):
    return access.enable(
        d.store,
        grant_id=g["grant_id"],
        work_order_id=s["work_order_id"],
        expected_version=s["version"],
        input_sha256=s["input_sha256"],
        **options,
    )


def adapter(c, g):
    return _ScopedProfile(
        c, "orchestrator", {k: g["me"][k] for k in ("installation_id", "project_id", "actor_id")}
    )


def coordinates(g, target, n=1):
    return dict(target, grant_id=g["grant_id"], expected_generation=n)


def legacy(d):
    g = orchestration.issue_orchestrator(d.store, "creator", allow_launch=True)
    c = SwarmariumClient(d.url, g["token"])
    fields = dict(title="Open file", description="Unassigned item")
    with patch("swarmarium.research.record_origin", return_value=None):
        original = c.scoped_call("create_work_order", dict(fields, idempotency_key="receipt"))
    return g, c, dict(original, input_sha256=hash_request(dict(fields, payload={})))


def test_untouched_legacy_receipt_and_mcp():
    pytest.importorskip("mcp")
    with Lab(False) as d:
        g, c, selected = legacy(d)
        t = dict(work_order_id=selected["work_order_id"])
        old = adapter(c, g)
        status = old.call("work_status", t)
        for wrong in (
            {},
            {"legacy_creation_key": "receipt"},
            {"legacy_grant_verified": True, "legacy_creation_key": "other"},
        ):
            with pytest.raises(SwarmariumError):
                bind(d, g, selected, **wrong)
        receipt = bind(d, g, selected, legacy_creation_key="receipt", legacy_grant_verified=True)
        assert receipt["generation"] == 1 and receipt["origin"] == "operator-attested"
        with pytest.raises(SwarmariumAPIError):
            old.verify()
        a = adapter(c, g)
        assert a.tools == set(g["me"]["tools"]) | set(access.READS)
        assert a.initial["read_order_id"] == t["work_order_id"] and a.initial["read_generation"] == 1
        for bad in ({"read_generation": True}, {"read_order_id": ""}, {"tools": list(a.tools)[:-1]}):
            with (
                patch.object(c, "scoped_call", return_value=a.initial | bad),
                pytest.raises(SwarmariumAPIError),
            ):
                adapter(c, g)
        server = _create_server(c, scoped=a)

        async def check():
            assert {tool.name for tool in await server.list_tools()} == a.tools
            snap = await server.call_tool("project_snapshot", t)
            assert snap["coverage"]["present"] == ["order"] and snap["evidence_ref"] is None
            assert "authorization" not in snap and snap["reason"] == "NOT_DISPATCHED"
            activity = await server.call_tool("list_activity", dict(t, since=None))
            assert len(activity["events"]) == 1 and activity["events"][0]["kind"] == "created"
            assert activity["events"][0]["input_sha256"] == selected["input_sha256"]
            assert (await server.call_tool("get_briefing", dict(t, since=activity["cutoff"])))[
                "changes"
            ] == []
            attention = await server.call_tool("get_attention", dict(t, reference=snap["attention"]))
            assert attention["kind"] == "fyi" and attention["options"] == []
            assert (await server.call_tool("list_attention", t))["items"] == [attention]
            assert (await server.call_tool("work_status", t)) == status
            with pytest.raises(SwarmariumAPIError):
                a.call("get_evidence", dict(t, reference=snap["attention"]))

        asyncio.run(check())
        with d.store._transaction() as conn:
            assert not conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name IN ('scoped_order_origin','launches')"
            ).fetchone()
            assert conn.execute("SELECT version,status FROM work_orders").fetchall() == [(1, "OPEN")]


def test_no_secondary_or_cross_order_and_current_parent_only():
    with Lab(False) as d:
        g, c, s, sibling = generic(d)
        t = dict(work_order_id=s["work_order_id"])
        other = orchestration.issue_orchestrator(d.store, "creator")
        for wrong, pin in ((other, s), (g, dict(s, input_sha256="0" * 64)), (g, dict(s, version=2))):
            with pytest.raises(SwarmariumError):
                bind(d, wrong, pin)
        bind(d, g, s)
        for op in (*access.READS, "work_status"):
            with pytest.raises(SwarmariumAPIError):
                SwarmariumClient(d.url, other["token"]).scoped_call(op, t)
        for bad in [
            dict(work_order_id=sibling["work_order_id"]),
            {},
            dict(t, grant_id=g["grant_id"]),
            dict(t, limit=1),
        ]:
            with pytest.raises(SwarmariumAPIError):
                c.scoped_call("project_snapshot", bad)
        previous = c.scoped_call("project_snapshot", t)
        d.store.renew_agent(
            d.devices["creator"], installation_id=d.installation, agent_token=token_urlsafe(32)
        )
        with pytest.raises(SwarmariumAPIError):
            c.scoped_call("project_snapshot", t)
        new = orchestration.issue_orchestrator(d.store, "creator")
        renewed = SwarmariumClient(d.url, new["token"])
        with pytest.raises(SwarmariumAPIError):
            renewed.scoped_call("work_status", t)
        wrong = orchestration.issue_orchestrator(d.store, "creator", allow_launch=True)
        for bad, n in ((wrong, 1), (new, 2)):
            with pytest.raises(SwarmariumError):
                access.rotate(d.store, **coordinates(g, t, n), replacement_grant_id=bad["grant_id"])
        with SqliteStore(d.db) as store:
            access.rotate(store, **coordinates(g, t), replacement_grant_id=new["grant_id"])
        a = adapter(renewed, new)
        assert a.initial["read_generation"] == 2
        assert a.call("project_snapshot", t)["attention"] != previous["attention"]
        with pytest.raises(SwarmariumAPIError):
            a.call("get_attention", dict(t, reference=previous["attention"]))
        orchestration.revoke_grant(d.store, new["grant_id"])
        with pytest.raises(SwarmariumAPIError):
            a.call("work_status", t)
        with pytest.raises(SwarmariumError):
            access.rotate(
                d.store,
                **coordinates(new, t, 2),
                replacement_grant_id=orchestration.issue_orchestrator(d.store, "creator")["grant_id"],
            )


def test_selected_exact_bytes_review_renewal_and_withdrawal():
    with Lab(False) as d:
        g, c, s, _ = generic(d)
        s.pop("sources")
        t = dict(work_order_id=s["work_order_id"])
        bind(d, g, s)
        worker, spec = route(d), profile()
        advertise(d, worker, spec)
        qualify(d, worker, spec, pin=s["input_sha256"])
        lid = install(d, [worker], spec, creator=g, selection=s)["launch_id"]
        a = adapter(c, g)
        new = orchestration.issue_orchestrator(d.store, "creator")
        with pytest.raises(SwarmariumError):
            access.rotate(d.store, **coordinates(g, t), replacement_grant_id=new["grant_id"])
        runner = OfflineWorker(d.devices["builder"], d.workspace)
        assert runner.poll(d.store, launch_id=lid) == "closed"
        assert a.call("work_status", t)["evidence"] is None
        snap = a.call("project_snapshot", t)
        assert snap["evidence_ref"] is None
        with pytest.raises(SwarmariumAPIError):
            a.call("get_evidence", dict(t, reference=snap["attention"]))
        d.want = runner.answer
        d.review(t)
        current = a.call("project_snapshot", t)
        assert (
            current["cutoff"]
            == supervised.read_dispatcher(
                d.store, d.devices["dispatcher"], "project_snapshot", **scope(t)
            )["cutoff"]
        )
        ref = current["evidence_ref"]
        approved = a.call("work_status", t)["evidence"]
        assert a.call("get_evidence", dict(t, reference=ref))["evidence"] == approved
        assert approved["text"].encode() == runner.answer.encode()
        for bad in (dict(ref, sha256="f" * 64), dict(ref, submission_revision=True), snap["attention"]):
            with pytest.raises(SwarmariumAPIError):
                a.call("get_evidence", dict(t, reference=bad))
        access.rotate(d.store, **coordinates(g, t), replacement_grant_id=new["grant_id"])
        orchestration.revoke_grant(d.store, g["grant_id"])
        renewed = SwarmariumClient(d.url, new["token"])
        with pytest.raises(SwarmariumAPIError):
            renewed.scoped_call("get_evidence", dict(t, reference=ref))
        assert renewed.scoped_call("work_status", t)["evidence"] == approved
        fresh = renewed.scoped_call("project_snapshot", t)["evidence_ref"]
        assert renewed.scoped_call("get_evidence", dict(t, reference=fresh))["evidence"] == approved
        access.withdraw(d.store, **coordinates(new, t, 2))
        for op, data in (("work_status", t), ("get_evidence", dict(t, reference=fresh))):
            with pytest.raises(SwarmariumAPIError):
                renewed.scoped_call(op, data)
        with pytest.raises(SwarmariumError):
            bind(d, g, s)


def test_expiry_while_open_and_stale_input():
    with Lab(False) as d:
        g, c, s, _ = generic(d)
        t = dict(work_order_id=s["work_order_id"])
        bind(d, g, s)
        with patch.object(d.store, "_now_ms", return_value=g["expires_at_ms"]):
            with pytest.raises(SwarmariumAPIError) as exc:
                c.scoped_call("project_snapshot", t)
            assert exc.value.code == "UNAUTHORIZED"
        with d.store._transaction(write=True) as conn:
            conn.execute(
                "UPDATE work_orders SET title='changed' WHERE work_order_id=?", tuple(t.values())
            )
        for op in ("project_snapshot", "work_status"):
            with pytest.raises(SwarmariumAPIError) as exc:
                c.scoped_call(op, t)
            assert exc.value.code == "STALE_INPUT"


def test_upgrade_two_exact_bindings_and_independent_withdrawal():
    with Lab(False) as d:
        g, c, first, later = generic(d)
        target = {"work_order_id": first["work_order_id"]}
        second = {"work_order_id": later["work_order_id"]}
        third = c.scoped_call("create_work_order", {"title": "Tail", "idempotency_key": "tail"})
        bind(d, g, first)
        # Recreate the previous on-disk index to exercise the owner-initiated migration.
        with d.store._transaction(write=True) as conn:
            conn.execute("ALTER TABLE creator_lineage RENAME TO current_schema")
            conn.execute("""CREATE TABLE creator_lineage (
                grant_id TEXT PRIMARY KEY REFERENCES scoped_grants, oid TEXT NOT NULL REFERENCES work_orders,
                generation INTEGER NOT NULL, UNIQUE(oid,generation))""")
            conn.execute("INSERT INTO creator_lineage SELECT * FROM current_schema")
            conn.execute("DROP TABLE current_schema")
        old = adapter(c, g)
        assert old.call("project_snapshot", target)["work_order_id"] == target["work_order_id"]
        pin = hash_request(dict(title="Other assignment", description="Unrelated tail", payload={}))
        bind(d, g, dict(second, version=1, input_sha256=pin))
        with pytest.raises(SwarmariumAPIError):
            old.verify()
        both = adapter(c, g)
        assert {o["work_order_id"] for o in both.initial["read_orders"]} == {
            target["work_order_id"],
            second["work_order_id"],
        }
        with pytest.raises(SwarmariumAPIError):
            both.call("project_snapshot", dict(work_order_id=third["work_order_id"]))
        for invalid in [
            [dict(target, generation=1)] * 2,
            [dict(target, generation=True), dict(second, generation=1)],
        ]:
            with patch.object(c, "scoped_call", return_value=dict(both.initial, read_orders=invalid)):
                with pytest.raises(SwarmariumAPIError):
                    adapter(c, g)
        fresh = orchestration.issue_orchestrator(d.store, "creator")
        fresh_client = SwarmariumClient(d.url, fresh["token"])
        for item in (target, second):
            access.rotate(d.store, **coordinates(g, item), replacement_grant_id=fresh["grant_id"])
            with pytest.raises(SwarmariumAPIError):
                c.scoped_call("project_snapshot", item)
        assert len(adapter(fresh_client, fresh).initial["read_orders"]) == 2
        access.withdraw(d.store, **coordinates(fresh, target, 2))
        remaining = adapter(fresh_client, fresh)
        assert remaining.initial["read_order_id"] == second["work_order_id"]
        assert remaining.call("project_snapshot", second)["scope"] == "single_order"
        with pytest.raises(SwarmariumAPIError):
            remaining.call("project_snapshot", target)
        with d.store._transaction() as conn:
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            assert conn.execute("SELECT count(*) FROM creator_lineage").fetchone() == (4,)
