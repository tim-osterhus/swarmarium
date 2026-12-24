"""Local opt-in to read each exact original order. No remote maintenance operations."""

import json

from . import launch_authority as ledger, research, scoped_grants as grants
from .models import NotFoundError, ValidationError, hash_request, validate_strict_int

READS = (
    "project_snapshot",
    "get_briefing",
    "list_activity",
    "list_attention",
    "get_attention",
    "get_evidence",
)
_require = ledger._require


def _binding(conn, oid):
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='creator_reads'"
    ).fetchone():
        return None
    found = conn.execute("SELECT record FROM creator_reads WHERE oid=?", (oid,)).fetchone()
    return json.loads(found[0]) if found else None


def _save(conn, record):
    oid = record["work_order_id"]
    if record["active"]:
        conn.execute(
            "INSERT INTO creator_lineage VALUES (?,?,?)", (record["grant_id"], oid, record["generation"])
        )
    conn.execute(
        "INSERT INTO creator_reads VALUES (?,?) ON CONFLICT(oid) DO UPDATE SET record=excluded.record",
        (oid, json.dumps(record)),
    )
    return {k: record[k] for k in ("work_order_id", "grant_id", "origin", "generation", "active")}


def _identity(store, conn, actor, me):
    _require(
        me["profile"] == "orchestrator"
        and tuple(me["tools"]) in (grants.ORCHESTRATOR, grants.ORCHESTRATOR + grants.LAUNCH),
        "WRONG_CREATOR_GRANT",
    )
    store._require_permission(actor, "work:read")
    _, parent = grants._actor(store, conn, actor.actor_id)
    return [me[k] for k in ("installation_id", "project_id", "actor_id", "tools")] + [
        parent["device_id"],
        parent["member_id"],
    ]


def _selection(store, conn, wo):
    row = ledger.latest(conn, wo.work_order_id)
    if row and "selection" in row.get("supervised", {}):
        return row
    # Manual launches that ended without starting leave the order undispatched.
    _require(
        wo.status == "OPEN"
        and not wo.latest_submission_rev
        and ledger.startable(store, conn, wo.work_order_id)[0],
        "NOT_SELECTED",
    )
    return None


def _executable(store, conn, row):
    """Whether this launch could still run or return under its original creator grant."""
    if ledger._view(store, row)["state"] in ledger._FINAL or ledger._superseded(conn, row):
        return False
    if row["state"] not in {"held", "cancel_requested"}:
        return True
    grants_used = {row["execution_id"], row.get("supervised", {}).get("route", {}).get("peer_id")} - {None}
    return any(
        conn.execute("SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL", (g,)).fetchone()
        for g in grants_used
    )


def _ensure_lineage(conn):
    # Upgrade on explicit owner writes only. The surrounding transaction retains
    # every historical binding, including withdrawn and rotated generations.
    pk = [col[1] for col in conn.execute("PRAGMA table_info(creator_lineage)") if col[5]]
    if pk == ["grant_id"]:
        conn.execute("ALTER TABLE creator_lineage RENAME TO creator_lineage_single")
    conn.execute("""CREATE TABLE IF NOT EXISTS creator_lineage (
        grant_id TEXT NOT NULL REFERENCES scoped_grants, oid TEXT NOT NULL REFERENCES work_orders,
        generation INTEGER NOT NULL, PRIMARY KEY(grant_id,oid), UNIQUE(oid,generation))""")
    if pk == ["grant_id"]:
        conn.execute(
            "INSERT INTO creator_lineage SELECT grant_id,oid,generation FROM creator_lineage_single"
        )
        conn.execute("DROP TABLE creator_lineage_single")


def enable(
    store,
    *,
    grant_id,
    work_order_id,
    expected_version,
    input_sha256,
    legacy_creation_key=None,
    legacy_grant_verified=False,
):
    validate_strict_int(expected_version, "expected_version", min_value=1)
    with store._transaction(write=True) as conn:
        grants._enabled(store, conn)
        actor, me = grants._grant(store, conn, grant_id)
        identity = _identity(store, conn, actor, me)
        wo = grants._owned(store, conn, actor, work_order_id)
        _require(wo.created_by == actor.actor_id and wo.version == expected_version, "STALE_VERSION")
        _require(input_sha256 == hash_request(json.loads(research.order_input(wo))), "STALE_INPUT")
        _require(not _binding(conn, work_order_id), "ALREADY_BOUND")
        row = _selection(store, conn, wo)
        if row:
            selected = row["supervised"]["selection"]
            _require(
                row["grant_id"] == grant_id and selected["input_sha256"] == input_sha256,
                "WRONG_CREATOR_GRANT",
            )
            origin = selected["origin"]
            _require(origin in ("operator-attested", "recorded"), "ORIGIN_UNVERIFIED")
        else:
            research.selected_order(
                store,
                conn,
                actor,
                {
                    "work_order_id": work_order_id,
                    "version": expected_version,
                    "input_sha256": input_sha256,
                },
                ordinary=True,
            )
            origin = research._origin(
                store, conn, wo, grant_id, legacy_creation_key, legacy_grant_verified
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS creator_reads (oid TEXT PRIMARY KEY REFERENCES work_orders, record TEXT NOT NULL)"
        )
        _ensure_lineage(conn)
        return _save(
            conn,
            dict(
                work_order_id=work_order_id,
                identity=identity,
                input_sha256=input_sha256,
                grant_id=grant_id,
                origin=origin,
                generation=1,
                active=True,
            ),
        )


