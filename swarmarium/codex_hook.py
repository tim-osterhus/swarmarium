"""Opt-in Codex CLI lifecycle hook for next-turn inbox notices."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys

from .capabilities import load_profile
from .client import SwarmariumAPIError, SwarmariumClient, token_from_env
from .models import ValidationError

_EVENTS = ("SessionStart", "UserPromptSubmit", "SessionEnd")
_PENDING_NOTICE = "Use Swarmarium pickup to inspect pending messages for this worker."
_DIAGNOSTIC = "Swarmarium Codex hook could not complete. Check the owner-configured connection and profile."


def main() -> int:
    url = os.environ.get("SWARMARIUM_URL")
    token_path = os.environ.get("SWARMARIUM_TOKEN_FILE")
    profile_path = os.environ.get("SWARMARIUM_PROFILE")
    if not (url and token_path and profile_path):
        return 0

    try:
        event = json.load(sys.stdin.buffer)
    except (OSError, ValueError, RecursionError):
        return 0
    if not isinstance(event, dict):
        return 0
    event_name = event.get("hook_event_name")
    host_session_id = event.get("session_id")
    if event_name not in _EVENTS or not isinstance(host_session_id, str) or not host_session_id.strip():
        return 0

    try:
        if not Path(token_path).is_absolute() or not Path(profile_path).is_absolute():
            raise ValueError("Configuration paths must be absolute")
        capabilities = load_profile(Path(profile_path))
        if capabilities["harness"] != "codex-cli" or capabilities["delivery"] != "next-turn":
            raise ValueError("Expected a Codex CLI next-turn profile")
        client = SwarmariumClient(url, token=token_from_env(), timeout=0.5)
        actor_id = client.me()["actor_id"]
        if not isinstance(actor_id, str) or not actor_id:
            raise ValueError("Expected a worker identity")
        session_key = json.dumps([client.base_url, actor_id, host_session_id]).encode("ascii")
        session_id = hashlib.sha256(session_key).hexdigest()
        if event_name == "SessionEnd":
            client.withdraw_session(session_id)
            return 0
        client.publish_session(session_id, capabilities)
        messages = client.pickup()["messages"]
        if not isinstance(messages, list):
            raise ValueError("Expected an inbox list")
    except (OSError, ValueError, KeyError, TypeError, RecursionError, SwarmariumAPIError, ValidationError):
        print(_DIAGNOSTIC, file=sys.stderr)
        return 0

    if messages:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": _PENDING_NOTICE,
            },
        }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
