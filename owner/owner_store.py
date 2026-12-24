"""Local operator inventory and optional, independently scoped human reviews."""

import hashlib
import os
import re
import secrets
import copy
import http.client
import json
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from uuid import UUID

from . import locks as fcntl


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
    if os.name == "nt":
        # Windows runs disposable tests only. The service entry point requires macOS or Linux.
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not windows_private(path):
            raise PermissionError
    elif (
        os.geteuid() != info.st_uid
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
    ):
        raise PermissionError


def windows_private(path):
    """No access for anyone but this user, SYSTEM and administrators, who like root can read everything anyway.

    Ordinary private folders of a Windows profile pass. Anything unreadable or unknown in the access list does not.
    """
    import ctypes
    from ctypes import wintypes
    from swarmarium import enrollment_cli as security

    owner, access, descriptor = (wintypes.LPVOID() for _ in range(3))
    # The owner and the access list of a file or directory.
    if security._security_info(os.fspath(path), 1, 5, ctypes.byref(owner), None, ctypes.byref(access), None,
                               ctypes.byref(descriptor)):
        return False
    try:
        trusted = {security._current_user_sid(), "S-1-5-18", "S-1-5-32-544"}
        if not access.value or security._sid_string(owner) not in trusted:
            return False  # Without an access list everyone has access.
        entry = access.value + 8
        for _ in range(wintypes.WORD.from_address(access.value + 4).value):
            kind = ctypes.c_ubyte.from_address(entry).value
            # Only plain entries. A denial (1) gives nobody access. S-1-3-4 is the owner checked above.
            if kind != 1 and (kind != 0 or security._sid_string(entry + 8) not in trusted | {"S-1-3-4"}):
                return False
            entry += wintypes.WORD.from_address(entry + 2).value
        return True
    finally:
        security._local_free(descriptor)


