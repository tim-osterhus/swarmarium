"""The loopback transport for every non-owner role, found through a small local file.

`swarm.loopback` serves runners only. A project that wants its creators, reviewers and
participants in other processes too opts in here. The hub still judges every request.

A request may name the project it is meant for, as `/project/operation` instead of
`/operation`. A hub of another project then refuses it before doing anything.

The endpoint file holds the current port in decimal and nothing secret. Whoever can write
it chooses who receives the clients' tokens, so keep it in a folder only its owner can change.

A participant on another computer has a file named remote.json in its place, from
`swarm.remote`. No other name, and nothing inside a file of another name, leads off this machine.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .hub import Access, Hub
from .loopback import _OPERATIONS, LoopbackClient, NotDelivered, _Operation, serve
from .protocol import (
    Actor, Agent, AgentReport, Announcement, Denied, Launch, NotFound, Order, OrderAgents,
    OrderSpec, Receipt, Result, ReviewPacket, Share, Submission, Terms, Verdict, check_id,
)

BUSY_WAIT = 2.0  # seconds, at most, to wait for readers to let go of the endpoint file

_PORT = re.compile(rb"[1-9][0-9]{0,4}")

_PROJECT_OPERATIONS = {
    **_OPERATIONS,
    "me": _Operation({}, Actor, lambda port, args: port.me()),
    "connector_identity": _Operation(
        {}, Actor, lambda port, args: port.connector_identity()),
    "create_order": _Operation(
        {"order_id": str, "spec": OrderSpec}, Receipt,
        lambda port, args: port.create_order(**args)),
    "revise": _Operation(
        {"order_id": str, "expected_revision": int, "spec": OrderSpec}, Receipt,
        lambda port, args: port.revise(**args)),
    "cancel": _Operation({"order_id": str}, Receipt, lambda port, args: port.cancel(**args)),
    "order": _Operation({"order_id": str}, Order, lambda port, args: port.order(**args)),
    "orders": _Operation({}, tuple[Order, ...], lambda port, args: port.orders()),
    "result": _Operation(
        {"order_id": str, "revision": int}, Result, lambda port, args: port.result(**args)),
    "request_worker": _Operation(
        {"work_order_id": str, "expected_version": int, "builder_id": str, "model": str,
         "idempotency_key": str, "expires_at_ms": int | None},
        Launch, lambda port, args: port.request_worker(**args)),
    "launch_status": _Operation(
        {"launch_id": str}, Launch, lambda port, args: port.launch_status(**args)),
    "cancel_launch": _Operation(
        {"launch_id": str, "idempotency_key": str}, Launch,
        lambda port, args: port.cancel_launch(**args)),
    "announce": _Operation(
        {"sequence": int, "report": AgentReport | None}, Announcement,
        lambda port, args: port.announce(**args)),
    "agents": _Operation(
        {"kind": str | None, "needs": tuple[str, ...], "units": int | None},
        tuple[Agent, ...], lambda port, args: port.agents(**args)),
    "create_order_for": _Operation(
        {"order_id": str, "spec": OrderSpec, "agents": tuple[str, ...]}, Receipt,
        lambda port, args: port.create_order_for(**args)),
    "route_order": _Operation(
        {"order_id": str, "expected_revision": int, "agents": tuple[str, ...],
         "idempotency_key": str},
        Receipt, lambda port, args: port.route_order(**args)),
    "order_agents": _Operation(
        {"order_id": str}, OrderAgents, lambda port, args: port.order_agents(**args)),
    "review_queue": _Operation(
        {}, tuple[Submission, ...], lambda port, args: port.review_queue()),
    "submission": _Operation(
        {"attempt_id": str}, ReviewPacket, lambda port, args: port.submission(**args)),
    "review": _Operation(
        {"attempt_id": str, "revision": int, "digest": str, "verdict": str, "note": str},
        Receipt, lambda port, args: port.review(**args)),
    "consent": _Operation(
        {"share_id": str, "terms": Terms}, Receipt, lambda port, args: port.consent(**args)),
    "withdraw": _Operation({"share_id": str}, Receipt, lambda port, args: port.withdraw(**args)),
    "shares": _Operation({}, tuple[Share, ...], lambda port, args: port.shares()),
}


# Hub side


class _OneProject:
    """Finds the operation that a request's path asks of this project."""

    def __init__(self, project: str):
        self._project = project

    def get(self, path: str) -> _Operation | None:
        project, named, name = path.partition("/")  # no project's name has a slash
        if not named:
            return _PROJECT_OPERATIONS.get(path)
        if project != self._project:
            raise Denied("wrong_project", "this hub serves another one")
        return _PROJECT_OPERATIONS.get(name)


