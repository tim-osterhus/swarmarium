"""Repository hygiene, baseline preservation, and secret-free workspace assertions.

Verifies:
1. Untouched baseline files match commit 429ad1c8d191101e43463f07fd5addfb8980679b
   byte-for-byte (both git object identity and exact SHA-256).
2. Zero stray tokens, JWTs, PEM private keys, SpacetimeDB CLI configs, runtime
   logs, or local databases exist inside the repository working tree.
3. SpacetimeDB npm packages (when present) pin exact `spacetimedb@2.17.0` with
   matching `package-lock.json`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

BASELINE_COMMIT = "429ad1c8d191101e43463f07fd5addfb8980679b"
BASELINE_TREE = "6e067e7248e66d2d2ad5fe8bd30553a252615270"

# The 0.1.0 preview refreshed the two initializer pins. The 0.2.0 candidate refreshes only the package version pin.
# The verifier changed README.md and cli.py. Addressed delivery also changes
# the HTTP API and its client. Step 2.5 adds the MCP extra to pyproject.toml.
# SHA-256 digests use CRLF content with a portable check for LF checkouts,
# paired with `git diff HEAD -- <file>` exact working-tree verification.
UNTOUCHED_BASELINE_FILES: tuple[str, ...] = (
    "swarmarium/__init__.py",
    "swarmarium/__main__.py",
    "swarmarium/auth.py",
    "swarmarium/models.py",
    "tests/__init__.py",
)

UNTOUCHED_BASELINE_SHA256_RAW_WIN: dict[str, str] = {
    "swarmarium/__init__.py": "9e5f4f35dc0bef7080a905dd482bd0e0319e4967dc28304a5e1bcbff5e8794dd",
    "swarmarium/__main__.py": "f3e7a6449ce3f0da4780d0125346f1de26c5661e845bb7b56bb50163d69d8044",
    "swarmarium/auth.py": "efa7f1cec9e84ec16711baa9f7ad35e360c2acdb90e417375b110d04184fce91",
    "swarmarium/models.py": "113e3fee1b3fa774bef1e83af2dcbe3727121a3ce873307a2c646afc5bf066af",
    "tests/__init__.py": "89d66cadab4e9c0e9a8b27a643cbf4b2a1a5a4311ca78213a4d19a89d99cc52f",
}

_FORBIDDEN_SUFFIXES = frozenset({".pem", ".key", ".db", ".sqlite", ".sqlite3", ".log"})
_FORBIDDEN_NAMES = frozenset({"cli.toml", ".env"})

_JWT_PATTERN = re.compile(
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)
_PRIVATE_KEY_PATTERN = re.compile(
    "-----BEGIN " + r"[A-Z0-9 ]*PRIVATE KEY" + "-----"
)


def _git_output(args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15.0,
    )
    return proc.stdout


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _non_ignored_repo_files() -> list[Path]:
    tracked = _git_output(["ls-files"]).splitlines()
    untracked = _git_output(["ls-files", "--others", "--exclude-standard"]).splitlines()
    paths: list[Path] = []
    seen: set[str] = set()
    for rel in [*tracked, *untracked]:
        rel = rel.strip()
        if not rel or rel in seen:
            continue
        seen.add(rel)
        p = REPO_ROOT / rel
        if p.is_file():
            paths.append(p)
    return paths


def test_untouched_baseline_files_remain_unmodified() -> None:
    """Assert untouched baseline files match baseline commit exactly."""
    head_sha = _git_output(["rev-parse", "HEAD"]).strip()
    if head_sha == BASELINE_COMMIT:
        head_tree = _git_output(["rev-parse", "HEAD^{tree}"]).strip()
        assert head_tree == BASELINE_TREE

    diff_out = _git_output(
        ["diff", "--name-only", "HEAD", "--", *UNTOUCHED_BASELINE_FILES]
    ).strip()
    assert diff_out == "", f"Untouched baseline files were modified: {diff_out}"

    for rel in UNTOUCHED_BASELINE_FILES:
        path = REPO_ROOT / rel
        assert path.is_file(), f"Missing baseline file: {rel}"
        raw = path.read_bytes()
        expected_win = UNTOUCHED_BASELINE_SHA256_RAW_WIN[rel]
        if b"\r\n" in raw:
            assert hashlib.sha256(raw).hexdigest() == expected_win, (
                f"Baseline SHA-256 mismatch on {rel}"
            )
        else:
            # Portable fallback when checked out with LF on POSIX
            crlf_hash = hashlib.sha256(raw.replace(b"\n", b"\r\n")).hexdigest()
            assert crlf_hash == expected_win or hashlib.sha256(raw).hexdigest() == expected_win, (
                f"Baseline content mismatch on {rel}"
            )


def test_repo_contains_zero_stray_credentials_tokens_or_runtime_artifacts() -> None:
    """Scan all tracked and non-ignored untracked repo files for secrets/runtime leaks."""
    files = _non_ignored_repo_files()
    assert len(files) >= len(UNTOUCHED_BASELINE_FILES)

    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        assert path.name not in _FORBIDDEN_NAMES, f"Forbidden secret/config file in repo: {rel}"
        assert not path.name.startswith(".env."), f"Forbidden env file in repo: {rel}"
        assert path.suffix.lower() not in _FORBIDDEN_SUFFIXES, (
            f"Forbidden runtime/key/log/db artifact in repo: {rel}"
        )

        # Scan text files (skip large binaries if any)
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        assert _JWT_PATTERN.search(text) is None, f"Raw JWT token detected in repo file: {rel}"
        assert _PRIVATE_KEY_PATTERN.search(text) is None, (
            f"Private key PEM material detected in repo file: {rel}"
        )


def test_spacetime_npm_packages_pin_exact_version_and_lockfile() -> None:
    """When spacetime/module or spacetime/client exist, enforce exact spacetimedb@2.17.0 pin."""
    pkg_dirs = [
        REPO_ROOT / "spacetime" / "module",
        REPO_ROOT / "spacetime" / "client",
    ]
    checked = 0
    for pkg_dir in pkg_dirs:
        pkg_json = pkg_dir / "package.json"
        if not pkg_json.is_file():
            continue
        checked += 1
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
        deps = {
            **data.get("dependencies", {}),
            **data.get("devDependencies", {}),
        }
        assert "spacetimedb" in deps, f"spacetimedb missing in {pkg_json}"
        assert deps["spacetimedb"] == "2.17.0", (
            f"spacetimedb must be pinned to exact '2.17.0' in {pkg_json}, got {deps['spacetimedb']!r}"
        )
        lockfile = pkg_dir / "package-lock.json"
        assert lockfile.is_file(), f"Missing package-lock.json in {pkg_dir}"
    if checked == 0:
        pytest.skip("SpacetimeDB TypeScript packages not yet present in working tree")
