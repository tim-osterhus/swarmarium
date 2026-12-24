"""First setup of an owner home and its pickup policy. Synthetic, offline. python -m pytest checks/test_owner_setup.py"""
import importlib.util
import json
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("setup_lab", Path(__file__).resolve().with_name("test.py"))
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)
l, q, owner = kit.l, kit.q, kit.owner


@pytest.fixture
def home(tmp_path):
    before = q.ROOT, q.STATE, q.DISPOSABLE
    q.use(tmp_path / "home")
    q.DISPOSABLE = True
    owner.init(owner="alex", creator="planner", creator_device="planner-device", timezone="UTC")
    yield tmp_path
    q.ROOT, q.STATE, q.DISPOSABLE = before


def test_setup_registration_and_explicit_enable(home, capsys):
    owner.create("alpha")
    assert q.call("alpha", "me", {})["actor_id"] == "planner" and owner.maintain("alpha") == "current"
    reviewer = "11111111-1111-4111-8111-111111111111"
    first = dict(usage="existing-credits", daily_limit=2, hosts=dict(here=dict(os="macos", cli="/opt/codex")),
                 reviewer=dict(host="here", thread=reviewer, account="reviewer@example.invalid"))
    f = home / "policy.json"
    f.write_text(json.dumps(dict(first, enabled=True)))
    with pytest.raises(l.Refused, match="enable"):
        l.main(["init", str(f)])
    f.write_text(json.dumps(first))
    l.main(["init", str(f)])
    assert l.config()["enabled"] is False and q.paused("alpha")
    row = dict(name="Core", project="alpha", host="here", role="core", thread="22222222-2222-4222-8222-222222222222", model="example", pin="a" * 64)
    for bad in (dict(row, thread=reviewer), dict(row, host="elsewhere"), dict(row, pin="x")):
        f.write_text(json.dumps(bad))
        with pytest.raises(l.Refused):
            l.main(["register", str(f)])
    f.write_text(json.dumps(row))
    l.main(["register", str(f)])
    with pytest.raises(l.Refused, match="already"):
        l.main(["register", str(f)])
    assert l.config()["enabled"] is False
    l.main(["enable"])
    assert not q.paused("alpha") and l.on_hold(l.config(), "alpha") is None
    l.main(["pause"])
    assert q.paused("alpha")
    l.main(["resume"])
    l.main(["disable"])
    assert q.paused("alpha")


def test_other_usage_choices_keep_pickup_on_hold(home):
    owner.create("alpha")
    l.put(q.STATE / "policy.json", dict(usage="included-only", enabled=True, daily_limit=2, after_ms=1, hosts={}, reviewer={}, targets=[], separate_authority=[]))
    assert "usage policy" in l.on_hold(l.config(), "alpha")


def test_a_home_is_named_once_and_never_adopts_another(home):
    owner.create("alpha")
    with pytest.raises(FileExistsError):
        owner.init(owner="other", creator="planner", creator_device="planner-device", timezone="UTC")
    owner.atomic(q.ROOT / "settings.json", json.dumps(dict(owner="other", creator="planner", creator_device="planner-device", timezone="UTC")))
    with pytest.raises(PermissionError):
        q.call("alpha", "me", {})


@pytest.mark.skipif(os.name == "posix", reason="Windows only")
def test_windows_is_refused_outside_the_checks(home):
    q.DISPOSABLE = False
    with pytest.raises(PermissionError, match="macOS or Linux"):
        q.settings()
