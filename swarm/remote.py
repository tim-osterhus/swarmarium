"""The way of an invited participant to a project on another computer, through Cloudflare Access.

It carries the messages of `swarm.loopback` unchanged, inside one HTTPS POST to the project's
origin. It decides nothing and sends nothing twice. As there, `NotDelivered` means that the
project never saw a call, and `AnswerLost` that it may have carried it out.

Only a local file named remote.json, made by `write_endpoint`, leads here. It holds no secret.

`cloudflared`, which the person installs, signs them in and keeps the sign-in. It is asked for
that once, and the answer stays in memory until it ends. Only `fetch_offer`, `pair`, `download`
and `sign_in` may open a browser, and not while a sign-in is still good. Every other call is
`NotDelivered` with "sign_in_required" instead.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import http.client
import io
import itertools
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Mapping, Sequence, TypeVar

from ._loopback_codec import dumps, loads
from .loopback import (
    _TOKEN, MAX_BODY, AnswerLost, LoopbackError, NotDelivered, _chunks, _read_exactly, _read_parts,
)
from .protocol import Denied, Invalid, SwarmError, check_id, sha256_hex

ENDPOINT_NAME = "remote.json"
PATH = "/owner/v1/contributor/m6"
KIND = "application/octet-stream"
DOWNLOADS = ("manifest", "windows", "macos")
TIMEOUT = 60.0  # seconds for each wait of the calls that a person makes
LOOKUP_TIMEOUT = 30.0  # seconds for cloudflared to find a sign-in that it keeps
SIGN_IN_TIMEOUT = 600.0  # seconds for a person, who may have to wait for a code by mail
PAUSE = 30.0  # seconds without another look after there was no usable sign-in
MARGIN = 60.0  # seconds before its end when a sign-in is no longer taken from memory

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ORIGIN = re.compile(rf"https://(?=[^:]{{1,253}}(?::|\Z)){_LABEL}(?:\.{_LABEL})*"
                     r"(?::([1-9][0-9]{0,4}))?")
_JWT = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}")
_OFFER = ("project", "principal", "actor", "share_id", "capabilities")
_SIGN_IN = {301, 302, 303, 307, 308, 401, 403}  # how Access answers in place of the project
_MAC_ROOTS = "/etc/ssl/cert.pem"  # the certificate authorities that macOS itself comes with
_SMALL = 64 * 1024  # bytes, at most, of an offer, a sign-in or an endpoint file

T = TypeVar("T")


# --- joining a project ---


def fetch_offer(origin: str, worker_token: str | None = None) -> dict[str, Any]:
    """What the person who signs in is invited to: project, principal, actor, share_id and
    capabilities. With the `worker_token` of a device that may be paired already, its digest
    is sent, so that this device gets its own offer again and not that of another one.
    Opens a browser if they are not signed in. Changes nothing at the project."""
    header = {"action": "offer"}
    if worker_token is not None:
        header["worker"] = _digest(worker_token)
    return _in_person(origin, lambda: _ask(origin, header, _read_offer))


def pair(origin: str, offer: Mapping[str, Any], worker_token: str, participant_token: str
         ) -> dict[str, Any]:
    """Register these two local tokens, of which only the digests are sent, for `offer`.
    After `AnswerLost` it may have been done, so keep the tokens."""
    offer = _check_offer({name: offer.get(name) for name in _OFFER})
    worker, participant = _digest(worker_token), _digest(participant_token)
    if worker == participant:
        raise Invalid("weak_secret", "each role needs a token of its own")
    header = {"action": "pair", "project": offer["project"], "share_id": offer["share_id"],
              "worker": worker, "participant": participant}
    answer = _in_person(origin, lambda: _ask(origin, header, _read_offer))
    if answer != offer:
        raise AnswerLost("different_offer")
    return answer


def download(origin: str, name: str) -> bytes:
    """The project's "manifest", or its kit for "windows" or "macos". Whether the bytes are
    the ones that the manifest promises is for the caller to check."""
    if name not in DOWNLOADS:
        raise Invalid("bad_name", f"expected one of {', '.join(DOWNLOADS)}")

    def read(stream: BinaryIO, total: int) -> bytes:
        if total > MAX_BODY:
            raise ValueError("too long")
        return _read_exactly(stream, total)

    return _in_person(origin, lambda: _send(origin, "GET", f"{PATH}/{name}", read))


def sign_in(origin: str, *, renew: bool = False) -> None:
    """Sign the person at this computer in, unless a sign-in that has not ended is kept here.
    `renew` has cloudflared try that one first, and replace it if the project's side no longer
    takes it. Raises `NotDelivered` if it did not finish."""
    _session(origin).sign_in(renew)


def _in_person(origin: str, ask: Callable[[], T]) -> T:
    """`ask` once, with a person there to sign in. If the sign-in turns out to be refused, it
    is renewed for the next attempt, and this one still fails: nothing is sent twice."""
    sign_in(origin)
    try:
        return ask()
    except AnswerLost as error:
        if error.code == "sign_in_refused":
            with contextlib.suppress(NotDelivered):  # which would be about the sign-in only
                sign_in(origin, renew=True)
        raise


def _digest(token: str) -> str:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise Invalid("weak_secret", "use new_token()")
    return sha256_hex(token.encode("ascii"))


def _read_offer(stream: BinaryIO, total: int) -> dict[str, Any]:
    if total > _SMALL:
        raise ValueError("too long for an offer")
    try:
        return _check_offer(loads(_read_exactly(stream, total)))
    except SwarmError as error:
        raise ValueError(error.code) from None


def _check_offer(offer: Any) -> dict[str, Any]:
    from .sharing import CAPABILITIES  # which may import this module

    if type(offer) is not dict or offer.keys() != set(_OFFER):
        raise Invalid("bad_offer", "expected exactly the fields of an offer")
    for name in _OFFER[:-1]:
        check_id(offer[name], name)
    found = offer["capabilities"]
    if type(found) is not list or found != [name for name in CAPABILITIES if name in found]:
        raise Invalid("bad_offer", "unknown capabilities")
    return offer


# --- the endpoint file ---


def write_endpoint(path: Path, origin: str, offer: Mapping[str, Any]) -> None:
    """Make every client that is given `path`, named remote.json, ask `origin` about the
    project and share of `offer`. Replaces such a file, in one step."""
    from .project_port import _publish  # which imports this module when it needs it

    path = Path(path)
    if path.name != ENDPOINT_NAME:
        raise Invalid("bad_endpoint", f"the file must be named {ENDPOINT_NAME}")
    _publish(path, dumps({
        "origin": check_origin(origin), "project": check_id(offer["project"], "project"),
        "share_id": check_id(offer["share_id"], "share_id")}))


def read_endpoint(path: Path) -> dict[str, str]:
    """The origin, project and share_id in the file, or `NotDelivered`."""
    try:
        with open(path, "rb") as handle:
            content = handle.read(_SMALL)
    except OSError:
        raise NotDelivered("no_endpoint") from None
    try:
        found = loads(content)
        if type(found) is not dict or found.keys() != {"origin", "project", "share_id"}:
            raise ValueError
        check_origin(found["origin"])
        check_id(found["project"])
        check_id(found["share_id"])
    except (ValueError, SwarmError):
        raise NotDelivered("bad_endpoint") from None
    return found


def check_origin(origin: str) -> str:
    """https://HOST or https://HOST:PORT in lower case, and nothing after it."""
    match = _ORIGIN.fullmatch(origin) if isinstance(origin, str) else None
    if match is None or int(match[1] or 443) > 65535:
        raise Invalid("bad_origin", "expected https://HOST")
    return origin


