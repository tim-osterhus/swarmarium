"""Optional explicit offline protocol check. No login, provider, work, offer or model turn."""

from pathlib import Path
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from swarmarium import text_codex as native  # noqa:E402
from swarmarium.models import canonical_json  # noqa:E402


def main():
    seen = []
    allowed = {
        "initialize",
        "initialized",
        "config/read",
        "thread/start",
        "thread/read",
        "mcpServerStatus/list",
    }
    send = native._Pipe._send

    def checked(pipe, frame):
        if frame.get("method") not in allowed:
            raise RuntimeError("unexpected protocol request")
        seen.append(frame["method"])
        return send(pipe, frame)

    with tempfile.TemporaryDirectory() as tmp:
        root = str(Path(tmp).resolve())
        # Find the real CLI before the environment below hides it.
        binary = native._binary(Path(root))
        env = {
            k: v
            for k, v in os.environ.items()
            if k in {"PATH", "SYSTEMROOT", "COMSPEC", "WINDIR"}
        }
        for k in (
            "CODEX_HOME",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "TMPDIR",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        ):
            env[k] = root
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env[k] = "http://127.0.0.1:1"
        with (
            patch.object(native, "_binary", return_value=binary),
            patch.object(native, "_env", return_value=env),
            patch.object(native, "_account", return_value="no-authentication"),
            patch.object(native, "_catalog", return_value=None),
            patch.object(native._Pipe, "_send", checked),
        ):
            with native.opened("0" * 64) as s:
                version = s.version
                platform = s.proof["platform"]
        if set(seen) != allowed or seen.count("thread/start") != 1:
            raise RuntimeError("protocol incomplete")
    print(
        canonical_json(
            dict(
                state="protocol_only",
                version=version,
                platform=platform,
                methods=seen,
                account_verified=False,
                catalog_verified=False,
                model_turns=0,
            )
        )
    )


if __name__ == "__main__":
    main()
