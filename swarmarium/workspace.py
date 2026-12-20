"""Portable, bounded snapshots of explicitly selected project files."""

from __future__ import annotations

import base64
import binascii
import hashlib
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
import unicodedata
from typing import Any

from .models import ValidationError, canonical_json

MAX_BYTES = 512 * 1024
MAX_FILES = 128
_REQUIRED = {"objective", "criteria", "stage", "procedure", "completed", "next_action", "review_stop"}
_OPTIONAL = {"unresolved", "rejected"}


def _invalid(message: str) -> ValidationError:
    return ValidationError("INVALID_CHECKPOINT", message)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _path(name: Any) -> list[str]:
    if not _text(name) or len(name) > 1024:
        raise _invalid("Expected a non-empty relative file path")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _invalid("Invalid Unicode in file path") from exc
    parts = name.split("/")
    for part in parts:
        if (not part or part.endswith((" ", ".")) or len(part.encode("utf-8")) > 255
                or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
                or (ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved())
                or part.casefold() in {".git", ".env", ".ssh"}
                or part.casefold().startswith(".env.")):
            raise _invalid("Use portable relative paths without reserved names or traversal")
    return parts


def _validate_progress(progress: Any) -> None:
    if not isinstance(progress, dict) or not _REQUIRED <= progress.keys():
        raise _invalid("Missing progress fields. Required fields are " + ", ".join(sorted(_REQUIRED)))
    if progress.keys() - _REQUIRED - _OPTIONAL - {"effects"}:
        raise _invalid("Unexpected progress field")
    if any(not _text(progress[k]) for k in progress.keys() - {"effects"}):
        raise _invalid("Progress fields must be non-empty strings")
    effects = progress.get("effects", [])
    if not isinstance(effects, list):
        raise _invalid("effects must be a list of external action receipts")
    for effect in effects:
        if (not isinstance(effect, dict) or set(effect) != {"status", "reference"}
                or effect["status"] not in ("completed", "unknown") or not _text(effect["reference"])):
            raise _invalid("Each effect needs a reference and a completed or unknown status")


def validate_manifest(manifest: Any) -> str:
    """Verify the full snapshot before storing, trusting its metadata or creating files."""
    if not isinstance(manifest, dict) or set(manifest) != {"entrypoint", "progress", "files"}:
        raise _invalid("Expected entrypoint, progress and files")
    _validate_progress(manifest["progress"])
    _path(manifest["entrypoint"])
    files = manifest["files"]
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise _invalid(f"Select 1 to {MAX_FILES} files")
    total = 0
    seen: set[str] = set()
    parents: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "sha256", "data"}:
            raise _invalid("File entries require path, sha256 and base64 data")
        parts = _path(item["path"])
        # A snapshot must extract unambiguously on case-insensitive filesystems too.
        key = unicodedata.normalize("NFC", item["path"]).casefold()
        if key in seen or key in parents:
            raise _invalid("Colliding file paths")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            normalized = unicodedata.normalize("NFC", parent).casefold()
            if normalized in seen or parents.setdefault(normalized, parent) != parent:
                raise _invalid("Colliding directory paths")
        seen.add(key)
        encoded = item["data"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_BYTES + 2) // 3):
            raise _invalid("Invalid or oversized base64 file")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise _invalid("Invalid base64 file") from exc
        total += len(data)
        if total > MAX_BYTES:
            raise _invalid("Selected files exceed 512 KiB")
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise _invalid("Checkpoint file digest mismatch")
    if not any(item["path"] == manifest["entrypoint"] for item in files):
        raise _invalid("The entrypoint must be one of the retained files")
    raw = canonical_json(manifest)
    try:
        if len(raw.encode("utf-8")) > 768 * 1024:
            raise _invalid("Checkpoint manifest exceeds 768 KiB")
    except UnicodeEncodeError as exc:
        raise _invalid("Invalid Unicode in manifest") from exc
    return raw


def build_manifest(root: Path, entrypoint: str, files: list[str], progress: dict) -> dict:
    """Package the map and allowlisted files only. Never traverse links or parse instructions."""
    root = root.resolve(strict=True)
    _validate_progress(progress)
    names = [entrypoint, *(f for f in files if f != entrypoint)]
    if len(names) > MAX_FILES:
        raise _invalid(f"Select at most {MAX_FILES} files")
    entries = []
    remaining = MAX_BYTES
    for name in names:
        path = root
        for part in _path(name):
            path /= part
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise _invalid("Linked files and directories cannot be shared")
        if not stat.S_ISREG(info.st_mode) or not path.resolve(strict=True).is_relative_to(root):
            raise _invalid("Share only regular files under the selected root")
        with path.open("rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise _invalid("Selected file changed before it could be read")
            data = source.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise _invalid("Selected files exceed 512 KiB")
        entries.append({"path": name, "sha256": hashlib.sha256(data).hexdigest(),
                        "data": base64.b64encode(data).decode("ascii")})
    manifest = {"entrypoint": entrypoint, "progress": progress, "files": entries}
    validate_manifest(manifest)
    return manifest


def restore_manifest(manifest: dict, destination: Path) -> list[str]:
    """Materialize verified bytes as ordinary files in a fresh directory. Never run them."""
    validate_manifest(manifest)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = []
    for item in manifest["files"]:
        path = destination / item["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as target:
            target.write(base64.b64decode(item["data"], validate=True))
        paths.append(item["path"])
    return paths
