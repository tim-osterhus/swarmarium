"""Swarmarium core v1.0 authority package."""

from __future__ import annotations

from .auth import DEFAULT_TEST_ACTORS, default_test_actor_specs, hash_token, verify_token
from .models import (
    ALL_PERMISSIONS,
    ALL_PERMISSIONS_SET,
    VALID_REVIEW_VERDICTS,
    VALID_WORK_ORDER_STATUSES,
    Actor,
    AuditEvent,
    AuditEventType,
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    LeaseInfo,
    MutationAction,
    MutationResult,
    NotFoundError,
    Review,
    ReviewVerdict,
    Submission,
    SwarmariumError,
    ValidationError,
    WorkOrder,
    WorkOrderStatus,
)
from .store import AuthorityStore, PostgresStore, SqliteStore, default_clock_ms, open_store

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "ALL_PERMISSIONS",
    "ALL_PERMISSIONS_SET",
    "VALID_REVIEW_VERDICTS",
    "VALID_WORK_ORDER_STATUSES",
    "DEFAULT_TEST_ACTORS",
    "default_test_actor_specs",
    "hash_token",
    "verify_token",
    "Actor",
    "AuditEvent",
    "AuditEventType",
    "AuthenticationError",
    "AuthorizationError",
    "BadRequestError",
    "ConflictError",
    "LeaseInfo",
    "MutationAction",
    "MutationResult",
    "NotFoundError",
    "Review",
    "ReviewVerdict",
    "Submission",
    "SwarmariumError",
    "ValidationError",
    "WorkOrder",
    "WorkOrderStatus",
    "AuthorityStore",
    "SqliteStore",
    "PostgresStore",
    "default_clock_ms",
    "open_store",
]
