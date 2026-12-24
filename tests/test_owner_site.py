import json
import os

import pytest

from swarmarium import owner_origin as origin


def write(root, value, mode=0o600):
    path = root / "site.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(mode)


@pytest.fixture(autouse=True)
def reserved(monkeypatch):
    monkeypatch.setattr(origin, "HOST", "owner.example.invalid")
    monkeypatch.setattr(origin, "ORIGIN", "https://owner.example.invalid")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_explicit_host(tmp_path):
    write(tmp_path, {"host": "owner.example.com"})
    origin.configure_site(tmp_path)
    assert (origin.HOST, origin.ORIGIN) == ("owner.example.com", "https://owner.example.com")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
@pytest.mark.parametrize("value", [{}, [], {"host": "one"}, {"host": "A.example"}, {"host": "a.example:1"},
                                   {"host": "a.example", "extra": 1}, {"host": 1}, {"host": "a.example\n"}])
def test_invalid_site_is_refused(tmp_path, value):
    write(tmp_path, value)
    with pytest.raises(ValueError):
        origin.configure_site(tmp_path)
    assert origin.HOST == "owner.example.invalid"


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")
def test_shared_site_file_is_refused(tmp_path):
    write(tmp_path, {"host": "owner.example.com"}, 0o644)
    with pytest.raises(ValueError):
        origin.configure_site(tmp_path)


def test_missing_site_never_serves(tmp_path):
    with pytest.raises(FileNotFoundError):
        origin.configure_site(tmp_path)
    assert origin.HOST.endswith(".invalid")
