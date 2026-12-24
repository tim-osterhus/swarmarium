"""Private, exposed and linked test files with the real protection of the system this runs on.

Windows ignores file modes, and a plain temporary directory there inherits access for SYSTEM and administrators.
These helpers use the package's own ACL creation and check, and icacls to share a disposable file with everyone.
On macOS and Linux they are the usual modes and links.

    root = private_directory(tmp_path/"p")  # Files created inside it stay private on every system.
"""
import os
from pathlib import Path
import stat
import subprocess

from swarmarium.enrollment_cli import EnrollmentFileError, make_private_directory, require_private

EVERYONE = "*S-1-1-0"  # The SID has the same name in every Windows language.


def private_directory(path):
    make_private_directory(path)
    require_private(path, directory=True)
    return path


def is_private(path):
    """Only the current user has access. A wrong file type, a link or a failed check counts as not private."""
    try:
        require_private(path, directory=stat.S_ISDIR(path.lstat().st_mode))
    except EnrollmentFileError:
        return False
    return True


def _icacls(path, *change):
    tool = Path(os.environ["SystemRoot"])/"System32/icacls.exe"
    subprocess.run([str(tool), str(path), *change], check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)


def expose(path):
    """Let everyone read this one path. Nothing below a directory changes."""
    if os.name == "nt":
        _icacls(path, "/grant", EVERYONE + ":(R)")
    else:
        path.chmod(0o755 if path.is_dir() else 0o644)
    assert not is_private(path)


def conceal(path):
    """Undo expose()."""
    if os.name == "nt":
        _icacls(path, "/remove:g", EVERYONE)
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)
    assert is_private(path)


def link_directory(link, target):
    """A symbolic link, or on Windows a junction, which needs no extra rights."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
