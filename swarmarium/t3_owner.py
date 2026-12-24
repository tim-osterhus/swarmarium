"""Local owner entry point. Requires a separately approved T3 outside client."""

import argparse
import json
import sys
import time
from pathlib import Path

from . import orchestration as auth
from .enrollment_cli import (
    open_new_private_file,
    read_private_json,
    require_private,
    write_durable,
)
from .store import SqliteStore
from .t3 import T3, Operator, require


def drive(adapter, lid, available_ram_mb, *, stopped=None):
    state = adapter.start(lid, available_ram_mb=available_ram_mb)
    if state != "running" or not adapter._token:
        return state
    deadline = time.monotonic() + adapter._owned(lid)["policy"]["max_seconds"]
    pending_until = None
    delay = 0.1
    while True:
        row = adapter._owned(lid)
        if row["state"] == "held":
            return "held"
        if row["state"] != "running":
            return adapter.reconcile(lid)
        if stopped is not None and stopped():
            return adapter.cancel(lid)
        now = time.monotonic()
        remaining = min(deadline - now, (row["expires_at_ms"] - adapter.store._now_ms()) / 1000)
        last = row["t3_sends"][-1]
        run = last.get("run")
        if not run:
            # A separate message process owns this send. Retain the worker
            # grant while waiting for its receipt, without resending or polling T3.
            if pending_until is None:
                pending_until = now + 30
            wait = min(remaining, pending_until - now)
            if wait <= 0:
                current = auth.hold(
                    adapter.store,
                    lid,
                    row["attempt_id"],
                    pending_t3_request=last["request"],
                )
                if current["state"] == "held":
                    adapter._token = None
                    return "held"
                continue
            time.sleep(min(wait, delay))
            delay = min(1.0, delay * 2)
            continue
        pending_until = None
        if remaining <= 0:
            return adapter.cancel(lid)
        info = adapter.client.call(
            "t3_thread_wait",
            threadId=row["thread_id"],
            runId=run,
            timeoutMs=max(1, min(2000, int(remaining * 1000))),
        )
        require(info["threadId"] == row["thread_id"] and info["runId"] == run, "wrong_run")
        if stopped is not None and stopped():
            return adapter.cancel(lid)
        if not info["timedOut"]:
            adapter.service(lid, expected_sends=row["t3_sends"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("launch_id")
    commands = parser.add_subparsers(dest="action", required=True)
    policy = commands.add_parser("policy")
    policy.add_argument("--out", type=Path, required=True)
    policy.add_argument("--pool", required=True)
    policy.add_argument("--reviewer", required=True)
    policy.add_argument("--reset-at-ms", type=int, required=True)
    policy.add_argument("--min-ram-mb", type=int, required=True)
    policy.add_argument("--messages", type=int, default=2)
    policy.add_argument("--seconds", type=int, default=180)
    commands.add_parser("run").add_argument("--available-ram-mb", type=int, required=True)
    commands.add_parser("message").add_argument("--key", required=True)
    commands.add_parser("cancel")
    commands.add_parser("reconcile")
    args = parser.parse_args(argv)
    lid = args.launch_id
    try:
        require_private(args.db.parent, directory=True)
        require_private(args.db)
        require_private(args.registration.parent, directory=True)
        cfg = read_private_json(args.registration)
        require(cfg.keys() - {"model","effort","server_version"} ==
                {"environment", "project", "workspace", "account", "port", "bearer"})
        workspace = Path(cfg["workspace"]).resolve()
        require(all(not p.resolve().is_relative_to(workspace) for p in (args.db, args.registration)))
        with SqliteStore(args.db, init_schema=False) as store:
            port, token = cfg.pop("port"), cfg.pop("bearer")
            adapter = T3(store, None, **cfg)
            if args.action == "policy":
                require_private(args.out.parent, directory=True)
                require(not args.out.resolve().is_relative_to(workspace))
                row = auth.inspect_launch(store, lid)
                require(row["state"] == "requested")
                data = adapter.binding(row) | {
                    "max_turns": args.messages,
                    "max_seconds": args.seconds,
                    "min_ram_mb": args.min_ram_mb,
                    "pool": args.pool,
                    "unit": "requests",
                    "reset_at_ms": args.reset_at_ms,
                    "reviewer_actor_id": args.reviewer,
                }
                with open_new_private_file(args.out) as stream:
                    write_durable(stream, json.dumps(data, sort_keys=True).encode())
                print(json.dumps({"state": "requested", "digest": row["digest"]}))
                return 0
            adapter._owned(lid)
            if args.action == "cancel":
                # Revoke the exact local execution even if T3 is offline.
                auth.cancel_local(store, lid)
            adapter.client = Operator(port, token)
            if args.action == "message":
                print(json.dumps(adapter.message(lid, args.key, sys.stdin.read())))
                return 0
            state = (
                drive(adapter, lid, args.available_ram_mb)
                if args.action == "run"
                else adapter.reconcile(lid)
            )
            print(json.dumps({"state": state}))
            return 0 if state in ("closed", "cancelled") else 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - redact all untrusted transport errors
        # Never print server payloads, credentials, assignments or worker text.
        print(
            "Held. Inspect the original launch and reconcile before taking further action.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
