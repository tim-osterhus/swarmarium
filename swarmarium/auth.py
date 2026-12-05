"""Token hashing, constant-time verification, and disposable test actor fixtures."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

DUMMY_TOKEN_HASH: str = hashlib.sha256(
    b"swarmarium-constant-time-dummy-token"
).hexdigest()

# Disposable local/CI test actor fixtures. Tokens are NEVER persisted in plaintext;
# only their SHA-256 hex digests are stored in the database.
DEFAULT_TEST_ACTORS: tuple[dict[str, Any], ...] = (
    {
        "actor_id": "creator-1",
        "display_name": "Creator 1",
        "permissions": ("work:create", "work:read"),
        "token": "swarm-test-creator-1",
    },
    {
        "actor_id": "worker-a",
        "display_name": "Worker A",
        "permissions": ("work:claim", "work:read", "work:submit"),
        "token": "swarm-test-worker-a",
    },
    {
        "actor_id": "worker-b",
        "display_name": "Worker B",
        "permissions": ("work:claim", "work:read", "work:submit"),
        "token": "swarm-test-worker-b",
    },
    {
        "actor_id": "reviewer-1",
        "display_name": "Reviewer 1",
        "permissions": ("work:read", "work:review"),
        "token": "swarm-test-reviewer-1",
    },
    {
        "actor_id": "dual-1",
        "display_name": "Dual Worker/Reviewer 1",
        "permissions": ("work:claim", "work:read", "work:review", "work:submit"),
        "token": "swarm-test-dual-1",
    },
    {
        "actor_id": "reader-1",
        "display_name": "Reader 1",
        "permissions": ("work:read",),
        "token": "swarm-test-reader-1",
    },
)


def hash_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of a non-empty bearer token."""
    if not isinstance(raw_token, str) or not raw_token:
        raise ValueError("Token must be a non-empty string")
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_token(raw_token: str, stored_hash: str) -> bool:
    """Verify raw_token against stored_hash using constant-time hmac.compare_digest."""
    if not isinstance(raw_token, str) or not raw_token or not isinstance(stored_hash, str):
        hmac.compare_digest(DUMMY_TOKEN_HASH, DUMMY_TOKEN_HASH)
        return False
    candidate_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    return hmac.compare_digest(candidate_hash, stored_hash)


def default_test_actor_specs() -> list[dict[str, Any]]:
    """Return fresh mutable copies of the disposable default test actor definitions."""
    return [
        {
            "actor_id": spec["actor_id"],
            "display_name": spec["display_name"],
            "permissions": list(spec["permissions"]),
            "token": spec["token"],
        }
        for spec in DEFAULT_TEST_ACTORS
    ]
