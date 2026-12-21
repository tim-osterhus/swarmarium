"""Emit a per-user LaunchAgent plist. No registration or service changes."""

import plistlib
import sys
from pathlib import Path

if __name__ == "__main__":
    release = Path(sys.argv[1]).resolve(strict=True)
    state = Path(sys.argv[2]).resolve(strict=True)
    if not (state / "owner.sqlite").is_file() or not (release / "origin.pyz").is_file():
        raise SystemExit("Missing release or state")
    plistlib.dump(
        {
            "Label": "com.swarmarium.tim-ko.origin",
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
