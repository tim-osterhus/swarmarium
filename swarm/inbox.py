"""`swarm inbox`: the owner reads what creators asked for, and may answer.

It opens the project's own records with the owner's token, as `swarm share` does, so it works
whether or not the project is served, and nothing of it is reachable through the hub's port.
The hub keeps every request and answer. An answer enrolls nobody, permits nothing and starts
nothing, and workers never wait for one.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import sharing
from .creator import _printable
from .hub import OPEN_LAUNCH
from .protocol import Invalid, LaunchRequest

# Reasons of `LaunchRequest.blocked` that do not explain themselves.
_BLOCKED = {
    "not_a_worker": "no worker here has that name",
    "retired": "that worker was retired",
    "no_live_share": "that worker has no share here",
    "not_consented": "that worker's owner has not accepted the share yet",
    "expired": "the share has expired",
}
_ABOUT = ("Approval gives this version priority among the named worker's eligible offers.\n"
          "It grants no access, starts nothing and never selects a model. Any eligible worker\n"
          "can still take the order. Use swarm share or swarm withdraw to manage access.")


def _inbox(args: argparse.Namespace) -> None:
    launch_id, decision = (args.approve, "approved") if args.approve is not None else (
        args.decline, "declined")
    if launch_id is None and args.note is not None:
        raise Invalid("bad_note", "a note goes with --approve or --decline")
    root = args.root.resolve()
    project = sharing._project(root)
    with sharing._authority(root) as (hub, owner):
        if hub.project_id() != project:
            raise Invalid("wrong_project", "the hub does not match project.json")
        if launch_id is not None:
            owner.decide_launch(launch_id, decision, args.note or "")
        found = [_facts(item) for item in owner.launch_requests()]
    if launch_id is not None:  # as it is now, which is not always what was just repeated
        shown = [item for item in found if item["launch_id"] == launch_id]
    else:
        shown = [item for item in found if args.all or item["status"] in OPEN_LAUNCH]
    hidden = len(found) - len(shown) if launch_id is None else 0
    if args.json:
        print(json.dumps({"project": project, "requests": shown, "ended_not_shown": hidden}))
        return
    encoding = sys.stdout.encoding or "utf-8"
    for item in shown:
        print(_text(item).encode(encoding, "backslashreplace").decode(encoding) + "\n")
    if shown:
        print(_ABOUT)
    else:
        print(f"No {'' if args.all else 'open '}requests for {project}.")
    if hidden:
        print(f"Ended and not shown: {hidden}. Use --all to see them.")


def _facts(item: LaunchRequest) -> dict[str, Any]:
    facts = asdict(item.launch)
    del facts["replayed"]
    # Whether the builder could take it says nothing once it is taken or has ended.
    matters = facts["status"] in ("requested", "approved")
    return {**facts, "requester_principal": item.requester_principal, "kind": item.kind,
            "eligible": item.blocked is None if matters else None,
            "blocked": item.blocked if matters else None}


def _text(item: dict[str, Any]) -> str:
    lines = [
        f"status: {item['status'].replace('_', ' ')}",
        f"from: {item['requester_principal']} ({item['requested_by']}), "
        + _when(item["requested_at"]),
        f"order: {item['work_order_id']}, version {item['version']}, kind {item['kind']}",
        f"asks for worker: {item['builder_id']}",
        "asks for model: " + item["model"].replace("\n", "\\n"),
    ]
    if item["eligible"] is not None:
        code = item["blocked"]
        lines.append("that worker: " + (
            "eligible, prioritized on next poll" if code is None and item["status"] == "approved"
            else "eligible at the hub" if code is None
            else f"blocked, {_BLOCKED.get(code, code.replace('_', ' '))}"))
    if item["worker"] is not None:
        label = "held by" if item["status"] == "picked_up" else "worker"
        lines.append(f"{label}: {item['worker']}, attempt {item['attempt_id']}")
    if item["expires_at_ms"] is not None:
        lines.append(f"request expires: {_when(item['expires_at_ms'] / 1000)}")
    if item["decision"] is not None:
        lines.append(f"answer from {item['decided_by']}: {item['decision']}, "
                     f"{_when(item['decided_at'])}")
    if item["note"]:
        lines.append(f"note: {item['note']}")
    return "\n  ".join([item["launch_id"], *map(_printable, lines)])


def _when(seconds: float) -> str:
    try:
        stamp = datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):  # a requester may choose any number
        return "in the far future"
    try:
        stamp = stamp.astimezone()
    except (OverflowError, OSError, ValueError):
        pass  # Windows local time can start later than the Unix epoch. Keep UTC.
    return stamp.isoformat(" ", "minutes")


def add_commands(subparsers: Any) -> None:
    """Add `inbox`. It sets `func`, which returns an exit status: 0 done, 2 refused."""
    parser = subparsers.add_parser(
        "inbox", help="read and answer requests for a worker, as the project's owner",
        description="Show which workers creators asked for, or answer one request. Approval gives"
                    " the order priority for that worker if eligible. It grants no access, starts"
                    " nothing and leaves other workers free to take the order. Works whether or"
                    " not the project is served.")
    parser.add_argument("root", type=Path, metavar="ROOT", help="your project's folder")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--approve", metavar="ID", help="prioritize this version for this worker")
    group.add_argument("--decline", metavar="ID",
                       help="decline this request, also after approving it. This is final")
    group.add_argument("--all", action="store_true", help="also show requests that have ended")
    parser.add_argument("--note", metavar="TEXT", help="add this to your answer. The requester"
                        " can read it")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    parser.set_defaults(func=sharing._command(_inbox))
