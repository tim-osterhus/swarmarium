"""Devices that the signed-in reviewer registered for the one configured project. A registration never grants work.

Runs inside the origin's dispatch, which has verified the person and their live review, and holds the state lock.
Every request may be repeated: the same key and record get the same answer and one registration.
"""
import hashlib
import hmac
import io
import json
import os
import secrets
import zipfile
from contextlib import contextmanager

from swarmarium.auth import hash_token
from swarmarium.models import (AuthenticationError, StrictJSONDecodeError, canonical_json, hash_request,
                               parse_strict_json_object)
from werkzeug.wrappers import Response

from .enroll import USAGE, proof_ok, reply, valid
from .owner_store import now_ms, private
from .queues import OwnerStore

ROUTE = "/owner/v1/contributor/"
MOVES = {"status": None, "pause": "paused", "resume": "available", "withdraw": "withdrawn"}
# Created in the transaction that writes the first row, so its presence also proves a complete store.
TABLE = """CREATE TABLE IF NOT EXISTS registrations (
    device_id TEXT PRIMARY KEY REFERENCES enrolled_devices(device_id), review TEXT NOT NULL, state TEXT NOT NULL,
    created_ms INTEGER NOT NULL, confirmation TEXT NOT NULL, record TEXT NOT NULL)"""
ROWS = """SELECT r.device_id, r.review, r.state, r.created_ms, r.confirmation, r.record, e.device_hash
          FROM registrations r JOIN enrolled_devices e USING (device_id) """


class OtherProject(Exception):
    """The store was created for another project. Its devices are not offered here."""


def device_id(key):
    """The participant computes the same name, so it can withdraw even when the first answer was lost."""
    return "device-" + hash_request(["registration", hash_token(key)])[:32]


@contextmanager
def opened(state, create=None):
    """One write transaction on the device store, or None while there is none. `create` is the project of a first device."""
    folder = state / "devices"
    path = folder / "authority.sqlite"
    if create and not folder.exists():
        folder.mkdir(mode=0o700)
    if not create and not os.path.lexists(path):
        yield None
        return
    private(folder, directory=True)
    if os.path.lexists(path):
        private(path)
    # An interrupted first registration leaves at most an empty schema, which this completes.
    with OwnerStore(path, init_schema=bool(create)) as store, store.rotation():
        if create:
            if not store._has_project(store.current):
                store.initialize_project("owner", create)
            store.current.execute(TABLE)
        ready = store.current.execute("SELECT 1 FROM sqlite_schema WHERE name='registrations'").fetchone()
        yield store if ready else None


def find(store, where, *values):
    names = ("device", "review", "state", "created_ms", "confirmation", "record", "device_hash")
    return [dict(zip(names, row), record=json.loads(row[5]))
            for row in store.current.execute(ROWS + where + " ORDER BY r.rowid", values)]


def live(store, row, key):
    """The same check every other device key gets. Revocation ends it."""
    project = store.project_info()
    try:
        return store._device_in_txn(store.current, key, project["installation_id"], project)["device_id"] == row["device"]
    except AuthenticationError:
        return False


def set_state(store, device, state):
    store.current.execute("UPDATE registrations SET state=? WHERE device_id=?", (state, device))
    if state in ("withdrawn", "revoked"):
        store.revoke_access(device_id=device)


def record_ok(r):
    try:
        name, platform = r["device"]["name"], r["device"]["platform"]
        return (set(r) == {"offer", "device", "usage", "proof", "agreed_ms"} and set(r["device"]) == {"name", "platform"}
                and isinstance(name, str) and name.strip() and name.isprintable()
                and type(r["agreed_ms"]) is int and r["agreed_ms"] > 0
                and proof_ok(r["proof"]) and r["proof"]["platform"] == platform and USAGE[r["proof"]["billing"]] == r["usage"])
    except (AttributeError, KeyError, TypeError):
        return False