@contextmanager
def serve_project(hub: Hub, endpoint: Path) -> Iterator[int]:
    """Serve `hub` on a new 127.0.0.1 port, yielded and written to `endpoint`, until the
    block ends. Run one at a time for each endpoint, and close the hub after it.

    Owner tokens are refused: owners work in the hub's own process.
    """
    endpoint = Path(endpoint)

    def authenticate(token: str) -> Access:
        access = hub.access(token)
        if "owner" in access.me().roles:
            raise Denied("owner_not_served", "use another actor's token here")
        return access

    with serve(authenticate, _operations=_OneProject(hub.project_id())) as port:
        content = str(port).encode("ascii")
        _publish(endpoint, content)
        try:
            yield port
        finally:
            _retract(endpoint, content)


def _publish(endpoint: Path, content: bytes) -> None:
    temporary = endpoint.with_name(f".{endpoint.name}.{uuid.uuid4().hex}")
    try:
        with open(temporary, "xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _when_free(lambda: os.replace(temporary, endpoint))
    finally:
        temporary.unlink(missing_ok=True)


def _retract(endpoint: Path, content: bytes) -> None:
    """Best effort. A file left behind, as after a crash, only names a port nobody serves."""
    try:
        if endpoint.read_bytes() == content:
            _when_free(endpoint.unlink)
    except OSError:
        pass


def _when_free(change: Callable[[], None]) -> None:
    """Windows refuses to replace or delete a file while somebody is reading it."""
    deadline = time.monotonic() + BUSY_WAIT
    while True:
        try:
            return change()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


# Client side


class NotThisProject(NotDelivered):
    """Another project's hub was asked, or one too old to tell. It did nothing, and the
    intended project never saw this call. So this is no decision about any work."""


class ProjectClient(LoopbackClient):
    """What a non-owner `Access` offers, asked of whichever hub `endpoint` names right now.

    The file is read again for every call, so a client outlives restarts of the hub. If it
    is missing or not a port, the call is `NotDelivered`. As in `LoopbackClient`, nothing is
    ever sent twice.

    With `project`, every call names it, and the hub that gets the call checks it before
    anything else. So whatever the file names by then, no other project can act on a call or
    answer it: that is `NotThisProject`. Without it, the endpoint and the token alone decide.

    If `endpoint` is named remote.json, the same calls go through `swarm.remote`.
    """

    _operations = _PROJECT_OPERATIONS

    def __init__(self, endpoint: Path, token: str, *, timeout: float = 60.0,
                 project: str | None = None):
        self._endpoint = Path(endpoint)
        self._project = None if project is None else check_id(project, "project")
        self._set_caller(token, timeout)

    def me(self) -> Actor:
        return self._call("me", {})

    def connector_identity(self) -> Actor:
        return self._call("connector_identity", {})

    def create_order(self, order_id: str, spec: OrderSpec) -> Receipt:
        return self._call("create_order", {"order_id": order_id, "spec": spec})

    def revise(self, order_id: str, expected_revision: int, spec: OrderSpec) -> Receipt:
        return self._call("revise", {
            "order_id": order_id, "expected_revision": expected_revision, "spec": spec})

    def cancel(self, order_id: str) -> Receipt:
        return self._call("cancel", {"order_id": order_id})

    def order(self, order_id: str) -> Order:
        return self._call("order", {"order_id": order_id})

    def orders(self) -> tuple[Order, ...]:
        return self._call("orders", {})

    def result(self, order_id: str, revision: int) -> Result:
        return self._call("result", {"order_id": order_id, "revision": revision})

    def request_worker(
        self, work_order_id: str, expected_version: int, builder_id: str, model: str,
        idempotency_key: str, expires_at_ms: int | None = None,
    ) -> Launch:
        return self._call("request_worker", {
            "work_order_id": work_order_id, "expected_version": expected_version,
            "builder_id": builder_id, "model": model, "idempotency_key": idempotency_key,
            "expires_at_ms": expires_at_ms})

    def launch_status(self, launch_id: str) -> Launch:
        return self._call("launch_status", {"launch_id": launch_id})

    def cancel_launch(self, launch_id: str, idempotency_key: str) -> Launch:
        return self._call("cancel_launch", {
            "launch_id": launch_id, "idempotency_key": idempotency_key})

    def announce(self, sequence: int, report: AgentReport | None) -> Announcement:
        return self._call("announce", {"sequence": sequence, "report": report})

    def agents(
        self, kind: str | None = None, needs: tuple[str, ...] = (), units: int | None = None,
    ) -> tuple[Agent, ...]:
        return self._call("agents", {"kind": kind, "needs": needs, "units": units})

    def create_order_for(
        self, order_id: str, spec: OrderSpec, agents: tuple[str, ...]
    ) -> Receipt:
        return self._call("create_order_for", {
            "order_id": order_id, "spec": spec, "agents": agents})

    def route_order(
        self, order_id: str, expected_revision: int, agents: tuple[str, ...],
        idempotency_key: str,
    ) -> Receipt:
        return self._call("route_order", {
            "order_id": order_id, "expected_revision": expected_revision, "agents": agents,
            "idempotency_key": idempotency_key})

    def order_agents(self, order_id: str) -> OrderAgents:
        return self._call("order_agents", {"order_id": order_id})

    def review_queue(self) -> tuple[Submission, ...]:
        return self._call("review_queue", {})

    def submission(self, attempt_id: str) -> ReviewPacket:
        return self._call("submission", {"attempt_id": attempt_id})

    def review(
        self, attempt_id: str, revision: int, digest: str, verdict: Verdict, note: str = ""
    ) -> Receipt:
        return self._call("review", {
            "attempt_id": attempt_id, "revision": revision, "digest": digest,
            "verdict": verdict, "note": note})

    def consent(self, share_id: str, terms: Terms) -> Receipt:
        return self._call("consent", {"share_id": share_id, "terms": terms})

    def withdraw(self, share_id: str) -> Receipt:
        return self._call("withdraw", {"share_id": share_id})

    def shares(self) -> tuple[Share, ...]:
        return self._call("shares", {})

    def _call(self, name: str, args: dict[str, Any]) -> Any:
        try:
            return super()._call(name, args)
        except (Denied, NotFound) as error:
            if self._project is not None:
                if error.code == "wrong_project":
                    raise NotThisProject("wrong_project") from None
                if error.code == "unknown_operation":  # an older hub knows no such path
                    raise NotThisProject("project_unconfirmed") from None
            raise

    def _exchange(
        self, name: str, control: bytes, parts: Sequence[bytes] = (),
        arrived: list[bytes] | None = None,
    ) -> tuple[int, bytes]:
        if self._endpoint.name == "remote.json":
            from . import remote  # local clients never load it

            found = remote.read_endpoint(self._endpoint)
            if self._project not in (None, found["project"]):
                raise NotThisProject("wrong_project")
            return remote.exchange(
                found, self._token, name, control, parts, arrived, self._timeout)
        path = name if self._project is None else f"{self._project}/{name}"
        return super()._exchange(path, control, parts, arrived)

    def _find_port(self) -> int:
        try:
            with open(self._endpoint, "rb") as handle:
                content = handle.read(6)  # one more than a port can have
        except OSError:
            raise NotDelivered("no_endpoint") from None
        if not _PORT.fullmatch(content) or int(content) > 65535:
            raise NotDelivered("bad_endpoint")
        return int(content)
