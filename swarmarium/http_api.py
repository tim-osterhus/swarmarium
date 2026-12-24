"""Stdlib HTTP v1 API server for Swarmarium core authority."""

from __future__ import annotations

import json
import re
import signal
import socket
import ssl
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlsplit

from swarmarium import activation_view, budgets
from swarmarium.models import (
    AuthenticationError,
    StrictJSONDecodeError,
    SwarmariumError,
    WorkOrderStatus,
    parse_strict_json_object,
)
from swarmarium.store import AuthorityStore, SqliteStore
from swarmarium.workspace import MAX_MANIFEST_BYTES

MAX_REQUEST_BODY_BYTES = 1024 * 1024  # 1 MiB
_EARLY_REJECT_MAX_DRAIN_BYTES = 2 * 1024 * 1024  # 2 MiB bounded drain
_EARLY_REJECT_DRAIN_TIMEOUT_S = 0.2
_EARLY_REJECT_TOTAL_DRAIN_S = 0.5
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
DEFAULT_AUDIT_LIMIT = 500
MAX_AUDIT_LIMIT = 1000
_MAX_INBOX_SEQUENCE = (1 << 53) - 1

_VALID_STATUSES = frozenset(s.value for s in WorkOrderStatus)
_NON_NEG_INT_RE = re.compile(r"^[0-9]+$")
_STDLIB_ERROR_CODES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    414: "URI_TOO_LONG",
    501: "NOT_IMPLEMENTED",
}
_CREATE_BODY_FIELDS: frozenset[str] = frozenset({"title", "description", "payload"})
_CLAIM_BODY_FIELDS: frozenset[str] = frozenset({"expected_version", "lease_seconds"})
_SUBMIT_BODY_FIELDS: frozenset[str] = frozenset(
    {
        "expected_version",
        "fence_token",
        "artifact_ref",
        "artifact_sha256",
        "test_evidence",
        "reviewer_actor_id",
        "context_ref",
    }
)
_REVIEW_BODY_FIELDS: frozenset[str] = frozenset(
    {
        "expected_version",
        "submission_revision",
        "artifact_sha256",
        "verdict",
        "notes",
    }
)
_RECEIPT_BODY_FIELDS: frozenset[str] = frozenset({"stage"})


