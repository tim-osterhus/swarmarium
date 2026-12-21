"""SpacetimeDB HTTP gateway AuthorityStore adapter for Swarmarium.

Delegates all state, transactions, leases, audit ordering, idempotency receipts,
and actor/identity grants to the authoritative SpacetimeDB `gateway` procedure
over loopback HTTP (`POST /v1/database/<db>/call/gateway?confirmed=true`).
Python holds zero shadow state or clock authority and never sends plaintext
actor bearer tokens to SpacetimeDB.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import select
import threading
import urllib.parse
from dataclasses import dataclass
from typing import Any, Iterable

from .auth import DEFAULT_TEST_ACTORS, DUMMY_TOKEN_HASH, hash_token, verify_token
from .models import (
    ALL_PERMISSIONS_SET,
    Actor,
    AuthenticationError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    MutationResult,
    NotFoundError,
    SwarmariumError,
    ValidationError,
    canonical_json,
    validate_actor_id,
    validate_idempotency_key,
    validate_lease_seconds,
    validate_non_empty_str,
    validate_optional_str,
    validate_payload_dict,
    validate_permissions,
    validate_sha256,
    validate_status_filter,
    validate_strict_int,
    validate_verdict,
)
from .store import AuthorityStore, ClockFn
from .workspace import validate_manifest

SPACETIME_TOKEN_ENV = "SWARMARIUM_SPACETIME_TOKEN"
_DEFAULT_TIMEOUT_SECONDS = 30.0
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IDENTITY_HEX_RE = re.compile(r"^(?:0x)?([0-9a-fA-F]{64})$")

_STATUS_TO_ERROR_CLASS: dict[int, type[SwarmariumError]] = {
    400: BadRequestError,
    401: AuthenticationError,
    403: AuthorizationError,
    404: NotFoundError,
    409: ConflictError,
    422: ValidationError,
}

_READ_ONLY_OPS: frozenset[str] = frozenset(
    {
        "health_check",
        "authenticate",
        "list_work_orders",
        "get_work_order",
        "get_checkpoint",
        "list_audit_events",
        "list_inbox",
        "admin_get_actor",
        "admin_list_actors",
        "admin_list_identity_bindings",
    }
)
_MAX_IDLE_CONNECTIONS = 16
_MAX_SAFE_INTEGER = (1 << 53) - 1


@dataclass(frozen=True)
class ParsedSpacetimeDSN:
    """Validated loopback SpacetimeDB DSN components."""

    host: str
    port: int
    database: str

    @property
    def canonical_dsn(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        return f"spacetimedb://{formatted_host}:{self.port}/{self.database}"

    @property
    def procedure_path(self) -> str:
        encoded_db = urllib.parse.quote(self.database, safe="")
        return f"/v1/database/{encoded_db}/call/gateway?confirmed=true"


def parse_spacetimedb_dsn(dsn: str | os.PathLike[str]) -> ParsedSpacetimeDSN:
    """Parse and strictly validate a loopback `spacetimedb://` DSN without leaking input."""
    raw = os.fspath(dsn)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("SpacetimeDB DSN must be a non-empty string")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("SpacetimeDB DSN must not contain control characters")

    trimmed = raw.strip()
    parts = urllib.parse.urlsplit(trimmed)
    if parts.scheme.lower() != "spacetimedb":
        raise ValueError(
            "Unsupported DSN URI scheme for SpacetimeStore; "
            "expected 'spacetimedb://127.0.0.1:<port>/<database>'"
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(
            "SpacetimeDB DSN must not contain credentials or userinfo; "
            f"supply the owner token via {SPACETIME_TOKEN_ENV} or owner_token"
        )
    if parts.query or parts.fragment:
        raise ValueError(
            "SpacetimeDB DSN must not contain query parameters or fragments"
        )

    host = (parts.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(
            "SpacetimeDB DSN host must be a loopback address "
            "(127.0.0.1, localhost, or ::1)"
        )

    try:
        port = parts.port
    except ValueError:
        raise ValueError(
            "SpacetimeDB DSN must specify an explicit integer port between 1 and 65535"
        ) from None

    if port is None or not (1 <= port <= 65535):
        raise ValueError(
            "SpacetimeDB DSN must specify an explicit integer port between 1 and 65535"
        )

    if not parts.path.startswith("/"):
        raise ValueError(
            "SpacetimeDB DSN must include a database name segment '/<database>'"
        )
    database = parts.path[1:]
    if "/" in database or ".." in database or _DB_NAME_RE.fullmatch(database) is None:
        raise ValueError(
            "SpacetimeDB DSN database name must be a single valid identifier segment"
        )

    return ParsedSpacetimeDSN(host=host, port=port, database=database)


def _validate_owner_token(token: Any) -> str:
    if not isinstance(token, str) or not token.strip():
        raise ValueError(
            "SpacetimeDB owner_token must be a non-empty string without whitespace"
        )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise ValueError(
            "SpacetimeDB owner_token must not contain whitespace or control characters"
        )
    return token


def _hash_actor_token(token: Any) -> str:
    """Validate and SHA-256 hash an actor bearer token; plaintext never leaves Python."""
    if not isinstance(token, str) or not token.strip():
        verify_token("", DUMMY_TOKEN_HASH)
        raise AuthenticationError("UNAUTHORIZED", "Missing or invalid bearer token")
    try:
        token.encode("utf-8")
    except UnicodeEncodeError:
        verify_token("", DUMMY_TOKEN_HASH)
        raise AuthenticationError(
            "UNAUTHORIZED", "Missing or invalid bearer token"
        ) from None
    return hash_token(token)


def _ensure_utf8_str(value: str, field: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} contains invalid lone UTF-16 surrogate code point",
        ) from exc
    return value


def _canonical_utf8_json(value: Any, field: str) -> str:
    encoded = canonical_json(value)
    try:
        encoded.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(
            "VALIDATION_ERROR",
            f"{field} contains invalid lone UTF-16 surrogate code point",
        ) from exc
    return encoded


def _normalize_identity_hex(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError(
            "VALIDATION_ERROR",
            "identity_hex must be a 64-character hexadecimal SpacetimeDB identity",
        )
    match = _IDENTITY_HEX_RE.fullmatch(value.strip())
    if match is None:
        raise ValidationError(
            "VALIDATION_ERROR",
            "identity_hex must be a 64-character hexadecimal SpacetimeDB identity",
        )
    return match.group(1).lower()


def _encode_control_int(value: Any) -> Any:
    """Losslessly encode integer control fields as base-10 strings for JS BigInt transport."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, str):
        return {"invalid_int_type": "str"}
    return value


