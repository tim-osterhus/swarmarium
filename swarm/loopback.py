"""`RunnerPort` between two processes on one machine. See docs/loopback.md.

This moves calls and answers. It decides nothing: the hub judges every request,
and the runner's journal judges every lost answer.

A message, in either direction, is one HTTP body. Without larger content it is JSON and
nothing else. With it, `Control-Length` tells how much of the body is JSON. The rest is
the content as it is, each piece after its length in 8 bytes, most significant first.
"""

from __future__ import annotations

import http.client
import io
import logging
import re
import socket
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer, ThreadingMixIn
from typing import Any, BinaryIO, Callable, Iterator, Mapping, Sequence

from ._loopback_codec import Outgoing, decode_message, dumps, encode, loads
from .protocol import (
    Conflict, Denied, Invalid, NotFound, Offer, OrderSpec, Outcome, Permit, Receipt, Resume,
    RunnerPort, Stale, SwarmError,
)

HOST = "127.0.0.1"
MAX_BODY = 64 * 1024 * 1024  # bytes of JSON, each way. Content sent beside it does not count
CHUNK = 1024 * 1024  # bytes handed to or taken from a socket at once, each with a full timeout
READ_TIMEOUT = 10.0  # seconds the server waits for more of a request
LINGER = 2.0  # seconds, at most, the server waits for the caller to hang up after an answer

_TOKEN = re.compile(r"[\x21-\x7e]{32,512}")
_log = logging.getLogger(__name__)

# Most specific first.
_ERRORS: dict[str, type[SwarmError]] = {
    "Stale": Stale, "Conflict": Conflict, "NotFound": NotFound, "Denied": Denied,
    "Invalid": Invalid, "SwarmError": SwarmError,
}


