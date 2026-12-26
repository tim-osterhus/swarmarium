"""Build the `swarmarium` wheel and source archive from public files alone, offline.

    python -IB tools/package.py --out DIR [--rev REV | --worktree] [--tools FOLDER] [--forbid TEXT]

Copies only pyproject.toml, README.md, LICENSE and swarm/. Makes the source archive from that copy and
the wheel from the archive, so neither can depend on anything else here. Checks both and writes them to
DIR with SHA256SUMS. Publishes nothing, installs nothing and downloads nothing. The same commit and
setuptools give the same wheel, byte for byte. The source archive holds build times.

It needs the setuptools version that pyproject.toml names: this Python's own, or the one in FOLDER. A
checkout also needs Git. An unpacked source ZIP has no commits, so it needs --worktree. Its files are
dated 1980 in the wheel, or by SOURCE_DATE_EPOCH: with the commit's time, the wheel is the commit's.
"""

from __future__ import annotations

import argparse
import ast
import base64
import csv
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from email import message_from_bytes
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

REPO = Path(__file__).resolve().parents[1]
PUBLIC = ("pyproject.toml", "README.md", "LICENSE", "swarm")
# What .gitignore leaves out, for a copy without Git.
IGNORED = re.compile(r"(?:^|/)(?:__pycache__|build|dist|\.venv|\.pytest_cache|[^/]+\.(?:py[cod]|egg-info"
                     r"|db|db-wal|db-shm))(?:/|$)")
# Third-party packages that may be imported, and the only file that may. Each is behind an extra.
OPTIONAL = {"swarm/creator_mcp.py": {"mcp"}}
PRIVATE = re.compile(rb"[A-Za-z]:[\\/]+Users[\\/]+\w|/Users/\w|/home/\w|PRIVATE KEY-----"
                     rb"|[\w.+-]+@[\w-]+\.(?:com|net|org|io|dev)\b")
RELATIVE = re.compile(rb"(?:\]\(|^\[[^\]\n]+\]: *)(?!https?://|mailto:|#)([^)\s]+)", re.M)
CHECK_SETUPTOOLS = """import sys
import setuptools
need = sys.argv[1]
if tuple(map(int, setuptools.__version__.split(".")[:3])) < tuple(map(int, need.split("."))):
    sys.exit(f"setuptools {need} or newer is needed, and this is {setuptools.__version__}. See --tools.")
"""
BUILD = CHECK_SETUPTOOLS + """from setuptools import build_meta
print("\\n" + getattr(build_meta, sys.argv[2])(sys.argv[3]))
"""


def require(ok: object, message: str) -> None:
    if not ok:
        raise SystemExit("Not built. " + message)


def has_git() -> bool:
    """Whether this folder is a checkout itself. One that only lies inside another repository is not."""
    return (REPO / ".git").exists()


def git(*args: str) -> bytes:
    require(has_git(), "This copy has no Git history. Use --worktree.")
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["GIT_CEILING_DIRECTORIES"] = str(REPO.parent)  # a broken .git must not lead to a parent repository
    done = subprocess.run(["git", "-C", str(REPO), *args], env=env, capture_output=True)
    require(done.returncode == 0, f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


def public_files(rev: str | None) -> dict[str, bytes]:
    """What a commit has of the public files, or this folder if `rev` is None. Ignored files never count."""
    if rev is None and not has_git():
        paths = [path for name in PUBLIC for path in (REPO / name, *(REPO / name).rglob("*"))]
        found = {path.relative_to(REPO).as_posix(): path for path in paths}
        names = sorted(name for name in found if not IGNORED.search(name))
        for name in names:
            require(not found[name].is_symlink(), f"{name} is a link.")
        return {name: found[name].read_bytes().replace(b"\r\n", b"\n") for name in names if found[name].is_file()}
    if rev is None:
        listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *PUBLIC)
    else:
        listed = git("ls-tree", "-r", "-z", "--name-only", rev, "--", *PUBLIC)
    names = sorted(set(listed.decode().split("\0")) - {""})
    if rev is None:
        return {name: (REPO / name).read_bytes().replace(b"\r\n", b"\n") for name in names
                if (REPO / name).is_file()}
    return {name: git("show", f"{rev}:{name}") for name in names}


