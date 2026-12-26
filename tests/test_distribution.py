"""The package that other people get: what is in it, and that it works installed on its own.

`Installed` builds this source tree and installs it, offline, in a temporary environment. It needs pip, and
the setuptools that pyproject.toml names: this Python's own, or in the folder SWARMARIUM_BUILD_TOOLS. With
SWARMARIUM_DIST it tests the wheel in that folder instead, and needs only pip. A Git checkout also needs Git,
and an unpacked source ZIP does not. What needs something that is missing is skipped. No agent is started.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from swarm import cli

REPO = Path(__file__).resolve().parents[1]
SETTINGS = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))
PROJECT = SETTINGS["project"]
MIN_SETUPTOOLS = SETTINGS["build-system"]["requires"][0].removeprefix("setuptools>=")
TOOLS = os.environ.get("SWARMARIUM_BUILD_TOOLS")
DIST = os.environ.get("SWARMARIUM_DIST")
WINDOWS = os.name == "nt"
WAIT = 120


def load(path: str):
    spec = importlib.util.spec_from_file_location(Path(path).stem, REPO / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package = load("tools/package.py")
LICENSE = (REPO / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
LISTED = shutil.which("git") or not package.has_git()  # whether the public files can be told here


class Sources(unittest.TestCase):
    GOOD = {"pyproject.toml": b"", "README.md": b"", "LICENSE": b"", "swarm/__init__.py": b"import json\n"}

    def test_the_names_and_the_only_optional_dependency(self):
        self.assertEqual((PROJECT["name"], PROJECT["version"]), ("swarmarium", cli.VERSION))
        self.assertEqual(PROJECT["scripts"], dict.fromkeys(("swarmarium", "swarm"), "swarm.cli:main"))
        self.assertEqual(PROJECT["dependencies"], [])
        self.assertEqual(PROJECT["optional-dependencies"], {"creator": ["mcp>=1.30,<2"]})

    @unittest.skipUnless(LISTED, "needs Git, as this is a checkout")
    def test_this_checkout_has_nothing_private_or_undeclared(self):
        files = package.public_files(None)
        package.check_sources(files, [])
        self.assertEqual({name.partition("/")[0] for name in files},
                         {"pyproject.toml", "README.md", "LICENSE", "swarm"})

    def test_the_license_text_is_unchanged(self):
        self.assertEqual((PROJECT["license"], PROJECT["license-files"]), ("AGPL-3.0-only", ["LICENSE"]))
        self.assertEqual(hashlib.sha256(LICENSE).hexdigest(),
                         "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0")

    def test_nothing_is_built_without_the_license(self):
        with self.assertRaisesRegex(SystemExit, "LICENSE is missing"):
            package.check_sources({name: data for name, data in self.GOOD.items() if name != "LICENSE"}, [])

    def test_setuptools_patch_version_matters(self):
        for version in ("77.0.0", "77.0.2", "77.0.3", "77.1.0"):
            with self.subTest(version), mock.patch.object(sys, "argv", ["-c", MIN_SETUPTOOLS]), \
                    mock.patch.dict(sys.modules, setuptools=mock.Mock(__version__=version)):
                if version in ("77.0.0", "77.0.2"):
                    with self.assertRaisesRegex(SystemExit, "setuptools 77.0.3 or newer"):
                        exec(package.CHECK_SETUPTOOLS, {})
                else:
                    exec(package.CHECK_SETUPTOOLS, {})

    def test_private_text_and_undeclared_imports_stop_the_build(self):
        package.check_sources(self.GOOD, ["secret"])
        for said, name, data in (
                ("private path", "README.md", b"\nC:\\Users\\someone"),
                ("private path", "README.md", b"\nC:/Users/someone"),
                ("private path", "README.md", b"\nC:/Users\\someone"),
                ("line 2", "README.md", b"\n/Users/someone"),
                ("links to docs/c.md#c", "README.md", b"[a](https://a.example) [b](#b) [c](docs/c.md#c)"),
                ("links to d.md", "README.md", b"See [d].\n\n[d]: d.md\n"),
                ("private path", "swarm/a.py", b"# someone@example.com"),
                ("--forbid text number 1", "swarm/a.py", b"# a SECRET name"),
                ("imports what is not in the package: requests", "swarm/a.py",
                 b"def f():\n    import requests.auth\n"),
                ("imports what is not in the package: mcp", "swarm/a.py", b"from mcp import types\n")):
            with self.subTest(said), self.assertRaises(SystemExit) as stopped:
                package.check_sources({**self.GOOD, name: data}, ["secret"])
            self.assertIn(said, str(stopped.exception))
            self.assertNotIn("SECRET", str(stopped.exception).upper())
        package.check_sources({**self.GOOD, "swarm/creator_mcp.py": b"from mcp import types\n"}, [])

    def test_a_copy_without_git_leaves_out_what_git_would_ignore(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(package, "REPO", Path(folder)):
            for name in (*self.GOOD, "swarm/data.txt", "swarm/__pycache__/a.cpython-311.pyc", "swarm/hub.db",
                         "swarm/hub.db-wal", "swarm/build/a.py", "docs/a.md", "notes.txt"):
                (Path(folder) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / name).write_bytes(b"one\r\ntwo\n")
            self.assertEqual(package.public_files(None),
                             dict.fromkeys([*self.GOOD, "swarm/data.txt"], b"one\ntwo\n"))
            with self.assertRaisesRegex(SystemExit, "no Git history"):
                package.public_files("HEAD")


class Wheel(unittest.TestCase):
    """Which wheels the build refuses to hand out. All of them are made here."""

    NAME = "swarmarium-1.2.3-py3-none-any.whl"
    INFO = "swarmarium-1.2.3.dist-info"
    PROJECT = {"name": "swarmarium", "version": "1.2.3", "license": "AGPL-3.0-only"}
    FILES = {"LICENSE": b"the license\n", "swarm/__init__.py": b"", "swarm/cli.py": b"def main(): pass\n"}
    SAID = ("Metadata-Version: 2.4\nName: swarmarium\nVersion: 1.2.3\nRequires-Python: >=3.11\n"
            "License-Expression: AGPL-3.0-only\nLicense-File: LICENSE\n"
            'Requires-Dist: mcp<2,>=1.30; extra == "creator"\n')

    def check(self, changes={}, listed={}, name=NAME):
        """`changes` are other files in the wheel, None for a missing one. `listed` are only in its list."""
        held = {
            "swarm/__init__.py": self.FILES["swarm/__init__.py"], "swarm/cli.py": self.FILES["swarm/cli.py"],
            f"{self.INFO}/METADATA": self.SAID.encode(),
            f"{self.INFO}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            f"{self.INFO}/entry_points.txt": b"[console_scripts]\nswarmarium = swarm.cli:main\n",
            f"{self.INFO}/licenses/LICENSE": self.FILES["LICENSE"], **changes}
        held = {path: data for path, data in held.items() if data is not None}
        rows = [f"{self.INFO}/RECORD,,"]
        for path, data in {**held, **listed}.items():
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            rows.append(f"{path},sha256={digest},{len(data)}")
        with tempfile.TemporaryDirectory() as folder:
            wheel = Path(folder) / name
            with zipfile.ZipFile(wheel, "w") as archive:
                for path, data in held.items():
                    archive.writestr(path, data)
                archive.writestr(f"{self.INFO}/RECORD", "\n".join(rows) + "\n")
            package.check_wheel(wheel, self.FILES, self.PROJECT)

    def test_a_complete_one_is_accepted(self):
        self.check()

    def test_any_other_is_refused(self):
        def file(name, content):
            return {"changes": {f"{self.INFO}/{name}": content}}

        def said(old, new):
            return file("METADATA", self.SAID.replace(old, new).encode())

        for message, given in (
                ("one pure Python wheel", {"name": "swarmarium-1.2.3-cp311-cp311-win_amd64.whl"}),
                ("another version", {"name": "swarmarium-1.2.4-py3-none-any.whl"}),
                ("not a complete wheel", file("WHEEL", None)),
                ("outside the swarm package", {"changes": {"other.pth": b"import os"}}),
                ("outside the swarm package", {"changes": {"swarm/../other.py": b""}}),
                ("compiled files", {"changes": {"swarm/fast.pyd": b""}}),
                ("without required dependencies", said('; extra == "creator"', "")),
                ("without required dependencies", said('== "creator"', "== 'x' or python_version > '3'")),
                ("for Python >=3.11", said(">=3.11", ">=3.9")),
                ("must be swarmarium", said("Name: swarmarium", "Name: other")),
                ("not pure Python", file("WHEEL", b"Root-Is-Purelib: false\nTag: py3-none-any\n")),
                ("the swarmarium command", file("entry_points.txt", b"[console_scripts]\nswarm = swarm.cli:main\n")),
                ("differ from its own list", {"listed": {"swarm/cli.py": b"something else"}}),
                ("does not name the license", said("AGPL-3.0-only", "MIT")),
                ("does not hold LICENSE unchanged", file("licenses/LICENSE", b"another")),
                ("differs from the public files", {"changes": {"swarm/extra.py": b""}})):
            with self.subTest(message, given=given), self.assertRaisesRegex(SystemExit, message):
                self.check(**given)


class Commands(unittest.TestCase):
    def test_suggestions_use_the_name_that_was_typed(self):
        for typed, name in (("bin/swarmarium", "swarmarium"), ("Scripts/swarm.EXE", "swarm"),
                            ("swarm/__main__.py", "python -m swarm")):
            with mock.patch.object(sys, "argv", [typed]):
                self.assertEqual(cli._name(), name)

    def test_the_mcp_server_gets_its_arguments_and_an_untouched_stdout(self):
        server = mock.Mock()
        server.main.return_value = 7
        with mock.patch.object(cli, "_included", return_value=server) as included, \
                mock.patch.object(sys, "stdout", mock.Mock()) as stdout:
            self.assertEqual(cli.main(["creator-mcp", "--config", "x"]), 7)
        included.assert_called_once_with("creator_mcp")
        server.main.assert_called_once_with(["--config", "x"])
        self.assertEqual(stdout.mock_calls, [])

    def test_creator_administration_adds_its_own_commands(self):
        admin = mock.Mock()
        admin.add_commands = lambda commands: commands.add_parser("probe").set_defaults(
            func=lambda args: 7)
        with mock.patch.object(cli, "_included", return_value=admin):
            self.assertEqual(cli.main(["probe"]), 7)
        with mock.patch.object(cli, "_included", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["probe"])

    def test_a_missing_module_is_told_from_a_broken_one(self):
        self.assertIsNone(cli._included("no_such_module"))
        with mock.patch.object(cli.importlib, "import_module", side_effect=ImportError), \
                self.assertRaises(ImportError):
            cli._included("creator")


def why_not() -> str | None:
    """Why the package cannot be installed here."""
    if importlib.util.find_spec("pip") is None:
        return "needs pip"
    if not (DIST or LISTED):
        return "needs Git, as this is a checkout, or SWARMARIUM_DIST"
    if not (DIST or TOOLS):
        # Asked in another process, because importing setuptools replaces distutils. Like the build, it
        # does not look at PYTHONPATH.
        done = subprocess.run([sys.executable, "-IB", "-c", package.CHECK_SETUPTOOLS, MIN_SETUPTOOLS],
                              capture_output=True)
        if done.returncode:
            return "needs a newer setuptools, SWARMARIUM_BUILD_TOOLS or SWARMARIUM_DIST"
    return None


@unittest.skipIf(reason := why_not(), reason)
class Installed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="dist test ", ignore_cleanup_errors=True)
        cls.addClassCleanup(temporary.cleanup)
        cls.dir = Path(temporary.name).resolve()
        if not DIST:
            try:
                package.build(cls.dir / "dist", None, Path(TOOLS) if TOOLS else None)
            except SystemExit as stopped:  # which would end the whole run here
                raise AssertionError(str(stopped)) from None
        (cls.wheel,) = Path(DIST or cls.dir / "dist").resolve().glob("*.whl")
        cls.venv = cls.dir / "venv"
        cls.env = {name: value for name, value in os.environ.items()
                   if not name.upper().startswith(("PYTHON", "PIP_", "SWARM"))}
        for command in (["-m", "venv", "--without-pip", cls.venv],
                        ["-m", "pip", "--isolated", "--disable-pip-version-check", "--python", cls.venv,
                         "install", "--no-index", "--no-cache-dir", cls.wheel]):  # with its dependencies
            done = subprocess.run([sys.executable, *map(str, command)], env=cls.env, cwd=cls.dir,
                                  capture_output=True, text=True, timeout=600)
            if done.returncode:
                raise AssertionError(done.stdout + done.stderr)
        cls.bin = cls.venv / ("Scripts" if WINDOWS else "bin")

    def command(self, name: str, *args: object) -> list[str]:
        return [str(self.bin / (name + (".exe" if WINDOWS else ""))), *map(str, args)]

    def run_command(self, name: str, *args: object, status: int = 0) -> str:
        done = subprocess.run(self.command(name, *args), env=self.env, cwd=self.dir, text=True,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout + done.stderr

    def test_it_installs_the_package_two_commands_and_nothing_else(self):
        with zipfile.ZipFile(self.wheel) as archive:
            names = archive.namelist()
        self.assertEqual({name.partition("/")[0] for name in names},
                         {"swarm", f"swarmarium-{cli.VERSION}.dist-info"})
        new = {path.stem for path in self.bin.iterdir() if path.stem.startswith("swarm")}
        self.assertEqual(new, {"swarmarium", "swarm"})

    def test_the_license_is_installed_with_it(self):
        code = ("import hashlib, importlib.metadata as m; d = m.distribution('swarmarium')\n"
                "text, = [f for f in d.files if f.parts[-2:] == ('licenses', 'LICENSE')]\n"
                "print(d.metadata['License-Expression'], hashlib.sha256(text.read_binary()).hexdigest())\n")
        self.assertEqual(self.run_command("python", "-I", "-c", code).split(),
                         ["AGPL-3.0-only", hashlib.sha256(LICENSE).hexdigest()])

    def test_every_module_loads_without_the_repository_or_another_package(self):
        code = ("import importlib, pkgutil, sys, swarm\n"
                "for found in pkgutil.iter_modules(swarm.__path__):\n"
                "    if found.name != '__main__' and (sys.platform == 'win32' or found.name != '_isolated_windows'):\n"
                "        importlib.import_module('swarm.' + found.name)\n"
                "print(swarm.__file__)\n")
        shown = self.run_command("python", "-I", "-c", code).strip()
        self.assertTrue(Path(shown).is_relative_to(self.venv), shown)

    def test_both_commands_are_the_same_program(self):
        for name in ("swarmarium", "swarm"):
            self.assertEqual(self.run_command(name, "--version").strip(), f"swarmarium {cli.VERSION}")
            self.assertTrue(self.run_command(name, "--help").startswith(f"usage: {name} "))
            self.run_command(name, "connect", "--help")
        shown = self.run_command("swarmarium", "--help")
        for command in ("init", "serve", "order", "connect", "creator-mcp", "allow-creator"):
            self.assertRegex(shown, rf"(?m)^\s+{command}\b")
        self.assertIn("usage:", self.run_command("python", "-m", "swarm.creator_mcp", "--help"))
        self.assertIn("usage:", self.run_command("swarmarium", "creator-mcp", "--help"))

    def test_an_owner_registers_serves_and_orders(self):
        """Real processes and the real hub. Its agents cannot be found, so no order is ever sent."""
        root, work = self.dir / "my project", self.dir / "work"
        work.mkdir()
        agents = [value for role in ("worker", "reviewer") for value in (
            f"--{role}", "codex", f"--{role}-executable", self.dir / "no agent")]
        shown = self.run_command("swarmarium", "init", root, "--cwd", work, *agents)
        self.assertIn(f'swarmarium serve "{root}"', shown)
        self.assertEqual(json.loads((root / "project.json").read_text())["project"], "work")
        with open(self.dir / "serve.log", "wb") as log:
            serving = subprocess.Popen(self.command("swarmarium", "serve", root), env=self.env, cwd=self.dir,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            try:
                until = time.monotonic() + WAIT
                while not (root / "hub/port").exists() and serving.poll() is None:
                    self.assertLess(time.monotonic(), until)
                    time.sleep(0.1)
                self.run_command("swarmarium", "order", root, "Do nothing.", "--id", "one")
                self.assertIn("one", self.run_command("swarm", "orders", root))
                self.assertIsNone(serving.poll())
            finally:
                end(serving)



def end(process: subprocess.Popen) -> None:
    """Also the Python that a Windows launcher started, which ending the launcher would leave."""
    if WINDOWS and process.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    process.kill()
    process.wait(WAIT)


if __name__ == "__main__":
    unittest.main()
