"""Opt-in, bounded owner listener. Run with python -m swarmarium.activation DIRECTORY."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import time
from uuid import uuid4

from . import codex_activation as codex
from .activation_view import PRIORITIES
from .peer_secrets import unseal
from .client import SwarmariumAPIError, SwarmariumClient
from .codex_activation import Hold
from .enrollment_cli import EnrollmentFileError, open_new_private_file, read_private_json, require_private

_SCOPE = {"installation_id", "project_id", "member_id", "device_id", "agent_id"}
_TARGET = {"cli", "home", "user_id", "profile", "daemon", "thread", "model", "cwd", "profile_sha256"}


def now():
    return time.time_ns() // 1_000_000


def registration(root, *, passive=False):
    require_private(root, directory=True)
    cfg = read_private_json(root / "registration.json")
    if cfg.get("enabled") is not True:
        raise Hold("disabled")
    if passive and cfg.get("mcp_hints") is not True:
        raise Hold("disabled")
    harness = cfg.get("harness", "codex")
    if not passive and harness != "codex":
        raise Hold("unsupported_harness")
    orders = cfg.get("steer_orders", [])
    required = _SCOPE | {"target", "gateway", "events", "expires_at_ms", "enabled", "token_file"}
    target_keys = _TARGET if harness == "codex" else {"model"}
    if (not isinstance(orders, list)
            or any(not isinstance(o, str) or not o or len(o) > 128 for o in orders)
            or type(cfg.get("mcp_hints", False)) is not bool
            or set(cfg) - {"steer_orders", "mcp_hints", "harness", "max_hints"} != required
            or not isinstance(harness, str) or not harness or (orders and harness != "codex")
            or not isinstance(cfg["target"], dict) or set(cfg["target"]) != target_keys
            or not all(isinstance(v, str) and v.strip() for v in
                       [*(cfg[k] for k in _SCOPE), *cfg["target"].values(), cfg["gateway"], cfg["token_file"]])
            # Optional lifetime cap chosen by the owner. Absent means no cap.
            or ("max_hints" in cfg and (type(cfg["max_hints"]) is not int or cfg["max_hints"] < 1))
            or type(cfg["expires_at_ms"]) is not int or not isinstance(cfg["events"], list)
            or not set(cfg["events"]) or set(cfg["events"]) - {"review", "completion", "work"}
            or not Path(cfg["token_file"]).is_absolute()):
        raise Hold("invalid_registration")
    if cfg["expires_at_ms"] <= now():
        raise Hold("expired")
    if not passive:
        codex.validate_target(cfg["target"])
    return cfg


def read_view(cfg, watched, mcp_client=None):
    path = Path(cfg["token_file"])
    require_private(path)
    token = unseal("worker", path.read_text(encoding="ascii").strip(), cfg["gateway"])
    if not token or not token.isprintable() or any(c.isspace() for c in token):
        raise Hold("invalid_credential")
    client = SwarmariumClient(cfg["gateway"], token, timeout=0.75 if mcp_client is not None else 3)
    if mcp_client is not None and (client.base_url != mcp_client.base_url or token != mcp_client.token):
        raise Hold("scope_mismatch")
    _, view = client.request("POST", "/v1/activation", body={"watch": sorted(watched)})
    if any(view.get(k) != cfg[k] for k in _SCOPE):
        raise Hold("scope_mismatch")
    if view["server_time_ms"] >= min(view["expires_at_ms"], cfg["expires_at_ms"]):
        raise Hold("expired")
    return view


def scoped(cfg, view):
    return [e for e in view["events"] if e["eligible"] is True and e["kind"] in cfg["events"]
            and e["priority"] in PRIORITIES and e.get("model") in (None, cfg["target"]["model"])]


def scope_binding(cfg):
    return "scope:" + hashlib.sha256(json.dumps({k: cfg[k] for k in _SCOPE}, sort_keys=True).encode()).hexdigest()


# Attempts from other projects or identities never mix. Older rows hold a digest of the
# whole registration and count as this scope, so none of their sends can repeat.
_IN_SCOPE = "(a.binding=? OR a.binding NOT LIKE 'scope:%') AND json_extract(a.details, '$.delivery') IS NOT 'cancelled'"


def refresh(db, cfg, mcp_client=None):
    stored = db.execute(f"""
        SELECT s.key, s.details, json_extract(a.details, '$.path')
        FROM signals s JOIN attempts a ON a.id=s.attempt
        WHERE {_IN_SCOPE}
    """, (scope_binding(cfg),)).fetchall()
    watched = {json.loads(raw)["order"] for _, raw, _ in stored}
    view = read_view(cfg, watched, mcp_client)
    current = {event["key"]: event for event in view["events"]}
    highest = {}
    for key, raw, path in stored:
        signal = json.loads(raw)
        order = view["orders"][signal["order"]]
        event = current.get(signal["key"], {})
        # At equal priority a transport intent outranks a passive offer.
        rank = (PRIORITIES.index(signal.get("priority", "normal")), path != "mcp")
        highest[signal["key"]] = max(highest.get(signal["key"], (-1, False)), rank)
        for fact in ("observed_at_ms", "acknowledged_at_ms"):
            if event.get(fact) is not None:
                signal[fact] = event[fact]
        signal["order_status"] = order["status"]
        signal["order_revision"] = order["revision"]
        if signal != json.loads(raw):
            db.execute("UPDATE signals SET details=? WHERE key=?", (json.dumps(signal), key))
    eligible = scoped(cfg, view)
    unread = [e for e in eligible if e["key"].startswith("message:") and e.get("observed_at_ms") is None]
    pending = []
    for event in eligible:
        previous, sent = highest.get(event["key"], (-1, False))
        level = PRIORITIES.index(event["priority"])
        if level > previous:
            pending.append(event)
        elif (mcp_client is None and level == previous and not sent and event in unread
              and event["priority"] in ("high", "critical") and event["order"] in cfg.get("steer_orders", [])):
            pending.append(dict(event, active_only=True))
    return pending, unread


def journal(root):
    path = root / "activation.sqlite3"
    if not path.exists():
        try:
            with open_new_private_file(path):
                pass
        except EnrollmentFileError:
            # Another listener may have won exclusive creation. Still require a private file.
            if not path.exists():
                raise
    require_private(path)
    db = sqlite3.connect(path, timeout=1)
    db.executescript("""
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS attempts(
            id TEXT PRIMARY KEY, binding TEXT NOT NULL, started INTEGER NOT NULL, details TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS signals(
            key TEXT PRIMARY KEY, attempt TEXT NOT NULL, details TEXT NOT NULL);
    """)
    return db


def save(db, attempt):
    db.execute("UPDATE attempts SET details=? WHERE id=?", (json.dumps(attempt), attempt["id"]))
    db.commit()


def settled(attempt):
    if attempt.get("delivery") == "cancelled":
        return attempt.get("writer") == "none"
    if attempt.get("path") == "mcp":
        return attempt["delivery"] == "offered"
    if attempt.get("path") == "steer":
        return attempt["writer"] == "replied" and attempt["delivery"] in ("accepted", "rejected")
    # An accepted hint is delivered. Any end of its turn frees the thread, including after a resume warning.
    return _accepted_wake(attempt) and attempt.get("activity") in ("completed", "failed", "interrupted", "unobserved")


def _accepted_wake(attempt):
    return (attempt.get("path") not in ("mcp", "steer") and attempt.get("writer") == "exited"
            and attempt.get("delivery") == "accepted")


def _check_unobserved(adapter, attempt):
    """The accepted turn left the readable window. Only a later turn on a positively idle thread shows that."""
    if not _accepted_wake(attempt) or settled(attempt):
        return
    try:
        latest = adapter.prepare()
    except Hold:
        return  # Busy, queued or locked. Keep holding.
    if latest and latest not in (attempt["prior_turn"], attempt.get("turn_id")):
        attempt["activity"] = "unobserved"


def _record(db, binding, target, path, events, **fields):
    attempt = dict(id=str(uuid4()), target=target, path=path, **fields)
    db.execute("INSERT INTO attempts VALUES (?,?,?,?)",
               (attempt["id"], binding, now(), json.dumps(attempt)))
    for event in events:
        # Retain each snapshot, including cancelled intents and passive offers.
        db.execute("INSERT INTO signals VALUES (?,?,?)",
                   (event["key"] + "/" + attempt["id"], attempt["id"], json.dumps(event)))
    db.commit()
    return attempt


def _cancel_unsent(db, attempt):
    # Only the dispatching process can prove that it has not entered transport.
    # Never infer this state during recovery or from a missing reply.
    if "steer_result" in attempt:
        attempt.update(path="steer", writer="replied", delivery="rejected", fallback="cancelled")
    else:
        attempt.update(writer="none", delivery="cancelled")
    attempt["cancelled_at_ms"] = now()
    save(db, attempt)


def _authorized(db, attempt, root, cfg, pending):
    try:
        if registration(root) != cfg:
            raise Hold("changed_before_dispatch")
        view = read_view(cfg, {e["order"] for e in pending})
        live = {(e["key"], e["priority"]): e for e in scoped(cfg, view)}
        for event in pending:
            current = live.get((event["key"], event["priority"]))
            if current is None or (event.get("active_only") and current.get("observed_at_ms") is not None):
                raise Hold("changed_before_dispatch")
    except (Hold, SwarmariumAPIError, EnrollmentFileError, OSError, ValueError, KeyError, TypeError):
        _cancel_unsent(db, attempt)
        raise


def _send(db, root, cfg, adapter, attempt, events, selected):
    # The intent is already durable. Unknown outcomes retain the budget and
    # original target forever. A definite refusal permits one fresh state check.
    if isinstance(selected, codex.ActiveTurn):
        try:
            _authorized(db, attempt, root, cfg, events)
            attempt.update(adapter.steer(selected.id))
        except codex.SteerRefused as exc:
            attempt.update(writer="replied", delivery="rejected", steer_result=str(exc), steer_replied_ms=now())
            save(db, attempt)
            current = adapter.prepare(allow_active=True)
            events = [e for e in events if not e.get("active_only")]
            if not events or current is None or isinstance(current, codex.ActiveTurn):
                return "pull"
            # Only a positively idle, same-thread target may receive the fallback.
            attempt.update(path="wake", prior_turn=current, writer="unknown", delivery="uncertain")
            save(db, attempt)
            selected = current
        else:
            save(db, attempt)
            return "steered"
    if selected is None:
        try:
            selected = adapter.prepare(restore=True)
        except Hold as exc:
            attempt["hold"] = str(exc)
            save(db, attempt)
            raise
        if selected is None:
            raise Hold("restore_unconfirmed")
        attempt["prior_turn"] = selected
        save(db, attempt)
    if "steer_result" not in attempt and adapter.prepare() != selected:
        _cancel_unsent(db, attempt)
        raise Hold("changed_before_dispatch")
    _authorized(db, attempt, root, cfg, events)
    attempt.update(adapter.dispatch())
    save(db, attempt)
    return "queued" if attempt["delivery"] == "accepted" and attempt["resume"] != "warning" else "held"


def cycle(root, *, mcp_client=None):
    cfg = registration(root, passive=mcp_client is not None)
    target = cfg["target"]
    binding = scope_binding(cfg)
    legacy = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    with closing(journal(root)) as db:
        # Serialize all mechanisms in the same private journal. Never let a
        # passive tool result perform daemon I/O or settle a previous launch.
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE attempts SET binding=? WHERE binding=?", (binding, legacy))
        records = db.execute(f"SELECT a.id,a.started,a.details FROM attempts a WHERE {_IN_SCOPE} ORDER BY a.rowid",
                             (binding,)).fetchall()
        # An unresolved attempt holds its own thread. It stays in the journal if the owner registers another.
        mine = [row for row in records if target.get("thread")
                and (json.loads(row[2])["target"] or {}).get("thread") == target["thread"]]
        pending, unread = refresh(db, cfg, mcp_client)
        active_wake = None
        if mine:
            last = json.loads(mine[-1][2])
            active_steer = (last.get("path") == "steer" and last["delivery"] == "accepted"
                            and last.get("activity") not in ("completed", "failed", "interrupted"))
            if not settled(last) or (active_steer and mcp_client is None):
                db.commit()
                if mcp_client is not None:
                    return None
                with codex.connect(target) as adapter:
                    adapter.reconcile(last)
                    _check_unobserved(adapter, last)
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT details FROM attempts WHERE id=?", (last["id"],)).fetchone()[0] != mine[-1][2]:
                    return "held_for_reconciliation"
                save(db, last)
                if (last.get("path") == "wake" and last.get("activity") == "inProgress"
                        and last["delivery"] == "accepted" and last["writer"] == "exited"
                        and last.get("turn_id")):
                    active_wake = last["turn_id"]
                if not settled(last) and not active_wake:
                    return "held_for_reconciliation"
                # The original intent has been reconciled. Select again under
                # the journal lock on the next pass, never from a stale page.
                if not (active_steer or active_wake) or not pending:
                    return "activity_seen"
                db.execute("BEGIN IMMEDIATE")
                latest = db.execute(f"SELECT a.id FROM attempts a WHERE {_IN_SCOPE} ORDER BY a.rowid DESC LIMIT 1",
                                    (binding,)).fetchone()
                if latest[0] != records[-1][0]:
                    return "held_for_reconciliation"
                pending, unread = refresh(db, cfg)
        if mcp_client is None:
            pending = [e for e in pending if e["priority"] != "informational"]
        else:
            pending = [e for e in pending if e in unread]
        held = ("idle" if not pending
                else "lifetime_cap" if "max_hints" in cfg and len(records) >= cfg["max_hints"]
                else "cooldown" if records and now() < records[-1][1] + 30000 else None)
        if held:
            db.commit()
            return held
        if mcp_client is not None:
            if registration(root, passive=True) != cfg:
                raise Hold("changed_before_dispatch")
            _record(db, binding, None, "mcp", pending, writer="none", delivery="offered")
            return {"unread": len(unread), "urgency": max((e["priority"] for e in unread), key=PRIORITIES.index),
                    "hint": "Check the Swarmarium inbox."}

        urgent = [e for e in pending if e["priority"] in ("high", "critical")
                  and e["order"] in cfg.get("steer_orders", [])]
        if active_wake and not urgent:
            return "busy"
        with codex.connect(target) as adapter:
            selected = adapter.prepare(allow_active=True) if urgent else adapter.prepare()
            active = isinstance(selected, codex.ActiveTurn)
            if active_wake and (not active or selected.id != active_wake):
                return "held_for_reconciliation"
            events = urgent if active else [e for e in pending if not e.get("active_only")]
            if not events:
                db.commit()
                return "idle"
            attempt = _record(db, binding, target, "steer" if active else "wake", events,
                              prior_turn=None if active else selected, expected_turn_id=selected.id if active else None,
                              writer="unknown", delivery="uncertain", resume="unconfirmed")
            try:
                return _send(db, root, cfg, adapter, attempt, events, selected)
            except (OSError, subprocess.SubprocessError):
                if settled(attempt):
                    raise
                attempt["hold"] = "reply_unknown"
                save(db, attempt)
                raise Hold("reply_unknown") from None


def inspect(root):
    require_private(root, directory=True)
    path = root / "activation.sqlite3"
    require_private(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        for ident, started, raw in db.execute("SELECT id,started,details FROM attempts ORDER BY rowid"):
            entry = json.loads(raw)
            entry.pop("target")
            entry["started_at_ms"] = started
            entry["signals"] = [json.loads(row[0]) for row in db.execute(
                "SELECT details FROM signals WHERE attempt=?", (ident,)
            )]
            print(json.dumps(entry))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--seconds", type=int, default=0, help="Poll for up to 3600 seconds. Default one pass.")
    parser.add_argument("--inspect", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.seconds <= 3600 or not args.directory.is_absolute():
        parser.error("Use an absolute private directory and 0 to 3600 seconds")
    stop = time.monotonic() + args.seconds
    delay = 5
    while True:
        try:
            if args.inspect:
                inspect(args.directory)
                return 0
            status = cycle(args.directory)
            delay = 5
        except Hold as exc:
            status = str(exc)
        except SwarmariumAPIError as exc:
            status = "access_denied" if exc.status_code in (401, 403) else "authority_unavailable"
        except (ImportError, KeyError, ValueError, TypeError, OSError, sqlite3.Error,
                subprocess.SubprocessError, EnrollmentFileError):
            status = "check_registration_or_use_pull"
        print(json.dumps({"state": status}), flush=True)
        remaining = stop - time.monotonic()
        if (args.inspect or remaining <= 0 or status in ("disabled", "expired", "access_denied")):
            return 0 if status in ("idle", "activity_seen", "queued", "steered") else 1
        time.sleep(min(delay, remaining))
        if time.monotonic() >= stop:
            return 0 if status in ("idle", "activity_seen", "queued", "steered") else 1
        delay = min(60, delay * 2)


if __name__ == "__main__":
    raise SystemExit(main())
