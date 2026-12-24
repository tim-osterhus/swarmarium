"""Local operator inventory and one optional, supervised human review."""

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


def install_review(db):
    # At most one live mapping. Retired rows retain no reviewer identity.
    db.execute("""CREATE TABLE review(
      item TEXT PRIMARY KEY, version INTEGER NOT NULL, feedback TEXT,
      locator TEXT UNIQUE, issuer TEXT, audience TEXT, email TEXT, subject TEXT,
      expires INTEGER, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))""")
    db.execute(
        "CREATE UNIQUE INDEX one_review ON review((1)) WHERE locator IS NOT NULL"
    )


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
        install_review(db)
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


@dataclass(frozen=True)
class Review:
    identity: Identity
    locator: str
    expires: int

    @property
    def account(self):
        return "review:" + self.locator


def active_review(db, account):
    r = db.execute(
        """SELECT r.* FROM review r JOIN assignments a ON r.item=a.locator
                   WHERE a.owner=? AND r.locator IS NOT NULL AND r.enabled=1 AND r.expires>?""",
        (account, now_ms()),
    ).fetchone()
    if r:
        return Review(
            Identity(r["issuer"], r["audience"], r["email"], r["subject"]),
            r["locator"],
            r["expires"],
        )


def manage_review(db, action, data, principal, account, enabled):
    current = db.execute("SELECT * FROM review WHERE locator IS NOT NULL").fetchone()
    if action == "review-stage":
        if current or set(data) != {"identity", "locator", "seconds"}:
            raise ValueError
        i = Identity(**data["identity"])
        item, seconds = data["locator"], data["seconds"]
        if (
            i.subject == principal.subject
            or i.email.casefold() == principal.email.casefold()
            or type(seconds) is not int
            or not 1 <= seconds <= 72 * 3600
            or not db.execute(
                "SELECT 1 FROM assignments WHERE owner=? AND locator=?", (account, item)
            ).fetchone()
        ):
            raise ValueError
        reference = secrets.token_hex(16)
        end = now_ms() + seconds * 1000
        db.execute(
            """INSERT INTO review VALUES (?,1,NULL,?,?,?,?,?,?,0)
                    ON CONFLICT(item) DO UPDATE SET version=version+1,feedback=NULL,
                    locator=excluded.locator,issuer=excluded.issuer,audience=excluded.audience,
                    email=excluded.email,subject=excluded.subject,expires=excluded.expires,enabled=0""",
            (item, reference, i.issuer, i.audience, i.email, i.subject, end),
        )
        version = db.execute(
            "SELECT version FROM review WHERE item=?", (item,)
        ).fetchone()[0]
        return dict(locator=reference, version=version, expires=end)
    if not current or data != {"locator": current["locator"]}:
        raise ValueError
    ref = current["locator"]
    db.execute("DELETE FROM sessions WHERE owner=?", ("review:" + ref,))
    if action == "review-revoke":
        db.execute(
            """UPDATE review SET enabled=0,locator=NULL,issuer=NULL,audience=NULL,
                   email=NULL,subject=NULL,expires=NULL WHERE locator=?""",
            (ref,),
        )
    elif action == "review-suspend":
        db.execute("UPDATE review SET enabled=0 WHERE locator=?", (ref,))
    elif action == "review-enable" and enabled and current["expires"] > now_ms():
        db.execute("UPDATE review SET enabled=1 WHERE locator=?", (ref,))
    else:
        raise ValueError
    return {}


