"""Local stand-in programs that the real product code can start on this system.

POSIX starts a script through its "#!" line. Windows only starts a real
executable, so there the same script is appended to the standard console-script
launcher that ships with Python's own pip. That is the format pip itself writes
to Scripts, so nothing here replaces product code or a subprocess boundary.
"""

import importlib.util
from io import BytesIO
import os
from pathlib import Path
import platform
import zipfile


def _launcher():
    names = {"amd64": "t64.exe", "arm64": "t64-arm.exe", "x86": "t32.exe"}
    member = "pip/_vendor/distlib/" + names[platform.machine().lower()]
    pip = importlib.util.find_spec("pip")
    if pip and pip.origin:
        installed = Path(pip.origin).parents[1] / member
        if installed.is_file():
            return installed.read_bytes()
    import ensurepip

    (wheel,) = (Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl")
    with zipfile.ZipFile(wheel) as bundle:
        return bundle.read(member)


def executable(path, source):
    """Write one "#!" Python script as a program at path, and return where it is."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = source.encode()
    if os.name == "nt":
        shebang, _, script = source.partition("\n")
        assert shebang.startswith("#!")
        packed = BytesIO()
        with zipfile.ZipFile(packed, "w") as bundle:
            bundle.writestr("__main__.py", script)
        interpreter = shebang[2:]
        if " " in interpreter:
            interpreter = f'"{interpreter}"'
        path = path.with_name(path.name + ".exe")
        body = _launcher() + f"#!{interpreter}\n".encode() + packed.getvalue()
    path.write_bytes(body)
    path.chmod(0o700)
    return path