# --- one request ---


def exchange(
    endpoint: Mapping[str, str], token: str, method: str, control: bytes,
    parts: Sequence[bytes], arrived: list[bytes] | None, timeout: float,
) -> tuple[int, bytes]:
    """`LoopbackClient._exchange` with the project that `read_endpoint` found."""
    def read(stream: BinaryIO, total: int) -> tuple[int, bytes]:
        line = stream.readline(1024)
        header = loads(line) if line.endswith(b"\n") else None
        if (type(header) is not dict or header.keys() != {"status", "control"}
                or any(type(value) is not int for value in header.values())):
            raise ValueError("not an answer of the project")
        size, left = header["control"], total - len(line)
        if not 0 <= size <= min(left, MAX_BODY):
            raise ValueError("bad length")
        raw = _read_exactly(stream, size)
        found = _read_parts(stream, left - size)
        if arrived is not None:
            arrived.extend(found)
        return header["status"], raw

    return _ask(endpoint["origin"], {
        "action": "call", "project": endpoint["project"], "share_id": endpoint["share_id"],
        "token": token, "method": method, "control": len(control)},
        read, control, parts, timeout)


def _ask(origin: str, header: Mapping[str, Any], read: Callable[[BinaryIO, int], T],
         control: bytes = b"", parts: Sequence[bytes] = (), timeout: float = TIMEOUT) -> T:
    line = dumps(header) + b"\n"
    size = len(line) + len(control) + sum(8 + len(part) for part in parts)
    return _send(origin, "POST", PATH, read, itertools.chain((line,), _chunks(control, parts)),
                 {"Content-Type": KIND, "Content-Length": str(size)}, timeout)


