"""The owner's standing consent, kept on the owner's machine.

This is separate from the consent recorded at the hub, and both must allow the
work. The hub cannot write this file and the runner never does. It is re-read at
each decision, so an edit takes effect without a restart.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Callable, Iterator

from .harness import EXCHANGE_CAPABILITIES, Readiness

CONSENT_FORMAT = "swarm-local-consent/1"
BUSY_WAIT = 2.0  # seconds, at most, to wait for readers to let go of the file


class ConsentUnreadable(Exception):
    """The file exists but cannot be used now. Permit nothing; decide nothing."""


class ConsentChanged(OSError):
    """The file is no longer the one that was loaded, so nothing was saved. Load it again."""


@dataclass(frozen=True)
class LocalShare:
    share_id: str  # the hub's share id
    project: str
    harness: str
    # Optional limits. None is no limit.
    kinds: tuple[str, ...] | None = None
    expires_at: float | None = None
    max_open: int | None = None
    max_total: int | None = None  # 0 permits delivering a recovered result, never a send
    max_input_bytes: int | None = None
    revoked: bool = False
    own_work_only: bool = False  # refuse orders whose requester is not the owner

    def fits(self, input_bytes: int) -> bool:
        return self.max_input_bytes is None or input_bytes <= self.max_input_bytes


@dataclass(frozen=True)
class LocalConsent:
    owner: str
    shares: tuple[LocalShare, ...] = ()
    # What `load` read, or b"" for no file. `replace` keeps it, and `save` compares it.
    _loaded: bytes | None = field(default=None, compare=False, repr=False)

    def find(self, project: str, share_id: str) -> LocalShare | None:
        return next((s for s in self.shares
                     if (s.project, s.share_id) == (project, share_id)), None)


def scope_denial(share: LocalShare | None, now: float, *, kind: str, own_work: bool,
                 harness: str | None = None) -> str | None:
    """Does this share stand and cover this work at all? None means yes.

    Asked before a claim, before a send and before a result leaves. `harness` is
    the one the attempt is bound to, once there is an attempt."""
    if share is None:
        return "local_share_missing"
    if share.revoked:
        return "local_share_revoked"
    if share.expires_at is not None and now >= share.expires_at:
        return "local_share_expired"
    if harness is not None and harness != share.harness:
        return "local_harness_changed"
    if share.kinds is not None and kind not in share.kinds:
        return "local_kind_not_shared"
    if share.own_work_only and not own_work:
        return "local_own_work_only"
    return None


def work_denial(share: LocalShare, *, kind: str, needs: tuple[str, ...], own_work: bool,
                probe: Callable[[], Readiness], open_now: int, used: int,
                input_bytes: int = 0) -> str | None:
    """May a share that covers this work be used for one more send? None means yes.
    These limits never apply to delivering a result.

    Another person's work needs every capability to be confined by the harness.
    There is deliberately no setting that waives this."""
    if share.max_total is not None and used >= share.max_total:
        return "local_total_reached"
    if share.max_open is not None and open_now >= share.max_open:
        return "local_busy"
    if not share.fits(input_bytes):
        return "local_input_too_large"
    readiness = probe()
    if not readiness.ready:
        return "harness_not_ready"
    if readiness.kinds is not None and kind not in readiness.kinds:
        return "unsupported_kind"
    needed = EXCHANGE_CAPABILITIES | set(needs)
    if not needed <= readiness.capabilities:
        return "capability_unavailable"
    if not own_work and not needed <= readiness.confined:
        return "unconfined_cross_owner"
    return None


def fit(share: LocalShare, readiness: Readiness) -> tuple[bool, bool]:
    """How directly was a share that may take this work meant for its kind? Greater is
    better. The owner naming the kind counts before the harness naming it.

    This only orders shares that are already allowed. It never allows one."""
    return share.kinds is not None, readiness.kinds is not None


def load(path: Path, owner: str) -> LocalConsent:
    """A missing file is no consent. A broken or foreign one is unreadable."""
    try:
        raw = _content(path)
    except OSError as exc:
        raise ConsentUnreadable(type(exc).__name__) from exc
    if raw is None:
        return LocalConsent(owner, _loaded=b"")
    try:
        body = json.loads(raw)
        if set(body) != {"format", "owner", "shares"} or body["format"] != CONSENT_FORMAT:
            raise ValueError("unexpected consent fields")
        if body["owner"] != owner:
            raise ValueError("consent belongs to another owner")
        shares = tuple(_share(item) for item in body["shares"])
        if len({(s.project, s.share_id) for s in shares}) != len(shares):
            raise ValueError("duplicate share")
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise ConsentUnreadable(str(exc)) from exc
    return LocalConsent(owner, shares, raw)


def _content(path: Path) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def _share(item: dict) -> LocalShare:
    if not set(item) <= {f.name for f in fields(LocalShare)}:
        raise ValueError("unknown share field")
    kinds = item.get("kinds")
    if kinds is not None:
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            raise ValueError("kinds must be a list of strings")
        kinds = tuple(kinds)
    share = LocalShare(**{**item, "kinds": kinds})
    if not all(isinstance(v, str) and v for v in (share.share_id, share.project, share.harness)):
        raise ValueError("share_id, project and harness are required")
    if share.expires_at is not None and (
            type(share.expires_at) not in (int, float) or not math.isfinite(share.expires_at)):
        raise ValueError("expires_at must be a finite number")
    if not all(v is None or type(v) is int and v >= 0
               for v in (share.max_open, share.max_total, share.max_input_bytes)):
        raise ValueError("limits must be non-negative integers")
    if type(share.revoked) is not bool or type(share.own_work_only) is not bool:
        raise ValueError("revoked and own_work_only must be true or false")
    return share


# Owner-side helpers. The runner does not call these.


def save(path: Path, consent: LocalConsent) -> None:
    """A consent made with `replace` from a loaded one is saved only if the file is still what
    was loaded, so it cannot undo a revocation made since then: else `ConsentChanged`. One that
    was made new takes the place of whatever is there."""
    _change(path, lambda: consent)


def revoke(path: Path, owner: str, project: str, share_id: str) -> None:
    def revoked() -> LocalConsent:
        consent = load(path, owner)
        share = consent.find(project, share_id)
        if share is None:
            raise KeyError(share_id)
        return replace(consent, shares=tuple(
            replace(s, revoked=True) if s is share else s for s in consent.shares))
    _change(path, revoked)


def _change(path: Path, wanted: Callable[[], LocalConsent]) -> None:
    """All of it or nothing. Windows refuses to replace a file while a service is reading it,
    so this can wait a little. `wanted` is asked again each time, for what is there by then."""
    path = Path(path)
    with _one_writer(path):
        deadline = time.monotonic() + BUSY_WAIT
        while True:
            try:
                return _write(path, wanted())
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)


@contextmanager
def _one_writer(path: Path) -> Iterator[None]:
    """One change at a time, from any process. Readers need not ask. The operating system ends
    this if the process dies. The file itself holds nothing and is left behind."""
    lock = None
    try:
        try:
            lock = sqlite3.connect(path.with_name(f".{path.name}.lock"),
                                   timeout=2 * BUSY_WAIT, isolation_level=None)
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.Error as error:
            raise OSError(f"cannot change {path} now: {error}") from error
        yield
    finally:
        if lock is not None:
            lock.close()


def _write(path: Path, consent: LocalConsent) -> None:
    body = {"format": CONSENT_FORMAT, "owner": consent.owner,
            "shares": [asdict(s) for s in consent.shares]}
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        with open(temporary, "xb") as handle:
            handle.write(json.dumps(body, indent=2).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if consent._loaded is not None:
            # Only a missing path loads as b"". An existing empty file is unreadable.
            expected = consent._loaded or None
            if _content(path) != expected:
                raise ConsentChanged(f"changed since it was loaded: {path}")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
