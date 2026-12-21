"""Single local operator. This database has no worker, sharing or membership tables."""

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from uuid import UUID


def now_ms():
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Identity:
    issuer: str
    audience: str
    email: str
    subject: str

    def __post_init__(self):
        if not (
            re.fullmatch(
                r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com",
                self.issuer,
            )
            and re.fullmatch("[0-9a-f]{64}", self.audience)
            and re.fullmatch(r"[^@\s*]+@[^@\s*]+", self.email)
            and self.email.isascii()
            and str(UUID(self.subject)) == self.subject
            and UUID(self.subject).int
        ):
            raise ValueError("invalid local binding")


def private(path, directory=False):
    info = path.lstat()
    if not (
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    ):
        raise PermissionError
    # Windows runs disposable tests only. The service entry point requires macOS.
    if os.name == "posix" and (
        os.geteuid() != info.st_uid
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
    ):
        raise PermissionError


@contextmanager
def transaction(path):
    private(path.parent, directory=True)
    private(path)
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)
    ) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def initialize(path, identity):
    path.parent.mkdir(mode=0o700, exist_ok=False)
    private(path.parent, directory=True)
    path.touch(mode=0o600, exist_ok=False)
    with transaction(path) as db:
        db.execute("""CREATE TABLE owner(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                       id TEXT UNIQUE, issuer TEXT, audience TEXT, email TEXT, subject TEXT,
                       enabled INTEGER CHECK(enabled IN(0,1)))""")
        db.execute(
            """CREATE TABLE sessions(digest TEXT PRIMARY KEY, owner TEXT, binding TEXT, expires INTEGER)"""
        )
        db.execute("""CREATE TABLE assignments(locator TEXT PRIMARY KEY, owner TEXT,
                       project TEXT, brief TEXT, criterion TEXT)""")
        db.execute("CREATE TABLE audit(at INTEGER, event TEXT)")
        db.execute(
            "INSERT INTO owner VALUES (1,?,?,?,?,?,0)",
            (
                secrets.token_hex(16),
                identity.issuer,
                identity.audience,
                identity.email,
                identity.subject,
            ),
        )
        audit(db, "init")


def owner(db):
    row = db.execute("SELECT * FROM owner WHERE singleton=1").fetchone()
    return (
        Identity(row["issuer"], row["audience"], row["email"], row["subject"]),
        row["id"],
        row["enabled"],
    )


def audit(db, event):
    db.execute("INSERT INTO audit VALUES (?,?)", (now_ms(), event))


def administer(path, action, data):
    """Only local stdin can change inventory or enable sign-in."""
    with transaction(path) as db:
        _, account, enabled = owner(db)
        result = {}
        if action in ("disable", "enable") and not data:
            db.execute("DELETE FROM sessions")
            db.execute("UPDATE owner SET enabled=?", (action == "enable",))
        elif action == "add" and set(data) == {"project", "brief", "criterion"}:
            fields = tuple(data[k] for k in ("project", "brief", "criterion"))
            for text, limit in zip(fields, (120, 2000, 500)):
                if not isinstance(text, str) or not text.strip() or len(text) > limit:
                    raise ValueError
            locator = secrets.token_hex(16)
            db.execute(
                "INSERT INTO assignments VALUES (?,?,?,?,?)",
                (locator, account, *fields),
            )
            result["locator"] = locator
        elif action == "remove" and set(data) == {"locator"}:
            if (
                db.execute(
                    "DELETE FROM assignments WHERE locator=? AND owner=?",
                    (data["locator"], account),
                ).rowcount
                != 1
            ):
                raise ValueError
        elif action == "status" and not data:
            return dict(
                enabled=bool(enabled),
                sessions=db.execute(
                    "SELECT COUNT(*) FROM sessions WHERE owner=? AND expires>?",
                    (account, now_ms()),
                ).fetchone()[0],
                locators=[
                    r[0]
                    for r in db.execute(
                        "SELECT locator FROM assignments WHERE owner=?", (account,)
                    )
                ],
            )
        else:
            raise ValueError
        audit(db, action)
        return result


def session(db, account, operation, locator, cookie, binding, deadline):
    """Caller holds the same write lock that checked the live identity and switch."""
    now = now_ms()
    if deadline <= now:
        return 403, dict(state="refused"), None
    db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
    digest = hashlib.sha256(cookie.encode()).hexdigest()
    current = db.execute(
        "SELECT * FROM sessions WHERE digest=? AND owner=?", (digest, account)
    ).fetchone()
    if operation == "start":
        token, nonce = secrets.token_hex(32), secrets.token_hex(32)
        expires = min(deadline, now + 900_000)
        db.execute("DELETE FROM sessions WHERE digest=? AND owner=?", (digest, account))
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), account, nonce, expires),
        )
        audit(db, "start")
        return (
            200,
            dict(state="connected", display="Owner", binding=nonce, expires=expires),
            token,
        )
    if not current:
        return 401, dict(state="signed-out"), None
    if operation == "session":
        return (
            200,
            dict(
                state="connected",
                display="Owner",
                binding=current["binding"],
                expires=min(deadline, current["expires"]),
            ),
            None,
        )
    if not binding.isascii() or not secrets.compare_digest(current["binding"], binding):
        return 403, dict(state="refused"), None
    if operation == "logout":
        db.execute("DELETE FROM sessions WHERE digest=?", (digest,))
        audit(db, "logout")
        return 200, dict(state="signed-out"), ""
    if operation != "view":
        raise ValueError
    rows = db.execute(
        """SELECT locator,project,brief,criterion FROM assignments
                         WHERE owner=? AND (? IS NULL OR locator=?) ORDER BY rowid""",
        (account, locator, locator),
    )
    items = [
        dict(r, version=1, role="owner", actions=[], response=None, expires=None)
        for r in rows
    ]
    if locator and not items:
        return 404, dict(state="unavailable"), None
    return 200, dict(state="ready", assignments=items), None