class _FramingError(Exception):
    """Internal HTTP framing/routing error mapped directly to JSON error envelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra_headers: dict[str, str] | None = None,
        *,
        drain_before_close: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra_headers = extra_headers
        self.drain_before_close = drain_before_close


def _validate_allowed_body_fields(
    body: dict[str, Any],
    allowed_fields: frozenset[str],
) -> None:
    unknown = sorted(set(body.keys()) - allowed_fields)
    if unknown:
        raise _FramingError(
            400,
            "BAD_REQUEST",
            f"Unknown request body field(s): {', '.join(unknown)}",
        )


def _parse_query_params(
    query: str,
    allowed_keys: frozenset[str],
) -> dict[str, str]:
    if not query:
        return {}
    params: dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True, strict_parsing=False):
        if key not in allowed_keys:
            raise _FramingError(
                400,
                "INVALID_QUERY_PARAM",
                f"Unknown query parameter: {key!r}",
            )
        if key in params:
            raise _FramingError(
                400,
                "INVALID_QUERY_PARAM",
                f"Duplicate query parameter: {key!r}",
            )
        params[key] = value
    return params


def _parse_non_neg_int_param(name: str, raw: str, *, min_value: int = 0, max_value: int | None = None) -> int:
    try:
        value = _parse_non_neg_int(raw)
    except ValueError as exc:
        raise _FramingError(
            400,
            "INVALID_QUERY_PARAM",
            f"Query parameter {name!r} must be a non-negative integer",
        ) from exc
    if value < min_value:
        raise _FramingError(
            400,
            "INVALID_QUERY_PARAM",
            f"Query parameter {name!r} must be >= {min_value}",
        )
    if max_value is not None and value > max_value:
        raise _FramingError(
            400,
            "INVALID_QUERY_PARAM",
            f"Query parameter {name!r} must be <= {max_value}",
        )
    return value


def _parse_non_neg_int(raw: str) -> int:
    if _NON_NEG_INT_RE.fullmatch(raw) is None:
        raise ValueError("Expected a non-negative integer")
    return int(raw.lstrip("0") or "0")


def _parse_bool_param(name: str, raw: str) -> bool:
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise _FramingError(
        400,
        "INVALID_QUERY_PARAM",
        f"Query parameter {name!r} must be 'true' or 'false'",
    )


def _split_route_segments(path: str) -> list[str] | None:
    if not path.startswith("/"):
        return None
    if path == "/":
        return None
    raw_segments = path[1:].split("/")
    if any(seg == "" for seg in raw_segments):
        return None
    decoded = [unquote(seg) for seg in raw_segments]
    for seg in decoded:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in seg):
            return None
    return decoded


class SwarmariumRequestHandler(BaseHTTPRequestHandler):
    """HTTP v1 request handler backed by a single thread-safe AuthorityStore."""

    protocol_version = "HTTP/1.1"
    server: SwarmariumHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.quiet:
            return
        msg = format % args
        sys.stderr.write(f"[swarmarium-http] {self.address_string()} - {msg}\n")
        sys.stderr.flush()

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        """Override stdlib HTML error responses to always emit JSON error envelopes."""
        err_code = _STDLIB_ERROR_CODES.get(code, "HTTP_ERROR")
        if message:
            err_msg = message
        elif code in self.responses:
            err_msg = self.responses[code][0]
        else:
            err_msg = f"HTTP {code}"
        command = getattr(self, "command", None)
        send_body = command != "HEAD" and code >= 200 and code not in (204, 205, 304)
        self._send_error_envelope(code, err_code, err_msg, send_body=send_body)

    def _graceful_drain_after_early_reject(self) -> None:
        """Flush response, half-close write side, and drain unread bytes briefly so Windows clients avoid RST."""
        try:
            self.wfile.flush()
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        prev_timeout = None
        try:
            prev_timeout = self.connection.gettimeout()
            self.connection.settimeout(_EARLY_REJECT_DRAIN_TIMEOUT_S)
            drained = 0
            deadline = time.monotonic() + _EARLY_REJECT_TOTAL_DRAIN_S
            while drained < _EARLY_REJECT_MAX_DRAIN_BYTES and time.monotonic() < deadline:
                chunk = self.connection.recv(65536)
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass
        finally:
            try:
                self.connection.settimeout(prev_timeout)
            except OSError:
                pass

    def do_GET(self) -> None:
        self._handle_request("GET")

    def do_POST(self) -> None:
        self._handle_request("POST")

    def do_PUT(self) -> None:
        self._handle_request("PUT")

    def do_PATCH(self) -> None:
        self._handle_request("PATCH")

    def do_DELETE(self) -> None:
        self._handle_request("DELETE")

    def do_HEAD(self) -> None:
        self._handle_request("HEAD")

    def do_OPTIONS(self) -> None:
        self._handle_request("OPTIONS")

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        *,
        send_body: bool = True,
    ) -> None:
        encoded = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.close_connection = True
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        if extra_headers:
            for header_name, header_val in extra_headers.items():
                self.send_header(header_name, header_val)
        self.end_headers()
        if send_body:
            try:
                self.wfile.write(encoded)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _send_error_envelope(
        self,
        status_code: int,
        code: str,
        message: str,
        extra_headers: dict[str, str] | None = None,
        *,
        send_body: bool = True,
    ) -> None:
        self._send_json(
            status_code,
            {"error": {"code": code, "message": message}},
            extra_headers=extra_headers,
            send_body=send_body,
        )

    def _extract_bearer_token(self) -> str:
        auth_headers = self.headers.get_all("Authorization")
        if not auth_headers or len(auth_headers) != 1:
            raise _FramingError(
                401,
                "UNAUTHORIZED",
                "Missing or invalid Authorization header",
            )
        raw_auth = auth_headers[0].strip()
        parts = raw_auth.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise _FramingError(
                401,
                "UNAUTHORIZED",
                "Authorization header must use Bearer scheme",
            )
        token = parts[1].strip()
        if not token or any(ch.isspace() for ch in token):
            raise _FramingError(
                401,
                "UNAUTHORIZED",
                "Bearer token is missing or malformed",
            )
        return token

    def _extract_idempotency_key(self) -> str | None:
        values = self.headers.get_all("Idempotency-Key")
        if values is None:
            return None
        if len(values) > 1:
            raise _FramingError(
                400,
                "INVALID_IDEMPOTENCY_KEY",
                "Duplicate Idempotency-Key headers are not allowed",
            )
        # Preserve the exact header value (including empty string "") so
        # downstream validation rejects empty/invalid keys with 400.
        return values[0]

    def _read_json_object_body(self, limit=MAX_REQUEST_BODY_BYTES) -> dict[str, Any]:
        transfer_encodings = self.headers.get_all("Transfer-Encoding")
        if transfer_encodings:
            normalized = [te.strip().lower() for te in transfer_encodings]
            if any(te != "identity" for te in normalized):
                raise _FramingError(
                    400,
                    "BAD_REQUEST",
                    "Transfer-Encoding is not supported; send Content-Length",
                )

        cl_headers = self.headers.get_all("Content-Length")
        if not cl_headers:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Content-Length header and JSON object body are required",
            )
        if len(cl_headers) > 1:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Duplicate Content-Length headers are not allowed",
            )
        raw_cl = cl_headers[0].strip()
        if not _NON_NEG_INT_RE.match(raw_cl):
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Invalid Content-Length header",
            )
        content_length = int(raw_cl)
        if content_length == 0:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Request body must be a non-empty JSON object",
            )
        if content_length > limit:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                f"Request body exceeds maximum allowed size of {limit} bytes",
                drain_before_close=True,
            )

        raw_bytes = self.rfile.read(content_length)
        if len(raw_bytes) < content_length:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Incomplete request body",
            )

        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Request body must be valid UTF-8",
            ) from exc

        try:
            return parse_strict_json_object(text)
        except StrictJSONDecodeError as exc:
            if exc.kind == "duplicate_key":
                raise _FramingError(
                    400,
                    "BAD_REQUEST",
                    f"Duplicate JSON object field: {exc.duplicate_key}",
                ) from exc
            if exc.kind == "not_object":
                raise _FramingError(
                    400,
                    "BAD_REQUEST",
                    "Request body must be a JSON object",
                ) from exc
            raise _FramingError(
                400,
                "BAD_REQUEST",
                "Request body must be valid JSON",
            ) from exc

    def _require_method(self, method: str, allowed: tuple[str, ...]) -> None:
        if method not in allowed:
            allow_header = ", ".join(allowed)
            raise _FramingError(
                405,
                "METHOD_NOT_ALLOWED",
                f"Method {method} is not allowed on this endpoint",
                extra_headers={"Allow": allow_header},
            )

    def _handle_request(self, method: str) -> None:
        send_body = method != "HEAD"
        try:
            split = urlsplit(self.path)
            segments = _split_route_segments(split.path)
            if segments is None:
                raise _FramingError(404, "NOT_FOUND", "Route not found")

            status_code, payload = self._dispatch(method, segments, split.query)
            self._send_json(status_code, payload, send_body=send_body)
        except _FramingError as exc:
            self._send_error_envelope(
                exc.status_code,
                exc.code,
                exc.message,
                extra_headers=exc.extra_headers,
                send_body=send_body,
            )
            if exc.drain_before_close:
                self._graceful_drain_after_early_reject()
        except SwarmariumError as exc:
            self._send_json(
                exc.http_status,
                exc.to_error_envelope(),
                send_body=send_body,
            )
        except Exception:
            if not self.server.quiet:
                traceback.print_exc(file=sys.stderr)
            self._send_error_envelope(
                500,
                "INTERNAL_ERROR",
                "Internal server error",
                send_body=send_body,
            )

    def _dispatch(
        self,
        method: str,
        segments: list[str],
        query: str,
    ) -> tuple[int, dict[str, Any]]:
        store = self.server.store

        # GET /v1/health
        if segments == ["v1", "health"]:
            self._require_method(method, ("GET",))
            _parse_query_params(query, frozenset())
            return 200, store.health_check()

        if segments in (["v1", "devices", "pair"], ["v1", "devices", "renew"]):
            if not isinstance(store, SqliteStore):
                raise _FramingError(404, "NOT_FOUND", "Route not found")
            self._require_method(method, ("POST",))
            if query or self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(400, "BAD_REQUEST", "Unexpected enrollment parameters")
            credential = self._extract_bearer_token()
            try:
                body = self._read_json_object_body()
            except _FramingError as exc:
                # Do not reflect even a duplicate JSON field name from a credential request.
                raise _FramingError(exc.status_code, exc.code, "Invalid enrollment request",
                                    drain_before_close=exc.drain_before_close) from None
            pairing = segments[-1] == "pair"
            fields = {"installation_id", "agent_token"}
            if pairing:
                if body.pop("approval", None) != "owner-v1":
                    raise _FramingError(400, "BAD_REQUEST", "Owner approval protocol required")
                fields.add("device_key")
            if not pairing and type(body.get("agent_ttl")) is int:
                fields.add("agent_ttl")
            if set(body) != fields or not all(isinstance(body[k], str) and body[k] for k in fields - {"agent_ttl"}):
                raise _FramingError(400, "BAD_REQUEST", "Invalid enrollment fields")
            if pairing:
                return 202, store.pair_device(credential, **body)
            return 200, store.renew_agent(credential, **body)

        if len(segments) == 3 and segments[:2] == ["v1", "scoped"]:
            if not isinstance(store, SqliteStore):
                raise _FramingError(404, "NOT_FOUND", "Route not found")
            self._require_method(method, ("POST",))
            if query or self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(400, "BAD_REQUEST", "Unexpected scoped request parameters")
            token = self._extract_bearer_token()
            try:
                limit = MAX_REQUEST_BODY_BYTES
                if segments[2] in {"peer", "create_work_order", "supervised_intake"} and self.server.owner_body_bytes:
                    # Authenticate the exact scope before allowing a larger owner-local frame.
                    from .orchestration import scoped_call
                    identity = scoped_call(store, token, "me", {})
                    if segments[2] in identity["tools"]:
                        limit = self.server.owner_body_bytes
                body = self._read_json_object_body(limit)
            except _FramingError as exc:
                # Only the size refusal is safe and useful to repeat. It contains no request content.
                raise _FramingError(exc.status_code, exc.code,
                                    exc.message if exc.drain_before_close else "Invalid scoped request",
                                    drain_before_close=exc.drain_before_close) from None
            from .orchestration import scoped_call

            return 200, scoped_call(store, token, segments[2], body)

        if len(segments) == 3 and segments[:2] == ["v1", "budgets"]:
            action = segments[2]
            if not isinstance(store, SqliteStore) or action not in {"offer", "status", "withdraw", "settle", "reserve"}:
                raise _FramingError(404, "NOT_FOUND", "Route not found")
            self._require_method(method, ("POST",))
            if query or self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(400, "BAD_REQUEST", "Unexpected budget parameters")
            token = self._extract_bearer_token()
            try:
                body = self._read_json_object_body()
            except _FramingError as exc:
                raise _FramingError(exc.status_code, exc.code, "Invalid budget request",
                                    drain_before_close=exc.drain_before_close) from None
            if action == "reserve":
                return 200, budgets.reserve(store, token, body)
            return 200, budgets.device_action(store, token, action, body)

        if segments in (["v1", "sessions"], ["v1", "sessions", "withdraw"]):
            if not isinstance(store, SqliteStore):
                raise _FramingError(404, "NOT_FOUND", "Route not found")
            withdraw = segments[-1] == "withdraw"
            self._require_method(method, ("POST",) if withdraw else ("GET", "POST"))
            token = self._extract_bearer_token()
            if query or self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(400, "BAD_REQUEST", "Unexpected session parameters")
            if method == "GET":
                return 200, store.list_sessions(token)
            try:
                body = self._read_json_object_body()
            except _FramingError as exc:
                raise _FramingError(exc.status_code, exc.code, "Invalid session request",
                                    drain_before_close=exc.drain_before_close) from None
            fields = {"session_id"} if withdraw else {"session_id", "capabilities"}
            if set(body) != fields:
                raise _FramingError(400, "BAD_REQUEST", "Invalid session fields")
            if withdraw:
                return 200, store.withdraw_session(token, body["session_id"])
            return 200, store.publish_session(token, body["session_id"], body["capabilities"])

        if segments == ["v1", "activation"] and isinstance(store, SqliteStore):
            self._require_method(method, ("POST",))
            if query or self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(400, "BAD_REQUEST", "Unexpected activation parameters")
            token = self._extract_bearer_token()
            return 200, activation_view.snapshot(store, token, self._read_json_object_body())

        # GET /v1/me
        if segments == ["v1", "me"]:
            self._require_method(method, ("GET",))
            token = self._extract_bearer_token()
            _parse_query_params(query, frozenset())
            actor = store.authenticate(token)
            return 200, actor.to_public_dict()

        # GET /v1/inbox
        if segments == ["v1", "inbox"]:
            self._require_method(method, ("GET",))
            token = self._extract_bearer_token()
            params = _parse_query_params(query, frozenset({"after_seq", "limit", "sent"}))
            after_seq = _parse_non_neg_int_param(
                "after_seq",
                params.get("after_seq", "0"),
                max_value=_MAX_INBOX_SEQUENCE,
            )
            limit = _parse_non_neg_int_param(
                "limit",
                params.get("limit", str(DEFAULT_LIST_LIMIT)),
                min_value=1,
                max_value=MAX_LIST_LIMIT,
            )
            sent = _parse_bool_param("sent", params.get("sent", "false"))
            return 200, store.list_inbox(token, after_seq=after_seq, limit=limit, sent=sent)

        # GET /v1/inbox/pending
        if segments == ["v1", "inbox", "pending"] and isinstance(store, SqliteStore):
            self._require_method(method, ("GET",))
            token = self._extract_bearer_token()
            _parse_query_params(query, frozenset())
            return 200, store.list_pending_inbox(token)

        # POST /v1/inbox/{message_id}/receipt
        if len(segments) == 4 and segments[:2] == ["v1", "inbox"] and segments[3] == "receipt":
            self._require_method(method, ("POST",))
            token = self._extract_bearer_token()
            _parse_query_params(query, frozenset())
            if self.headers.get_all("Idempotency-Key") is not None:
                raise _FramingError(
                    400,
                    "INVALID_IDEMPOTENCY_KEY",
                    "Idempotency-Key is not supported on receipts",
                )
            try:
                message_id = _parse_non_neg_int(segments[2])
            except ValueError as exc:
                raise _FramingError(400, "BAD_REQUEST", "Invalid message ID") from exc
            body = self._read_json_object_body()
            _validate_allowed_body_fields(body, _RECEIPT_BODY_FIELDS)
            result = store.record_receipt(token, message_id, body.get("stage"))
            return result.status_code, result.body

        # GET|POST /v1/work-orders
        if segments == ["v1", "work-orders"]:
            self._require_method(method, ("GET", "POST"))
            token = self._extract_bearer_token()
            if method == "GET":
                params = _parse_query_params(query, frozenset({"status", "available", "limit"}))
                status_filter = params.get("status")
                if status_filter is not None and status_filter not in _VALID_STATUSES:
                    raise _FramingError(
                        400,
                        "INVALID_QUERY_PARAM",
                        f"Invalid status filter: {status_filter!r}",
                    )
                available_filter: bool | None = None
                if "available" in params:
                    available_filter = _parse_bool_param("available", params["available"])
                limit = DEFAULT_LIST_LIMIT
                if "limit" in params:
                    limit = _parse_non_neg_int_param(
                        "limit",
                        params["limit"],
                        min_value=1,
                        max_value=MAX_LIST_LIMIT,
                    )
                data = store.list_work_orders(
                    token,
                    status=status_filter,
                    available=available_filter,
                    limit=limit,
                )
                return 200, data

            # POST /v1/work-orders
            _parse_query_params(query, frozenset())
            idem_key = self._extract_idempotency_key()
            body = self._read_json_object_body()
            _validate_allowed_body_fields(body, _CREATE_BODY_FIELDS)
            result = store.create_work_order(
                token,
                title=body.get("title"),  # type: ignore[arg-type]
                description=body.get("description", ""),  # type: ignore[arg-type]
                payload=body.get("payload"),
                idempotency_key=idem_key,
            )
            return result.status_code, result.body

        # GET /v1/audit
        if segments == ["v1", "audit"]:
            self._require_method(method, ("GET",))
            token = self._extract_bearer_token()
            params = _parse_query_params(query, frozenset({"after_seq", "limit"}))
            after_seq = 0
            if "after_seq" in params:
                after_seq = _parse_non_neg_int_param("after_seq", params["after_seq"], min_value=0)
            limit = DEFAULT_AUDIT_LIMIT
            if "limit" in params:
                limit = _parse_non_neg_int_param(
                    "limit",
                    params["limit"],
                    min_value=1,
                    max_value=MAX_AUDIT_LIMIT,
                )
            data = store.list_audit_events(
                token,
                work_order_id=None,
                after_seq=after_seq,
                limit=limit,
            )
            return 200, data

        # GET /v1/work-orders/{id}
        if len(segments) == 3 and segments[0] == "v1" and segments[1] == "work-orders":
            self._require_method(method, ("GET",))
            token = self._extract_bearer_token()
            _parse_query_params(query, frozenset())
            work_order_id = segments[2]
            data = store.get_work_order(token, work_order_id)
            return 200, data

        # /v1/work-orders/{id}/{action}
        if len(segments) == 4 and segments[0] == "v1" and segments[1] == "work-orders":
            work_order_id = segments[2]
            action = segments[3]

            if action == "checkpoints":
                self._require_method(method, ("GET", "POST"))
                token = self._extract_bearer_token()
                if method == "GET":
                    params = _parse_query_params(query, frozenset({"version"}))
                    version = None
                    if "version" in params:
                        version = _parse_non_neg_int_param(
                            "version", params["version"], min_value=1, max_value=_MAX_INBOX_SEQUENCE
                        )
                    return 200, store.get_checkpoint(token, work_order_id, version=version)
                _parse_query_params(query, frozenset())
                key = self._extract_idempotency_key()
                # Only an authenticated submitter gets the large frame. The store repeats every check.
                try:
                    large = store.authenticate(token).has_permission("work:submit")
                except AuthenticationError:
                    large = False
                body = self._read_json_object_body(MAX_REQUEST_BODY_BYTES + (MAX_MANIFEST_BYTES if large else 0))
                _validate_allowed_body_fields(body, frozenset({
                    "expected_version", "fence_token", "manifest", "successor_actor_id", "reviewer_actor_id"
                }))
                result = store.publish_checkpoint(
                    token, work_order_id, expected_version=body.get("expected_version"),
                    fence_token=body.get("fence_token"), manifest=body.get("manifest"),
                    successor_actor_id=body.get("successor_actor_id"),
                    reviewer_actor_id=body.get("reviewer_actor_id"), idempotency_key=key,
                )
                return result.status_code, result.body

            if action == "claim":
                self._require_method(method, ("POST",))
                token = self._extract_bearer_token()
                _parse_query_params(query, frozenset())
                idem_key = self._extract_idempotency_key()
                body = self._read_json_object_body()
                _validate_allowed_body_fields(body, _CLAIM_BODY_FIELDS)
                lease_seconds = body["lease_seconds"] if "lease_seconds" in body else 300
                result = store.claim_work_order(
                    token,
                    work_order_id,
                    expected_version=body.get("expected_version"),  # type: ignore[arg-type]
                    lease_seconds=lease_seconds,
                    idempotency_key=idem_key,
                )
                return result.status_code, result.body

            if action == "submit":
                self._require_method(method, ("POST",))
                token = self._extract_bearer_token()
                _parse_query_params(query, frozenset())
                idem_key = self._extract_idempotency_key()
                body = self._read_json_object_body()
                _validate_allowed_body_fields(body, _SUBMIT_BODY_FIELDS)
                address = {
                    field: body[field]
                    for field in ("reviewer_actor_id", "context_ref")
                    if body.get(field) is not None
                }
                result = store.submit_work_order(
                    token,
                    work_order_id,
                    expected_version=body.get("expected_version"),  # type: ignore[arg-type]
                    fence_token=body.get("fence_token"),  # type: ignore[arg-type]
                    artifact_ref=body.get("artifact_ref"),  # type: ignore[arg-type]
                    artifact_sha256=body.get("artifact_sha256"),  # type: ignore[arg-type]
                    test_evidence=body.get("test_evidence"),  # type: ignore[arg-type]
                    idempotency_key=idem_key,
                    **address,
                )
                return result.status_code, result.body

            if action == "review":
                self._require_method(method, ("POST",))
                token = self._extract_bearer_token()
                _parse_query_params(query, frozenset())
                idem_key = self._extract_idempotency_key()
                body = self._read_json_object_body()
                _validate_allowed_body_fields(body, _REVIEW_BODY_FIELDS)
                notes = body["notes"] if "notes" in body else ""
                result = store.review_work_order(
                    token,
                    work_order_id,
                    expected_version=body.get("expected_version"),  # type: ignore[arg-type]
                    submission_revision=body.get("submission_revision"),  # type: ignore[arg-type]
                    artifact_sha256=body.get("artifact_sha256"),  # type: ignore[arg-type]
                    verdict=body.get("verdict"),  # type: ignore[arg-type]
                    notes=notes,
                    idempotency_key=idem_key,
                )
                return result.status_code, result.body

            if action == "audit":
                self._require_method(method, ("GET",))
                token = self._extract_bearer_token()
                params = _parse_query_params(query, frozenset({"after_seq", "limit"}))
                after_seq = 0
                if "after_seq" in params:
                    after_seq = _parse_non_neg_int_param("after_seq", params["after_seq"], min_value=0)
                limit = DEFAULT_AUDIT_LIMIT
                if "limit" in params:
                    limit = _parse_non_neg_int_param(
                        "limit",
                        params["limit"],
                        min_value=1,
                        max_value=MAX_AUDIT_LIMIT,
                    )
                data = store.list_audit_events(
                    token,
                    work_order_id=work_order_id,
                    after_seq=after_seq,
                    limit=limit,
                )
                return 200, data

        raise _FramingError(404, "NOT_FOUND", "Route not found")


class SwarmariumHTTPServer(ThreadingHTTPServer):
    """Multi-threaded stdlib HTTP server owning a Swarmarium AuthorityStore reference."""

    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: AuthorityStore,
        *,
        quiet: bool = False,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        self.owner_body_bytes = None
        self.store = store
        self.quiet = quiet
        self.tls_context = tls_context
        super().__init__(server_address, SwarmariumRequestHandler)

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if self.tls_context is not None:
            # An incomplete handshake must not stall the listener or a worker indefinitely.
            try:
                request.settimeout(5.0)
                request = self.tls_context.wrap_socket(request, server_side=True)
                request.settimeout(None)
            except OSError:
                self.shutdown_request(request)
                return
        super().process_request_thread(request, client_address)

    @property
    def bound_host(self) -> str:
        return str(self.server_address[0])

    @property
    def bound_port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        host = self.bound_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        scheme = "https" if self.tls_context is not None else "http"
        return f"{scheme}://{host}:{self.bound_port}"


def create_server(
    store: AuthorityStore,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    quiet: bool = False,
    tls_context: ssl.SSLContext | None = None,
    owner_body_bytes: int | None = None,
) -> SwarmariumHTTPServer:
    """Create and bind a SwarmariumHTTPServer (supports port=0 for ephemeral port)."""
    if owner_body_bytes is not None and (
        host != "127.0.0.1" or type(owner_body_bytes) is not int or owner_body_bytes < MAX_REQUEST_BODY_BYTES
    ):
        raise ValueError("Owner framing requires an explicit loopback byte allowance")
    server = SwarmariumHTTPServer((host, port), store, quiet=quiet, tls_context=tls_context)
    server.owner_body_bytes = owner_body_bytes
    return server


def serve_until_stopped(
    server: SwarmariumHTTPServer,
    *,
    on_ready: Callable[[SwarmariumHTTPServer], None] | None = None,
    stop_event: threading.Event | None = None,
    close_store: bool = False,
) -> None:
    """Run server on a daemon thread and wait for SIGINT/SIGTERM/SIGBREAK without deadlocking."""
    event = stop_event if stop_event is not None else threading.Event()
    installed_handlers: list[tuple[int, Any]] = []

    def _request_stop(_signum: int, _frame: Any) -> None:
        event.set()

    if threading.current_thread() is threading.main_thread():
        candidate_signals = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            candidate_signals.append(signal.SIGBREAK)  # type: ignore[attr-defined]
        for sig in candidate_signals:
            try:
                prev = signal.getsignal(sig)
                signal.signal(sig, _request_stop)
                installed_handlers.append((sig, prev))
            except (OSError, ValueError):
                pass

    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.2},
        name="swarmarium-http-server",
        daemon=True,
    )
    thread.start()

    try:
        if on_ready is not None:
            on_ready(server)
        while not event.is_set() and thread.is_alive():
            event.wait(timeout=0.2)
    except KeyboardInterrupt:
        event.set()
    finally:
        for sig, prev in installed_handlers:
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()
        if close_store:
            server.store.close()
