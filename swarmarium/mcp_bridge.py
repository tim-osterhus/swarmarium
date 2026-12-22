"""Optional Streamable HTTP transport for a single approved local client."""

from __future__ import annotations

import hmac
import os
from pathlib import Path
import re

from .client import read_private_credential
from .enrollment_cli import EnrollmentFileError


_HOST = "127.0.0.1"
_PATH = "/mcp"


class LoopbackBridge:
    def __init__(self, port: int, token: str) -> None:
        self.port = port
        self._host_header = f"{_HOST}:{port}".encode("ascii")
        self._token = token.encode("ascii")

    @classmethod
    def from_env(cls, authority_token: str) -> LoopbackBridge:
        raw_port = os.environ.get("SWARMARIUM_MCP_BRIDGE_PORT", "")
        if not re.fullmatch(r"[0-9]{1,5}", raw_port) or not 1 <= int(raw_port) <= 65535:
            raise ValueError("Set SWARMARIUM_MCP_BRIDGE_PORT to a local TCP port.")
        try:
            token = read_private_credential(Path(os.environ.get("SWARMARIUM_MCP_BRIDGE_TOKEN_FILE", "")))
        except (OSError, UnicodeError, EnrollmentFileError):
            raise ValueError("Could not read the private SWARMARIUM_MCP_BRIDGE_TOKEN_FILE.") from None
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token) or token == authority_token:
            raise ValueError("Use a separate URL-safe random bearer for the MCP bridge.")
        return cls(int(raw_port), token)

    def wrap(self, app):
        from starlette.responses import Response

        async def authenticated(scope, receive, send):
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            headers = scope["headers"]
            peer = scope.get("client")
            host = [value for name, value in headers if name == b"host"]
            auth = [value for name, value in headers if name == b"authorization"]
            if (
                not peer or peer[0] != _HOST or host != [self._host_header]
                or any(name in (b"origin", b"forwarded") or name.startswith(b"x-forwarded-") for name, _ in headers)
            ):
                response = Response(status_code=403)
            elif scope["path"] != _PATH or scope.get("raw_path", b"/mcp") != b"/mcp" or scope["query_string"]:
                response = Response(status_code=404)
            else:
                scheme, _, supplied = auth[0].partition(b" ") if len(auth) == 1 else (b"", b"", b"")
                if scheme.lower() == b"bearer" and hmac.compare_digest(supplied, self._token):
                    clean = {**scope, "headers": [(name, value) for name, value in headers if name != b"authorization"]}
                    await app(clean, receive, send)
                    return
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)

        return authenticated

    def run(self, server) -> None:
        import uvicorn

        uvicorn.run(
            self.wrap(server.streamable_http_app()),
            host=_HOST, port=self.port, proxy_headers=False, access_log=False, ws="none",
        )
