"""Foreground, single-slot contributor controller for a disposable trusted project."""

from __future__ import annotations

import argparse
import json
import signal
import time
from pathlib import Path

from . import (
    budgets,
    local_worker,
    peer_secrets,
    research,
    standing,
    supervised,
    t3,
    t3_owner,
)
from . import launch_authority as ledger
from .client import read_private_credential
from .enrollment_cli import (
    locked_device_key,
    open_new_private_file,
    read_private_json,
    require_private,
)
from .models import SwarmariumError, canonical_json
from .store import SqliteStore

_require = ledger._require


def _load_identity(directory):
    require_private(directory, directory=True)
    meta = read_private_json(directory / "identity.json")

    def unlock(role):
        wrapped = read_private_credential(directory / (role + ".token"))
        _require(wrapped.startswith(peer_secrets.PREFIX), "PROTECTED_IDENTITY_REQUIRED")
        return peer_secrets.unseal(role, wrapped, meta["authority"])

    return meta["installation_id"], unlock("device"), unlock("worker")


def _route(store, installation, device, token, workspace):
    with store._transaction() as conn:
        project, actor, _ = store._session_access_in_txn(conn, token)
        grant = store._device_in_txn(conn, device, installation, project)
        route = json.loads(conn.execute("SELECT route FROM supervised_route").fetchone()[0])
        _require(
            actor.actor_id == route["builder"] == grant["agent_id"]
            and grant["device_id"] == route["builder_device"]
            and grant["member_id"] == route["builder_member"],
            "WRONG_DEVICE",
        )
        _require("peer_id" not in route, "WRONG_ROUTE")
        supervised._roles(store, conn, route)
        _require(supervised.workspace_id(workspace) == route["workspace"], "WRONG_WORKSPACE")
        return route


def _session(store, conn, builder):
    if not store._has_session_directory(conn):
        return None
    return conn.execute(
        "SELECT session_id, capabilities_json, expires_at_ms FROM worker_sessions WHERE agent_id=?",
        (builder,),
    ).fetchone()


def _job(store, conn, route, revision=None):
    if ledger._exists(conn):
        for (raw,) in conn.execute(
            """SELECT record FROM launches WHERE json_extract(record,'$.standing_revision') IS ?
               AND (? IS NULL OR unresolved=1) ORDER BY attempt_id IS NULL, rowid""", (revision, revision)
        ):
            row = json.loads(raw)
            if "capability" in row.get("supervised", {}) or row.get("supervised", {}).get("route") != route:
                continue
            # A new controller may only reconcile an earlier attempt on this one-use route.
            if row["attempt_id"] or ledger._view(store, row)["state"] == "approved":
                return row
    return None


def _recover(store, row, adapter):
    lid = row["launch_id"]
    if row["state"] in ledger._FINAL:
        return row["state"]
    if not adapter:
        return local_worker.reconcile(store, lid)
    if not row.get("dispatched"):
        return ledger.cancel_local(store, lid)["state"]
    if row["state"] not in {"submitted", "cancel_requested", "held"}:
        ledger.hold(store, lid, row["attempt_id"])
    # Never acquire a replacement grant or resume inference. A verified, closed run
    # can settle. No proof of the exact thread or send means keep the hold.
    return adapter.reconcile(lid)


def _monitor(store, route, token, device, until, stopped, revision, await_research):
    now = store._now_ms()
    if now >= until:
        return "expired", None
    if stopped():
        return "stopped", None
    with store._transaction() as conn:
        _, actor, _ = store._session_access_in_txn(conn, token)
        session = _session(store, conn, actor.actor_id)
        if not session or session[0] != route["workspace"] or session[2] <= now:
            return "paused", None
        budgets.active_offer(
            conn,
            actor,
            {
                "unit": "requests",
                "pool": route["workspace"],
                "reset_at_ms": route["reset_at_ms"],
                "model": supervised.local_model(route),
            },
            now,
        )
        if revision is not None:
            if await_research and standing.awaiting(conn, revision):
                return None, None
            rule = standing._active(store, conn, revision)
            _require(not await_research or rule["selection"], "WRONG_TASK")
        row = _job(store, conn, route, revision)
        if row:
            supervised.check_device(store, conn, row, device, "builder")
        return None, row


