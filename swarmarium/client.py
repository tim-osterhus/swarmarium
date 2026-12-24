"""Stdlib HTTP v1 client for Swarmarium core authority."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import peer_secrets
from .enrollment_cli import EnrollmentFileError, require_private
from .models import ValidationError
from .workspace import validate_manifest

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def read_private_credential(path: Path) -> str:
    """Read a small ASCII secret from an absolute current-user-only file."""
    if not path.is_absolute():
        raise EnrollmentFileError("Credential file must have an absolute path")
    require_private(path)
    with path.open("rb") as stream:
        data = stream.read(4097)
    if not data or len(data) > 4096:
        raise EnrollmentFileError("Invalid credential file size")
    return data.decode("ascii").strip()


def token_from_env(authority: str | None = None, *, protected: bool = False) -> str | None:
    """Load a worker credential. A paired device key stays with its owner."""
    token = os.environ.get("SWARMARIUM_TOKEN")
    filename = os.environ.get("SWARMARIUM_TOKEN_FILE")
    if protected and (filename is None or token is not None):
        raise ValueError("Scoped MCP requires a sealed SWARMARIUM_TOKEN_FILE")
    if filename is None:
        return token
    if token:
        raise ValueError("Configure only one of SWARMARIUM_TOKEN and SWARMARIUM_TOKEN_FILE")
    try:
        path = Path(filename)
        token = read_private_credential(path) if protected else path.read_text(encoding="ascii").strip()
        if token.startswith(peer_secrets.PREFIX):
            if not protected:
                require_private(path)
            endpoint = authority if authority is not None else os.environ.get("SWARMARIUM_URL", "")
            token = peer_secrets.unseal("worker", token, endpoint)
        elif protected:
            raise EnrollmentFileError("Expected a sealed credential")
    except (OSError, UnicodeError, EnrollmentFileError):
        raise ValueError("Could not read SWARMARIUM_TOKEN_FILE") from None
    if not token or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError("Invalid worker credential file")
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # A redirect must never forward project or device credentials.
        return None


class SwarmariumAPIError(Exception):
    """Structured error raised when an HTTP v1 API call fails."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        body: Any = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.body = body
        super().__init__(f"HTTP {status_code} [{code}]: {message}")

    @property
    def disconnected(self) -> bool:
        """The authority was not reached or did not answer. Never a refusal or a revocation."""
        return self.status_code in (502, 503, 504) or (
            self.status_code == 0 and self.code == "CONNECTION_ERROR"
        )

    def to_error_envelope(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "status_code": self.status_code,
            }
        }


