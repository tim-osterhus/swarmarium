"""Stdlib CLI for Swarmarium core v1.0 authority."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import time
from typing import Any, NoReturn, Sequence

from swarmarium import activation_view, budgets, enrollment, peer_secrets
from swarmarium.capabilities import load_profile
from swarmarium.client import SwarmariumAPIError, SwarmariumClient, token_from_env
from swarmarium.enrollment_cli import (
    EnrollmentFileError,
    json_bytes,
    locked_device_key,
    make_private_directory,
    open_new_private_file,
    read_private_json,
    replace_private_file,
    require_private,
    write_durable,
)
from swarmarium.http_api import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    create_server,
    serve_until_stopped,
)
from swarmarium.models import (
    ALL_PERMISSIONS_SET,
    NotFoundError,
    StrictJSONDecodeError,
    SwarmariumError,
    ValidationError,
    parse_strict_json_object,
    validate_actor_id,
)
from swarmarium.store import SqliteStore, open_store
from swarmarium.workspace import build_manifest, restore_manifest

DEFAULT_DSN = "swarmarium.db"
DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT = 30.0
TEST_ACTORS_WARNING = (
    "Disposable local/test actors only; do not use these tokens in production."
)

_UNSET = object()
_CREDENTIAL_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
_IDENTITY_IDS = ("installation_id", "project_id", "member_id", "device_id", "agent_id")


class _CLIUsageError(Exception):
    """Raised on CLI argument or JSON flag errors."""

    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports usage errors cleanly via _CLIUsageError."""

    def error(self, message: str) -> NoReturn:
        raise _CLIUsageError("CLI_USAGE_ERROR", message, exit_code=2)


def _emit_stdout_json(payload: dict[str, Any], *, compact: bool = False) -> None:
    if compact:
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    else:
        text = json.dumps(payload, indent=2, ensure_ascii=True)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _emit_stderr_error(
    code: str,
    message: str,
    *,
    status_code: int | None = None,
) -> None:
    err: dict[str, Any] = {"code": code, "message": message}
    if status_code is not None:
        err["status_code"] = status_code
    sys.stderr.write(json.dumps({"error": err}, separators=(",", ":"), ensure_ascii=True) + "\n")
    sys.stderr.flush()


def _parse_json_object_arg(flag_name: str, raw: str) -> dict[str, Any]:
    try:
        return parse_strict_json_object(raw)
    except StrictJSONDecodeError as exc:
        if exc.kind == "not_object":
            raise _CLIUsageError(
                "INVALID_JSON",
                f"{flag_name} must be a JSON object",
                exit_code=2,
            ) from exc
        raise _CLIUsageError(
            "INVALID_JSON",
            f"Invalid JSON for {flag_name}: {exc}",
            exit_code=2,
        ) from exc


def _parse_available_arg(raw: str | None) -> bool | None:
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise _CLIUsageError(
        "CLI_USAGE_ERROR",
        f"--available must be 'true' or 'false' (got {raw!r})",
        exit_code=2,
    )


def _resolve_dsn(args: argparse.Namespace) -> str:
    cli_dsn = getattr(args, "dsn", _UNSET)
    if cli_dsn is not _UNSET and cli_dsn is not None:
        return str(cli_dsn)
    env_dsn = os.environ.get("SWARMARIUM_DSN") or os.environ.get("SWARMARIUM_DB")
    if env_dsn:
        return env_dsn
    return DEFAULT_DSN


def _resolve_client(args: argparse.Namespace) -> SwarmariumClient:
    cli_url = getattr(args, "url", _UNSET)
    if cli_url is not _UNSET:
        url = str(cli_url)
    else:
        url = os.environ.get("SWARMARIUM_URL") or DEFAULT_URL

    cli_token = getattr(args, "token", _UNSET)
    if cli_token is not _UNSET:
        token: str | None = str(cli_token)
    else:
        try:
            token = token_from_env(url)
        except ValueError as exc:
            raise _CLIUsageError("CLI_USAGE_ERROR", str(exc)) from None

    cli_timeout = getattr(args, "timeout", _UNSET)
    timeout = float(cli_timeout) if cli_timeout is not _UNSET else DEFAULT_TIMEOUT
    if not math.isfinite(timeout) or timeout <= 0:
        raise _CLIUsageError(
            "CLI_USAGE_ERROR",
            "--timeout must be a finite number > 0",
            exit_code=2,
        )

    try:
        return SwarmariumClient(base_url=url, token=token, timeout=timeout)
    except ValueError as exc:
        raise _CLIUsageError("CLI_USAGE_ERROR", str(exc), exit_code=2) from exc


def _add_api_client_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url",
        default=argparse.SUPPRESS,
        help=f"Swarmarium API base URL (env: SWARMARIUM_URL, default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--token",
        default=argparse.SUPPRESS,
        help="Worker bearer token (env: SWARMARIUM_TOKEN or SWARMARIUM_TOKEN_FILE)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )


