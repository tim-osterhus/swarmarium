"""Shared limits and public device confirmation for owner-managed SQLite projects."""

import hashlib

from .auth import hash_token
from .models import canonical_json, validate_strict_int

INVITE_TTL = 1200
MAX_INVITE_TTL = 86400
AGENT_TTL = 86400
MAX_AGENT_TTL = 1209600


def invitation_seconds(value: int) -> int:
    return validate_strict_int(value, "invite_ttl", min_value=1, max_value=MAX_INVITE_TTL)


def worker_seconds(value: int) -> int:
    return validate_strict_int(value, "agent_ttl", min_value=1, max_value=MAX_AGENT_TTL)


def fingerprint(invite: dict, device_key: str, agent_token: str) -> str:
    """Computed independently at both endpoints. Only the digest is compared."""
    binding = {k: invite[k] for k in (
        "installation_id", "project_id", "member_id", "device_id", "agent_id",
        "permissions", "expires_at_ms", "agent_ttl",
    )}
    binding.update(purpose="swarmarium-enrollment-v1", invitation=hash_token(invite["invitation"]),
                   device=hash_token(device_key), worker=hash_token(agent_token))
    return hashlib.sha256(canonical_json(binding).encode("utf-8")).hexdigest()
