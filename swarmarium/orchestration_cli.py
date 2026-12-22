"""Local-only owner commands. There is no HTTP route for these decisions."""
import argparse
import json
from pathlib import Path
import sys

from . import orchestration as auth, peer_secrets
from .client import SwarmariumClient
from .enrollment_cli import (
    EnrollmentFileError, open_new_private_file, read_private_json, require_private, write_durable,
)
from .models import SwarmariumError
from .store import SqliteStore


def _issue(store, args):
    client = SwarmariumClient(args.url)
    if not client._private_transport:
        raise EnrollmentFileError("Use a loopback or HTTPS authority")
    grant = auth.issue_orchestrator(
        store, args.agent_id, allow_launch=args.allow_launch, ttl_seconds=args.ttl_seconds,
    )
    try:
        sealed = peer_secrets.seal("worker", grant["token"], client.base_url)
        with open_new_private_file(args.out) as stream:
            write_durable(stream, sealed)
    except Exception:
        auth.revoke_grant(store, grant["grant_id"])
        raise
    return grant["me"] | {"grant_id": grant["grant_id"], "authority": client.base_url}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage scoped authority on the local owner's private SQLite database")
    parser.add_argument("--db", type=Path, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    issue = actions.add_parser("issue", help="Write one new protected orchestrator credential")
    issue.add_argument("agent_id")
    issue.add_argument("--url", required=True)
    issue.add_argument("--out", type=Path, required=True)
    issue.add_argument("--allow-launch", action="store_true", help="Allow launch requests requiring local approval")
    issue.add_argument("--ttl-seconds", type=int, default=3600)
    actions.add_parser("revoke").add_argument("grant_id")
    actions.add_parser("cancel").add_argument("launch_id")
    for action in ("inspect", "approve", "decline"):
        cmd = actions.add_parser(action)
        cmd.add_argument("launch_id")
        if action != "inspect":
            cmd.add_argument("digest")
        if action == "approve":
            cmd.add_argument("--policy", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        require_private(args.db.parent, directory=True)
        require_private(args.db)
        with SqliteStore(args.db, init_schema=False) as store:
            if args.action == "issue":
                result = _issue(store, args)
            elif args.action == "revoke":
                result = auth.revoke_grant(store, args.grant_id)
            elif args.action == "cancel":
                result = auth.cancel_local(store, args.launch_id)
            elif args.action == "inspect":
                result = auth.inspect_launch(store, args.launch_id)
            else:
                approve = args.action == "approve"
                result = auth.decide_launch(
                    store, args.launch_id, args.digest, approve=approve,
                    policy=read_private_json(args.policy) if approve else None,
                )
        print(json.dumps(result))
        return 0
    except (SwarmariumError, EnrollmentFileError) as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError):
        print("Invalid owner input", file=sys.stderr)
    return 1
