"""Build from two reviewed Git objects only. No working tree files or test code."""

import re
import subprocess
import sys
from zipfile import ZipFile, ZipInfo


def build(core, web, target):
    for rev in (core, web):
        if not re.fullmatch("[0-9a-f]{40}", rev):
            raise ValueError("full commit IDs required")
    files = {
        "__main__.py": b'import runpy\nrunpy.run_module("owner.owner_origin", run_name="__main__")\n',
        "owner/__init__.py": b"",
    }
    for name in ("owner_origin.py", "owner_store.py"):
        files["owner/" + name] = subprocess.check_output(
            ["git", "show", core + ":swarmarium/" + name]
        )
    for name in ("index.html", "app.js", "style.css"):
        files["owner/public/" + name] = subprocess.check_output(
            ["git", "show", web + ":dashboard/personal-owner/public/" + name]
        )
    with ZipFile(target, "x") as archive:
        for name, content in files.items():
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, content)


if __name__ == "__main__":
    build(*sys.argv[1:])