def _send(origin: str, method: str, path: str, read: Callable[[BinaryIO, int], T],
          body: Iterable[bytes] | None = None, headers: Mapping[str, str] | None = None,
          timeout: float = TIMEOUT) -> T:
    """Send one request once. `read` gets the body of the answer and its length."""
    session = _session(origin)
    credential = session.token()
    # A new connection each time: one kept open can end just as a request is sent, and then
    # nobody could tell whether it arrived. http.client uses no proxy and follows no redirect.
    connection = _connection(origin, timeout)
    try:
        try:
            connection.connect()
        except OSError:  # includes a certificate that is not the origin's
            raise NotDelivered("unreachable") from None
        try:
            connection.request(method, path, body, {
                "Cf-Access-Token": credential, "User-Agent": "swarm", **(headers or {})})
            response = connection.getresponse()
            if response.status in _SIGN_IN:
                session.refused(credential)
                raise AnswerLost("sign_in_refused")
            if (method == "POST" and response.status in (409, 410, 503)
                    and response.headers.get_content_type() == "application/json"
                    and "Content-Encoding" not in response.headers
                    and response.length is not None and response.length <= _SMALL):
                state = loads(response.read())
                if response.status == 503 and state == {"state": "not-delivered"}:
                    raise NotDelivered("hub_unreachable")
                if response.status == 410 and state == {"state": "ended"}:
                    # A gateway stop does not confirm withdrawal at the hub.
                    raise AnswerLost("device_disabled")
                if (response.status == 409 and read is _read_offer
                        and state == {"state": "no-invitation"}):
                    raise Denied("no_invitation", "ask the project owner for another device invitation")
            if (response.status != 200 or "Content-Encoding" in response.headers
                    or method == "POST" and response.headers.get_content_type() != KIND):
                raise ValueError("not an answer of the project")
            if response.length is not None:
                return read(response, response.length)
            if not response.chunked:
                raise ValueError("an answer cut short would look complete")
            whole = response.read()
            return read(io.BytesIO(whole), len(whole))
        except LoopbackError:  # an OSError too
            raise
        except (ValueError, EOFError):
            raise AnswerLost("bad_answer") from None
        except (OSError, http.client.HTTPException):
            raise AnswerLost("no_answer") from None
    finally:
        connection.close()


def _connection(origin: str, timeout: float) -> http.client.HTTPConnection:
    """Not connected yet. Offline tests replace this, or set SSL_CERT_FILE and use localhost."""
    return http.client.HTTPSConnection(
        origin.removeprefix("https://"), timeout=timeout, context=_tls())


