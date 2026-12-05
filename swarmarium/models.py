"""Core domain models, constants, error hierarchy, and validators for Swarmarium."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import math
import re
from typing import Any, Iterable

ALL_PERMISSIONS: tuple[str, ...] = (
    "work:claim",
    "work:create",
    "work:read",
    "work:review",
    "work:submit",
)
ALL_PERMISSIONS_SET: frozenset[str] = frozenset(ALL_PERMISSIONS)


class WorkOrderStatus(StrEnum):
    OPEN = "OPEN"
    CLAIMED = "CLAIMED"
    SUBMITTED = "SUBMITTED"
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"


VALID_WORK_ORDER_STATUSES: frozenset[str] = frozenset(s.value for s in WorkOrderStatus)


class ReviewVerdict(StrEnum):
    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"


VALID_REVIEW_VERDICTS: frozenset[str] = frozenset(v.value for v in ReviewVerdict)


class AuditEventType(StrEnum):
    WORK_ORDER_CREATED = "WORK_ORDER_CREATED"
    WORK_ORDER_CLAIMED = "WORK_ORDER_CLAIMED"
    WORK_ORDER_SUBMITTED = "WORK_ORDER_SUBMITTED"
    WORK_ORDER_REVIEWED = "WORK_ORDER_REVIEWED"


class MutationAction(StrEnum):
    CREATE_WORK_ORDER = "create_work_order"
    CLAIM_WORK_ORDER = "claim_work_order"
    SUBMIT_WORK_ORDER = "submit_work_order"
    REVIEW_WORK_ORDER = "review_work_order"


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_IDEMPOTENCY_KEY_LEN = 128
_MIN_LEASE_SECONDS = 1
_MAX_LEASE_SECONDS = 86_400


class SwarmariumError(Exception):
    """Base domain error with structured code and HTTP status mapping."""

    default_http_status: int = 500
    default_code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = (
            self.default_http_status if http_status is None else http_status
        )

    def to_error_envelope(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


class BadRequestError(SwarmariumError):
    default_http_status = 400
    default_code = "BAD_REQUEST"


class AuthenticationError(SwarmariumError):
    default_http_status = 401
    default_code = "UNAUTHORIZED"


class AuthorizationError(SwarmariumError):
    default_http_status = 403
    default_code = "PERMISSION_DENIED"


class NotFoundError(SwarmariumError):
    default_http_status = 404
    default_code = "NOT_FOUND"


class ConflictError(SwarmariumError):
    default_http_status = 409
    default_code = "CONFLICT"


class ValidationError(SwarmariumError):
    default_http_status = 422
    default_code = "VALIDATION_ERROR"


@dataclass(frozen=True)
class Actor:
    actor_id: str
    display_name: str
    permissions: tuple[str, ...]
    active: bool
    token_hash: str
    created_at_ms: int
    updated_at_ms: int

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "display_name": self.display_name,
            "permissions": list(self.permissions),
            "active": self.active,
        }


@dataclass(frozen=True)
class LeaseInfo:
    holder_id: str
    fence_token: int
    claimed_at_ms: int
    lease_expires_at_ms: int
    status: str
    is_active: bool
    is_expired: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "holder_id": self.holder_id,
            "fence_token": self.fence_token,
            "claimed_at_ms": self.claimed_at_ms,
            "lease_expires_at_ms": self.lease_expires_at_ms,
            "status": self.status,
            "is_active": self.is_active,
            "is_expired": self.is_expired,
        }


@dataclass(frozen=True)
class WorkOrder:
    work_order_id: str
    title: str
    description: str
    payload: dict[str, Any]
    status: str
    version: int
    fence_token: int
    created_by: str
    active_holder_id: str | None
    claimed_at_ms: int | None
    lease_expires_at_ms: int | None
    latest_submission_rev: int
    created_at_ms: int
    updated_at_ms: int

    def lease_info(self, now_ms: int) -> LeaseInfo | None:
        if (
            self.status != WorkOrderStatus.CLAIMED
            or self.active_holder_id is None
            or self.claimed_at_ms is None
            or self.lease_expires_at_ms is None
        ):
            return None
        is_active = now_ms < self.lease_expires_at_ms
        return LeaseInfo(
            holder_id=self.active_holder_id,
            fence_token=self.fence_token,
            claimed_at_ms=self.claimed_at_ms,
            lease_expires_at_ms=self.lease_expires_at_ms,
            status="ACTIVE" if is_active else "EXPIRED",
            is_active=is_active,
            is_expired=not is_active,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_order_id": self.work_order_id,
            "title": self.title,
            "description": self.description,
            "payload": self.payload,
            "status": self.status,
            "version": self.version,
            "fence_token": self.fence_token,
            "created_by": self.created_by,
            "active_holder_id": self.active_holder_id,
            "claimed_at_ms": self.claimed_at_ms,
            "lease_expires_at_ms": self.lease_expires_at_ms,
            "latest_submission_rev": self.latest_submission_rev,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True)
class Submission:
    submission_id: str
    work_order_id: str
    revision: int
    submitter_actor_id: str
    fence_token: int
    artifact_ref: str
    artifact_sha256: str
    test_evidence: dict[str, Any]
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "work_order_id": self.work_order_id,
            "revision": self.revision,
            "submitter_actor_id": self.submitter_actor_id,
            "fence_token": self.fence_token,
            "artifact_ref": self.artifact_ref,
            "artifact_sha256": self.artifact_sha256,
            "test_evidence": self.test_evidence,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class Review:
    review_id: str
    work_order_id: str
    submission_revision: int
    artifact_sha256: str
    reviewer_actor_id: str
    verdict: str
    notes: str
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "work_order_id": self.work_order_id,
            "submission_revision": self.submission_revision,
            "artifact_sha256": self.artifact_sha256,
            "reviewer_actor_id": self.reviewer_actor_id,
            "verdict": self.verdict,
            "notes": self.notes,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class AuditEvent:
    seq: int
    event_type: str
    work_order_id: str
    actor_id: str
    version: int
    fence_token: int
    payload: dict[str, Any]
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_type": self.event_type,
            "work_order_id": self.work_order_id,
            "actor_id": self.actor_id,
            "version": self.version,
            "fence_token": self.fence_token,
            "payload": self.payload,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class MutationResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


class StrictJSONDecodeError(ValueError):
    """Raised when strict JSON object decoding fails."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        duplicate_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.duplicate_key = duplicate_key