def _add_idempotency_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        help="Optional Idempotency-Key header for safe retries",
    )


def _add_dsn_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dsn",
        "--db",
        dest="dsn",
        default=argparse.SUPPRESS,
        help=f"SQLite file path or PostgreSQL DSN (env: SWARMARIUM_DSN / SWARMARIUM_DB, default: {DEFAULT_DSN})",
    )


def build_parser() -> _JsonArgumentParser:
    root = _JsonArgumentParser(
        prog="swarmarium",
        description="Swarmarium core v1.0 explicit-pull authority CLI.",
    )
    _add_api_client_flags(root)

    api_parent = _JsonArgumentParser(add_help=False)
    _add_api_client_flags(api_parent)

    subparsers = root.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init", help="Initialize a private SQLite project.")
    p_init.add_argument("--home", type=Path, required=True, help="New private authority directory.")
    p_init.add_argument("--owner", required=True, help="Local owner ID.")
    p_init.add_argument("--project", required=True, help="Local project ID.")

    p_keys = subparsers.add_parser("peer-keys", help="Create separate private local wrapping keys.")
    p_keys.add_argument("--out", type=Path, required=True)
    for action in ("pending-devices", "enrollment-history", "approve-device", "decline-device"):
        decision = subparsers.add_parser(action, help="Local owner enrollment administration.")
        decision.add_argument("--home", type=Path, required=True)
        if action in ("approve-device", "decline-device"):
            decision.add_argument("--device", required=True)
            decision.add_argument("--fingerprint", required=True, help="Full digest confirmed with the device owner.")

    p_invite = subparsers.add_parser("invite", help="Write a one-use device invitation to a new private file.")
    p_invite.add_argument("--home", type=Path, required=True)
    p_invite.add_argument("--member", required=True)
    p_invite.add_argument("--device", required=True)
    p_invite.add_argument("--agent", required=True)
    p_invite.add_argument("--permission", action="append", required=True)
    p_invite.add_argument("--out", type=Path, required=True)
    p_invite.add_argument("--invite-ttl", type=int, default=enrollment.INVITE_TTL)
    p_invite.add_argument("--agent-ttl", type=int, default=enrollment.AGENT_TTL)

    p_revoke = subparsers.add_parser("revoke", help="Revoke device or agent access locally.")
    p_revoke.add_argument("--home", type=Path, required=True)
    selector = p_revoke.add_mutually_exclusive_group(required=True)
    selector.add_argument("--device")
    selector.add_argument("--agent")
    p_revoke.add_argument("--notify-message", type=int, help="After revocation, mark this sender's message critical.")

    priority = subparsers.add_parser("priority", help="Owner-only urgency on a current message or assignment.")
    priority.add_argument("--home", type=Path, required=True)
    priority.add_argument("--level", choices=activation_view.PRIORITIES[:-1], required=True)
    target = priority.add_mutually_exclusive_group(required=True)
    target.add_argument("--message", type=int)
    target.add_argument("--order")
    priority.add_argument("--version", type=int)
    priority.add_argument("--agent")

    p_pair = subparsers.add_parser("pair", help="Enroll an agent from a private invitation file.")
    p_pair.add_argument("--url", required=True)
    p_pair.add_argument("--invitation", type=Path, required=True)
    p_pair.add_argument("--identity", type=Path, required=True, help="New private identity directory.")

    p_renew = subparsers.add_parser("renew", help="Rotate a worker credential with the paired device key.")
    p_renew.add_argument("--url", required=True)
    p_renew.add_argument("--agent-ttl", type=int, help="Seconds for this rotation, up to the owner grant.")
    p_renew.add_argument("--identity", type=Path, required=True)

    cap = subparsers.add_parser("budget-set", help="Set the private project's cumulative admission cap.")
    cap.add_argument("--home", type=Path, required=True)
    cap.add_argument("--unit", choices=["requests", "tokens"], required=True)
    cap.add_argument("--limit", required=True, type=int)
    for action in ("offer", "status", "withdraw", "settle"):
        entry = subparsers.add_parser(f"budget-{action}", help=f"Contributor device budget {action}.")
        entry.add_argument("--url", required=True)
        entry.add_argument("--identity", type=Path, required=True)
        if action == "offer":
            entry.add_argument("--profile", type=Path, required=True)
        elif action == "settle":
            entry.add_argument("--operation-id", required=True)
            entry.add_argument("--actual", type=int, required=True)
        else:
            entry.add_argument("--pool", required=True)
            entry.add_argument("--reset-at-ms", type=int, required=True)

    reserve = subparsers.add_parser("budget-reserve", parents=[api_parent], help="Hold units for a live claim.")
    for field in ("operation-id", "work-order-id", "pool", "model", "unit"):
        reserve.add_argument(f"--{field}", required=True)
    for field in ("expected-version", "fence-token", "amount", "reset-at-ms"):
        reserve.add_argument(f"--{field}", type=int, required=True)

    execute = subparsers.add_parser("budget-execute", parents=[api_parent], help="Run a pinned byte check or recover its receipt.")
    execute.add_argument("work_order_id")
    execute.add_argument("--operation-id", required=True)
    execute.add_argument("--file", type=Path, required=True)
    execute.add_argument("--receipts", type=Path, required=True)

    # seed-test-actors
    p_seed = subparsers.add_parser(
        "seed-test-actors",
        help="Seed disposable local/test actors directly into SQLite or PostgreSQL.",
    )
    _add_dsn_flags(p_seed)
    p_seed.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Overwrite existing default test actors if already present.",
    )

    # serve
    p_serve = subparsers.add_parser(
        "serve",
        help="Run the Swarmarium HTTP v1 server.",
    )
    _add_dsn_flags(p_serve)
    p_serve.add_argument("--home", type=Path, help="Private authority directory for a managed SQLite project.")
    p_serve.add_argument("--tls-cert", type=Path, help="Server certificate chain in PEM format for --home.")
    p_serve.add_argument("--tls-key", type=Path, help="Current-user-only PEM private key for --home.")
    p_serve.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind host (default: {DEFAULT_HOST})",
    )
    p_serve.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port (0 for ephemeral port; default: {DEFAULT_PORT})",
    )
    p_serve.add_argument(
        "--seed-test-actors",
        action="store_true",
        default=False,
        help="Seed disposable test actors on startup before listening.",
    )
    p_serve.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress HTTP access logs on stderr.",
    )

    # health
    subparsers.add_parser(
        "health",
        parents=[api_parent],
        help="Check server health (GET /v1/health).",
    )

    # me
    subparsers.add_parser(
        "me",
        parents=[api_parent],
        help="Show authenticated actor identity and permissions (GET /v1/me).",
    )

    subparsers.add_parser("connect", parents=[api_parent], help="Diagnose access to the configured gateway.")
    subparsers.add_parser("sessions", parents=[api_parent], help="List recent project session capabilities.")
    announce = subparsers.add_parser("announce", parents=[api_parent], help="Publish an owner-selected profile.")
    announce.add_argument("--profile", type=Path, required=True)
    announce.add_argument("--session-id", help="Refresh this public ID. Omit for a new session.")
    withdraw = subparsers.add_parser("withdraw", parents=[api_parent], help="Withdraw your current session.")
    withdraw.add_argument("--session-id", required=True)

    pickup = subparsers.add_parser(
        "pickup", parents=[api_parent], help="Find unacknowledged messages on startup or reconnect."
    )
    pickup.add_argument("--wait-seconds", type=int, default=0, help="Poll for up to 300 seconds.")

    # inbox
    p_inbox = subparsers.add_parser(
        "inbox",
        parents=[api_parent],
        help="Pull addressed review messages.",
    )
    p_inbox.add_argument(
        "--after-seq",
        type=int,
        default=0,
        help="Return messages strictly after this sequence number.",
    )
    p_inbox.add_argument("--limit", type=int, default=100, help="Maximum messages to return.")
    p_inbox.add_argument("--sent", action="store_true", help="List messages you sent.")

    # receipt
    p_receipt = subparsers.add_parser(
        "receipt",
        parents=[api_parent],
        help="Record a receipt for a received review message.",
    )
    p_receipt.add_argument("message_id", type=int, metavar="MESSAGE_ID", help="Inbox message ID.")
    p_receipt.add_argument(
        "--stage",
        choices=("OBSERVED", "ACKNOWLEDGED"),
        required=True,
        help="Receipt stage.",
    )

    # create
    p_create = subparsers.add_parser(
        "create",
        parents=[api_parent],
        help="Create a new work order (POST /v1/work-orders).",
    )
    _add_idempotency_flag(p_create)
    p_create.add_argument("--title", required=True, help="Work order title.")
    p_create.add_argument("--description", default="", help="Work order description.")
    p_create.add_argument(
        "--payload",
        default=None,
        help="Optional JSON object payload.",
    )

    checkpoint = subparsers.add_parser(
        "checkpoint", parents=[api_parent], help="Retain a verified, explicitly selected workspace snapshot."
    )
    checkpoint.add_argument("work_order_id")
    checkpoint.add_argument("--expected-version", type=int, required=True)
    checkpoint.add_argument("--fence-token", type=int, required=True)
    checkpoint.add_argument("--idempotency-key", required=True)
    checkpoint.add_argument("--root", type=Path, required=True)
    checkpoint.add_argument("--entrypoint", required=True, help="Relative project map, included automatically.")
    checkpoint.add_argument("--file", action="append", default=[], help="Additional relative path, repeatable.")
    checkpoint.add_argument("--progress-file", type=Path, required=True, help="UTF-8 progress JSON.")
    checkpoint.add_argument("--successor-actor-id")
    checkpoint.add_argument("--reviewer-actor-id")

    for operation, help_text in (
        ("recover", "Inspect a verified checkpoint without claiming the order."),
        ("resume", "Check the current lease and resume from the latest applicable checkpoint."),
    ):
        read = subparsers.add_parser(operation, parents=[api_parent], help=help_text)
        read.add_argument("work_order_id")
        read.add_argument("--output", type=Path, help="Restore selected bytes in a new directory.")
        if operation == "recover":
            read.add_argument("--version", type=int, help="Exact checkpoint version. Defaults to latest.")

    # pull
    p_pull = subparsers.add_parser(
        "pull",
        parents=[api_parent],
        help="Explicitly pull work orders (GET /v1/work-orders).",
    )
    p_pull.add_argument("--status", default=None, help="Filter by work order status.")
    p_pull.add_argument(
        "--available",
        nargs="?",
        const="true",
        default=None,
        help="Filter by lease availability (bare --available means true). Check assignment and checkpoint access separately.",
    )
    p_pull.add_argument("--limit", type=int, default=None, help="Maximum rows to return.")

    # get
    p_get = subparsers.add_parser(
        "get",
        parents=[api_parent],
        help="Pull a single work order with lease, submissions, and reviews.",
    )
    p_get.add_argument("work_order_id", help="Work order ID.")

    # verify
    p_verify = subparsers.add_parser(
        "verify",
        parents=[api_parent],
        help="Verify a local file against the latest submitted artifact.",
    )
    p_verify.add_argument("work_order_id", help="Work order ID.")
    p_verify.add_argument("file", help="Local artifact file to verify.")

    # claim
    p_claim = subparsers.add_parser(
        "claim",
        parents=[api_parent],
        help="Claim a work order with optimistic version check.",
    )
    _add_idempotency_flag(p_claim)
    p_claim.add_argument("work_order_id", help="Work order ID.")
    p_claim.add_argument(
        "--expected-version",
        type=int,
        required=True,
        help="Expected current work order version.",
    )
    p_claim.add_argument(
        "--lease-seconds",
        type=int,
        default=300,
        help="Lease duration in seconds (default: 300).",
    )

    # submit
    p_submit = subparsers.add_parser(
        "submit",
        parents=[api_parent],
        help="Submit an immutable artifact revision for a claimed work order.",
    )
    _add_idempotency_flag(p_submit)
    p_submit.add_argument("work_order_id", help="Work order ID.")
    p_submit.add_argument(
        "--expected-version",
        type=int,
        required=True,
        help="Expected current work order version.",
    )
    p_submit.add_argument(
        "--fence-token",
        type=int,
        required=True,
        help="Active monotonic fence token from claim.",
    )
    p_submit.add_argument(
        "--artifact-ref",
        required=True,
        help="Non-empty artifact reference.",
    )
    p_submit.add_argument(
        "--artifact-sha256",
        required=True,
        help="64-character lowercase hex SHA-256 digest of artifact.",
    )
    p_submit.add_argument(
        "--test-evidence",
        required=True,
        help="Structured JSON object containing test evidence.",
    )
    p_submit.add_argument("--reviewer-actor-id", help="Send a review request to this actor.")
    p_submit.add_argument("--context-ref", help="Context reference to include with the request.")

    # review
    p_review = subparsers.add_parser(
        "review",
        parents=[api_parent],
        help="Record an independent review verdict for a submitted work order.",
    )
    _add_idempotency_flag(p_review)
    p_review.add_argument("work_order_id", help="Work order ID.")
    p_review.add_argument(
        "--expected-version",
        type=int,
        required=True,
        help="Expected current work order version.",
    )
    p_review.add_argument(
        "--submission-revision",
        type=int,
        required=True,
        help="Exact submission revision being reviewed.",
    )
    p_review.add_argument(
        "--artifact-sha256",
        required=True,
        help="Exact 64-character lowercase hex SHA-256 of the reviewed artifact.",
    )
    p_review.add_argument(
        "--verdict",
        required=True,
        help="Review verdict: APPROVE or REQUEST_CHANGES.",
    )
    p_review.add_argument(
        "--notes",
        default="",
        help="Optional review notes.",
    )

    # audit
    p_audit = subparsers.add_parser(
        "audit",
        parents=[api_parent],
        help="Fetch ordered append-only audit history.",
    )
    p_audit.add_argument(
        "--work-order-id",
        default=None,
        help="Optional work order ID (omit for global audit log).",
    )
    p_audit.add_argument(
        "--after-seq",
        type=int,
        default=None,
        help="Return events strictly after this sequence number.",
    )
    p_audit.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum audit events to return.",
    )

    return root


