"""The owner store refuses files and folders that others can reach, with the real protection of this system."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from owner import owner_store as store
from tests.windows_privacy import EVERYONE, conceal, expose, link_directory, private_directory

IDENTITY = store.Identity("https://synthetic.cloudflareaccess.com", "a" * 64, "owner@example.invalid",
                          "00000000-0000-4000-8000-000000000001")
windows = pytest.mark.skipif(os.name != "nt", reason="Windows access lists")


def icacls(path, *change):
    subprocess.run([str(Path(os.environ["SystemRoot"])/"System32/icacls.exe"), str(path), *change],
                   check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)


@pytest.fixture
def path(tmp_path):
    path = private_directory(tmp_path/"state")/"storage.json"
    path.write_text('{"storage": "local"}')
    path.chmod(0o600)
    store.initialize(path, IDENTITY)
    return path


def test_every_shared_part_of_the_store_is_refused(path):
    saved = path.parent/"dashboard.json"
    for part in (path, path.parent, saved):
        before = saved.read_bytes()
        expose(part)
        with pytest.raises(PermissionError):
            store.administer(path, "enable", {})
        assert saved.read_bytes() == before  # A refusal changes nothing.
        conceal(part)
        assert store.administer(path, "status", {})["enabled"] is False
    store.administer(path, "enable", {})
    assert store.administer(path, "status", {})["enabled"] is True


def test_wrong_types_and_links_are_refused(path, tmp_path):
    link_directory(tmp_path/"link", path.parent)
    for wrong, directory in ((tmp_path/"link", True), (path, True), (path.parent, False)):
        with pytest.raises(PermissionError):
            store.private(wrong, directory)
    os.link(path, path.parent/"second")
    with pytest.raises(PermissionError):
        store.private(path)
    with pytest.raises(FileNotFoundError):
        store.private(path.parent/"missing")


@windows
def test_the_usual_private_profile_folder_is_accepted(path):
    """The user, SYSTEM and administrators, as Windows sets up a profile and its temporary directory."""
    for account in ("*S-1-5-18", "*S-1-5-32-544", "*S-1-3-4"):
        icacls(path.parent, "/grant", account + ":(OI)(CI)F")
    store.private(path.parent, directory=True)
    store.private(path)
    assert json.loads(path.read_text()) == {"storage": "local"}


@windows
@pytest.mark.parametrize("account", [EVERYONE, "*S-1-5-11", "*S-1-5-32-545", "*S-1-5-32-546"])
@pytest.mark.parametrize("right", ["(R)", "(W)", "(RD)"])
def test_any_access_for_another_account_is_refused(path, account, right):
    icacls(path, "/grant", account + ":" + right)
    with pytest.raises(PermissionError):
        store.private(path)
    icacls(path, "/remove:g", account)
    store.private(path)


@windows
def test_inherited_access_is_refused_and_a_denial_is_not_access(path):
    icacls(path, "/deny", "*S-1-5-32-546:(R)")
    store.private(path)
    icacls(path.parent, "/grant", EVERYONE + ":(OI)(CI)(IO)(R)")  # For the files only, not the folder itself.
    for part, directory in ((path.parent, True), (path, False)):
        with pytest.raises(PermissionError):
            store.private(part, directory)