def _current(conn, oid, gid, expected):
    validate_strict_int(expected, "expected_generation", min_value=1)
    record = _binding(conn, oid)
    _require(
        record and record["active"] and record["grant_id"] == gid and record["generation"] == expected,
        "STALE_BINDING",
    )
    return record


def withdraw(store, *, work_order_id, grant_id, expected_generation):
    with store._transaction(write=True) as conn:
        record = _current(conn, work_order_id, grant_id, expected_generation)
        return _save(conn, dict(record, active=False))


def rotate(store, *, work_order_id, grant_id, expected_generation, replacement_grant_id):
    with store._transaction(write=True) as conn:
        record = _current(conn, work_order_id, grant_id, expected_generation)
        _require(
            conn.execute(
                "SELECT 1 FROM scoped_grants WHERE grant_id=? AND revoked_ms IS NULL", (grant_id,)
            ).fetchone(),
            "REVOKED",
        )
        _ensure_lineage(conn)
        _require(
            not conn.execute(
                "SELECT 1 FROM creator_lineage WHERE grant_id=? AND oid=?",
                (replacement_grant_id, work_order_id),
            ).fetchone(),
            "ALREADY_BOUND",
        )
        actor, me = grants._grant(store, conn, replacement_grant_id)
        _require(_identity(store, conn, actor, me) == record["identity"], "WRONG_CREATOR_GRANT")
        wo = grants._owned(store, conn, actor, work_order_id)
        _input(wo, record)
        # A stopped, uncertain attempt cannot run again. Moving the binding changes nothing about it.
        _require(
            not any(_executable(store, conn, row) for row in ledger.history(conn, work_order_id)),
            "ACTIVE_ASSIGNMENT",
        )
        return _save(
            conn, dict(record, grant_id=replacement_grant_id, generation=expected_generation + 1)
        )


def _input(wo, record):
    _require(
        wo.created_by == record["identity"][2]
        and hash_request(json.loads(research.order_input(wo))) == record["input_sha256"],
        "STALE_INPUT",
    )


def check(store, conn, wo, gid, row=None):
    """Ordinary permissions are unchanged outside the bound order."""
    record = _binding(conn, wo.work_order_id)
    if record:
        if not record["active"] or gid != record["grant_id"]:
            raise NotFoundError("NOT_FOUND", "Unknown scoped work order")
        actor, me = grants._grant(store, conn, gid)
        _require(_identity(store, conn, actor, me) == record["identity"], "WRONG_CREATOR_GRANT")
        _input(wo, record)
        if row:
            _require(
                conn.execute(
                    "SELECT 1 FROM creator_lineage WHERE oid=? AND grant_id=?",
                    (wo.work_order_id, row["grant_id"]),
                ).fetchone(),
                "WRONG_CREATOR_GRANT",
            )
    return record


def identity(store, conn, gid, actor, me):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='creator_lineage'").fetchone():
        return me
    rows = conn.execute(
        """SELECT r.record FROM creator_lineage l JOIN creator_reads r USING(oid)
           WHERE l.grant_id=? ORDER BY l.oid""",
        (gid,),
    )
    orders = []
    identity = None
    for (raw,) in rows:
        record = json.loads(raw)
        if record["active"] and record["grant_id"] == gid:
            if identity is None:
                identity = _identity(store, conn, actor, me)
            _require(identity == record["identity"], "WRONG_CREATOR_GRANT")
            orders.append(dict(work_order_id=record["work_order_id"], generation=record["generation"]))
    if not orders:
        return me
    scoped = dict(me, tools=me["tools"] + list(READS))
    if len(orders) == 1:
        return dict(
            scoped, read_order_id=orders[0]["work_order_id"], read_generation=orders[0]["generation"]
        )
    return dict(scoped, read_orders=orders)


def read(store, conn, gid, actor, me, op, data):
    from . import attention, supervised

    fields = {"work_order_id"}
    if op in ("get_attention", "get_evidence"):
        fields.add("reference")
    if op in ("get_briefing", "list_activity") and isinstance(data, dict) and "since" in data:
        fields.add("since")
    if not isinstance(data, dict) or set(data) != fields:
        raise ValidationError("INVALID_FIELDS", "Use exact scoped read fields")
    if not isinstance(data["work_order_id"], str) or (
        me.get("read_order_id") != data["work_order_id"]
        and not any(o["work_order_id"] == data["work_order_id"] for o in me.get("read_orders", []))
    ):
        raise NotFoundError("NOT_FOUND", "Unknown scoped work order")
    wo = grants._owned(store, conn, actor, data["work_order_id"])
    row = _selection(store, conn, wo)
    record = check(store, conn, wo, gid, row)
    _require(record, "WRONG_CREATOR_GRANT")
    options = {k: v for k, v in data.items() if k != "work_order_id"}
    if row:
        supervised._read_intent(wo, row)
        return attention.project(store, conn, wo, ledger._view(store, row), "creator", op, **options)
    return attention.undispatched(wo, me["project_id"], record, op, **options)