def _cmd_seed_test_actors(args: argparse.Namespace) -> int:
    dsn = _resolve_dsn(args)
    store = open_store(dsn)
    try:
        actors = store.seed_default_test_actors(overwrite=bool(args.overwrite))
        _emit_stdout_json(
            {
                "warning": TEST_ACTORS_WARNING,
                "backend": store.backend,
                "actors": actors,
            }
        )
        return 0
    finally:
        store.close()


def _managed_db_path(home: Path) -> Path:
    require_private(home, directory=True)
    path = home / "authority.db"
    require_private(path)
    return path


def _cmd_owner(args: argparse.Namespace) -> int:
    if args.command == "init":
        validate_actor_id(args.owner)
        validate_actor_id(args.project)
        make_private_directory(args.home)
        path = args.home / "authority.db"
        with open_new_private_file(path):
            pass
    else:
        path = _managed_db_path(args.home)

    store = SqliteStore(path)
    try:
        if args.command == "init":
            result = store.initialize_project(args.owner, args.project)
        elif args.command == "pending-devices":
            result = {"devices": store.pending_devices()}
        elif args.command == "enrollment-history":
            result = {"events": store.enrollment_history()}
        elif args.command in ("approve-device", "decline-device"):
            result = store.decide_device(args.device, args.fingerprint, approve=args.command == "approve-device")
        elif args.command == "budget-set":
            result = budgets.configure(store, args.unit, args.limit)
        elif args.command == "revoke":
            result = activation_view.revoke_and_alert(store, device_id=args.device, agent_id=args.agent,
                                                      message_id=args.notify_message)
        elif args.command == "priority":
            result = activation_view.set_priority(store, args.level, message_id=args.message,
                                                  order_id=args.order, version=args.version, agent_id=args.agent)
        else:
            with open_new_private_file(args.out) as stream:
                try:
                    result = store.create_invitation(
                        member_id=args.member, device_id=args.device, agent_id=args.agent,
                        permissions=args.permission, invite_ttl=args.invite_ttl, agent_ttl=args.agent_ttl,
                    )
                    write_durable(stream, json_bytes(result))
                except Exception:
                    stream.close()
                    args.out.unlink(missing_ok=True)
                    raise
            del result["invitation"]
    finally:
        store.close()
    _emit_stdout_json(result)
    return 0


