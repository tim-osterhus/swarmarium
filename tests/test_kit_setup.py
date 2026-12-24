"""Which Python the kits accept: bundled wheels, selection by pip, real installs and the Mac launcher.

Selection for the other system and for versions that are not installed here uses pip's own tag options. That does not replace a run there.
"""
from collections import namedtuple
import os
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

W = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kit_fixture", W/"tests/kit_fixture.py")
kit_fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit_fixture)
HERE = kit_fixture.HERE
MAC = sys.platform == "darwin"
FITS = (11, 12, 13, 14, 15)
TAGS = {"macos": "macosx_11_0_arm64", "windows": "win_amd64"}
FOLDERS = ("/Library/Frameworks/Python.framework/Versions/3.{0}/bin", "/opt/homebrew/bin", "/usr/local/bin")


def load(name):
    spec = importlib.util.spec_from_file_location("kit_" + name, W/"guide"/f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup, build = load("setup"), load("build")


@pytest.fixture(scope="module")
def kits(tmp_path_factory):
    if not (os.environ.get("SWARMARIUM_KIT_SITE") and os.environ.get("SWARMARIUM_KIT_WHEELHOUSE")):
        pytest.skip("Name a site file and wheelhouse. See docs/guided-setup.md.")
    out = tmp_path_factory.mktemp("kits")
    build.build(out)
    for target in TAGS:
        with zipfile.ZipFile(out/f"swarmarium-{target}.zip") as z:
            z.extractall(out/target)
    return out


@pytest.fixture(scope="module")
def pip(tmp_path_factory):
    """A disposable environment, because the one running the tests may have no pip."""
    env = tmp_path_factory.mktemp("pip")/"env"
    subprocess.run([sys.executable, "-IB", "-m", "venv", str(env)], check=True, capture_output=True, timeout=120)
    return [str(setup.python_in(env.parent)), "-IB", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir"]


def package(folder):
    scope = {}
    exec(re.search("^PACKAGE = .*", (folder/"setup.py").read_text("utf8"), re.M)[0], scope)
    return scope["PACKAGE"]


def select(pip, folder, target, minor, tmp_path, abi=None):
    """The wheels pip takes for another Python, under the kit's own hash list."""
    out = tmp_path/"picked"
    shutil.rmtree(out, ignore_errors=True)
    abis = [abi] if abi else [f"cp3{minor}", "abi3"]
    r = subprocess.run([*pip, "download", "--no-index", "--find-links", "wheels", "--only-binary=:all:", "--require-hashes", "-r", "requirements.txt",
                        "-d", str(out), "--platform", TAGS[target], "--implementation", "cp", "--python-version", f"3.{minor}",
                        *(a for abi in [*abis, "none"] for a in ("--abi", abi))],
                       cwd=folder, capture_output=True, text=True, timeout=120)
    return r, sorted(p.name for p in out.glob("*.whl"))


@pytest.mark.parametrize("target", TAGS)
def test_pip_selects_the_matching_wheels(pip, kits, target, tmp_path):
    for minor in FITS:
        r, names = select(pip, kits/target, target, minor, tmp_path)
        assert r.returncode == 0, r.stderr
        assert names == [f"cffi-2.1.1-cp3{minor}-cp3{minor}-{TAGS[target]}.whl",
                         f"cryptography-51.0.1-cp311-abi3-{TAGS[target]}.whl", "pycparser-3.12-py3-none-any.whl"]
    for minor, abi in ((10, None), (16, None), (14, "cp314t")):
        r, names = select(pip, kits/target, target, minor, tmp_path, abi)
        assert r.returncode and "No matching distribution" in r.stderr and not names


@pytest.mark.parametrize("target,system,machine", [("macos", "darwin", "arm64"), ("windows", "win32", "AMD64")])
def test_versions_follow_the_bundled_wheels(kits, target, system, machine, monkeypatch):
    platform, pins = package(kits/target)
    assert platform == system
    version = namedtuple("version", "major minor micro releaselevel serial")
    monkeypatch.setattr(setup.sys, "platform", system)
    monkeypatch.setattr(setup.platform, "machine", lambda: machine)
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    free = []
    monkeypatch.setattr(setup.sysconfig, "get_config_var", lambda name: free and name == "Py_GIL_DISABLED")
    for minor in range(9, 18):
        monkeypatch.setattr(setup.sys, "version_info", version(3, minor, 1, "final", 0))
        if minor in FITS:
            setup.platform_check(platform, pins)
        else:
            with pytest.raises(SystemExit, match="no matching wheel"):
                setup.platform_check(platform, pins)
    # The rule is the wheel, not a fixed list.
    setup.platform_check(platform, [*pins, "wheels/cffi-9-cp317-cp317-x.whl"])
    monkeypatch.setattr(setup.sys, "version_info", version(3, 14, 1, "final", 0))
    free.append(True)
    with pytest.raises(SystemExit, match="no matching wheel for free-threaded"):
        setup.platform_check(platform, pins)
    free.clear()
    monkeypatch.setattr(setup.platform, "machine", lambda: "riscv")
    with pytest.raises(SystemExit, match="Apple silicon"):
        setup.platform_check(platform, pins)


def test_directions_name_the_versions_that_fit():
    first, last = f"3.{FITS[0]}", f"3.{FITS[-1]}"
    assert ", ".join(f"3.{v}" for v in FITS[:-1]) + f" or {last}" in (W/"guide/GUIDE.md").read_text("utf8")
    for name in ("guide/contributor.js", "owner/public/app.js"):
        assert f"You need Python {first} to {last}," in (W/name).read_text("utf8")


def test_build_refuses_wheels_that_are_not_listed(tmp_path):
    if not (os.environ.get("SWARMARIUM_KIT_SITE") and os.environ.get("SWARMARIUM_KIT_WHEELHOUSE")):
        pytest.skip("Name a site file and wheelhouse. See docs/guided-setup.md.")
    house = tmp_path/"wheels"
    shutil.copytree(os.environ["SWARMARIUM_KIT_WHEELHOUSE"], house)
    assert all(len(files) == 8 for files in build.bundled(house).values())  # Seven wheels and the license.
    wheel = next(house.glob("*cp314*win_amd64*"))
    data = wheel.read_bytes()
    wheel.write_bytes(data + b"x")
    with pytest.raises(SystemExit, match="Missing: .'3222ba5d"):
        build.bundled(house)
    wheel.unlink()
    with pytest.raises(SystemExit, match="Missing: .'3222ba5d"):
        build.bundled(house)


def find(minor):
    if minor == sys.version_info[1]:
        return Path(sys._base_executable)
    if HERE == "windows":
        return next((p for key, sub in (("LOCALAPPDATA", "Programs/Python"), ("ProgramFiles", ""))
                     if os.environ.get(key) and (p := Path(os.environ[key], sub, f"Python3{minor}/python.exe")).is_file()), None)
    return next((p for f in FOLDERS if (p := Path(f.format(minor))/f"python3.{minor}").is_file()), None)


@pytest.mark.skipif(not HERE, reason="No kit for this system")
@pytest.mark.parametrize("minor", FITS)
def test_real_offline_install(kits, minor):
    python = find(minor)
    if not python:
        pytest.skip(f"Python 3.{minor} is not installed here")
    r = subprocess.run([str(python), "-B", str(W/"checks/verify-kit.py"), str(kits)], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0 and "install and local bridge lifecycle passed" in r.stdout, r.stdout + r.stderr


@pytest.mark.skipif(not HERE, reason="No kit for this system")
@pytest.mark.parametrize("damage,message", [("missing", "No matching distribution"), ("changed", "DO NOT MATCH THE HASHES")])
def test_pip_never_falls_back(kits, tmp_path, damage, message):
    folder = tmp_path/"kit"
    shutil.copytree(kits/HERE, folder)
    wheel = next(folder.glob(f"wheels/*-cp3{sys.version_info[1]}-cp3*"))
    if damage == "missing":
        wheel.unlink()
    else:
        with zipfile.ZipFile(wheel, "a") as z:
            z.writestr("extra.py", "")
    code = ('import pathlib,runpy,sys;s=runpy.run_path("setup.py");s["load_runtime"]();s["build"].__globals__["verify"]=lambda *a:None;'
            's["build"](pathlib.Path(sys.argv[1]).resolve(),{n:"" for n in s["PACKAGE"][1] if pathlib.Path(n).is_file()})')
    r = subprocess.run([sys.executable, "-IB", "-c", code, str(tmp_path/"out")], cwd=folder, capture_output=True, text=True, timeout=300)
    assert r.returncode and "offline installation did not finish" in r.stderr and not (tmp_path/"out/installed.sha256").exists()
    assert not list((tmp_path/"out/env").rglob("cryptography"))
    assert message in r.stderr, r.stderr


# The launcher

def shell(folder, path, *args):
    return subprocess.run(["/bin/sh", str(folder/"Start.command"), *args], capture_output=True, text=True, timeout=120,
                          env={"PATH": str(path), "HOME": str(folder)})


def fake(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o700)


@pytest.fixture
def launcher(tmp_path):
    """The launcher alone, looking only at PATH."""
    folder = tmp_path/"kit folder"
    folder.mkdir()
    text = (W/"guide/Start.command").read_text()
    (folder/"Start.command").write_text(re.sub(r"/(Library|opt|usr/local)/", r"/absent/\1/", text))
    return folder


@pytest.mark.skipif(not MAC, reason="macOS launcher")
def test_mac_launcher_opens_the_kit(kits):
    r = shell(kits/"macos", "/usr/bin:/bin", "verify")  # As a desktop launch would, with nothing useful on PATH.
    if any(map(find, FITS)):
        assert r.returncode == 0 and "Verified the platform" in r.stdout, r


@pytest.mark.skipif(not MAC, reason="macOS launcher")
def test_mac_launcher_passes_over_what_does_not_fit(launcher, tmp_path):
    fake(tmp_path/"old/python3", "echo old; exit 3")
    fake(tmp_path/"new one/python3.14", '[ "$3" = verify ] && exit 0; echo "opened $*"')
    fake(launcher/"python3", "echo planted")
    r = shell(launcher, f".:{tmp_path}/old:{tmp_path}/new one:/usr/bin:/bin", "setup", "--agree", "included-only", "--parent", "a b")
    assert r.returncode == 0 and r.stdout == "opened -IB setup.py setup --agree included-only --parent a b\n", r
    # Nothing fits: setup.py gives the reason itself.
    r = shell(launcher, f"{tmp_path}/old:/usr/bin:/bin")
    assert r.returncode == 3 and r.stdout == "old\n"
    r = shell(launcher, "/usr/bin:/bin")
    assert r.returncode == 1 and "Nothing was installed" in r.stdout and "python.org/downloads" in r.stdout


def test_windows_launcher_text():
    """Read on every system. The two tests below run it."""
    text = (W/"guide/Start.cmd").read_text()
    assert "call :try py -3\n" in text and "$PATH:python.exe" in text and not re.search(r"3\.?1\d", text)
    assert text.count("setup.py verify") == 1 and set(re.findall(r"goto (\w+)|call :(\w+)", text)) == {("open", ""), ("", "try")}
    assert {"open", "try"} == set(re.findall(r"^:(\w+)$", text, re.M))


def windows_start(folder, tmp_path, path, *args):
    """Only the fakes on PATH count: the usual install folders are empty here."""
    root = os.environ["SystemRoot"]
    env = {"SystemRoot": root, "COMSPEC": rf"{root}\System32\cmd.exe", "PATHEXT": ".COM;.EXE;.BAT;.CMD",
           "PROCESSOR_ARCHITECTURE": os.environ["PROCESSOR_ARCHITECTURE"], "TEMP": str(tmp_path), "TMP": str(tmp_path),
           "PATH": os.pathsep.join([rf"{root}\System32", *map(str, path)]), **dict.fromkeys(("LOCALAPPDATA", "ProgramFiles", "SystemDrive"), str(tmp_path/"none"))}
    return subprocess.run([env["COMSPEC"], "/d", "/c", r".\Start.cmd", *args], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(HERE != "windows", reason="Windows launcher")
def test_windows_launcher_opens_the_kit(kits, tmp_path):
    python = find(sys.version_info[1])
    r = windows_start(kits/"windows", tmp_path, [python.parent], "verify")
    assert r.returncode == 0 and "Verified the platform" in r.stdout, r


@pytest.mark.skipif(HERE != "windows", reason="Windows launcher")
def test_windows_launcher_passes_over_what_does_not_fit(tmp_path):
    folder = tmp_path/"kit folder"
    folder.mkdir()
    shutil.copyfile(W/"guide/Start.cmd", folder/"Start.cmd")
    old = "import sys\nif '-c' in sys.argv: sys.exit()\nprint('old')\nsys.exit(3)\n"
    new = "import sys\nif '-c' in sys.argv or 'verify' in sys.argv: sys.exit()\nprint('opened', sys.argv[1:])\n"
    kit_fixture.program(tmp_path/"old", "python", old)
    kit_fixture.program(tmp_path/"new one", "python", new)
    for name in ("py", "python", "where"):  # A download can hold anything. None of it is an installed Python.
        kit_fixture.program(folder, name, "print('planted')")
    r = windows_start(folder, tmp_path, [tmp_path/"old", tmp_path/"new one"], "setup", "--agree", "included-only", "--parent", "a b")
    assert r.returncode == 0 and r.stdout.strip() == "opened ['-IB', 'setup.py', 'setup', '--agree', 'included-only', '--parent', 'a b']", r
    r = windows_start(folder, tmp_path, [tmp_path/"old"], "status")
    assert r.returncode == 3 and r.stdout.strip() == "old", r
    r = windows_start(folder, tmp_path, [], "status")
    assert r.returncode == 1 and "Nothing was installed" in r.stdout and "python.org/downloads" in r.stdout and "planted" not in r.stdout, r