def check_sources(files: dict[str, bytes], forbidden: list[str]) -> None:
    for name in ("pyproject.toml", "README.md", "LICENSE", "swarm/__init__.py"):
        require(name in files, f"{name} is missing.")
    # The README is also the package's description, where a path in the repository leads nowhere.
    if found := RELATIVE.search(files["README.md"]):
        raise SystemExit(f"Not built. README.md links to {found[1].decode()}, which the package does not have."
                         " Use a full https address, or name the file without a link.")
    for name, data in files.items():
        if found := PRIVATE.search(data):
            line = data[:found.start()].count(b"\n") + 1
            raise SystemExit(f"Not built. {name}, line {line}, has what looks like a private path, address or key.")
        for number, text in enumerate(forbidden, 1):  # not repeated, because it may be private
            require(text.lower().encode() not in data.lower(), f"{name} has --forbid text number {number}.")
        if name.endswith(".py"):
            extra = imported(data) - sys.stdlib_module_names - {"swarm"} - OPTIONAL.get(name, set())
            require(not extra, f"{name} imports what is not in the package: {', '.join(sorted(extra))}.")


def imported(source: bytes) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            found.add(node.module.partition(".")[0])
    return found


def run_backend(step: str, tree: Path, out: Path, need: str, tools: Path | None, epoch: str) -> Path:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "PIP_", "SETUPTOOLS"))}
    env.update(SOURCE_DATE_EPOCH=epoch, PYTHONDONTWRITEBYTECODE="1")
    if tools:
        env["PYTHONPATH"] = str(tools.resolve())
    done = subprocess.run([sys.executable, "-c", BUILD, need, step, str(out)], cwd=tree, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    require(done.returncode == 0, f"{step}: {(done.stderr.strip() or done.stdout.strip())[-2000:]}")
    return out / done.stdout.strip().rpartition("\n")[2]


def differing(held: set[str], given: set[str]) -> str:
    return ", ".join(sorted(held ^ given)[:9]) or "their contents"


def unpack(sdist: Path, into: Path, files: dict[str, bytes], version: str) -> Path:
    """The source archive's tree. It holds the public files, what setuptools generates, and nothing else."""
    top = f"swarmarium-{version}"
    held = {}
    with tarfile.open(sdist) as archive:
        for entry in archive:
            require(entry.isfile() or entry.isdir(), f"The source archive holds a link: {entry.name}.")
            if entry.isfile():
                held[entry.name] = archive.extractfile(entry).read()
    generated = {name for name in held if name in (f"{top}/PKG-INFO", f"{top}/setup.cfg")
                 or name.startswith(f"{top}/swarmarium.egg-info/")}
    given = {f"{top}/{name}": data for name, data in files.items()}
    require({name: held[name] for name in held.keys() - generated} == given,
            f"The source archive differs from the public files: {differing(held.keys() - generated, given.keys())}.")
    for name, data in held.items():
        path = into / name
        require(path.resolve().is_relative_to(into.resolve()), "The source archive leaves its folder.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return into / top


def check_wheel(wheel: Path, files: dict[str, bytes], project: dict) -> None:
    """A complete, pure `swarmarium` wheel: exactly the package's public files, its metadata and the license."""
    found = re.fullmatch(r"swarmarium-([0-9][A-Za-z0-9.!+]*)-py3-none-any\.whl", wheel.name)
    require(found, "Expected one pure Python wheel named swarmarium-VERSION-py3-none-any.whl.")
    version = found[1]
    require(version == project["version"], "The wheel has another version.")
    info = f"swarmarium-{version}.dist-info"
    try:
        with ZipFile(wheel) as archive:
            names = archive.namelist()
            packed = {name: archive.read(name) for name in names}
        said, tags = (message_from_bytes(packed[f"{info}/{name}"]) for name in ("METADATA", "WHEEL"))
        rows = list(csv.reader(io.StringIO(packed[f"{info}/RECORD"].decode())))
        entry = packed[f"{info}/entry_points.txt"].decode()
    except (BadZipFile, KeyError, ValueError) as error:
        raise SystemExit(f"Not built. This is not a complete wheel ({type(error).__name__}).") from None
    require(len(packed) == len(names) and all(
        PurePosixPath(name).parts[0] in ("swarm", info) and not {"..", ""} & set(name.split("/"))
        and "\\" not in name and ":" not in name for name in names),
        "The wheel holds files outside the swarm package.")
    require(not any(name.lower().endswith((".pyd", ".so", ".dylib", ".dll", ".exe", ".pyc")) for name in names),
            "The wheel holds compiled files.")
    # Each optional dependency must be behind an extra and nothing else.
    require(said["Name"] == "swarmarium" and said["Version"] == version and said["Requires-Python"] == ">=3.11"
            and all(re.fullmatch(r"""[^;]+; *extra *== *(["'])[a-z0-9-]+\1""", need)
                    for need in said.get_all("Requires-Dist", [])),
            "The wheel must be swarmarium, for Python >=3.11, without required dependencies.")
    require(tags["Root-Is-Purelib"] == "true" and tags.get_all("Tag") == ["py3-none-any"],
            "The wheel is not pure Python.")
    require(re.search(r"^swarmarium\s*=\s*swarm\.cli:main\s*$", entry, re.M),
            "The wheel does not install the swarmarium command.")
    listed = {}
    for row in rows:
        require(len(row) == 3 and row[0] not in listed, "The wheel's list of files is not usable.")
        listed[row[0]] = row[1]
    actual = {name: "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
              for name, data in packed.items()}
    actual[f"{info}/RECORD"] = ""
    require(listed == actual, "The wheel's files differ from its own list.")
    held = {name: data for name, data in packed.items() if name.startswith("swarm/")}
    texts = {name: data for name, data in packed.items() if name.startswith(f"{info}/licenses/")}
    require(said.get_all("License-Expression") == [project.get("license")] and said.get_all("License-File") == ["LICENSE"]
            and texts == {f"{info}/licenses/LICENSE": files["LICENSE"]},
            "The wheel does not name the license in pyproject.toml, or does not hold LICENSE unchanged.")
    given = {name: data for name, data in files.items() if name.startswith("swarm/")}
    require(held == given, "The wheel differs from the public files. A file that is not a module needs"
            f" package-data in pyproject.toml: {differing(held.keys(), given.keys())}.")


def build(out: Path, rev: str | None = "HEAD", tools: Path | None = None, forbidden: list[str] = []) -> list[Path]:
    """Returns the wheel, the source archive and SHA256SUMS."""
    out = Path(out).resolve()
    require(not out.exists() or out.is_dir() and not any(out.iterdir()), f"Choose a new or empty folder: {out}")
    files = public_files(rev)
    check_sources(files, forbidden)
    settings = tomllib.loads(files["pyproject.toml"].decode())
    project, (need,) = settings["project"], settings["build-system"]["requires"]
    require(project["name"] == "swarmarium", "This commit does not make the swarmarium package.")
    require(f'\nVERSION = "{project["version"]}"'.encode() in files["swarm/cli.py"],
            "VERSION in swarm/cli.py is not the version in pyproject.toml.")
    need = re.fullmatch(r"setuptools>=([0-9.]+)", need)[1]
    if rev is None and not has_git():
        epoch = os.environ.get("SOURCE_DATE_EPOCH") or "315532800"  # 1980, the earliest a ZIP can say
        require(re.fullmatch("[0-9]+", epoch), "SOURCE_DATE_EPOCH is not a whole number of seconds.")
    else:
        epoch = git("log", "-1", "--format=%ct", rev or "HEAD").decode().strip()
    # A virus scanner may still read a new file, and that must not fail a finished build.
    with tempfile.TemporaryDirectory(prefix="swarmarium-package-", ignore_cleanup_errors=True) as temporary:
        work = Path(temporary).resolve()
        for name, data in files.items():
            path = work / "tree" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (work / "dist").mkdir()
        sdist = run_backend("build_sdist", work / "tree", work / "dist", need, tools, epoch)
        tree = unpack(sdist, work / "from-sdist", files, project["version"])
        wheel = run_backend("build_wheel", tree, work / "dist", need, tools, epoch)
        check_wheel(wheel, files, project)
        made = [wheel, sdist]
        sums = "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in made)
        out.mkdir(parents=True, exist_ok=True)
        for path in made:
            shutil.copyfile(path, out / path.name)
        (out / "SHA256SUMS").write_bytes(sums.encode())
    return [out / path.name for path in made] + [out / "SHA256SUMS"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the swarmarium wheel and source archive offline.")
    parser.add_argument("--out", required=True, type=Path, metavar="DIR", help="a new or empty folder")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--rev", default="HEAD", help="the commit to build, HEAD if left out")
    which.add_argument("--worktree", action="store_true",
                       help="build this folder as it is: an unpacked source ZIP, or a checkout with its"
                            " uncommitted and new files, for a trial only")
    parser.add_argument("--tools", type=Path, metavar="FOLDER", help="a folder that has setuptools in it")
    parser.add_argument("--forbid", action="append", default=[], metavar="TEXT",
                        help="stop if a public file has this text, in any case. Can be repeated")
    args = parser.parse_args()
    made = build(args.out, None if args.worktree else args.rev, args.tools, args.forbid)
    print("Built from this folder, uncommitted changes included. Not for release." if args.worktree
          else f"Built from commit {git('rev-parse', args.rev + '^{commit}').decode().strip()}.")
    print(made[-1].read_text("ascii"), end="")


if __name__ == "__main__":
    main()