def _reject_json_constant(token: str) -> Any:
    raise StrictJSONDecodeError(
        f"Non-standard JSON constant is not allowed: {token}",
        kind="invalid_json",
    )


def _parse_lossless_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise StrictJSONDecodeError(
            "JSON number overflows finite float range",
            kind="invalid_json",
        )
    mantissa = token.split("e", 1)[0].split("E", 1)[0]
    if value == 0.0 and any("1" <= ch <= "9" for ch in mantissa):
        raise StrictJSONDecodeError(
            "JSON number underflows finite float precision",
            kind="invalid_json",
        )
    try:
        exact_token = Decimal(token)
        roundtrip_value = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise StrictJSONDecodeError(
            f"Invalid JSON number: {exc}",
            kind="invalid_json",
        ) from exc
    if roundtrip_value != exact_token:
        raise StrictJSONDecodeError(
            "JSON number cannot be represented losslessly as float; pass precise values as strings",
            kind="invalid_json",
        )
    return value


def _reject_duplicate_json_object_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise StrictJSONDecodeError(
                f"Duplicate JSON object field: {key}",
                kind="duplicate_key",
                duplicate_key=key,
            )
        obj[key] = value
    return obj


def _validate_no_lone_surrogates(root: Any) -> None:
    stack: list[Any] = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise StrictJSONDecodeError(
                    "JSON string contains invalid lone surrogate code point",
                    kind="invalid_json",
                ) from exc
        elif isinstance(item, dict):
            for key, value in item.items():
                stack.append(key)
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)


def parse_strict_json_object(text: str) -> dict[str, Any]:
    """Decode a strict JSON object rejecting NaN/Infinity, duplicate keys, lossy floats, and lone surrogates."""
    if not isinstance(text, str):
        raise StrictJSONDecodeError(
            "JSON input must be a string",
            kind="invalid_json",
        )
    try:
        decoded = json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_lossless_json_float,
            object_pairs_hook=_reject_duplicate_json_object_keys,
        )
    except StrictJSONDecodeError:
        raise
    except ValueError as exc:
        raise StrictJSONDecodeError(
            str(exc),
            kind="invalid_json",
        ) from exc
    if not isinstance(decoded, dict):
        raise StrictJSONDecodeError(
            "JSON value must be an object",
            kind="not_object",
        )
    _validate_no_lone_surrogates(decoded)
    return decoded


