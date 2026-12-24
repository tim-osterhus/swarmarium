"""Disposable provider boundary for the local subprocess tests only."""

from contextlib import contextmanager
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from swarmarium import billing, provision, text_codex as native  # noqa: E402


@contextmanager
def opened(challenge, choice=billing.INCLUDED_ONLY):
    with subprocess.Popen(
        [sys.executable, "-IBS", str(ROOT / "tests/text_peer.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        with native._Pipe(process, choice) as pipe:
            yield native.TextSession(pipe, "/empty", "d" * 64, challenge)


if __name__ == "__main__":
    native.opened = opened
    provision.MODE = "simulation"
    runpy.run_path(str(ROOT / "provision.py"), run_name="__main__")