@functools.lru_cache(maxsize=1)
def _tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if (sys.platform == "darwin" and not context.cert_store_stats()["x509"]
            and os.path.isfile(_MAC_ROOTS)):
        context.load_verify_locations(_MAC_ROOTS)  # python.org's Python comes without any
    context.set_alpn_protocols(["http/1.1"])
    return context


# --- the sign-in ---


class _Session:
    """The sign-in for one origin. Its token is held only here, and never shown or written."""

    def __init__(self, origin: str):
        self._url = check_origin(origin) + PATH
        self._lock = threading.Lock()  # so that one process opens one browser at a time
        self._token, self._until = "", 0.0
        self._pause_until = 0.0
        self._refused = ""  # the last one that Access did not take

    def token(self) -> str:
        """Never opens a browser, and after a failure does not even look for a while."""
        with self._lock:
            if self._token and time.time() < self._until:
                return self._token
            if time.monotonic() >= self._pause_until and self._look():
                return self._token
            raise NotDelivered("sign_in_required")

    def sign_in(self, renew: bool) -> None:
        with self._lock:
            if not renew:
                if self._token and time.time() < self._until:
                    return
                if self._look() and self._token != self._refused:
                    return
            # Its output can hold the token, so it is not shown.
            try:
                done = subprocess.run(
                    [_cloudflared(), "access", "login", "--quiet", "--auto-close", self._url],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=SIGN_IN_TIMEOUT)
            except (OSError, subprocess.SubprocessError) as error:
                if isinstance(error, LoopbackError):
                    raise
                raise NotDelivered("sign_in_failed") from None
            if done.returncode or not self._look():
                raise NotDelivered("sign_in_failed")
            self._refused = ""

    def refused(self, token: str) -> None:
        with self._lock:
            if token == self._token:  # and not a newer one
                self._refused = token
                self._forget()

    def _look(self) -> bool:
        """Ask cloudflared for the sign-in it keeps. This command never starts a new one."""
        self._forget()
        done = None
        try:
            done = subprocess.run(
                [_cloudflared(), "access", "token", f"--app={self._url}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=LOOKUP_TIMEOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except LoopbackError:
            raise
        except (OSError, subprocess.SubprocessError):
            pass
        if done is None or done.returncode or len(done.stdout) > _SMALL:
            return False
        token = done.stdout.decode("ascii", "replace").strip()
        if not _JWT.fullmatch(token):
            return False
        ends = _ends(token)
        if ends is not None and ends <= time.time():
            return False
        # Without a known end it serves this one request, and the next asks again.
        self._token, self._until = token, 0.0 if ends is None else ends - MARGIN
        self._pause_until = 0.0
        return True

    def _forget(self) -> None:
        self._token, self._until = "", 0.0
        self._pause_until = time.monotonic() + PAUSE


@functools.lru_cache(maxsize=None)
def _session(origin: str) -> _Session:
    return _Session(origin)


def _ends(token: str) -> float | None:
    """When it expires by its own account. The project's side is what checks it."""
    try:
        payload = token.split(".")[1]
        found = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"]
        return float(found) if type(found) in (int, float) else None
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return None


def _cloudflared() -> str:
    """The first one on PATH, or where its installers put it. A relative entry of PATH and the
    working directory, which Windows would search too, never count."""
    windows = sys.platform == "win32"
    names = [f"cloudflared{end}" for end in ((".exe", ".cmd", ".bat") if windows else ("",))]
    folders = [entry.strip('"') for entry in os.environ.get("PATH", "").split(os.pathsep)]
    if windows:
        folders += [os.path.join(os.environ.get(key, ""), below) for key, below in (
            ("ProgramFiles", "cloudflared"), ("ProgramFiles(x86)", "cloudflared"),
            ("ProgramW6432", "cloudflared"), ("LOCALAPPDATA", r"Microsoft\WinGet\Links"))]
    else:
        folders += ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    for folder in folders:
        if os.path.isabs(folder):
            for name in names:
                path = os.path.join(folder, name)
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return path
    raise NotDelivered("cloudflared_missing")