def administer(path, action, data):
    """Only local stdin can change inventory or enable sign-in."""
    with transaction(path) as db:
        principal, account, enabled = owner(db)
        result = {}
        if action == "upgrade" and not data:
            if enabled:
                raise ValueError
            install_review(db)
            db.execute("DELETE FROM sessions")
        elif action == "review-status" and not data:
            row = db.execute(
                "SELECT locator,item,expires,enabled,version FROM review WHERE locator IS NOT NULL"
            ).fetchone()
            return dict(
                mapping=dict(row) if row else None,
                active=bool(enabled and active_review(db, account)),
            )
        elif action.startswith("review-"):
            result = manage_review(db, action, data, principal, account, enabled)
        elif action in ("disable", "enable") and not data:
            db.execute("DELETE FROM sessions")
            db.execute("UPDATE review SET enabled=0 WHERE enabled=1")
            db.execute("UPDATE owner SET enabled=?", (action == "enable",))
        elif action == "add" and set(data) == {"project", "brief", "criterion"}:
            fields = tuple(data[k] for k in ("project", "brief", "criterion"))
            for text in fields:
                if not isinstance(text, str) or not text.replace("\ufeff", "").strip():
                    raise ValueError
            locator = secrets.token_hex(16)
            db.execute(
                "INSERT INTO assignments VALUES (?,?,?,?,?)",
                (locator, account, *fields),
            )
            result["locator"] = locator
        elif action == "remove" and set(data) == {"locator"}:
            db.execute(
                "DELETE FROM sessions WHERE owner IN (SELECT 'review:'||locator FROM review WHERE item=?)",
                (data["locator"],),
            )
            db.execute("DELETE FROM review WHERE item=?", (data["locator"],))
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


def session(db, account, operation, data, cookie, binding, deadline, review=None):
    """Caller holds the same write lock that checked the live identity and switch."""
    locator = data.get("locator")
    principal = review.account if review else account
    display = "Reviewer" if review else "Owner"
    now = now_ms()
    if deadline <= now:
        return 403, dict(state="refused"), None
    db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
    digest = hashlib.sha256(cookie.encode()).hexdigest()
    current = db.execute(
        "SELECT * FROM sessions WHERE digest=? AND owner=?", (digest, principal)
    ).fetchone()
    if operation == "start":
        token, nonce = secrets.token_hex(32), secrets.token_hex(32)
        expires = min(deadline, now + 900_000)
        db.execute(
            "DELETE FROM sessions WHERE digest=? AND owner=?", (digest, principal)
        )
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), principal, nonce, expires),
        )
        audit(db, "start")
        return (
            200,
            dict(state="connected", display=display, binding=nonce, expires=expires),
            token,
        )
    if not current:
        return 401, dict(state="signed-out"), None
    if operation == "session":
        return (
            200,
            dict(
                state="connected",
                display=display,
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
    if operation == "respond" and not review:
        return 403, dict(state="refused"), None
    if review:
        if locator is not None and locator != review.locator:
            return 404, dict(state="unavailable"), None
        row = db.execute(
            """SELECT a.project,a.brief,a.criterion,r.version,r.feedback FROM review r
                          JOIN assignments a ON a.locator=r.item
                          WHERE a.owner=? AND r.locator=? AND r.enabled=1 AND r.expires>?""",
            (account, review.locator, now_ms()),
        ).fetchone()
        if not row:
            return 403, dict(state="refused"), None
        if operation == "respond":
            if data["version"] != row["version"]:
                return 409, dict(state="stale"), None
            if data["action"] != "feedback":
                return 403, dict(state="refused"), None
            if row["feedback"] == data["text"]:
                return 200, dict(state="recorded"), None
            if row["feedback"] is not None:
                return 409, dict(state="duplicate"), None
            if min(deadline, current["expires"]) <= now_ms():
                return 403, dict(state="refused"), None
            db.execute(
                "UPDATE review SET feedback=? WHERE locator=?",
                (data["text"], review.locator),
            )
            audit(db, "feedback")
            return 200, dict(state="recorded"), None
        rows = [dict(row, locator=review.locator)]
    else:
        rows = db.execute(
            """SELECT a.locator,a.project,a.brief,a.criterion,
                           coalesce(r.version,1) AS version,r.feedback FROM assignments a
                           LEFT JOIN review r ON a.locator=r.item
                           WHERE a.owner=? AND (? IS NULL OR a.locator=?) ORDER BY a.rowid""",
            (account, locator, locator),
        )
    items = []
    for row in rows:
        item = dict(row)
        text = item.pop("feedback")
        items.append(
            dict(
                item,
                role="reviewer" if review else "owner",
                actions=["feedback"] if review and text is None else [],
                expires=review.expires if review else None,
                response=dict(action="feedback", text=text)
                if text is not None
                else None,
            )
        )
    if locator and not items:
        return 404, dict(state="unavailable"), None
    return 200, dict(state="ready", assignments=items), None