def local_state(folder, op, data):
    """The same two operations on one private file. The caller holds the lock on the configuration for all of it."""
    path = folder / "dashboard.json"
    state = dict(version=0, rows={name: {} for name in ("owner", "assignments", "review", "sessions")}, audit=[])
    if os.path.lexists(path):
        private(path)
        state = json.loads(path.read_text(encoding="utf-8"))
    if op == "read":
        return dict(state, audit=[])
    if op != "commit" or data["version"] != state["version"]:
        raise RuntimeError("transaction not confirmed")
    for name, edits in data["changes"].items():
        for key, row in edits.items():
            if row is None:
                state["rows"][name].pop(key, None)
            else:
                state["rows"][name][key] = row
    state["version"] += 1
    state["audit"] += data["audit"]
    descriptor, name = tempfile.mkstemp(dir=folder, prefix=".dashboard-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(state, file, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def call(config, op, data=None):
    if "local" in config:
        return local_state(config["local"], op, data)
    port, database = config["port"], config["database"]
    if type(port) is not int or not 1024 <= port <= 65535 or not re.fullmatch("[0-9a-f]{64}", database):
        raise ValueError("invalid target")
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
        conn.request("POST", f"/v1/database/{database}/call/dashboard?confirmed=true",
                     json.dumps([op, json.dumps(data, allow_nan=False)]),
                     {"Authorization": "Bearer " + config["token"],
                      "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("database unavailable")
        result = json.load(response)
        if op == "commit":
            if result != "ok":
                raise RuntimeError("transaction not confirmed")
        else:
            return json.loads(result)


def commit(config, before, after):
    changes = {}
    for name, old in before["rows"].items():
        new = after["rows"][name]
        edits = {k:v for k,v in new.items() if old.get(k) != v}
        edits.update({k:None for k in old.keys() - new.keys()})
        changes[name] = edits
    if any(changes.values()) or after["audit"]:
        call(config, "commit", dict(version=before["version"], changes=changes,
                                    audit=after["audit"]))


@contextmanager
def transaction(path):
    # Serialize this origin with local operator commands, never cache grants.
    # SpacetimeDB also rejects stale writes at commit across processes.
    private(path.parent, directory=True)
    private(path)
    with path.open() as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        config = json.load(file)
        if config == {"storage": "local"}:
            config = dict(local=path.parent)
        elif "local" in config:
            raise ValueError("invalid storage")
        before = call(config, "read")
        state = copy.deepcopy(before)
        yield dict(state["rows"], audit=state["audit"])
        commit(config, before, state)


def initialize(path, identity):
    with transaction(path) as db:
        if db["owner"]:
            raise FileExistsError
        db["owner"]["1"] = dict(singleton=1, id=secrets.token_hex(16),
                                 enabled=0, **vars(identity))
        audit(db, "init")


def owner(db):
    row = db["owner"]["1"]
    return (
        Identity(row["issuer"], row["audience"], row["email"], row["subject"]),
        row["id"],
        row["enabled"],
    )


def audit(db, event):
    db["audit"].append(dict(at=now_ms(), event=event))


@dataclass(frozen=True)
class Review:
    identity: Identity
    locator: str
    expires: int
    item: str

    @property
    def account(self):
        return "review:" + self.locator


# Each review row is one reviewer's mapping and response. A revoked row keeps only its item,
# version and feedback. The first row of an item uses the item as its key, as the original
# single-reviewer state did. Later rows use their own locator. Always select rows by content.
def mappings(db):
    return [r for r in db["review"].values() if r["locator"] is not None]


def active_reviews(db, account):
    return [
        Review(
            Identity(r["issuer"], r["audience"], r["email"], r["subject"]),
            r["locator"],
            r["expires"],
            r["item"],
        )
        for r in mappings(db)
        if r["enabled"] and r["expires"] > now_ms()
        and db["assignments"].get(r["item"], {}).get("owner") == account
    ]


def manage_review(db, action, data, principal, account, enabled):
    if action == "review-stage":
        if set(data) != {"identity", "locator", "seconds"}:
            raise ValueError
        i = Identity(**data["identity"])
        item, seconds = data["locator"], data["seconds"]
        if (
            i.subject == principal.subject
            or i.email.casefold() == principal.email.casefold()
            or type(seconds) is not int
            or not 1 <= seconds <= 70 * 86400
            or db["assignments"].get(item, {}).get("owner") != account
        ):
            raise ValueError
        # Sign-in selects the mapping by identity, so one person holds one live review at a time.
        if any(r["subject"] == i.subject or r["email"].casefold() == i.email.casefold()
               for r in mappings(db)):
            raise ValueError("Revoke this reviewer's current mapping first")
        reference = secrets.token_hex(16)
        end = now_ms() + seconds * 1000
        # Count past reviews only. A reviewer must not learn about another current one.
        version = 1 + max((r["version"] for r in db["review"].values()
                           if r["item"] == item and r["locator"] is None), default=0)
        previous = db["review"].get(item)
        free = previous is None or (previous["locator"] is None and previous["feedback"] is None)
        db["review"][item if free else reference] = dict(item=item, version=version, feedback=None,
                                 locator=reference, expires=end, enabled=0, **vars(i))
        return dict(locator=reference, version=version, expires=end)
    current = next((r for r in mappings(db) if data == {"locator": r["locator"]}), None)
    if not current:
        raise ValueError
    ref = current["locator"]
    discard_sessions(db, "review:" + ref)
    if action == "review-revoke":
        current.update(enabled=0, locator=None, issuer=None, audience=None,
                       email=None, subject=None, expires=None)
    elif action == "review-suspend":
        current["enabled"] = 0
    elif action == "review-enable" and enabled and current["expires"] > now_ms():
        current["enabled"] = 1
    else:
        raise ValueError
    return {}


def discard_sessions(db, principal):
    for key, value in list(db["sessions"].items()):
        if value["owner"] == principal:
            del db["sessions"][key]


def administer(path, action, data):
    """Only local stdin can change inventory or enable sign-in."""
    with transaction(path) as db:
        principal, account, enabled = owner(db)
        result = {}
        if action == "review-status" and not data:
            active = {r.locator for r in active_reviews(db, account)} if enabled else set()
            return dict(reviews=[
                dict({k: r[k] for k in ("locator","item","email","expires","enabled","version")},
                     active=r["locator"] in active, responded=r["feedback"] is not None)
                for r in mappings(db)
            ])
        elif action.startswith("review-"):
            result = manage_review(db, action, data, principal, account, enabled)
        elif action in ("disable", "enable") and not data:
            db["sessions"].clear()
            for r in db["review"].values():
                r["enabled"] = 0
            db["owner"]["1"]["enabled"] = int(action == "enable")
        elif action == "add" and set(data) == {"project", "brief", "criterion"}:
            fields = tuple(data[k] for k in ("project", "brief", "criterion"))
            for text in fields:
                if not isinstance(text, str) or not text.replace("\ufeff", "").strip():
                    raise ValueError
            locator = secrets.token_hex(16)
            db["assignments"][locator] = dict(locator=locator, owner=account,
                                               position=max((a["position"] for a in db["assignments"].values()), default=0)+1, **data)
            result["locator"] = locator
        elif action == "remove" and set(data) == {"locator"}:
            item = data["locator"]
            if db["assignments"].get(item, {}).get("owner") != account:
                raise ValueError
            for key, previous in list(db["review"].items()):
                if previous["item"] == item:
                    if previous["locator"]:
                        discard_sessions(db, "review:" + previous["locator"])
                    del db["review"][key]
            del db["assignments"][item]
        elif action == "status" and not data:
            return dict(
                enabled=bool(enabled),
                sessions=sum(s["owner"] == account and s["expires"] > now_ms()
                             for s in db["sessions"].values()),
                locators=[x["locator"] for x in sorted(db["assignments"].values(),
                          key=lambda x:x["position"]) if x["owner"] == account],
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
    sessions = db["sessions"]
    for key, record in list(sessions.items()):
        if record["expires"] <= now:
            del sessions[key]
    digest = hashlib.sha256(cookie.encode()).hexdigest()
    current = sessions.get(digest)
    if current and current["owner"] != principal:
        current = None
    if operation == "start":
        token, nonce = secrets.token_hex(32), secrets.token_hex(32)
        expires = min(deadline, now + 900_000)
        if current:
            del sessions[digest]
        key = hashlib.sha256(token.encode()).hexdigest()
        sessions[key] = dict(digest=key, owner=principal, binding=nonce, expires=expires)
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
    if operation == "operator":
        if review is not None:
            return 403, dict(state="refused"), None
        return 200, dict(expires=min(deadline, current["expires"])), None
    if operation == "logout":
        del sessions[digest]
        audit(db, "logout")
        return 200, dict(state="signed-out"), ""
    if operation == "respond" and not review:
        return 403, dict(state="refused"), None
    if review:
        if locator is not None and locator != review.locator:
            return 404, dict(state="unavailable"), None
        if review not in active_reviews(db, account):
            return 403, dict(state="refused"), None
        row = next(r for r in mappings(db) if r["locator"] == review.locator)
        if operation == "respond":
            if data["version"] != row["version"]:
                return 409, dict(state="stale"), None
            if data["action"] != "feedback":
                return 403, dict(state="refused"), None
            if min(deadline, current["expires"]) <= now_ms():
                return 403, dict(state="refused"), None
            if row["feedback"] is not None:
                if row["feedback"] == data["text"]:
                    return 200, dict(state="recorded"), None
                return 409, dict(state="duplicate"), None
            row["feedback"] = data["text"]
            audit(db, "feedback")
            return 200, dict(state="recorded"), None
    rows = []
    for a in sorted(db["assignments"].values(), key=lambda x:x["position"]):
        if a["owner"] != account:
            continue
        if review and a["locator"] != row["item"]:
            continue
        if not review and locator and locator != a["locator"]:
            continue
        # The owner sees every reviewer of an item. A reviewer sees only their own row.
        found = [row] if review else [r for r in db["review"].values() if r["item"] == a["locator"]]
        shown = [r for r in found if r["locator"] or r["feedback"] is not None]
        entry = dict(project=a["project"], brief=a["brief"], criterion=a["criterion"],
                     locator=review.locator if review else a["locator"],
                     version=max((r["version"] for r in found), default=1),
                     feedback=shown[0]["feedback"] if len(shown) == 1 else None)
        if len(shown) > 1:
            entry["responses"] = [dict(reviewer=r["email"] or "Former reviewer", version=r["version"],
                                       text=r["feedback"]) for r in shown]
        rows.append(entry)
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
