"""Selected workspace files round-trip without following project links."""

import copy
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

from swarmarium.client import SwarmariumAPIError, SwarmariumClient
from swarmarium.models import ValidationError
from swarmarium.workspace import MAX_BYTES, build_manifest, restore_manifest, validate_manifest

PROGRESS = dict(objective="Review patch", criteria="Exact digest", stage="Review",
                procedure="Review steps v1", completed="Evidence retained",
                next_action="Check patch", review_stop="Wait for independent verdict")


@pytest.mark.parametrize("entry,selected", [
    ("AGENTS.md", "tests/input.patch"),
    ("Index.md", "02_review/instructions.md"),
    ("Shared/Welcome.md", "Shared/Notes/What changed.md"),
])
def test_portable_workspace_selects_only_explicit_files(tmp_path, entry, selected):
    project = tmp_path / "project"
    for name in (entry, selected, "Private/Personal.md"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
    (project / entry).write_bytes(b"Read the procedure. [[Private/Personal]]\r\n")
    raw = b"\x00exact\r\nbytes\n\xff"
    (project / selected).write_bytes(raw)
    (project / "Private/Personal.md").write_text("Never copy this")
    manifest = build_manifest(project, entry, [selected], PROGRESS)
    assert [f["path"] for f in manifest["files"]] == [entry, selected]
    target = tmp_path / "recovered"
    restore_manifest(manifest, target)
    assert (target / selected).read_bytes() == raw
    assert not (target / "Private").exists()
    with pytest.raises(FileExistsError):
        restore_manifest(manifest, target)
    with pytest.raises(FileNotFoundError):
        build_manifest(project, entry, ["absent"], PROGRESS)


@pytest.mark.parametrize("name", [
    "../private", "/absolute", "x//y", "X:/input", "x\\y", ".git/config", ".env",
    "x:stream", "a/CON.txt", "entry.md", "Entry.md/child", "dir/../file",
    "文" * 86 + ".md", "\ud800",
])
def test_untrusted_checkpoint_rejects_nonportable_or_colliding_paths(tmp_path, name):
    (tmp_path / "Entry.md").write_text("Map")
    manifest = build_manifest(tmp_path, "Entry.md", [], PROGRESS)
    manifest["files"].append({**manifest["files"][0], "path": name})
    with pytest.raises(ValidationError):
        restore_manifest(manifest, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_checkpoint_rejects_ambiguous_directory_names_before_restore(tmp_path):
    (tmp_path / "Docs").mkdir()
    (tmp_path / "Docs/map").write_text("Map")
    manifest = build_manifest(tmp_path, "Docs/map", [], PROGRESS)
    manifest["files"].append({**manifest["files"][0], "path": "docs/other"})
    with pytest.raises(ValidationError):
        restore_manifest(manifest, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_checkpoint_rejects_links_and_oversized_or_tampered_files(tmp_path):
    (tmp_path / "map").write_text("Instructions")
    manifest = build_manifest(tmp_path, "map", [], PROGRESS)
    (tmp_path / "large").write_bytes(b"x" * MAX_BYTES)
    with pytest.raises(ValidationError):
        build_manifest(tmp_path, "map", ["large"], PROGRESS)
    for override in ({"sha256": "f" * 64}, {"data": "!"}):
        bad = copy.deepcopy(manifest)
        bad["files"][0].update(override)
        with pytest.raises(ValidationError):
            validate_manifest(bad)
    try:
        (tmp_path / "linked").symlink_to(tmp_path / "map")
    except OSError:
        # Some Windows installations do not allow creating symlinks.
        return
    with pytest.raises(ValidationError):
        build_manifest(tmp_path, "map", ["linked"], PROGRESS)


def test_checkpoint_checks_open_file_identity_before_reading(tmp_path):
    selected = tmp_path / "map"
    selected.write_text("Public")
    replacement = tmp_path / "other"
    replacement.write_text("Private")
    normal_open = Path.open

    def swap(path, mode):
        replacement.replace(path)
        return normal_open(path, mode)

    with patch.object(Path, "open", swap), pytest.raises(ValidationError, match="changed"):
        build_manifest(tmp_path, "map", [], PROGRESS)


def test_client_checks_manifest_commitment_and_identity(tmp_path):
    (tmp_path / "map").write_text("Map")
    manifest = build_manifest(tmp_path, "map", [], PROGRESS)
    meta = {"manifest_sha256": hashlib.sha256(validate_manifest(manifest).encode()).hexdigest(),
            "version": 3, "work_order_id": "one"}
    client = SwarmariumClient("http://127.0.0.1:1", "test")
    with patch.object(client, "request", return_value=(200, {"checkpoint": meta, "manifest": manifest})):
        for oid, version in (("two", 3), ("one", 4)):
            with pytest.raises(SwarmariumAPIError, match="INVALID_CHECKPOINT"):
                client.get_checkpoint(oid, version=version)
        manifest["progress"] = {**PROGRESS, "next_action": "Changed"}
        with pytest.raises(SwarmariumAPIError, match="INVALID_CHECKPOINT"):
            client.get_checkpoint("one", version=3)
