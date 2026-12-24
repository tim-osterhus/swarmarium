"""Local-only owner commands. There is no HTTP route for these decisions."""
import argparse
import json
from pathlib import Path
import sys

from . import orchestration as auth, peer_secrets
from .client import SwarmariumClient
from .codex_activation import Hold
from .codex_launch import _DAEMON, _THREAD, approval_hold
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


def _launcher_check(store, policy, args):
    """Never record an approval that the native launcher would then refuse to run."""
    daemon = policy.get("daemon") if isinstance(policy, dict) else None
    if daemon == _THREAD and args.zero_turn:
        raise Hold("Not approved, nothing was recorded: --zero-turn applies only to a dedicated-stdio policy.")
    if daemon == _DAEMON and args.zero_turn:
        print("Approval for the no-inference probe only. No work will be done.", file=sys.stderr)
        return
    try:
        reason = approval_hold(policy, args.registration, candidate=auth.inspect_launch(store, args.launch_id))
    except Hold as exc:
        reason = str(exc)
    if reason:
        raise Hold(f"Not approved, nothing was recorded: {reason}. " + (
            "This registration cannot run it as approved. Correct that and approve again." if daemon == _THREAD else
            "This launcher cannot do the work in a new thread. Approve it for your own existing thread with a "
            "configured-thread registration, or send it through standing dispatch or to a project contributor. "
            "Use --zero-turn to approve only the no-inference probe."
        ))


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
            cmd.add_argument("--registration", type=Path, help="Launcher registration, for a configured-thread or dedicated-stdio policy")
            cmd.add_argument("--zero-turn", action="store_true", help="Approve only the native no-inference probe")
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
                policy = read_private_json(args.policy) if approve else None
                if approve:
                    _launcher_check(store, policy, args)
                result = auth.decide_launch(
                    store, args.launch_id, args.digest, approve=approve,
                    policy=policy,
                )
        print(json.dumps(result))
        return 0
    except (SwarmariumError, EnrollmentFileError, Hold) as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError):
        print("Invalid owner input", file=sys.stderr)
    return 1