def canonical_json(value: Any) -> str:
    """Serialize value into canonical deterministic JSON without NaN/Infinity."""
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"Value is not valid JSON: {exc}",
        ) from exc


def hash_request(payload: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest of canonical JSON request payload."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def validate_strict_int(
    value: Any,
    field: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
    error_cls: type[SwarmariumError] = ValidationError,
    error_code: str = "VALIDATION_ERROR",
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise error_cls(error_code, f"{field} must be an integer")
    if min_value is not None and value < min_value:
        raise error_cls(error_code, f"{field} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise error_cls(error_code, f"{field} must be <= {max_value}")
    return value


def validate_non_empty_str(
    value: Any,
    field: str,
    *,
    max_length: int | None = None,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} must be a non-empty string",
        )
    if max_length is not None and len(value) > max_length:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} length must be <= {max_length}",
        )
    return value


def validate_optional_str(
    value: Any,
    field: str,
    *,
    max_length: int | None = None,
) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError("VALIDATION_ERROR", f"{field} must be a string")
    if max_length is not None and len(value) > max_length:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} length must be <= {max_length}",
        )
    return value


def validate_sha256(value: Any, field: str = "artifact_sha256") -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} must be a 64-character lowercase hexadecimal SHA-256 digest",
        )
    return value


def validate_idempotency_key(key: Any) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str):
        raise BadRequestError(
            "INVALID_IDEMPOTENCY_KEY",
            "Idempotency-Key must be a string",
        )
    if len(key) < 1 or len(key) > _MAX_IDEMPOTENCY_KEY_LEN:
        raise BadRequestError(
            "INVALID_IDEMPOTENCY_KEY",
            f"Idempotency-Key length must be between 1 and {_MAX_IDEMPOTENCY_KEY_LEN}",
        )
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in key):
        raise BadRequestError(
            "INVALID_IDEMPOTENCY_KEY",
            "Idempotency-Key must contain only printable non-whitespace ASCII characters",
        )
    return key


def validate_lease_seconds(value: Any) -> int:
    return validate_strict_int(
        value,
        "lease_seconds",
        min_value=_MIN_LEASE_SECONDS,
        max_value=_MAX_LEASE_SECONDS,
    )


def validate_verdict(value: Any) -> str:
    if not isinstance(value, str) or value not in VALID_REVIEW_VERDICTS:
        raise ValidationError(
            "VALIDATION_ERROR",
            "verdict must be one of: APPROVE, REQUEST_CHANGES",
        )
    return value


def validate_payload_dict(
    value: Any,
    field: str = "payload",
    *,
    allow_none: bool = True,
    allow_empty: bool = True,
) -> dict[str, Any]:
    if value is None:
        if allow_none:
            return {}
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} must be a JSON object",
        )
    if not isinstance(value, dict):
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} must be a JSON object",
        )
    if not allow_empty and len(value) == 0:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} must be a non-empty JSON object",
        )
    # Ensure JSON serializable without NaN/Infinity
    canonical_json(value)
    return value


def validate_permissions(permissions: Iterable[str]) -> tuple[str, ...]:
    if isinstance(permissions, (str, bytes)):
        raise ValidationError(
            "VALIDATION_ERROR",
            "permissions must be an iterable of permission strings",
        )
    normalized: set[str] = set()
    for perm in permissions:
        if not isinstance(perm, str) or perm not in ALL_PERMISSIONS_SET:
            raise ValidationError(
                "VALIDATION_ERROR",
                f"Invalid permission: {perm!r}",
            )
        normalized.add(perm)
    return tuple(sorted(normalized))


def validate_status_filter(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_WORK_ORDER_STATUSES:
        raise BadRequestError(
            "INVALID_QUERY_PARAM",
            f"Invalid status filter: {value!r}",
        )
    return value


def validate_actor_id(value: Any) -> str:
    if not isinstance(value, str) or not (1 <= len(value) <= 128):
        raise ValidationError(
            "VALIDATION_ERROR",
            "actor_id must be a string between 1 and 128 characters",
        )
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in value):
        raise ValidationError(
            "VALIDATION_ERROR",
            "actor_id must contain only printable non-whitespace ASCII characters",
        )
    return value
