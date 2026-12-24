"""The dashboard's own storage, sign-in state and reviewer view. Synthetic, offline. python -m pytest checks/test_owner_dashboard.py"""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from owner import owner_store as store  # noqa: E402
from swarmarium.enrollment_cli import make_private_directory  # noqa: E402

LATER = store.now_ms() + 3_600_000


def person(name, number):
    return store.Identity("https://synthetic.cloudflareaccess.com", "a" * 64, name + "@example.invalid",
                          "00000000-0000-4000-8000-%012d" % number)


@pytest.fixture
def path(tmp_path):
    folder = tmp_path / "state"
    make_private_directory(folder)
    path = folder / "storage.json"
    path.write_text('{"storage": "local"}')
    path.chmod(0o600)
    store.initialize(path, person("owner", 1))
    return path


def test_inventory_sessions_and_one_reviewer_reply(path):
    with pytest.raises(FileExistsError):
        store.initialize(path, person("other", 2))
    store.administer(path, "enable", {})
    item = store.administer(path, "add", dict(project="Demo", brief="Read it", criterion="Clear"))["locator"]
    store.administer(path, "add", dict(project="Private", brief="Hidden", criterion="None"))
    made = store.administer(path, "review-stage", dict(identity=vars(person("reviewer", 3)), locator=item, seconds=600))
    with store.transaction(path) as db:
        assert store.active_reviews(db, store.owner(db)[1]) == []  # Staged is not enabled.
    store.administer(path, "review-enable", dict(locator=made["locator"]))
    with store.transaction(path) as db:
        _, account, enabled = store.owner(db)
        (review,) = store.active_reviews(db, account)
        assert enabled == 1
        _, body, cookie = store.session(db, account, "start", {}, "", "", LATER, review)
    with store.transaction(path) as db:
        use = lambda op, data, binding=body["binding"]: store.session(db, account, op, data, cookie, binding, LATER, review)
        assert [a["project"] for a in use("view", {})[1]["assignments"]] == ["Demo"]
        assert use("view", {}, "0" * 64)[0] == 403
        # A reviewer's session is not an owner's session.
        assert store.session(db, account, "view", {}, cookie, body["binding"], LATER, None)[0] == 401
        reply = dict(locator=made["locator"], version=made["version"], action="feedback", text="Clear")
        assert use("respond", dict(reply, version=9))[1]["state"] == "stale"
        assert use("respond", reply)[1]["state"] == use("respond", reply)[1]["state"] == "recorded"
        assert use("respond", dict(reply, text="Other"))[1]["state"] == "duplicate"
    store.administer(path, "disable", {})
    with store.transaction(path) as db:
        assert db["sessions"] == {} and store.active_reviews(db, account) == []


def test_failures_and_stale_writes_change_nothing(path):
    saved = path.with_name("dashboard.json")
    before = saved.read_bytes()
    with pytest.raises(ZeroDivisionError):
        with store.transaction(path) as db:
            db["sessions"]["x"] = dict(owner="x")
            raise ZeroDivisionError
    with pytest.raises(RuntimeError):
        store.local_state(path.parent, "commit", dict(version=0, changes={}, audit=[]))
    assert saved.read_bytes() == before and json.loads(before)["version"] == 1
    path.write_text('{"local": "elsewhere"}')
    with pytest.raises(ValueError):
        store.administer(path, "status", {})