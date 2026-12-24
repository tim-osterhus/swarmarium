"""Opt-in local human sessions and home enforcement. No worker authentication here."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from .store import SqliteStore

PASSWORD = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
VERBS = {"reviewer": "feedback", "guest": "acknowledge"}

# The index selects candidate homes. It can never authorize a projection.
IDENTITY = """
CREATE TABLE issuer (id TEXT PRIMARY KEY);
CREATE TABLE people (id TEXT PRIMARY KEY, username TEXT UNIQUE, display TEXT, verifier TEXT);
CREATE TABLE sessions (digest TEXT PRIMARY KEY, person TEXT REFERENCES people,
                       binding TEXT, expires INTEGER);
CREATE TABLE homes (id TEXT PRIMARY KEY, project TEXT, owner TEXT REFERENCES people, path TEXT UNIQUE);
CREATE TABLE routes (person TEXT REFERENCES people, locator TEXT, home TEXT REFERENCES homes,
                     expires INTEGER, PRIMARY KEY(person,locator));
CREATE TABLE access_log (at INTEGER, person TEXT, operation TEXT, outcome TEXT);
CREATE INDEX access_window ON access_log(at);
"""

# This data lives in each actual enrolled SQLite project. Human feedback is
# deliberately separate from actor mutations, audit_events and review_messages.
HOME = """
CREATE TABLE IF NOT EXISTS human_issuer (singleton INTEGER PRIMARY KEY CHECK(singleton=1), id TEXT);
CREATE TABLE IF NOT EXISTS human_assignments (
  work_order_id TEXT PRIMARY KEY REFERENCES work_orders, work_version INTEGER NOT NULL,
  locator TEXT UNIQUE NOT NULL, version INTEGER NOT NULL, brief TEXT NOT NULL, criterion TEXT,
  person TEXT, role TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS human_responses (
  work_order_id TEXT REFERENCES work_orders, version INTEGER, person TEXT,
  action TEXT, text TEXT, at INTEGER, PRIMARY KEY(work_order_id, version));
CREATE TABLE IF NOT EXISTS human_audit (
  at INTEGER, actor TEXT, operation TEXT, work_order_id TEXT, version INTEGER, subject TEXT,
  role TEXT, expires INTEGER);
"""


class Denied(Exception):
    def __init__(self, status, state):
        self.status, self.state = status, state
        super().__init__(state)


def require(value, status=400, state="invalid"):
    if not value:
        raise Denied(status, state)


def now_ms():
    return time.time_ns() // 1_000_000


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def transaction(path):
    # Never recreate a missing installation. All writers take identity then
    # project locks in that order. Recheck deadlines after acquiring both.
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def audit(db, actor, action, assignment):
    db.execute(
        "INSERT INTO human_audit VALUES (?,?,?,?,?,?,?,?)",
        (
            now_ms(),
            actor,
            action,
            assignment["work_order_id"],
            assignment["version"],
            assignment["person"],
            assignment["role"],
            assignment["expires"],
        ),
    )


class Personal:
    """One trusted, local identity directory. Owner operations have no HTTP route."""

    def __init__(self, path, session_seconds=1800):
        self.path = Path(path).resolve()
        self.session_seconds = session_seconds
        self.offline = set()
        self.dummy = PASSWORD.hash(secrets.token_hex(32))

    def initialize(self):
        self.path.touch(exist_ok=False, mode=0o600)
        with transaction(self.path) as db:
            db.executescript(IDENTITY)
            db.execute("INSERT INTO issuer VALUES (?)", (secrets.token_hex(16),))

    def person(self, username, display, password):
        require(16 <= len(password) <= 256 and username and display)
        subject = secrets.token_hex(16)
        with transaction(self.path) as db:
            db.execute(
                "INSERT INTO people VALUES (?,?,?,?)",
                (subject, username, display, PASSWORD.hash(password)),
            )
            db.execute(
                "INSERT INTO access_log VALUES (?,?,?,?)",
                (now_ms(), subject, "create", "local"),
            )
        return subject

    def register(self, store: SqliteStore):
        """Opt in locally. The installer must control this project and directory."""
        info = store.project_info()
        home = info["installation_id"]
        with transaction(self.path) as db:
            issuer = db.execute("SELECT id FROM issuer").fetchone()[0]
            db.execute(
                "INSERT INTO homes VALUES (?,?,?,?)",
                (home, info["project_id"], info["owner_id"], store.path),
            )
            with transaction(Path(store.path)) as project:
                project.executescript(HOME)
                project.execute("INSERT INTO human_issuer VALUES (1,?)", (issuer,))
        return home

    @contextmanager
    def _project(self, db, home, *, local=False):
        target = db.execute("SELECT * FROM homes WHERE id=?", (home,)).fetchone()
        require(target and (local or home not in self.offline), 503, "disconnected")
        with transaction(Path(target["path"])) as project:
            actual = project.execute("""SELECT installation_id,project_id,owner_id
                                         FROM owner_installation WHERE singleton=1""").fetchone()
            issuer = project.execute(
                "SELECT id FROM human_issuer WHERE singleton=1"
            ).fetchone()
            require(
                actual
                and tuple(actual) == (home, target["project"], target["owner"])
                and issuer
                and issuer[0] == db.execute("SELECT id FROM issuer").fetchone()[0],
                503,
                "disconnected",
            )
            yield project, target

    def publish(
        self,
        home,
        order,
        brief,
        criterion,
        *,
        person=None,
        role=None,
        expires=None,
        revise=False,
    ):
        """Local owner only. Replace access with a fresh locator or revise the current brief."""
        require(brief.strip() and (criterion is None or criterion.strip()))
        with (
            transaction(self.path) as db,
            self._project(db, home, local=True) as (project, target),
        ):
            old = project.execute(
                "SELECT * FROM human_assignments WHERE work_order_id=?", (order,)
            ).fetchone()
            work = project.execute(
                "SELECT version FROM work_orders WHERE work_order_id=?", (order,)
            ).fetchone()
            require(work)
            locator = secrets.token_hex(16)
            version = old["version"] + 1 if old else 1
            if revise:
                require(old and person is None and role is None and expires is None)
                locator, person, role, expires = (
                    old[k] for k in ("locator", "person", "role", "expires")
                )
                require(old["work_version"] == work[0], 409, "stale")
            if person is not None:
                require(
                    role in VERBS
                    and person != target["owner"]
                    and type(expires) is int
                    and expires > now_ms()
                    and (role != "reviewer" or criterion)
                    and db.execute(
                        "SELECT 1 FROM people WHERE id=?", (person,)
                    ).fetchone()
                )
            else:
                require(role is None and expires is None)
            if old:
                db.execute(
                    "DELETE FROM routes WHERE home=? AND locator=?",
                    (home, old["locator"]),
                )
                if old["person"] and not revise:
                    audit(project, target["owner"], "remove", old)
            project.execute(
                """INSERT OR REPLACE INTO human_assignments VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    order,
                    work[0],
                    locator,
                    version,
                    brief,
                    criterion,
                    person,
                    role,
                    expires,
                ),
            )
            db.execute(
                "INSERT INTO routes VALUES (?,?,?,NULL)",
                (target["owner"], locator, home),
            )
            if person:
                db.execute(
                    "INSERT INTO routes VALUES (?,?,?,?)",
                    (person, locator, home, expires),
                )
            row = project.execute(
                "SELECT * FROM human_assignments WHERE locator=?", (locator,)
            ).fetchone()
            audit(project, target["owner"], "revise" if revise else "publish", row)
            return locator

    def _login(self, db, data, cookie):
        require(
            set(data) == {"username", "password"}
            and all(type(x) is str and 0 < len(x) <= 256 for x in data.values())
        )
        recent = db.execute(
            """SELECT count(*) FROM access_log WHERE at>? AND
                             operation='login' AND outcome='signed-out'""",
            (now_ms() - 60000,),
        ).fetchone()[0]
        require(recent < 8, 429, "limited")
        row = db.execute(
            "SELECT * FROM people WHERE username=?", (data["username"],)
        ).fetchone()
        try:
            PASSWORD.verify(row["verifier"] if row else self.dummy, data["password"])
        except VerifyMismatchError:
            raise Denied(401, "signed-out") from None
        require(row, 401, "signed-out")
        token = secrets.token_urlsafe(32)
        db.execute(
            "DELETE FROM sessions WHERE digest=? OR expires<=?",
            (digest(cookie), now_ms()),
        )
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?)",
            (
                digest(token),
                row["id"],
                secrets.token_hex(24),
                now_ms() + self.session_seconds * 1000,
            ),
        )
        return token

    def call(self, operation, data, cookie="", binding=""):
        """Return status, projection and a cookie change only on explicit login/logout."""
        with transaction(self.path) as db:
            subject = None
            changed = None
            try:
                require(
                    operation in ("login", "session", "logout", "view", "respond"),
                    404,
                    "unavailable",
                )
                require(type(data) is dict)
                if operation == "login":
                    changed = self._login(db, data, cookie)
                session = db.execute(
                    """SELECT s.*,p.display FROM sessions s
                                    JOIN people p ON p.id=s.person WHERE digest=?""",
                    (digest(changed or cookie),),
                ).fetchone()
                require(session and session["expires"] > now_ms(), 401, "signed-out")
                subject = session["person"]
                if operation not in ("login", "session"):
                    require(
                        secrets.compare_digest(
                            binding.encode(), session["binding"].encode()
                        ),
                        401,
                        "signed-out",
                    )
                if operation in ("login", "session"):
                    require(operation == "login" or not data)
                    body = dict(
                        state="connected",
                        display=session["display"],
                        expires=session["expires"],
                        binding=session["binding"],
                    )
                elif operation == "logout":
                    require(not data)
                    db.execute(
                        "DELETE FROM sessions WHERE digest=?", (session["digest"],)
                    )
                    body, changed = dict(state="signed-out"), ""
                else:
                    body = self._authorized(db, session, operation, data)
                status = 200
            except Denied as exc:
                status, body, changed = exc.status, dict(state=exc.state), None
            except sqlite3.Error:
                status, body, changed = 503, dict(state="disconnected"), None
            db.execute(
                "INSERT INTO access_log VALUES (?,?,?,?)",
                (
                    now_ms(),
                    subject,
                    operation
                    if operation in ("login", "logout", "session", "view", "respond")
                    else "unknown",
                    body["state"],
                ),
            )
            return status, body, changed

    def _authorized(self, db, session, op, data):
        write = op == "respond"
        require(
            set(data) == {"locator", "version", "action", "text"}
            if write
            else set(data) in (set(), {"locator"})
        )
        if "locator" in data:
            require(type(data["locator"]) is str and len(data["locator"]) <= 128)
        if write:
            require(
                type(data["version"]) is int
                and 0 < data["version"] < 2**63
                and type(data["text"]) is str
                and type(data["action"]) is str
            )
        who = session["person"]
        routes = db.execute(
            """SELECT home,locator FROM routes
                          WHERE person=? AND (expires IS NULL OR expires>?)
                          AND (? IS NULL OR locator=?) ORDER BY locator""",
            (who, now_ms(), data.get("locator"), data.get("locator")),
        ).fetchall()
        result = []
        for route in routes:
            with self._project(db, route["home"]) as (project, target):
                row = project.execute(
                    """SELECT a.* FROM human_assignments a
                              JOIN work_orders w ON w.work_order_id=a.work_order_id
                              WHERE a.locator=? AND w.version=a.work_version""",
                    (route["locator"],),
                ).fetchone()
                now = now_ms()
                require(session["expires"] > now, 401, "signed-out")
                owner = who == target["owner"]
                if not row or not (
                    owner
                    or (
                        row["person"] == who
                        and row["role"] in VERBS
                        and row["expires"] > now
                    )
                ):
                    continue
                role = "owner" if owner else row["role"]
                verb = VERBS.get(role)
                response = project.execute(
                    """SELECT action,text FROM human_responses
                                           WHERE work_order_id=? AND version=? AND person=?""",
                    (row["work_order_id"], row["version"], row["person"]),
                ).fetchone()
                if write:
                    require(row["version"] == data["version"], 409, "stale")
                    require(verb and data["action"] == verb, 403, "refused")
                    require(not response, 409, "duplicate")
                    text = data["text"]
                    require(
                        (verb == "feedback" and text.replace("\ufeff", "").strip())
                        or (verb == "acknowledge" and text == "")
                    )
                    project.execute(
                        "INSERT INTO human_responses VALUES (?,?,?,?,?,?)",
                        (row["work_order_id"], row["version"], who, verb, text, now),
                    )
                    audit(project, who, verb, row)
                    return dict(state="recorded")
                audit(project, who, "view", row)
                result.append(
                    dict(
                        locator=row["locator"],
                        project=target["project"],
                        brief=row["brief"],
                        role=role,
                        criterion=None if role == "guest" else row["criterion"],
                        expires=row["expires"] if not owner else None,
                        version=row["version"],
                        actions=[verb] if verb and not response else [],
                        response=dict(response) if response else None,
                    )
                )
        require(result or "locator" not in data, 404, "unavailable")
        require(session["expires"] > now_ms(), 401, "signed-out")
        return dict(state="ready", assignments=result)
