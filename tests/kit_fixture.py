"""Synthetic parts for the kit tests: local programs, folder links and an earlier kit. Nothing here is downloaded or private."""
import ast
import ensurepip
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

HERE = {"darwin": "macos", "win32": "windows"}.get(sys.platform)


def program(folder, name, code):
    """A real program for this system that runs `code`. Windows gets the .exe launcher that pip itself uses for scripts."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        (folder/f"{name}.py").write_text(code, "utf8")
        path = folder/name
        path.write_text(f"#!/bin/sh\nexec '{sys.executable}' -IB '{folder/name}.py' \"$@\"\n")
        path.chmod(0o700)
        return path
    (wheel,) = Path(ensurepip.__file__).parent.glob("_bundled/pip-*.whl")
    with zipfile.ZipFile(wheel) as z:
        launcher = z.read("pip/_vendor/distlib/t64.exe")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as z:
        z.writestr("__main__.py", code)
    path = folder/f"{name}.exe"
    path.write_bytes(launcher + f'#!"{sys.executable}" -IB\n'.encode() + packed.getvalue())
    return path


def folder_link(link, target):
    """A link to a folder that needs no special rights: a junction on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def prior_kit(build, current, out, version):
    """An earlier kit, made from the one just built. The same input gives the same bytes.

    Version 7 is an earlier release that registers. Version 6 paired work offers and had no registration."""
    with zipfile.ZipFile(current) as z:
        files = {name: z.read(name) for name in z.namelist()}
    setup = files.pop("setup.py").decode()
    platform, _ = ast.literal_eval(re.search("^PACKAGE = (.*)", setup, re.M)[1])
    files["swarmarium/connect.py"] += b"\n# Earlier synthetic release.\n"
    if version < 7:
        del files["register.py"], files["swarmarium/registration.py"]
        setup = replace(setup, r'^    run\(python, "register\.py", "--help"\)\n', "")
    setup = replace(setup, r"^VERSION = .*", f"VERSION = {version}")
    pins = {name: build.digest(data) for name, data in sorted(files.items())}
    files["setup.py"] = replace(setup, "^PACKAGE = .*", f"PACKAGE = {platform!r}, {pins!r}").encode()
    build.archive(out, files)
    return out


def replace(text, pattern, new):
    text, count = re.subn(pattern, lambda _: new, text, flags=re.M)
    assert count == 1, pattern
    return text


def run_kit(root, code, *args):
    """Code inside an extracted kit, in a new isolated process. Nobody can answer a question there."""
    return subprocess.run([sys.executable, "-IB", "-c", 'import pathlib,runpy,sys\ns=runpy.run_path("setup.py")\ns["verify"](s["ROOT"],s["PACKAGE"][1])\n'
                           's["platform_check"](*s["PACKAGE"]);s["load_runtime"]()\n' + code, *map(str, args)],
                          cwd=root, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf8", errors="replace", timeout=300)