class Devices:
    def __init__(self, state, project, item, packages):
        self.state, self.project, self.item, self.packages = state, project, item, packages
        self.pins, self.kits = {}, {}
        for target, data in packages.items():
            with zipfile.ZipFile(io.BytesIO(data)) as kit:
                # setup.py pins every other file, so its digest names the whole kit.
                self.pins[target] = hashlib.sha256(kit.read("setup.py")).hexdigest()
            self.kits[target] = dict(filename=f"swarmarium-{target}.zip", bytes=len(data),
                                     sha256=hashlib.sha256(data).hexdigest(), download=ROUTE + "kit-" + target)

    @contextmanager
    def store(self, create=False):
        with opened(self.state, self.project if create else None) as store:
            if store and store.project_info()["project_id"] != self.project:
                raise OtherProject
            yield store

    def offer(self, db, review, platform):
        return dict(project=self.project, title=db["assignments"][review.item]["project"], permission="registration",
                    kit=self.pins[platform], platform=platform, expires=review.expires)

    def respond(self, req, db, review):
        try:
            if review.item == self.item:
                if req.method == "GET" and req.path == ROUTE + "kits":
                    return reply(self.kits)
                if req.method == "GET":
                    for target, info in self.kits.items():
                        if req.path == info["download"]:
                            return Response(self.packages[target], mimetype="application/zip", headers={
                                "Content-Disposition": f'attachment; filename="{info["filename"]}"'})
                if req.method == "POST" and req.path == ROUTE + "device":
                    return self.device(req, db, review)
        except OtherProject:
            pass
        return reply({"state": "unavailable"}, 404)

    def device(self, req, db, review):
        if "Origin" in req.headers or req.mimetype != "application/json":
            return reply({"state": "refused"}, 403)
        if (req.content_length or 0) > 16384:
            return reply({"state": "too-large"}, 413)
        invalid = reply({"state": "invalid"}, 400)
        try:
            m = parse_strict_json_object(req.get_data().decode())
        except (StrictJSONDecodeError, UnicodeError):
            return invalid
        action, key, fields = m.get("action"), m.get("key"), set(m) - {"action"}
        if action == "offer" and fields == {"platform", "kit"}:
            if not isinstance(m["platform"], str) or m["platform"] not in self.pins or not valid(m["kit"]):
                return invalid
            if m["kit"] != self.pins[m["platform"]]:
                return reply({"state": "update"}, 409)
            return reply({"state": "offer", "offer": self.offer(db, review, m["platform"])})
        try:
            OwnerStore._enrollment_token_hash(key, "key", bearer=True)
        except AuthenticationError:
            return invalid
        if action == "register" and fields == {"record", "key"} and record_ok(m["record"]):
            return self.register(db, review, m["record"], key)
        if isinstance(action, str) and action in MOVES and fields == {"device", "key"} and isinstance(m["device"], str):
            return self.move(review, action, m["device"], key)
        return invalid

    def register(self, db, review, record, key):
        platform = record["device"]["platform"]
        current = platform in self.pins and record["offer"] == self.offer(db, review, platform)
        with self.store(create=current) as store:
            known = store and find(store, "WHERE e.device_hash=?", hash_token(key))
            if known:
                (row,) = known
                if row["review"] != review.locator or row["record"] != record:
                    return reply({"state": "changed"}, 409)
                if not live(store, row, key):
                    return reply({"state": "ended"}, 410)
            elif not current:
                return reply({"state": "changed"}, 409)
            else:
                row = self.add(store, review, record, key)
        return reply({"state": row["state"], "device": row["device"], "confirmation": row["confirmation"],
                      "expires": record["offer"]["expires"]})

    def add(self, store, review, record, key):
        """Every step here commits together, or none does. The worker bearer is never sent to anyone."""
        device = device_id(key)
        invitation = store.create_invitation(device_id=device, agent_id="reader-" + device, member_id="review-" + review.locator,
                                             permissions=["work:read"], agent_ttl=1)
        request = store.pair_device(invitation["invitation"], installation_id=invitation["installation_id"],
                                    device_key=key, agent_token=secrets.token_urlsafe(32))
        store.decide_device(device, request["fingerprint"], approve=True)
        row = dict(device=device, state="available", confirmation=hash_request([device, hash_token(key), record]))
        store.current.execute("INSERT INTO registrations VALUES (?,?,?,?,?,?)",
                              (device, review.locator, row["state"], now_ms(), row["confirmation"], canonical_json(record)))
        return row

    def move(self, review, action, device, key):
        ended = reply({"state": "ended"}, 410)
        with self.store() as store:
            known = store and find(store, "WHERE r.device_id=? AND r.review=?", device, review.locator)
            if not known or not hmac.compare_digest(known[0]["device_hash"], hash_token(key)):
                return ended
            (row,) = known
            state = row["state"]
            if state != "withdrawn":
                if not live(store, row, key):
                    return ended
                state = MOVES[action] or state
                if state != row["state"]:
                    set_state(store, device, state)
        return reply({"state": state, "device": device, "expires": row["record"]["offer"]["expires"]})

    def registered(self, review, device, key=None):
        """The available registration with this id, or None. A given key must be its own."""
        if not isinstance(device, str) or not isinstance(key, (str, type(None))):
            return None
        try:
            with self.store() as store:
                for row in store and find(store, "WHERE r.device_id=? AND r.review=?", device, review.locator) or []:
                    if row["state"] == "available" and (key is None or live(store, row, key)):
                        return dict(device=device, confirmation=row["confirmation"], usage=row["record"]["usage"],
                                    platform=row["record"]["device"]["platform"])
        except OtherProject:
            pass
        return None

    def shown(self, review):
        try:
            with self.store() as store:
                return [dict(row["record"]["device"], state=row["state"])
                        for row in store and find(store, "WHERE r.review=? AND r.state IN ('available','paused')", review.locator) or []]
        except OtherProject:
            return []


# Local operator

def inventory(state, reviews):
    """Every registration, oldest first. `reviews` are the live ones. The others have ended with their review."""
    with opened(state) as store:
        return [dict(row["record"]["device"], device=row["device"], usage=row["record"]["usage"], review=row["review"],
                     state=row["state"] if row["review"] in reviews or row["state"] in ("withdrawn", "revoked") else "ended",
                     registered_ms=row["created_ms"], expires=row["record"]["offer"]["expires"])
                for row in (find(store, "") if store else [])]


def revoke(state, device):
    """End one registration and any work window it opened."""
    with opened(state) as store:
        (row,) = store and find(store, "WHERE r.device_id=?", device) or [None]
        if row is None:
            raise ValueError("No such device")
        if row["state"] != "withdrawn":
            row["state"] = "revoked"
            set_state(store, device, "revoked")
    window = state / "participant-window"
    if (window / "request.json").is_file():
        if json.loads((window / "request.json").read_bytes()).get("registration", {}).get("device") == device:
            (window / "stop").touch(mode=0o600)
    return dict(device=device, state=row["state"])
