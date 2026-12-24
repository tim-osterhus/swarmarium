"""Emit a per-user LaunchAgent plist. No registration or service changes."""

import plistlib
import sys
from pathlib import Path

if __name__ == "__main__":
    release = Path(sys.argv[1]).resolve(strict=True)
    state = Path(sys.argv[2]).resolve(strict=True)
    needed = (state / "owner.sqlite", state / "site.json", release / "origin.pyz")
    if not all(path.is_file() for path in needed):
        raise SystemExit("Missing release, state or site.json with the public host")
    plistlib.dump(
        {
            "Label": "com.swarmarium.owner.origin",
            "ProgramArguments": [
                sys.executable,
                "-I",
                "-B",
                str(release / "origin.pyz"),
                str(state),
                "serve",
            ],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "Umask": 0o077,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        },
        sys.stdout.buffer,
    )