def serve(
    store, *, identity, workspace, until, adapter, ram, stopped, ready,
    revision=None, max_orders=None, await_research=False,
):
    """One bounded window. Caller holds the project controller lock throughout."""
    installation, device, token = identity
    route = _route(store, installation, device, token, workspace)
    waiting = False
    # Only a standing policy authorizes more than the single assigned order.
    if max_orders is None and (revision is None or await_research):
        max_orders = 1
    if await_research:
        _require(adapter and max_orders == 1 and revision is not None, "WRONG_RESEARCH_ROUTE")
        with store._transaction() as conn:
            waiting = standing.awaiting(conn, revision)
    rule = None
    if revision is not None and not waiting:
        rule = standing.worker_rule(store, revision, max_orders)
        if max_orders is None:
            max_orders = rule["max_requests"] // (2 if "t3" in route else 1)
        _require(not await_research or rule["selection"], "WRONG_RESEARCH_ROUTE")
    _require(rule is not None or max_orders == 1, "POLICY_REQUIRED")
    if rule:
        _require(rule["route"] == route, "ROUTE_CHANGED")
        until = min(until, rule["expires_at_ms"])
    pool = route["workspace"]
    target = route.get("t3")
    _require(bool(target) == bool(adapter), "EXECUTOR_MISMATCH")
    if target:
        _require(
            target["environment"]==adapter.environment and target["project"]==adapter.project
            and target["workspace"]==str(adapter.folder) and target["account"]==adapter.account
            and target.get("model",t3.MODEL)==adapter.model
            and target.get("effort","medium")==adapter.effort
            and target.get("server_version","0.1.5")==adapter.server_version
            and ram > 0
            and adapter.store is store,
            "EXECUTOR_MISMATCH",
        )
    window = {
        "installation_id": installation,
        "pool": pool,
        "reset_at_ms": route["reset_at_ms"],
    }
    now = store._now_ms()
    with store._transaction() as conn:
        prior = _job(store, conn, route, revision)
        completed = 0
        if rule and ledger._exists(conn):
            completed = conn.execute(
                """SELECT count(*) FROM launches WHERE json_extract(record,'$.standing_revision')=?
                   AND attempt_id IS NOT NULL AND unresolved IS NULL""", (revision,)
            ).fetchone()[0]
    if prior and prior["attempt_id"]:
        try:
            return _recover(store, prior, adapter)
        finally:
            _withdraw(store, token, device, window)
    if completed >= max_orders:
        return "closed"
    _require(now < until <= route["reset_at_ms"], "WINDOW_INVALID")
    if stopped():
        return "stopped"
    deadline = time.monotonic() + (until - now) / 1000
    task = research.TASK if await_research else (rule["task"] if rule else supervised.STOCK)
    profile = {
        "harness": "codex" if target else supervised.PROFILE,
        "version": "1",
        "os": "local",
        "delivery": "pull",
        "ram_mib": ram,
        "tools": [t3.PROFILE, task] if target else [supervised.RESULT],
        "data": [],
        "simulators": [],
        "checks": [f"standing-{revision}"] if revision is not None else [],
    }
    with store._transaction() as conn:
        previous = _session(store, conn, route["builder"])
        _require(
            not previous or previous[:2] == (pool, canonical_json(profile)),
            "SESSION_CONFLICT",
        )
    offer = dict(
        window,
        expires_at_ms=until,
        agents=[route["builder"]],
        parallel=1,
        models=[supervised.local_model(route)],
        capacity=2 * max_orders if target else max_orders,
        unit="requests",
    )
    budgets.device_action(store, device, "offer", offer)
    current = None
    try:
        store.publish_session(token, pool, profile)
        ready(
            {
                "state": "ready",
                "until_ms": until,
                "limit": offer["capacity"],
                "model": offer["models"][0],
                "slots": 1,
            }
        )
        delay = 0.25
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "expired"
            state, current = _monitor(store, route, token, device, until, stopped, revision, await_research)
            if state:
                return state
            if current:
                _require(supervised.workspace_id(workspace) == pool, "WRONG_WORKSPACE")
                if current["attempt_id"]:
                    return _recover(store, current, adapter)
                if stopped():
                    return "stopped"
                if adapter:
                    return t3_owner.drive(adapter, current["launch_id"], ram, stopped=stopped)
                result = local_worker.LocalWorker(device, workspace).poll(store, launch_id=current["launch_id"])
                completed += 1
                if result != "closed" or completed >= max_orders:
                    return result
                current = None
                delay = 0.25
                continue
            time.sleep(min(remaining, delay))
            delay = min(2.0, delay * 2)
    except (Exception, KeyboardInterrupt):
        if current:
            row = ledger.inspect_launch(store, current["launch_id"])
            if row["attempt_id"] and row["state"] not in ledger._FINAL:
                # Drop the execution grant before attempting an outside readback.
                if adapter and row.get("dispatched"):
                    ledger.hold(store, row["launch_id"], row["attempt_id"])
                else:
                    _recover(store, row, adapter)
        raise
    finally:
        _withdraw(store, token, device, window)