class LoopbackError(ConnectionError):
    """The hub's decision is not known here. Deliberately not a `SwarmError`,
    so it cannot be mistaken for a refusal. Nothing is ever retried."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class NotDelivered(LoopbackError):
    """No connection was made, so the hub never saw this call."""


class AnswerLost(LoopbackError):
    """The hub may or may not have carried out this call."""


@dataclass(frozen=True)
class _Operation:
    params: Mapping[str, Any]
    returns: Any
    call: Callable[[RunnerPort, dict[str, Any]], Any]


# Everything that can be asked. Parameters are checked against `params` before `call`.
_OPERATIONS = {
    "offers": _Operation({}, tuple[Offer, ...], lambda port, args: port.offers()),
    "claim": _Operation(
        {"attempt_id": str, "order_id": str, "revision": int, "input_digest": str,
         "share_id": str},
        Receipt, lambda port, args: port.claim(**args)),
    "brief": _Operation(
        {"order_id": str, "revision": int}, OrderSpec, lambda port, args: port.brief(**args)),
    "begin": _Operation({"attempt_id": str}, Permit, lambda port, args: port.begin(**args)),
    "report": _Operation(
        {"attempt_id": str, "outcome": str, "units": int | None, "digest": str | None,
         "evidence": Mapping[str, str] | None},
        Receipt, lambda port, args: port.report(**args)),
    "submit": _Operation(
        {"attempt_id": str, "content": bytes, "digest": str, "units": int | None},
        Receipt, lambda port, args: port.submit(**args)),
    "submission_receipt": _Operation(
        {"attempt_id": str}, Receipt, lambda port, args: port.submission_receipt(**args)),
    "resume": _Operation(
        {"after": int, "limit": int}, Resume, lambda port, args: port.resume(**args)),
}


# Both sides


def _lengths(headers: Any) -> tuple[int, int]:
    """How many bytes of JSON a message has, and how many bytes in all."""
    total = headers.get_all("Content-Length", [])
    control = headers.get_all("Control-Length", total)
    if "Transfer-Encoding" in headers or not all(
            len(values) == 1 and re.fullmatch(r"[0-9]{1,18}", values[0])
            for values in (control, total)):
        raise ValueError("one Content-Length is required, and at most one Control-Length")
    control, total = int(control[0]), int(total[0])
    if control > total:
        raise ValueError("more JSON than body")
    return control, total


def _length_headers(control: bytes, parts: Sequence[bytes]) -> dict[str, str]:
    total = len(control) + sum(8 + len(part) for part in parts)
    return {"Content-Length": str(total)} | (
        {"Control-Length": str(len(control))} if parts else {})


def _chunks(control: bytes, parts: Sequence[bytes]) -> Iterator[bytes | memoryview]:
    """The whole body, without copying the content."""
    yield control
    for part in parts:
        yield len(part).to_bytes(8, "big")
        view = memoryview(part)
        for start in range(0, len(part), CHUNK):
            yield view[start:start + CHUNK]


def _read_exactly(stream: BinaryIO, size: int) -> bytes:
    """Takes memory for what has arrived, never for what was only announced."""
    found, buffer = io.BytesIO(), memoryview(bytearray(min(size, CHUNK)))
    while size:
        count = stream.readinto(buffer[:size])
        if not count:
            raise EOFError("incomplete body")
        found.write(buffer[:count])
        size -= count
    return found.getvalue()  # BytesIO hands over its own buffer


def _read_parts(stream: BinaryIO, left: int) -> list[bytes]:
    """The content that makes up exactly the `left` bytes after the JSON."""
    parts = []
    while left:
        left -= 8
        if left < 0 or (size := int.from_bytes(_read_exactly(stream, 8), "big")) > left:
            raise EOFError("content reaches past the end of the body")
        parts.append(_read_exactly(stream, size))
        left -= size
    return parts


# Hub side


@contextmanager
def serve(
    authenticate: Callable[[str], RunnerPort],
    *, _operations: Mapping[str, _Operation] = _OPERATIONS,
) -> Iterator[int]:
    """Serve on an ephemeral 127.0.0.1 port, which is yielded, until the block ends.

    `authenticate` gets the bearer token of every request and returns the port that
    token may use, or raises `SwarmError`. `hub.access` is one. It and the ports it
    returns are called from several threads. Requests already being handled finish
    before the block exits, so close the hub after it.
    """
    server = _Server((HOST, 0), _Handler)
    server.authenticate, server.operations = authenticate, _operations
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, name="swarm-loopback",
        daemon=True)
    try:
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()
    finally:
        server.server_close()


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = False  # so server_close() waits for requests in progress
    allow_reuse_address = False
    request_queue_size = 128  # the default of 5 lets Windows refuse a burst of callers
    authenticate: Callable[[str], RunnerPort]
    operations: Mapping[str, _Operation]

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else may share the port
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)  # HTTPServer's version does a name lookup
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request: Any, client_address: Any) -> None:
        _log.warning("connection dropped: %s", sys.exc_info()[0].__name__)


class _Handler(BaseHTTPRequestHandler):
    timeout = READ_TIMEOUT
    server: _Server

    def finish(self) -> None:
        """Closing while request bytes are unread, or still to come, resets the connection
        and can destroy the answer. So end the answer, then read until the caller hangs up."""
        super().finish()
        deadline = time.monotonic() + LINGER
        try:
            self.connection.shutdown(socket.SHUT_WR)
            while (left := deadline - time.monotonic()) > 0:
                self.connection.settimeout(left)
                if not self.connection.recv(65536):
                    break
        except OSError:
            pass  # out of time, or the caller has gone

    def do_POST(self) -> None:
        parts: list[bytes] = []
        try:
            result, parts = self._perform()
            status, answer = 200, dumps({"result": result})
            if len(answer) > MAX_BODY:
                status, answer, parts = 500, dumps({"lost": "answer_too_large"}), []
        except SwarmError as error:
            status, answer = 400, dumps({"error": _describe(error)})
        except Exception as error:
            # The operation may have committed before this, so do not call it a refusal.
            _log.error("request failed: %s", type(error).__name__)
            status, answer, parts = 500, dumps({"lost": "hub_failure"}), []
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in _length_headers(answer, parts).items():
                self.send_header(name, value)
            self.end_headers()
            for chunk in _chunks(answer, parts):
                self.wfile.write(chunk)
        except OSError:
            pass  # the caller has gone and will treat the answer as lost

    def _perform(self) -> tuple[Any, list[bytes]]:
        control, total = self._lengths()
        try:
            port = self._authenticated()
        except SwarmError:
            self._discard(total)  # closing on unread data could destroy the answer
            raise
        body = self._read(control)
        parts = self._read_parts(total - control)
        operation = self.server.operations.get(self.path.removeprefix("/"))
        if operation is None:
            raise NotFound("unknown_operation")
        try:
            args = decode_message(operation.params, loads(body), parts)
        except ValueError:
            raise Invalid("bad_arguments", "arguments do not match the operation") from None
        outgoing = Outgoing()
        return encode(operation.returns, operation.call(port, args), outgoing), outgoing.parts

    def _authenticated(self) -> RunnerPort:
        if self._header("Host") != f"{HOST}:{self.server.server_port}":
            raise Denied("bad_host")
        scheme, _, token = self._header("Authorization").partition(" ")
        if scheme != "Bearer" or not _TOKEN.fullmatch(token):
            raise Denied("unauthenticated")
        return self.server.authenticate(token)

    def _header(self, name: str) -> str:
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else ""

    def _lengths(self) -> tuple[int, int]:
        try:
            control, total = _lengths(self.headers)
        except ValueError as error:
            raise Invalid("bad_request", str(error)) from None
        if control > MAX_BODY:
            raise Invalid("too_large", f"at most {MAX_BODY} bytes of JSON")
        return control, total

    def _read(self, length: int) -> bytes:
        try:
            return _read_exactly(self.rfile, length)
        except (OSError, EOFError):
            raise Invalid("bad_request", "incomplete body") from None

    def _read_parts(self, length: int) -> list[bytes]:
        try:
            return _read_parts(self.rfile, length)
        except (OSError, EOFError):
            raise Invalid("bad_request", "incomplete content") from None

    def _discard(self, length: int) -> None:
        try:
            while length > 0 and (chunk := self.rfile.read(min(length, 65536))):
                length -= len(chunk)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _describe(error: SwarmError) -> dict[str, str]:
    kind = next(name for name, cls in _ERRORS.items() if isinstance(error, cls))
    text = str(error)
    message = "" if text == error.code else text.removeprefix(f"{error.code}: ")
    return {"type": kind, "code": error.code, "message": message}


# Runner side


class LoopbackClient:
    """A `RunnerPort` that asks the hub at 127.0.0.1:`port`.

    One call is one connection and one request, so it is safe to share between
    threads. `timeout` bounds each wait for the hub, not the whole call.
    """

    _operations: Mapping[str, _Operation] = _OPERATIONS

    def __init__(self, port: int, token: str, *, timeout: float = 60.0):
        if type(port) is not int or not 0 < port < 65536:
            raise Invalid("bad_port", "expected the number that serve() yields")
        self._port = port
        self._set_caller(token, timeout)

    def _set_caller(self, token: str, timeout: float) -> None:
        if type(timeout) not in (int, float) or not 0 < timeout < 1e6:
            raise Invalid("bad_timeout", "expected a positive number of seconds")
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise Invalid("weak_secret", "use new_token()")
        self._token, self._timeout = token, timeout

    def offers(self) -> tuple[Offer, ...]:
        return self._call("offers", {})

    def claim(
        self, attempt_id: str, order_id: str, revision: int, input_digest: str, share_id: str
    ) -> Receipt:
        return self._call("claim", {
            "attempt_id": attempt_id, "order_id": order_id, "revision": revision,
            "input_digest": input_digest, "share_id": share_id})

    def brief(self, order_id: str, revision: int) -> OrderSpec:
        return self._call("brief", {"order_id": order_id, "revision": revision})

    def begin(self, attempt_id: str) -> Permit:
        return self._call("begin", {"attempt_id": attempt_id})

    def report(
        self, attempt_id: str, outcome: Outcome, *, units: int | None = None,
        digest: str | None = None, evidence: Mapping[str, str] | None = None,
    ) -> Receipt:
        return self._call("report", {
            "attempt_id": attempt_id, "outcome": outcome, "units": units, "digest": digest,
            "evidence": evidence})

    def submit(
        self, attempt_id: str, content: bytes, digest: str, *, units: int | None = None
    ) -> Receipt:
        return self._call("submit", {
            "attempt_id": attempt_id, "content": content, "digest": digest, "units": units})

    def submission_receipt(self, attempt_id: str) -> Receipt:
        return self._call("submission_receipt", {"attempt_id": attempt_id})

    def resume(self, after: int = 0, limit: int = 500) -> Resume:
        return self._call("resume", {"after": after, "limit": limit})

    def _call(self, name: str, args: dict[str, Any]) -> Any:
        operation, outgoing = self._operations[name], Outgoing()
        try:
            control = dumps({key: encode(kind, args[key], outgoing)
                             for key, kind in operation.params.items()})
        except ValueError as error:
            raise Invalid("bad_arguments", str(error)) from None
        if len(control) > MAX_BODY:
            raise Invalid("too_large", f"at most {MAX_BODY} bytes of JSON")
        arrived: list[bytes] = []
        status, raw = self._exchange(name, control, outgoing.parts, arrived)
        try:
            answer = _open(operation.returns, status, loads(raw), arrived)
        except ValueError:
            raise AnswerLost("bad_answer") from None
        if isinstance(answer, SwarmError):
            raise answer
        return answer

    def _find_port(self) -> int:
        return self._port

    def _exchange(
        self, name: str, control: bytes, parts: Sequence[bytes] = (),
        arrived: list[bytes] | None = None,
    ) -> tuple[int, bytes]:
        """The answer's status and JSON. Content sent beside that JSON is added to `arrived`."""
        # http.client uses no proxy settings and follows no redirects.
        connection = http.client.HTTPConnection(HOST, self._find_port(), timeout=self._timeout)
        try:
            try:
                connection.connect()
            except OSError:
                raise NotDelivered("unreachable") from None
            try:
                connection.request("POST", f"/{name}", _chunks(control, parts), {
                    "Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                    **_length_headers(control, parts)})
                response = connection.getresponse()
                length, total = _lengths(response.headers)
                if length > MAX_BODY:
                    raise ValueError("too much JSON")
                raw = _read_exactly(response, length)
                found = _read_parts(response, total - length)
                if arrived is not None:
                    arrived += found
                return response.status, raw
            except (ValueError, EOFError):
                raise AnswerLost("bad_answer") from None
            except (OSError, http.client.HTTPException):
                raise AnswerLost("no_answer") from None
        finally:
            connection.close()


def _open(returns: Any, status: int, envelope: Any, parts: Sequence[bytes]) -> Any:
    """The hub's answer or its refusal. Anything unrecognized raises ValueError."""
    if status == 200:
        return decode_message({"result": returns}, envelope, parts)["result"]
    if status == 400:
        error = decode_message({"error": Mapping[str, str]}, envelope, parts)["error"]
        if error.keys() == {"type", "code", "message"} and error["type"] in _ERRORS:
            return _ERRORS[error["type"]](error["code"], error["message"])
    if status == 500:
        raise AnswerLost(decode_message({"lost": str}, envelope, parts)["lost"])
    raise ValueError("unrecognized answer")