class SwarmariumClient:
    """Stdlib urllib.request client using fresh HTTP connections per request."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        self.base_url = base_url.strip().rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        if (parsed.scheme.lower() not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError(
                "base_url must use http:// or https:// with a valid host"
            )
        self.token = token
        self.timeout = timeout
        host = (parsed.hostname or "").lower()
        self._private_transport = parsed.scheme == "https" or host in _LOOPBACK_HOSTS
        handlers: list[urllib.request.BaseHandler] = []
        if host in _LOOPBACK_HOSTS:
            handlers.append(urllib.request.ProxyHandler({}))
        ca_file = os.environ.get("SWARMARIUM_CA_FILE")
        if parsed.scheme == "https" and ca_file is not None:
            if not ca_file:
                raise ValueError("Could not load SWARMARIUM_CA_FILE")
            try:
                context = ssl.create_default_context(cafile=ca_file)
            except (OSError, ValueError):
                raise ValueError("Could not load SWARMARIUM_CA_FILE") from None
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(_NoRedirect(), *handlers)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        token: str | None = None,
        include_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute an HTTP request and return (status_code, parsed_json_dict)."""
        norm_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{norm_path}"

        if query:
            encoded_pairs: list[tuple[str, str]] = []
            for key, val in query.items():
                if val is None:
                    continue
                if isinstance(val, bool):
                    encoded_pairs.append((key, "true" if val else "false"))
                else:
                    encoded_pairs.append((key, str(val)))
            if encoded_pairs:
                url = f"{url}?{urllib.parse.urlencode(encoded_pairs)}"

        headers: dict[str, str] = {
            "Accept": "application/json",
            "Connection": "close",
        }

        if include_auth:
            effective_token = self.token if token is None else token
            if effective_token is not None:
                headers["Authorization"] = f"Bearer {effective_token}"

        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key

        data: bytes | None = None
        if body is not None:
            data = json.dumps(
                body,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        if extra_headers:
            headers.update(extra_headers)

        if not self._private_transport and any(h.lower() == "authorization" for h in headers):
            raise SwarmariumAPIError(0, "INSECURE_TRANSPORT", "Use loopback or HTTPS for credentials")

        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method=method.upper(),
        )

        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status_code = int(resp.status)
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            raw = b""
            try:
                raw = exc.read()
            except (TimeoutError, OSError, http.client.HTTPException):
                raw = b""
            finally:
                exc.close()
            parsed_body: Any = None
            code = "HTTP_ERROR"
            message = str(exc.reason or f"HTTP {status_code}")
            if raw:
                text = raw.decode("utf-8", errors="replace")
                try:
                    parsed_body = json.loads(text)
                except ValueError:
                    parsed_body = text
                if isinstance(parsed_body, dict) and isinstance(parsed_body.get("error"), dict):
                    err = parsed_body["error"]
                    if isinstance(err.get("code"), str):
                        code = err["code"]
                    if isinstance(err.get("message"), str):
                        message = err["message"]
            raise SwarmariumAPIError(status_code, code, message, body=parsed_body) from None
        except urllib.error.URLError as exc:
            raise SwarmariumAPIError(
                0,
                "CONNECTION_ERROR",
                f"Failed to connect to {self.base_url}: {exc.reason}",
                body=None,
            ) from None
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise SwarmariumAPIError(
                0,
                "CONNECTION_ERROR",
                f"HTTP request to {self.base_url} failed: {exc}",
                body=None,
            ) from None

        text = raw.decode("utf-8") if raw else "{}"
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise SwarmariumAPIError(
                status_code,
                "INVALID_RESPONSE",
                f"Server returned non-JSON response: {exc}",
                body=text,
            ) from None
        if not isinstance(parsed, dict):
            raise SwarmariumAPIError(
                status_code,
                "INVALID_RESPONSE",
                "Server returned non-object JSON response",
                body=parsed,
            )
        return status_code, parsed

    def pair_device(
        self, invitation: str, *, installation_id: str, device_key: str, agent_token: str,
    ) -> dict[str, Any]:
        _, result = self.request("POST", "/v1/devices/pair", token=invitation, body={
            # A legacy gateway rejects this field before auto-granting access.
            "approval": "owner-v1", "installation_id": installation_id,
            "device_key": device_key, "agent_token": agent_token,
        })
        return result

    def renew_agent(
        self, device_key: str, *, installation_id: str, agent_token: str, agent_ttl: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"installation_id": installation_id, "agent_token": agent_token}
        if agent_ttl is not None:
            body["agent_ttl"] = agent_ttl
        _, result = self.request("POST", "/v1/devices/renew", token=device_key, body=body)
        return result

    def reserve_budget(self, request: dict[str, Any]) -> dict[str, Any]:
        _, result = self.request("POST", "/v1/budgets/reserve", body=request)
        return result

    def device_budget(
        self, device_key: str, installation_id: str, action: str, data: dict[str, Any],
    ) -> dict[str, Any]:
        if action not in ("offer", "status", "withdraw", "settle"):
            raise ValueError("Invalid device budget action")
        _, result = self.request("POST", f"/v1/budgets/{action}", token=device_key,
                                 body={**data, "installation_id": installation_id})
        return result

    def scoped_call(self, operation: str, data: dict[str, Any]) -> dict[str, Any]:
        """Call the project authority with the configured scoped credential."""
        if not re.fullmatch(r"[a-z][a-z_]{0,63}", operation):
            raise ValueError("Invalid scoped operation")
        _, result = self.request("POST", f"/v1/scoped/{operation}", body=data)
        return result

    def health(self) -> dict[str, Any]:
        _, body = self.request("GET", "/v1/health", include_auth=False)
        return body

    def me(self) -> dict[str, Any]:
        _, body = self.request("GET", "/v1/me")
        return body

    def connection_status(self) -> dict[str, str]:
        """Classify an authenticated probe locally without echoing URLs or server text."""
        try:
            actor = self.me()
        except SwarmariumAPIError as exc:
            if exc.status_code in (401, 403):
                return {"state": "access_denied", "action": "Check the worker grant and expiry with the owner."}
            if exc.code == "INSECURE_TRANSPORT":
                return {"state": "unsafe_route", "action": "Use an SSH loopback forward or verified HTTPS."}
            if exc.status_code == 0:
                return {"state": "unreachable", "action": "Check the gateway, tunnel and TLS trust settings."}
        else:
            if self.token and isinstance(actor.get("actor_id"), str) and actor["actor_id"]:
                return {"state": "connected", "actor_id": actor["actor_id"]}
        return {"state": "gateway_error", "action": "Check the gateway URL, API version and server health."}

    def publish_session(self, session_id: str, capabilities: dict[str, Any]) -> dict[str, Any]:
        _, result = self.request("POST", "/v1/sessions", body={
            "session_id": session_id, "capabilities": capabilities,
        })
        return result

    def withdraw_session(self, session_id: str) -> dict[str, Any]:
        _, result = self.request("POST", "/v1/sessions/withdraw", body={"session_id": session_id})
        return result

    def list_sessions(self) -> dict[str, Any]:
        _, result = self.request("GET", "/v1/sessions")
        return result

    def list_inbox(
        self,
        *,
        after_seq: int = 0,
        limit: int = 100,
        sent: bool = False,
    ) -> dict[str, Any]:
        _, body = self.request(
            "GET",
            "/v1/inbox",
            query={"after_seq": after_seq, "limit": limit, "sent": sent},
        )
        return body

    def record_receipt(self, message_id: int, stage: str) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(str(message_id), safe="")
        _, body = self.request(
            "POST",
            f"/v1/inbox/{encoded_id}/receipt",
            body={"stage": stage},
        )
        return body

    def pickup(self, wait_seconds: int = 0) -> dict[str, Any]:
        """Return the first batch still needing acknowledgment. Never mark delivery on read."""
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 300:
            raise SwarmariumAPIError(400, "INVALID_WAIT", "wait_seconds must be between 0 and 300")
        if wait_seconds == 0:
            try:
                status, body = self.request("GET", "/v1/inbox/pending")
            except SwarmariumAPIError as exc:
                if (exc.status_code, exc.code) != (404, "NOT_FOUND"):
                    raise
            else:
                messages = body.get("messages")
                if status != 200 or not isinstance(messages, list) or len(messages) > 100:
                    raise SwarmariumAPIError(status, "INVALID_RESPONSE", "Invalid pending inbox page", body=body)
                previous = 0
                for message in messages:
                    if (not isinstance(message, dict) or type(message.get("message_id")) is not int
                            or message["message_id"] <= previous or "acknowledged_at_ms" not in message
                            or message["acknowledged_at_ms"] is not None
                            or message.get("kind") not in ("REVIEW_REQUEST", "REVIEW_COMPLETED")
                            or not isinstance(message.get("work_order_id"), str) or not message["work_order_id"]
                            or type(message.get("submission_revision")) is not int or message["submission_revision"] < 1):
                        raise SwarmariumAPIError(status, "INVALID_RESPONSE", "Invalid pending inbox message", body=body)
                    previous = message["message_id"]
                return {"messages": messages}
        deadline = time.monotonic() + wait_seconds
        cursor = 0
        while True:
            try:
                page = self.list_inbox(after_seq=cursor, limit=100)
            except SwarmariumAPIError as exc:
                if exc.code != "CONNECTION_ERROR" or time.monotonic() >= deadline:
                    raise
            else:
                messages = page["messages"]
                pending = [m for m in messages if m["acknowledged_at_ms"] is None]
                if pending:
                    return {"messages": pending}
                if messages:
                    cursor = page["next_after_seq"]
                    if len(messages) == 100:
                        continue
                if time.monotonic() >= deadline:
                    return {"messages": []}
            time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))

    def create_work_order(
        self,
        title: str,
        *,
        description: str = "",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        req_body: dict[str, Any] = {
            "title": title,
            "description": description,
        }
        if payload is not None:
            req_body["payload"] = payload
        _, body = self.request(
            "POST",
            "/v1/work-orders",
            body=req_body,
            idempotency_key=idempotency_key,
        )
        return body

    def list_work_orders(
        self,
        *,
        status: str | None = None,
        available: bool | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        _, body = self.request(
            "GET",
            "/v1/work-orders",
            query={
                "status": status,
                "available": available,
                "limit": limit,
            },
        )
        return body

    def get_work_order(self, work_order_id: str) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(work_order_id, safe="")
        _, body = self.request("GET", f"/v1/work-orders/{encoded_id}")
        return body

    def publish_checkpoint(
        self, work_order_id: str, *, expected_version: int, fence_token: int,
        manifest: dict[str, Any], successor_actor_id: str | None = None,
        reviewer_actor_id: str | None = None, idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        oid = urllib.parse.quote(work_order_id, safe="")
        _, result = self.request("POST", f"/v1/work-orders/{oid}/checkpoints", body={
            "expected_version": expected_version, "fence_token": fence_token,
            "successor_actor_id": successor_actor_id, "reviewer_actor_id": reviewer_actor_id,
            "manifest": manifest,
        }, idempotency_key=idempotency_key)
        return result

    def get_checkpoint(
        self, work_order_id: str, *, version: int | None = None,
    ) -> dict[str, Any]:
        oid = urllib.parse.quote(work_order_id, safe="")
        _, result = self.request("GET", f"/v1/work-orders/{oid}/checkpoints", query={"version": version})
        meta = result.get("checkpoint")
        try:
            raw = validate_manifest(result.get("manifest"))
        except ValidationError as exc:
            raise SwarmariumAPIError(0, "INVALID_CHECKPOINT", exc.message) from exc
        if (not isinstance(meta, dict) or meta.get("work_order_id") != work_order_id
                or (version is not None and meta.get("version") != version)
                or hashlib.sha256(raw.encode("utf-8")).hexdigest() != meta.get("manifest_sha256")):
            raise SwarmariumAPIError(0, "INVALID_CHECKPOINT", "Checkpoint identity or digest mismatch")
        return result

    def resume_checkpoint(self, work_order_id: str) -> dict[str, Any]:
        """Check eligibility at read time. Protected writes must still check the live fence."""
        result = self.get_checkpoint(work_order_id)
        meta = result["checkpoint"]
        actor = self.me()
        if (actor["actor_id"] not in (meta["author_actor_id"], meta["successor_actor_id"])
                or not {"work:read", "work:claim", "work:submit"}.issubset(actor["permissions"])):
            raise SwarmariumAPIError(403, "CHECKPOINT_ACCESS_DENIED", "No authorized worker route")
        detail = self.get_work_order(work_order_id)
        order, lease = detail["work_order"], detail["lease"]
        if not lease or not lease["is_active"] or lease["holder_id"] != actor["actor_id"]:
            raise SwarmariumAPIError(409, "ACTIVE_CLAIM_REQUIRED", "Obtain an active claim before resuming")
        # Only a claim advances both counters. Submissions, reviews or newer
        # checkpoints advance the version alone and invalidate this snapshot.
        delta = order["fence_token"] - meta["fence_token"]
        if delta < 0 or order["version"] - meta["version"] != delta:
            raise SwarmariumAPIError(409, "STALE_CHECKPOINT", "Inspect newer work before continuing")
        if any(e["status"] == "unknown" for e in result["manifest"]["progress"].get("effects", [])):
            raise SwarmariumAPIError(409, "UNKNOWN_EFFECT", "Reconcile uncertain effects before resuming")
        return {**result, "work_order": order, "lease": lease}

    def claim_work_order(
        self,
        work_order_id: str,
        expected_version: int,
        *,
        lease_seconds: int = 300,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(work_order_id, safe="")
        _, body = self.request(
            "POST",
            f"/v1/work-orders/{encoded_id}/claim",
            body={
                "expected_version": expected_version,
                "lease_seconds": lease_seconds,
            },
            idempotency_key=idempotency_key,
        )
        return body

    def submit_work_order(
        self,
        work_order_id: str,
        expected_version: int,
        fence_token: int,
        artifact_ref: str,
        artifact_sha256: str,
        test_evidence: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        reviewer_actor_id: str | None = None,
        context_ref: str | None = None,
    ) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(work_order_id, safe="")
        req_body: dict[str, Any] = {
            "expected_version": expected_version,
            "fence_token": fence_token,
            "artifact_ref": artifact_ref,
            "artifact_sha256": artifact_sha256,
            "test_evidence": test_evidence,
        }
        if reviewer_actor_id is not None:
            req_body["reviewer_actor_id"] = reviewer_actor_id
        if context_ref is not None:
            req_body["context_ref"] = context_ref
        _, body = self.request(
            "POST",
            f"/v1/work-orders/{encoded_id}/submit",
            body=req_body,
            idempotency_key=idempotency_key,
        )
        return body

    def review_work_order(
        self,
        work_order_id: str,
        expected_version: int,
        submission_revision: int,
        artifact_sha256: str,
        verdict: str,
        *,
        notes: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(work_order_id, safe="")
        _, body = self.request(
            "POST",
            f"/v1/work-orders/{encoded_id}/review",
            body={
                "expected_version": expected_version,
                "submission_revision": submission_revision,
                "artifact_sha256": artifact_sha256,
                "verdict": verdict,
                "notes": notes,
            },
            idempotency_key=idempotency_key,
        )
        return body

    def get_work_order_audit(
        self,
        work_order_id: str,
        *,
        after_seq: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        encoded_id = urllib.parse.quote(work_order_id, safe="")
        _, body = self.request(
            "GET",
            f"/v1/work-orders/{encoded_id}/audit",
            query={
                "after_seq": after_seq,
                "limit": limit,
            },
        )
        return body

    def get_audit(
        self,
        *,
        after_seq: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        _, body = self.request(
            "GET",
            "/v1/audit",
            query={
                "after_seq": after_seq,
                "limit": limit,
            },
        )
        return body