def _withdraw(store, token, device, window):
    try:
        store.withdraw_session(token, window["pool"])
    except SwarmariumError:
        # Revocation invalidates the session independently of this process.
        pass
    try:
        budgets.device_action(store, device, "withdraw", window)
    except SwarmariumError:
        pass


class _ControllerOperator(t3.Operator):
    """Never start another external effect after observing local stop or expiry."""

    def __init__(self, port, bearer, *, stopped):
        self.stopped = stopped
        super().__init__(port, bearer)

    def call(self, name, **args):
        if name in {"t3_thread_launch", "t3_thread_send"}:
            _require(not self.stopped(), "STOPPED")
        return super().call(name, **args)


def _emit(record):
    print(json.dumps(record, sort_keys=True), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "workspace", "identity"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--opt-in", action="store_true", required=True)
    p.add_argument("--policy-revision", type=int)
    p.add_argument("--await-research", action="store_true")
    p.add_argument("--max-orders", type=int, help="Optional lower limit for this worker window")
    p.add_argument("--until-ms", type=int, required=True)
    p.add_argument("--t3-registration", type=Path)
    p.add_argument("--available-ram-mb", type=int)
    p.add_argument("--confirm-owner-policy", "--confirm-included", dest="confirm_owner_policy", action="store_true")
    args = p.parse_args(argv)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        for path in (args.db, args.workspace, args.identity):
            _require(path.is_absolute() and path.resolve() == path)
        require_private(args.db.parent, directory=True)
        require_private(args.db)
        require_private(args.workspace, directory=True)
        _require(not any(p.is_relative_to(args.workspace) for p in (args.db, args.identity)))
        identity = _load_identity(args.identity)
        lock = args.db.with_name(args.db.name + ".activation.lock")
        if not lock.exists():
            with open_new_private_file(lock) as f:
                f.write(b"1")
        # Nonblocking OS lock on a private sidecar, never on a participant credential.
        with locked_device_key(lock), SqliteStore(args.db, init_schema=False) as store:
            adapter = None
            route = _route(store, *identity, args.workspace)
            reg = args.t3_registration
            _require(
                bool(reg) == args.confirm_owner_policy == ("t3" in route),
                "EXECUTOR_MISMATCH",
            )
            if reg:
                _require(
                    reg.is_absolute() and reg.resolve() == reg and not reg.is_relative_to(args.workspace)
                )
                require_private(reg.parent, directory=True)
                cfg = read_private_json(reg)
                port, bearer = cfg.pop("port"), cfg.pop("bearer")
                _require(cfg == route["t3"] and args.available_ram_mb and args.available_ram_mb > 0)
                operator = _ControllerOperator(
                    port,
                    bearer,
                    stopped=lambda: stopping or store._now_ms() >= args.until_ms,
                )
                adapter = t3.T3(store, operator, contributor_key=identity[1], **cfg)
            state = serve(
                store,
                identity=identity,
                workspace=args.workspace,
                until=args.until_ms,
                adapter=adapter,
                ram=args.available_ram_mb or 1,
                stopped=lambda: stopping,
                ready=_emit,
                revision=args.policy_revision,
                max_orders=args.max_orders,
                await_research=args.await_research,
            )
        _emit({"state": state})
        return 0 if state in {"closed", "expired", "paused", "stopped", "cancelled"} else 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - redact all transport failures
        # No paths, role labels, private payloads or untrusted transport errors.
        _emit({"state": "held"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