def _sanitize_text(text: str, secret: str) -> str:
    cleaned = text.replace(secret, "[REDACTED]") if secret else text
    return cleaned[:300]


def _raise_gateway_error(status: int, body: dict[str, Any]) -> None:
    err_cls = _STATUS_TO_ERROR_CLASS.get(status, SwarmariumError)
    err_obj = body.get("error") if isinstance(body, dict) else None
    code = err_cls.default_code
    message = f"Gateway returned status {status}"
    if isinstance(err_obj, dict):
        raw_code = err_obj.get("code")
        raw_msg = err_obj.get("message")
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
        if isinstance(raw_msg, str) and raw_msg:
            message = raw_msg
    raise err_cls(code, message, http_status=status)


class SpacetimeStore(AuthorityStore):
    """AuthorityStore backed by a SpacetimeDB module `gateway` procedure."""

    def __init__(
        self,
        dsn: str | os.PathLike[str],
        *,
        clock_fn: ClockFn | None = None,
        init_schema: bool = True,
        owner_token: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if clock_fn is not None:
            raise ValueError(
                "SpacetimeStore uses authoritative SpacetimeDB server time; "
                "custom clock_fn is not supported"
            )
        super().__init__(clock_fn=None)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite number > 0")

        self._parsed = parse_spacetimedb_dsn(dsn)
        self._timeout = float(timeout)
        self._owner_token: str | None = (
            None if owner_token is None else _validate_owner_token(owner_token)
        )
        self._pool_lock = threading.Lock()
        self._idle_conns: list[http.client.HTTPConnection] = []
        self._closed = False

        if init_schema:
            self.init_schema()

    def __repr__(self) -> str:
        return (
            f"SpacetimeStore(host={self._parsed.host!r}, "
            f"port={self._parsed.port!r}, database={self._parsed.database!r})"
        )

    @property
    def backend(self) -> str:
        return "spacetimedb"

    @property
    def dsn(self) -> str:
        return self._parsed.canonical_dsn

    @property
    def host(self) -> str:
        return self._parsed.host

    @property
    def port(self) -> int:
        return self._parsed.port

    @property
    def database(self) -> str:
        return self._parsed.database

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            conns = list(self._idle_conns)
            self._idle_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _is_conn_alive(conn: http.client.HTTPConnection) -> bool:
        sock = conn.sock
        if sock is None:
            return False
        try:
            readable, _, errored = select.select([sock], [], [sock], 0.0)
            return not readable and not errored
        except (OSError, ValueError):
            return False

    def _acquire_connection(self) -> tuple[http.client.HTTPConnection, bool]:
        while True:
            with self._pool_lock:
                if not self._idle_conns:
                    break
                conn = self._idle_conns.pop()
            if self._is_conn_alive(conn):
                return conn, True
            try:
                conn.close()
            except OSError:
                pass
        return (
            http.client.HTTPConnection(
                self._parsed.host,
                self._parsed.port,
                timeout=self._timeout,
            ),
            False,
        )

    def _release_connection(
        self,
        conn: http.client.HTTPConnection,
        *,
        reusable: bool,
    ) -> None:
        if reusable:
            with self._pool_lock:
                if not self._closed and len(self._idle_conns) < _MAX_IDLE_CONNECTIONS:
                    self._idle_conns.append(conn)
                    return
        try:
            conn.close()
        except OSError:
            pass

    def _now_ms(self) -> int:
        raise NotImplementedError(
            "SpacetimeStore uses authoritative SpacetimeDB server time"
        )

    def _transaction(self, *, write: bool = False) -> Any:
        raise NotImplementedError(
            "SpacetimeStore executes transactions via SpacetimeDB gateway procedures"
        )

    def _is_unique_violation(self, exc: BaseException) -> bool:
        return False

    def _resolve_owner_token(self) -> str:
        if self._owner_token is not None:
            return self._owner_token
        env_val = os.environ.get(SPACETIME_TOKEN_ENV)
        if not env_val or not env_val.strip():
            raise RuntimeError(
                f"SpacetimeStore requires owner bearer token via {SPACETIME_TOKEN_ENV} "
                "environment variable or owner_token parameter"
            )
        return _validate_owner_token(env_val.strip())

    def _call_gateway(
        self,
        op: str,
        token_hash: str,
        args: dict[str, Any],
    ) -> tuple[int, dict[str, Any], bool]:
        if self._closed:
            raise RuntimeError("SpacetimeStore has been closed")

        owner_token = self._resolve_owner_token()
        try:
            args_json = json.dumps(
                args,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            wire_bytes = json.dumps(
                [op, token_hash, args_json],
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ValidationError(
                "VALIDATION_ERROR",
                f"Request payload is not valid UTF-8 JSON: {exc}",
            ) from exc

        headers = {
            "Authorization": f"Bearer {owner_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "keep-alive",
        }

        raw_status = 0
        raw_bytes = b""
        for attempt in range(2):
            conn, reused = self._acquire_connection()
            reusable = False
            try:
                conn.request(
                    "POST",
                    self._parsed.procedure_path,
                    body=wire_bytes,
                    headers=headers,
                )
                resp = conn.getresponse()
                raw_status = int(resp.status)
                raw_bytes = resp.read()
                reusable = not resp.will_close
                break
            except (
                http.client.RemoteDisconnected,
                ConnectionResetError,
                BrokenPipeError,
                ConnectionAbortedError,
            ) as exc:
                if reused and attempt == 0 and op in _READ_ONLY_OPS:
                    continue
                safe_msg = _sanitize_text(str(exc), owner_token)
                raise RuntimeError(
                    f"SpacetimeDB gateway request failed for op '{op}' "
                    f"on {self._parsed.canonical_dsn}: {type(exc).__name__}: {safe_msg}"
                ) from None
            except (TimeoutError, OSError, http.client.HTTPException) as exc:
                safe_msg = _sanitize_text(str(exc), owner_token)
                raise RuntimeError(
                    f"SpacetimeDB gateway request failed for op '{op}' "
                    f"on {self._parsed.canonical_dsn}: {type(exc).__name__}: {safe_msg}"
                ) from None
            finally:
                self._release_connection(conn, reusable=reusable)

        raw_text = raw_bytes.decode("utf-8", errors="replace")
        if raw_status != 200:
            snippet = _sanitize_text(raw_text.strip(), owner_token)
            raise RuntimeError(
                f"SpacetimeDB HTTP {raw_status} calling gateway op '{op}' "
                f"on {self._parsed.canonical_dsn}: {snippet}"
            )

        try:
            outer = json.loads(raw_text)
            envelope = json.loads(outer) if isinstance(outer, str) else outer
        except ValueError as exc:
            raise RuntimeError(
                f"SpacetimeDB gateway returned invalid JSON for op '{op}': {exc}"
            ) from None

        if not isinstance(envelope, dict):
            raise RuntimeError(
                f"SpacetimeDB gateway returned non-object envelope for op '{op}'"
            )

        status = envelope.get("status")
        body = envelope.get("body")
        replayed = envelope.get("replayed", False)
        if (
            isinstance(status, bool)
            or not isinstance(status, int)
            or not isinstance(body, dict)
            or not isinstance(replayed, bool)
        ):
            raise RuntimeError(
                f"SpacetimeDB gateway returned malformed envelope for op '{op}'"
            )

        if status >= 400:
            _raise_gateway_error(status, body)

        return status, body, replayed

    # --- Wire decoding helpers ---

    @staticmethod
    def _decode_actor(raw: dict[str, Any]) -> Actor:
        perms_raw = raw.get("permissions", [])
        perms = tuple(sorted(str(p) for p in perms_raw))
        return Actor(
            actor_id=str(raw["actor_id"]),
            display_name=str(raw["display_name"]),
            permissions=perms,
            active=bool(raw["active"]),
            token_hash=str(raw["token_hash"]),
            created_at_ms=int(raw["created_at_ms"]),
            updated_at_ms=int(raw["updated_at_ms"]),
        )

    @staticmethod
    def _decode_work_order_dict(raw: dict[str, Any]) -> dict[str, Any]:
        if "payload_json" in raw:
            payload = json.loads(str(raw["payload_json"]))
        else:
            payload = raw["payload"]
        return {
            "work_order_id": str(raw["work_order_id"]),
            "title": str(raw["title"]),
            "description": str(raw["description"]),
            "payload": payload,
            "status": str(raw["status"]),
            "version": int(raw["version"]),
            "fence_token": int(raw["fence_token"]),
            "created_by": str(raw["created_by"]),
            "active_holder_id": (
                None
                if raw.get("active_holder_id") is None
                else str(raw["active_holder_id"])
            ),
            "claimed_at_ms": (
                None
                if raw.get("claimed_at_ms") is None
                else int(raw["claimed_at_ms"])
            ),
            "lease_expires_at_ms": (
                None
                if raw.get("lease_expires_at_ms") is None
                else int(raw["lease_expires_at_ms"])
            ),
            "latest_submission_rev": int(raw["latest_submission_rev"]),
            "created_at_ms": int(raw["created_at_ms"]),
            "updated_at_ms": int(raw["updated_at_ms"]),
        }

    @staticmethod
    def _decode_lease_dict(raw: dict[str, Any] | None) -> dict[str, Any] | None:
        if raw is None:
            return None
        return {
            "holder_id": str(raw["holder_id"]),
            "fence_token": int(raw["fence_token"]),
            "claimed_at_ms": int(raw["claimed_at_ms"]),
            "lease_expires_at_ms": int(raw["lease_expires_at_ms"]),
            "status": str(raw["status"]),
            "is_active": bool(raw["is_active"]),
            "is_expired": bool(raw["is_expired"]),
        }

    @staticmethod
    def _decode_submission_dict(raw: dict[str, Any]) -> dict[str, Any]:
        if "test_evidence_json" in raw:
            test_evidence = json.loads(str(raw["test_evidence_json"]))
        else:
            test_evidence = raw["test_evidence"]
        return {
            "submission_id": str(raw["submission_id"]),
            "work_order_id": str(raw["work_order_id"]),
            "revision": int(raw["revision"]),
            "submitter_actor_id": str(raw["submitter_actor_id"]),
            "fence_token": int(raw["fence_token"]),
            "artifact_ref": str(raw["artifact_ref"]),
            "artifact_sha256": str(raw["artifact_sha256"]),
            "test_evidence": test_evidence,
            "created_at_ms": int(raw["created_at_ms"]),
        }

    @staticmethod
    def _decode_review_dict(raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "review_id": str(raw["review_id"]),
            "work_order_id": str(raw["work_order_id"]),
            "submission_revision": int(raw["submission_revision"]),
            "artifact_sha256": str(raw["artifact_sha256"]),
            "reviewer_actor_id": str(raw["reviewer_actor_id"]),
            "verdict": str(raw["verdict"]),
            "notes": str(raw["notes"]),
            "created_at_ms": int(raw["created_at_ms"]),
        }

    @staticmethod
    def _decode_audit_event_dict(raw: dict[str, Any]) -> dict[str, Any]:
        if "payload_json" in raw and "payload" not in raw:
            payload = json.loads(str(raw["payload_json"]))
        else:
            payload = raw["payload"]
        return {
            "seq": int(raw["seq"]),
            "event_type": str(raw["event_type"]),
            "work_order_id": str(raw["work_order_id"]),
            "actor_id": str(raw["actor_id"]),
            "version": int(raw["version"]),
            "fence_token": int(raw["fence_token"]),
            "payload": payload,
            "created_at_ms": int(raw["created_at_ms"]),
        }

    @staticmethod
    def _decode_identity_binding_dict(raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "identity": str(raw["identity"]),
            "actor_id": str(raw["actor_id"]),
            "has_read_grant": bool(raw["has_read_grant"]),
            "created_at_ms": int(raw["created_at_ms"]),
            "updated_at_ms": int(raw["updated_at_ms"]),
        }

    def _verify_auth_before_local_validation_error(
        self,
        token_hash: str,
        *required_permissions: str,
    ) -> None:
        """Preserve 401/403 precedence before raising a local 400/422 validation error."""
        _, body, _ = self._call_gateway("authenticate", token_hash, {})
        actor = self._decode_actor(body["actor"])
        for permission in required_permissions:
            self._require_permission(actor, permission)

    # --- Lifecycle & health ---

    def init_schema(self) -> None:
        """Verify live SpacetimeDB module reachability and owner authorization."""
        self.health_check()

    def health_check(self) -> dict[str, Any]:
        _, body, _ = self._call_gateway("health_check", "", {})
        return {
            "status": str(body["status"]),
            "backend": self.backend,
            "server_time_ms": int(body["server_time_ms"]),
        }

    # --- Auth & store-only owner-gated admin/fixture helpers ---

    def authenticate(self, token: str) -> Actor:
        token_hash = _hash_actor_token(token)
        _, body, _ = self._call_gateway("authenticate", token_hash, {})
        return self._decode_actor(body["actor"])

    def seed_default_test_actors(
        self, *, overwrite: bool = False
    ) -> list[dict[str, Any]]:
        actors_payload: list[dict[str, Any]] = []
        seeded: list[dict[str, Any]] = []
        for spec in DEFAULT_TEST_ACTORS:
            perms = validate_permissions(spec["permissions"])
            raw_token = str(spec["token"])
            actors_payload.append(
                {
                    "actor_id": spec["actor_id"],
                    "display_name": spec["display_name"],
                    "token_hash": hash_token(raw_token),
                    "permissions": list(perms),
                    "active": True,
                }
            )
            seeded.append(
                {
                    "actor_id": spec["actor_id"],
                    "display_name": spec["display_name"],
                    "permissions": list(perms),
                    "token": raw_token,
                }
            )

        self._call_gateway(
            "admin_seed_actors",
            "",
            {
                "actors": actors_payload,
                "overwrite": bool(overwrite),
            },
        )
        return seeded

    def upsert_actor(
        self,
        actor_id: str,
        display_name: str,
        token: str,
        permissions: Iterable[str],
        *,
        active: bool = True,
    ) -> Actor:
        valid_actor_id = validate_actor_id(actor_id)
        valid_display = _ensure_utf8_str(
            validate_non_empty_str(display_name, "display_name", max_length=256),
            "display_name",
        )
        if not isinstance(token, str) or not token.strip():
            raise ValidationError(
                "VALIDATION_ERROR", "token must be a non-empty string"
            )
        _ensure_utf8_str(token, "token")
        perms = validate_permissions(permissions)
        if not isinstance(active, bool):
            raise ValidationError("VALIDATION_ERROR", "active must be a boolean")

        token_digest = hash_token(token)
        _, body, _ = self._call_gateway(
            "admin_upsert_actor",
            "",
            {
                "actor_id": valid_actor_id,
                "display_name": valid_display,
                "token_hash": token_digest,
                "permissions": list(perms),
                "active": active,
            },
        )
        return self._decode_actor(body["actor"])

    def get_actor(self, actor_id: str) -> Actor:
        if not isinstance(actor_id, str):
            raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
        _ensure_utf8_str(actor_id, "actor_id")
        _, body, _ = self._call_gateway(
            "admin_get_actor", "", {"actor_id": actor_id}
        )
        return self._decode_actor(body["actor"])

    def list_actors(self) -> list[Actor]:
        _, body, _ = self._call_gateway("admin_list_actors", "", {})
        actors = [self._decode_actor(a) for a in body["actors"]]
        actors.sort(key=lambda a: a.actor_id)
        return actors

    def snapshot_actor_permissions(self) -> dict[str, list[str]]:
        return {actor.actor_id: list(actor.permissions) for actor in self.list_actors()}

    def set_actor_permissions(
        self,
        actor_id: str,
        permissions: Iterable[str],
    ) -> Actor:
        perms = validate_permissions(permissions)
        if not isinstance(actor_id, str):
            raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
        _ensure_utf8_str(actor_id, "actor_id")
        _, body, _ = self._call_gateway(
            "admin_set_actor_permissions",
            "",
            {"actor_id": actor_id, "permissions": list(perms)},
        )
        return self._decode_actor(body["actor"])

    def revoke_actor_permission(self, actor_id: str, permission: str) -> Actor:
        if not isinstance(permission, str) or permission not in ALL_PERMISSIONS_SET:
            raise ValidationError(
                "VALIDATION_ERROR", f"Invalid permission: {permission!r}"
            )
        if not isinstance(actor_id, str):
            raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
        _ensure_utf8_str(actor_id, "actor_id")
        _, body, _ = self._call_gateway(
            "admin_revoke_actor_permission",
            "",
            {"actor_id": actor_id, "permission": permission},
        )
        return self._decode_actor(body["actor"])

    def set_actor_active(self, actor_id: str, active: bool) -> Actor:
        if not isinstance(active, bool):
            raise ValidationError("VALIDATION_ERROR", "active must be a boolean")
        if not isinstance(actor_id, str):
            raise NotFoundError("ACTOR_NOT_FOUND", f"Actor '{actor_id}' was not found")
        _ensure_utf8_str(actor_id, "actor_id")
        _, body, _ = self._call_gateway(
            "admin_set_actor_active",
            "",
            {"actor_id": actor_id, "active": active},
        )
        return self._decode_actor(body["actor"])

    def bind_identity(self, identity_hex: str, actor_id: str) -> dict[str, Any]:
        """Bind a SpacetimeDB subscriber identity to an actor for `my_events` grants."""
        norm_hex = _normalize_identity_hex(identity_hex)
        valid_actor_id = validate_actor_id(actor_id)
        _, body, _ = self._call_gateway(
            "admin_bind_identity",
            "",
            {"identity_hex": norm_hex, "actor_id": valid_actor_id},
        )
        return self._decode_identity_binding_dict(body["binding"])

    def unbind_identity(self, identity_hex: str) -> dict[str, Any]:
        """Remove a SpacetimeDB subscriber identity binding and live read grant."""
        norm_hex = _normalize_identity_hex(identity_hex)
        _, body, _ = self._call_gateway(
            "admin_unbind_identity",
            "",
            {"identity_hex": norm_hex},
        )
        return {
            "identity": str(body["identity"]),
            "unbound": bool(body["unbound"]),
        }

    def list_identity_bindings(
        self, *, actor_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List identity-to-actor bindings (optionally filtered by actor_id)."""
        args: dict[str, Any] = {}
        if actor_id is not None:
            args["actor_id"] = validate_actor_id(actor_id)
        _, body, _ = self._call_gateway("admin_list_identity_bindings", "", args)
        return [self._decode_identity_binding_dict(b) for b in body["bindings"]]

    # --- Read operations (require work:read) ---

    def list_work_orders(
        self,
        token: str,
        *,
        status: str | None = None,
        available: bool | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        token_hash = _hash_actor_token(token)
        try:
            status_filter = validate_status_filter(status)
            if available is not None and not isinstance(available, bool):
                raise BadRequestError(
                    "INVALID_QUERY_PARAM",
                    "available must be a boolean or None",
                )
            limit_val = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=500,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        args: dict[str, Any] = {"limit": limit_val}
        if status_filter is not None:
            args["status"] = status_filter
        if available is not None:
            args["available"] = available

        _, body, _ = self._call_gateway("list_work_orders", token_hash, args)
        return {
            "work_orders": [
                self._decode_work_order_dict(w) for w in body["work_orders"]
            ],
            "server_time_ms": int(body["server_time_ms"]),
        }

    def get_work_order(self, token: str, work_order_id: str) -> dict[str, Any]:
        token_hash = _hash_actor_token(token)
        try:
            if not isinstance(work_order_id, str):
                raise ValidationError(
                    "VALIDATION_ERROR", "work_order_id must be a string"
                )
            _ensure_utf8_str(work_order_id, "work_order_id")
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        _, body, _ = self._call_gateway(
            "get_work_order",
            token_hash,
            {"work_order_id": work_order_id},
        )
        return {
            "work_order": self._decode_work_order_dict(body["work_order"]),
            "lease": self._decode_lease_dict(body.get("lease")),
            "submissions": [
                self._decode_submission_dict(s) for s in body["submissions"]
            ],
            "reviews": [self._decode_review_dict(r) for r in body["reviews"]],
            "server_time_ms": int(body["server_time_ms"]),
        }

    def get_checkpoint(
        self, token: str, work_order_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        token_hash = _hash_actor_token(token)
        try:
            wo_id = _ensure_utf8_str(
                validate_non_empty_str(work_order_id, "work_order_id", max_length=128),
                "work_order_id",
            )
            if version is not None:
                version = validate_strict_int(
                    version,
                    "version",
                    min_value=1,
                    max_value=_MAX_SAFE_INTEGER,
                    error_cls=BadRequestError,
                    error_code="INVALID_QUERY_PARAM",
                )
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        _, body, _ = self._call_gateway(
            "get_checkpoint", token_hash, {"work_order_id": wo_id, "version": version}
        )
        return {
            "checkpoint": body["checkpoint"],
            "manifest": json.loads(body["manifest_json"]),
        }

    def list_audit_events(
        self,
        token: str,
        *,
        work_order_id: str | None = None,
        after_seq: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        token_hash = _hash_actor_token(token)
        try:
            after_seq_val = validate_strict_int(
                after_seq,
                "after_seq",
                min_value=0,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            limit_val = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=1000,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            if work_order_id is not None:
                if not isinstance(work_order_id, str):
                    raise ValidationError(
                        "VALIDATION_ERROR", "work_order_id must be a string"
                    )
                _ensure_utf8_str(work_order_id, "work_order_id")
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        args: dict[str, Any] = {
            "after_seq": _encode_control_int(after_seq_val),
            "limit": limit_val,
        }
        if work_order_id is not None:
            args["work_order_id"] = work_order_id

        _, body, _ = self._call_gateway("list_audit_events", token_hash, args)
        return {
            "events": [self._decode_audit_event_dict(e) for e in body["events"]],
        }

    def list_inbox(
        self,
        token: str,
        *,
        after_seq: int = 0,
        limit: int = 100,
        sent: bool = False,
    ) -> dict[str, Any]:
        token_hash = _hash_actor_token(token)
        try:
            cursor = validate_strict_int(
                after_seq,
                "after_seq",
                min_value=0,
                max_value=_MAX_SAFE_INTEGER,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            page_size = validate_strict_int(
                limit,
                "limit",
                min_value=1,
                max_value=500,
                error_cls=BadRequestError,
                error_code="INVALID_QUERY_PARAM",
            )
            if not isinstance(sent, bool):
                raise BadRequestError("INVALID_QUERY_PARAM", "sent must be a boolean")
        except BadRequestError:
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        _, body, _ = self._call_gateway(
            "list_inbox", token_hash, {"after_seq": cursor, "limit": page_size, "sent": sent}
        )
        return body

    def record_receipt(self, token: str, message_id: int, stage: str) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            valid_id = validate_strict_int(
                message_id,
                "message_id",
                min_value=1,
                max_value=_MAX_SAFE_INTEGER,
                error_cls=BadRequestError,
                error_code="BAD_REQUEST",
            )
            if not isinstance(stage, str) or stage not in ("OBSERVED", "ACKNOWLEDGED"):
                raise BadRequestError("BAD_REQUEST", "stage must be OBSERVED or ACKNOWLEDGED")
        except BadRequestError:
            self._verify_auth_before_local_validation_error(token_hash, "work:read")
            raise

        status, body, replayed = self._call_gateway(
            "record_receipt", token_hash, {"message_id": valid_id, "stage": stage}
        )
        return MutationResult(status_code=status, body=body, replayed=replayed)

    # --- Atomic mutations ---

    def create_work_order(
        self,
        token: str,
        *,
        title: str,
        description: str = "",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            idem_key = validate_idempotency_key(idempotency_key)
            valid_title = _ensure_utf8_str(
                validate_non_empty_str(title, "title", max_length=500),
                "title",
            )
            valid_desc = _ensure_utf8_str(
                validate_optional_str(description, "description", max_length=10_000),
                "description",
            )
            valid_payload = validate_payload_dict(
                payload, "payload", allow_none=True, allow_empty=True
            )
            if "resource_policy" in valid_payload:
                raise ValidationError("POLICY_UNSUPPORTED", "Resource policy requires enrolled SQLite")
            payload_json = _canonical_utf8_json(valid_payload, "payload")
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:create")
            raise

        args: dict[str, Any] = {
            "title": valid_title,
            "description": valid_desc,
            "payload_json": payload_json,
        }
        if idem_key is not None:
            args["idempotency_key"] = idem_key

        status, body, replayed = self._call_gateway(
            "create_work_order", token_hash, args
        )
        return MutationResult(
            status_code=status,
            body={"work_order": self._decode_work_order_dict(body["work_order"])},
            replayed=replayed,
        )

    def claim_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        lease_seconds: int = 300,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            idem_key = validate_idempotency_key(idempotency_key)
            wo_id = _ensure_utf8_str(
                validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                ),
                "work_order_id",
            )
            exp_ver = validate_strict_int(
                expected_version, "expected_version", min_value=1
            )
            lease_sec = validate_lease_seconds(lease_seconds)
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:claim")
            raise

        args: dict[str, Any] = {
            "work_order_id": wo_id,
            "expected_version": _encode_control_int(exp_ver),
            "lease_seconds": lease_sec,
        }
        if idem_key is not None:
            args["idempotency_key"] = idem_key

        status, body, replayed = self._call_gateway(
            "claim_work_order", token_hash, args
        )
        return MutationResult(
            status_code=status,
            body={
                "work_order": self._decode_work_order_dict(body["work_order"]),
                "lease": self._decode_lease_dict(body["lease"]),
            },
            replayed=replayed,
        )

    def publish_checkpoint(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        fence_token: int,
        manifest: dict[str, Any],
        successor_actor_id: str | None = None,
        reviewer_actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            idem_key = validate_idempotency_key(idempotency_key)
            if idem_key is None:
                raise BadRequestError("IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key is required")
            wo_id = _ensure_utf8_str(
                validate_non_empty_str(work_order_id, "work_order_id", max_length=128),
                "work_order_id",
            )
            exp_ver = validate_strict_int(expected_version, "expected_version", min_value=1)
            fence = validate_strict_int(fence_token, "fence_token", min_value=1)
            manifest_json = validate_manifest(manifest)
            try:
                if successor_actor_id is not None:
                    successor_actor_id = validate_actor_id(successor_actor_id)
                if reviewer_actor_id is not None:
                    reviewer_actor_id = validate_actor_id(reviewer_actor_id)
            except ValidationError as exc:
                raise AuthorizationError("INVALID_RECIPIENT", exc.message) from exc
        except (BadRequestError, ValidationError, AuthorizationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:submit", "work:read")
            raise

        status, body, replayed = self._call_gateway(
            "publish_checkpoint",
            token_hash,
            {
                "work_order_id": wo_id,
                "expected_version": _encode_control_int(exp_ver),
                "fence_token": _encode_control_int(fence),
                "manifest_json": manifest_json,
                "successor_actor_id": successor_actor_id,
                "reviewer_actor_id": reviewer_actor_id,
                "idempotency_key": idem_key,
            },
        )
        return MutationResult(status_code=status, body=body, replayed=replayed)

    def submit_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        fence_token: int,
        artifact_ref: str,
        artifact_sha256: str,
        test_evidence: dict[str, Any],
        idempotency_key: str | None = None,
        reviewer_actor_id: str | None = None,
        context_ref: str | None = None,
    ) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            idem_key = validate_idempotency_key(idempotency_key)
            wo_id = _ensure_utf8_str(
                validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                ),
                "work_order_id",
            )
            exp_ver = validate_strict_int(
                expected_version, "expected_version", min_value=1
            )
            fence = validate_strict_int(fence_token, "fence_token", min_value=1)
            art_ref = _ensure_utf8_str(
                validate_non_empty_str(
                    artifact_ref, "artifact_ref", max_length=2048
                ),
                "artifact_ref",
            )
            art_sha = validate_sha256(artifact_sha256, "artifact_sha256")
            evidence = validate_payload_dict(
                test_evidence,
                "test_evidence",
                allow_none=False,
                allow_empty=False,
            )
            evidence_json = _canonical_utf8_json(evidence, "test_evidence")
            try:
                if reviewer_actor_id is not None:
                    reviewer_actor_id = validate_actor_id(reviewer_actor_id)
                if context_ref is not None:
                    if reviewer_actor_id is None:
                        raise BadRequestError("BAD_REQUEST", "context_ref requires reviewer_actor_id")
                    context_ref = _ensure_utf8_str(
                        validate_non_empty_str(context_ref, "context_ref", max_length=2048),
                        "context_ref",
                    )
            except ValidationError as exc:
                raise BadRequestError("BAD_REQUEST", exc.message) from exc
        except (BadRequestError, ValidationError):
            permissions = ("work:submit", "work:read") if reviewer_actor_id is not None else ("work:submit",)
            self._verify_auth_before_local_validation_error(token_hash, *permissions)
            raise

        args: dict[str, Any] = {
            "work_order_id": wo_id,
            "expected_version": _encode_control_int(exp_ver),
            "fence_token": _encode_control_int(fence),
            "artifact_ref": art_ref,
            "artifact_sha256": art_sha,
            "test_evidence_json": evidence_json,
        }
        if idem_key is not None:
            args["idempotency_key"] = idem_key
        if reviewer_actor_id is not None:
            args["reviewer_actor_id"] = reviewer_actor_id
        if context_ref is not None:
            args["context_ref"] = context_ref

        # An older module rejects this operation before any state change.
        op = "submit_for_review" if reviewer_actor_id is not None else "submit_work_order"
        status, body, replayed = self._call_gateway(op, token_hash, args)
        return MutationResult(
            status_code=status,
            body={
                "work_order": self._decode_work_order_dict(body["work_order"]),
                "submission": self._decode_submission_dict(body["submission"]),
            },
            replayed=replayed,
        )

    def review_work_order(
        self,
        token: str,
        work_order_id: str,
        *,
        expected_version: int,
        submission_revision: int,
        artifact_sha256: str,
        verdict: str,
        notes: str = "",
        idempotency_key: str | None = None,
    ) -> MutationResult:
        token_hash = _hash_actor_token(token)
        try:
            idem_key = validate_idempotency_key(idempotency_key)
            wo_id = _ensure_utf8_str(
                validate_non_empty_str(
                    work_order_id, "work_order_id", max_length=128
                ),
                "work_order_id",
            )
            exp_ver = validate_strict_int(
                expected_version, "expected_version", min_value=1
            )
            sub_rev = validate_strict_int(
                submission_revision, "submission_revision", min_value=1
            )
            art_sha = validate_sha256(artifact_sha256, "artifact_sha256")
            valid_verdict = validate_verdict(verdict)
            valid_notes = _ensure_utf8_str(
                validate_optional_str(notes, "notes", max_length=10_000),
                "notes",
            )
        except (BadRequestError, ValidationError):
            self._verify_auth_before_local_validation_error(token_hash, "work:review")
            raise

        args: dict[str, Any] = {
            "work_order_id": wo_id,
            "expected_version": _encode_control_int(exp_ver),
            "submission_revision": _encode_control_int(sub_rev),
            "artifact_sha256": art_sha,
            "verdict": valid_verdict,
            "notes": valid_notes,
        }
        if idem_key is not None:
            args["idempotency_key"] = idem_key

        status, body, replayed = self._call_gateway(
            "review_work_order", token_hash, args
        )
        return MutationResult(
            status_code=status,
            body={
                "work_order": self._decode_work_order_dict(body["work_order"]),
                "review": self._decode_review_dict(body["review"]),
            },
            replayed=replayed,
        )