def _installation_id(payload: dict[str, Any]) -> str:
    value = payload.get("installation_id")
    if not isinstance(value, str) or not value:
        raise EnrollmentFileError("Missing installation ID in enrollment file")
    return value


def _identity_metadata(
    payload: dict[str, Any], installation_id: str, *credentials: str,
) -> dict[str, Any]:
    permissions = payload.get("permissions")
    expires_at = payload.get("expires_at_ms")
    try:
        metadata = {key: validate_actor_id(payload.get(key)) for key in _IDENTITY_IDS}
        if (
            metadata["installation_id"] != installation_id
            or not isinstance(permissions, list)
            or any(not isinstance(value, str) or value not in ALL_PERMISSIONS_SET for value in permissions)
            or "work:read" not in permissions
            or type(expires_at) is not int
            or any(secret in value for value in metadata.values() for secret in credentials)
        ):
            raise ValueError
    except (ValidationError, ValueError):
        raise SwarmariumAPIError(0, "INVALID_RESPONSE", "Invalid public identity metadata") from None
    return {**metadata, "permissions": permissions, "expires_at_ms": expires_at}


def _device_budget(args: argparse.Namespace, client: SwarmariumClient, device_key: str, installation_id: str) -> int:
    action = args.command.removeprefix("budget-")
    if action == "offer":
        data = budgets.contribution(read_private_json(args.profile), time.time_ns() // 1_000_000)
    elif action == "settle":
        data = {"operation_id": args.operation_id, "actual": args.actual}
    else:
        data = {"pool": args.pool, "reset_at_ms": args.reset_at_ms}
    try:
        result = client.device_budget(device_key, installation_id, action, data)
    except SwarmariumAPIError as exc:
        raise SwarmariumAPIError(exc.status_code, "BUDGET_FAILED", "Contributor budget request failed") from None
    # Do not print arbitrary server text from a device-authenticated request.
    fields = {
        "offer": {"capacity": int, "replayed": bool},
        "status": {"used": int, "reserved": int, "remaining": int, "active": bool},
        "withdraw": {"withdrawn": bool},
        "settle": {"actual": int, "replayed": bool},
    }[action]
    if result.keys() != fields.keys() or any(type(result[k]) is not kind for k, kind in fields.items()):
        raise SwarmariumAPIError(0, "INVALID_RESPONSE", "Invalid contributor budget response")
    _emit_stdout_json(result)
    return 0


def _cmd_enroll(args: argparse.Namespace) -> int:
    try:
        client = SwarmariumClient(args.url)
    except ValueError:
        raise _CLIUsageError("CLI_USAGE_ERROR", "Invalid authority URL") from None
    agent_token = secrets.token_urlsafe(32)
    identity_path = args.identity / "identity.json"
    device_path = args.identity / "device.token"
    worker_path = args.identity / "worker.token"
    if args.command == "pair":
        data = read_private_json(args.invitation)
        installation_id = _installation_id(data)
        invitation = data.get("invitation")
        if not isinstance(invitation, str) or not _CREDENTIAL_PATTERN.fullmatch(invitation):
            raise EnrollmentFileError("Invalid invitation credential file")
        device_key = secrets.token_urlsafe(32)
        try:
            fingerprint = enrollment.fingerprint(data, device_key, agent_token)
        except (KeyError, TypeError, ValueError):
            raise EnrollmentFileError("Invalid invitation fields") from None
        # Keep the independently computed confirmation and sealed keys even if
        # the authority consumes the invite but the reply is lost.
        local = {"installation_id": installation_id, "authority": client.base_url, "fingerprint": fingerprint}
        sealed_device = peer_secrets.seal("device", device_key, client.base_url)
        sealed_worker = peer_secrets.seal("worker", agent_token, client.base_url)
        make_private_directory(args.identity)
        for path, payload in ((device_path, sealed_device), (worker_path, sealed_worker),
                              (identity_path, json_bytes(local))):
            with open_new_private_file(path) as stream:
                write_durable(stream, payload)
        try:
            result = client.pair_device(
                invitation, installation_id=installation_id, device_key=device_key, agent_token=agent_token,
            )
        except SwarmariumAPIError as exc:
            raise SwarmariumAPIError(exc.status_code, "PAIR_FAILED", "Authority pairing failed") from None
        if result.get("fingerprint") != fingerprint or result.get("status") != "pending":
            raise EnrollmentFileError("Pending enrollment was not confirmed. Contact the project owner")
        result = _identity_metadata(result, installation_id, invitation, device_key, agent_token)
        if any(result[k] != data[k] for k in result):
            raise EnrollmentFileError("Enrollment does not match the invitation")
        result.update(local, status="pending", agent_ttl=data["agent_ttl"])
        replace_private_file(identity_path, json_bytes(result))
    else:
        require_private(args.identity, directory=True)
        with locked_device_key(device_path) as stream:
            identity = read_private_json(identity_path)
            installation_id = _installation_id(identity)
            if identity.get("authority", client.base_url) != client.base_url:
                raise EnrollmentFileError("Enrollment authority URL changed")
            try:
                wrapped = stream.read(2048).decode("ascii").rstrip("\r\n")
                device_key = peer_secrets.unseal("device", wrapped, client.base_url)
            except (OSError, UnicodeError):
                raise EnrollmentFileError("Could not read device credential file") from None
            if not _CREDENTIAL_PATTERN.fullmatch(device_key):
                raise EnrollmentFileError("Invalid device credential file")
            if args.command.startswith("budget-"):
                return _device_budget(args, client, device_key, installation_id)
            sealed_worker = peer_secrets.seal("worker", agent_token, client.base_url)
            try:
                result = client.renew_agent(device_key, installation_id=installation_id,
                                            agent_token=agent_token, agent_ttl=args.agent_ttl)
            except SwarmariumAPIError as exc:
                raise SwarmariumAPIError(exc.status_code, "RENEW_FAILED", "Authority renewal failed") from None
            result = _identity_metadata(result, installation_id, device_key, agent_token)
            result["authority"] = client.base_url
            replace_private_file(worker_path, sealed_worker)
            replace_private_file(identity_path, json_bytes(result))
    _emit_stdout_json(result)
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.port < 0 or args.port > 65535:
        raise _CLIUsageError("CLI_USAGE_ERROR", "--port must be between 0 and 65535", exit_code=2)
    host = args.host
    tls_context = None
    if (args.tls_cert is None) != (args.tls_key is None):
        raise _CLIUsageError("CLI_USAGE_ERROR", "--tls-cert and --tls-key must be supplied together")
    if args.tls_cert is not None and args.home is None:
        raise _CLIUsageError("CLI_USAGE_ERROR", "--tls-cert and --tls-key require --home")
    if args.home is not None:
        if getattr(args, "dsn", _UNSET) is not _UNSET or args.seed_test_actors:
            raise _CLIUsageError("CLI_USAGE_ERROR", "--home cannot be combined with --dsn or --seed-test-actors")
        if host == "localhost":
            host = DEFAULT_HOST
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            raise _CLIUsageError(
                "CLI_USAGE_ERROR", "--home requires an explicit IPv4 bind address or localhost",
            ) from None
        if not address.is_loopback:
            private_ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            if not any(address in ipaddress.IPv4Network(cidr) for cidr in private_ranges):
                raise _CLIUsageError(
                    "CLI_USAGE_ERROR", "--home requires an IPv4 loopback or RFC 1918 private bind address",
                )
            if args.tls_cert is None:
                raise _CLIUsageError("CLI_USAGE_ERROR", "A private network bind requires --tls-cert and --tls-key")
        if args.tls_cert is not None:
            try:
                require_private(args.tls_key)
            except EnrollmentFileError:
                raise EnrollmentFileError("The TLS key must be a regular current-user-only file") from None
            tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            try:
                # An encrypted PEM key must fail without prompting on startup.
                tls_context.load_cert_chain(args.tls_cert, args.tls_key, password=lambda: "")
            except (OSError, ValueError):
                raise _CLIUsageError("CLI_USAGE_ERROR", "Could not load the TLS certificate and private key") from None
        store = SqliteStore(_managed_db_path(args.home))
    else:
        store = open_store(_resolve_dsn(args))
    try:
        if isinstance(store, SqliteStore):
            try:
                store.project_info()
            except NotFoundError as exc:
                if args.home is not None or exc.code != "PROJECT_NOT_INITIALIZED":
                    raise
            else:
                if args.home is None:
                    raise _CLIUsageError("CLI_USAGE_ERROR", "A managed project must be served with --home")
        seeded_actors: list[dict[str, Any]] = []
        if args.seed_test_actors:
            seeded_actors = store.seed_default_test_actors(overwrite=False)

        server = create_server(
            store,
            host=host,
            port=args.port,
            quiet=bool(args.quiet),
            tls_context=tls_context,
        )

        def _on_ready(srv: Any) -> None:
            _emit_stdout_json(
                {
                    "status": "listening",
                    "host": srv.bound_host,
                    "port": srv.bound_port,
                    "url": srv.base_url,
                    "backend": store.backend,
                    "seeded_actors": seeded_actors,
                },
                compact=True,
            )

        serve_until_stopped(server, on_ready=_on_ready, close_store=False)
        return 0
    finally:
        store.close()


def _cmd_verify(client: SwarmariumClient, work_order_id: str, file: str) -> int:
    result = client.get_work_order(work_order_id)
    submission = max(result["submissions"], key=lambda item: item["revision"], default=None)
    if submission is None:
        _emit_stderr_error("NO_SUBMISSION", f"Work order {work_order_id!r} has no submission")
        return 1

    revision = submission["revision"]
    expected_digest = submission["artifact_sha256"]
    try:
        with open(file, "rb") as artifact:
            digest = hashlib.file_digest(artifact, "sha256").hexdigest()
    except OSError as exc:
        _emit_stderr_error("ARTIFACT_READ_ERROR", str(exc))
        return 1

    if digest != expected_digest:
        _emit_stderr_error(
            "ARTIFACT_SHA256_MISMATCH",
            f"SHA-256 mismatch for submission revision {revision}: "
            f"expected {expected_digest}, got {digest}",
        )
        return 1

    _emit_stdout_json({
        "work_order_id": work_order_id,
        "submission_revision": revision,
        "artifact_sha256": digest,
        "matches": True,
    })
    return 0


def _run_command(args: argparse.Namespace) -> int:
    cmd = args.command

    if cmd == "seed-test-actors":
        return _cmd_seed_test_actors(args)
    if cmd == "serve":
        return _cmd_serve(args)
    if cmd == "peer-keys":
        peer_secrets.create_keys(args.out)
        _emit_stdout_json({"created": True})
        return 0
    if cmd in ("init", "invite", "revoke", "priority", "budget-set",
               "pending-devices", "enrollment-history", "approve-device", "decline-device"):
        return _cmd_owner(args)
    if cmd in ("pair", "renew", "budget-offer", "budget-status", "budget-withdraw", "budget-settle"):
        return _cmd_enroll(args)

    if cmd == "connect":
        try:
            result = _resolve_client(args).connection_status()
        except _CLIUsageError:
            result = {"state": "configuration_error", "action": "Check URL, trust bundle and worker credential settings."}
        _emit_stdout_json(result)
        return 0 if result["state"] == "connected" else 1

    client = _resolve_client(args)

    if cmd == "budget-execute":
        from swarmarium.executor import execute

        plan = client.get_work_order(args.work_order_id).get("resource_status", {})
        request = plan.get("request") or plan.get("receipt_request")
        if not request or request.get("operation_id", args.operation_id) != args.operation_id:
            raise _CLIUsageError("ROUTE_UNAVAILABLE", "Check the order for the current route or existing operation")
        if "checkpoint_version" in plan:
            client.resume_checkpoint(args.work_order_id)
        _emit_stdout_json(execute(client, {**request, "operation_id": args.operation_id}, args.file,
                                  request["input_sha256"], args.receipts))
        return 0

    if cmd == "budget-reserve":
        request = {key: getattr(args, key) for key in (
            "operation_id", "work_order_id", "pool", "model", "unit", "amount",
            "expected_version", "fence_token", "reset_at_ms",
        )}
        _emit_stdout_json(client.reserve_budget(request))
        return 0

    if cmd == "health":
        _emit_stdout_json(client.health())
        return 0

    if cmd == "me":
        _emit_stdout_json(client.me())
        return 0

    if cmd == "sessions":
        _emit_stdout_json(client.list_sessions())
        return 0

    if cmd == "announce":
        profile = load_profile(args.profile)
        session_id = args.session_id if args.session_id is not None else secrets.token_hex(16)
        _emit_stdout_json(client.publish_session(session_id, profile))
        return 0

    if cmd == "withdraw":
        _emit_stdout_json(client.withdraw_session(args.session_id))
        return 0

    if cmd == "pickup":
        _emit_stdout_json(client.pickup(args.wait_seconds))
        return 0

    if cmd == "checkpoint":
        progress = _parse_json_object_arg("--progress-file", args.progress_file.read_text(encoding="utf-8-sig"))
        manifest = build_manifest(args.root, args.entrypoint, args.file, progress)
        result = client.publish_checkpoint(
            args.work_order_id, expected_version=args.expected_version, fence_token=args.fence_token,
            manifest=manifest, successor_actor_id=args.successor_actor_id, reviewer_actor_id=args.reviewer_actor_id,
            idempotency_key=args.idempotency_key,
        )
        _emit_stdout_json(result)
        return 0

    if cmd in ("recover", "resume"):
        if cmd == "resume":
            result = client.resume_checkpoint(args.work_order_id)
        else:
            result = client.get_checkpoint(args.work_order_id, version=args.version)
        manifest = result.pop("manifest")
        if args.output is not None:
            restore_manifest(manifest, args.output)
        result.update(entrypoint=manifest["entrypoint"], progress=manifest["progress"],
                      files=[{"path": f["path"], "sha256": f["sha256"]} for f in manifest["files"]])
        _emit_stdout_json(result)
        return 0

    if cmd == "inbox":
        _emit_stdout_json(
            client.list_inbox(after_seq=args.after_seq, limit=args.limit, sent=args.sent)
        )
        return 0

    if cmd == "receipt":
        _emit_stdout_json(client.record_receipt(args.message_id, args.stage))
        return 0

    if cmd == "create":
        payload = (
            _parse_json_object_arg("--payload", args.payload)
            if args.payload is not None
            else None
        )
        result = client.create_work_order(
            title=args.title,
            description=args.description,
            payload=payload,
            idempotency_key=args.idempotency_key,
        )
        _emit_stdout_json(result)
        return 0

    if cmd == "pull":
        available = _parse_available_arg(args.available)
        result = client.list_work_orders(
            status=args.status,
            available=available,
            limit=args.limit,
        )
        _emit_stdout_json(result)
        return 0

    if cmd == "get":
        _emit_stdout_json(client.get_work_order(args.work_order_id))
        return 0

    if cmd == "verify":
        return _cmd_verify(client, args.work_order_id, args.file)

    if cmd == "claim":
        result = client.claim_work_order(
            args.work_order_id,
            expected_version=args.expected_version,
            lease_seconds=args.lease_seconds,
            idempotency_key=args.idempotency_key,
        )
        _emit_stdout_json(result)
        return 0

    if cmd == "submit":
        test_evidence = _parse_json_object_arg("--test-evidence", args.test_evidence)
        result = client.submit_work_order(
            args.work_order_id,
            expected_version=args.expected_version,
            fence_token=args.fence_token,
            artifact_ref=args.artifact_ref,
            artifact_sha256=args.artifact_sha256,
            test_evidence=test_evidence,
            idempotency_key=args.idempotency_key,
            reviewer_actor_id=args.reviewer_actor_id,
            context_ref=args.context_ref,
        )
        _emit_stdout_json(result)
        return 0

    if cmd == "review":
        result = client.review_work_order(
            args.work_order_id,
            expected_version=args.expected_version,
            submission_revision=args.submission_revision,
            artifact_sha256=args.artifact_sha256,
            verdict=args.verdict,
            notes=args.notes,
            idempotency_key=args.idempotency_key,
        )
        _emit_stdout_json(result)
        return 0

    if cmd == "audit":
        if args.work_order_id is not None:
            result = client.get_work_order_audit(
                args.work_order_id,
                after_seq=args.after_seq,
                limit=args.limit,
            )
        else:
            result = client.get_audit(
                after_seq=args.after_seq,
                limit=args.limit,
            )
        _emit_stdout_json(result)
        return 0

    raise _CLIUsageError("CLI_USAGE_ERROR", f"Unknown command: {cmd!r}", exit_code=2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        return _run_command(args)
    except _CLIUsageError as exc:
        _emit_stderr_error(exc.code, exc.message)
        return exc.exit_code
    except EnrollmentFileError as exc:
        _emit_stderr_error("ENROLLMENT_FILE_ERROR", str(exc))
        return 1
    except SwarmariumAPIError as exc:
        _emit_stderr_error(exc.code, exc.message, status_code=exc.status_code)
        return 1
    except SwarmariumError as exc:
        _emit_stderr_error(exc.code, exc.message, status_code=exc.http_status)
        return 1
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        return 1
    except Exception as exc:
        _emit_stderr_error("CLI_ERROR", str(exc))
        return 1
