"""Participant kits: build, install, update, work offers, recovery, connection loss, consent and platform guidance.

Registration itself is in test_device_registration.py.

The installer and local programs run natively. Tests named simulated cover the other system. Codex, cloudflared and the workspace are fakes.
"""
import hashlib
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import venv
import zipfile

import pytest
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

import swarmarium

W = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"


def load(name, path):
    if name in sys.modules:  # Shared with the registration tests, as in the kit.
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# In the kit these three are part of the package.
link = load("swarmarium.participant_link", W/"guide/participant_link.py")
swarmarium.participant_link = link
connect = load("swarmarium.connect", W/"guide/connect.py")
swarmarium.connect = connect
kit_fixture = load("kit_fixture", W/"tests/kit_fixture.py")
registration = load("swarmarium.registration", W/"guide/registration.py")
swarmarium.registration = registration
enroll = load("onboard_enroll", W/"owner/enroll.py")
relay = load("onboard_relay", W/"owner/relay.py")
setup = load("onboard_setup", W/"guide/setup.py")
build = load("onboard_build", W/"guide/build.py")

from swarmarium.enrollment_cli import locked_device_key, make_private_directory, open_new_private_file  # noqa: E402
from swarmarium.models import canonical_json, hash_request  # noqa: E402

HERE = kit_fixture.HERE


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    if not (os.environ.get("SWARMARIUM_KIT_SITE") and os.environ.get("SWARMARIUM_KIT_WHEELHOUSE")):
        pytest.skip("Name a site file and wheelhouse. See docs/guided-setup.md.")
    out = tmp_path_factory.mktemp("kits")
    build.build(out)
    return out


def extract(zipped, folder):
    folder.mkdir(parents=True)
    with zipfile.ZipFile(zipped) as z:
        z.extractall(folder)
    return folder


def private(path, data):
    with open_new_private_file(path) as f:
        f.write(data if isinstance(data, bytes) else canonical_json(data).encode())


# Build

def test_build_is_reproducible_and_participant_only(dist, tmp_path):
    build.build(tmp_path)
    for name in ("swarmarium-macos.zip", "swarmarium-windows.zip", "web.zip", "manifest.json"):
        assert (tmp_path/name).read_bytes() == (dist/name).read_bytes()
    for target in ("macos", "windows"):
        with zipfile.ZipFile(dist/f"swarmarium-{target}.zip") as z:
            names = set(z.namelist())
            text = {n: z.read(n) for n in names if not n.startswith("wheels/")}
        assert not {n for n in names if re.search(r"owner_origin|owner_store|enroll\.py|relay|operator|witness|check|test|http_api|cli\.py$", n)
                    } - {"swarmarium/enrollment_cli.py", "swarmarium/orchestration_cli.py"}
        for name, data in text.items():
            # The one owner setting is the workspace address.
            assert name == "site.json" or not re.search(rb"/Users/|/home/|[A-Z]:.Users", data, re.I), name
        assert not re.search(rb"gpt-|blue ledger", text["setup.py"] + text["swarmarium/connect.py"])
        assert text["swarmarium/registration.py"] == (W/"guide/registration.py").read_bytes() and "register.py" in text
        for name in ("setup.py", "register.py", "swarmarium/registration.py", "swarmarium/connect.py", "swarmarium/participant_link.py"):
            # Nothing asks a person to wait for the owner, read out a number or hold a separate paper.
            assert not re.search(rb"type PAIR|request number|on a call|separate receipt|owner's receipt|Compare both", text[name], re.I), name
    with zipfile.ZipFile(dist/"swarmarium-windows.zip") as z:
        start = z.read("Start.cmd")
    assert (W/"guide/enroll.py").read_bytes() == (W/"owner/enroll.py").read_bytes()
    assert start.count(b"\n") == start.count(b"\r\n") > 20


def test_web_guide_names_the_built_kits(dist, tmp_path):
    manifest = json.loads((dist/"manifest.json").read_bytes())
    with zipfile.ZipFile(dist/"web.zip") as z:
        app = z.read("app.js").decode()
    for target, info in manifest.items():
        assert f"body.{target}.sha256 !== '{info['sha256']}'" in app and f"body.{target}.bytes !== {info['bytes']}" in app
        assert info["bytes"] == (dist/info["filename"]).stat().st_size < 24 * 1024 * 1024
    assert app.count("function contributorPanel(") == app.count("function nativePreparation(") == 1


# Folders

def test_any_extraction_folder_is_accepted_but_changed_code_is_not(dist, tmp_path):
    root = extract(dist/f"swarmarium-{HERE or 'macos'}.zip", tmp_path/"OneDrive - Work"/"Dropbox"/"repo"/"kit")
    (root.parent/".git").mkdir()
    for stray in (".DS_Store", "desktop.ini", "json.py", "Icon" if WINDOWS else "Icon\r"):  # Windows has no name with a line end.
        (root/stray).write_text("raise SystemExit(9)")
    pins = runpy.run_path(str(root/"setup.py"))["PACKAGE"][1]
    setup.verify(root, pins)
    r = subprocess.run([sys.executable, "-IB", "setup.py", "verify"], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0 or not HERE, r.stderr
    (root/"swarmarium/extra.py").write_text("")
    with pytest.raises(SystemExit, match="extra files"):
        setup.verify(root, pins)
    (root/"swarmarium/extra.py").unlink()
    (root/"swarmarium/models.py").write_text("")
    with pytest.raises(SystemExit, match="file changed"):
        setup.verify(root, pins)


def test_private_state_stays_local(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    assert setup.destination(base) == base/"Swarmarium Contributor"
    for name in ("Dropbox", "OneDrive - Work", "iCloud Drive", "Mobile Documents", "CloudStorage"):
        (base/name).mkdir()
        with pytest.raises(SystemExit, match="synced.*--parent"):
            setup.destination(base/name)
    (base/"renamed").mkdir()
    monkeypatch.setenv("OneDriveCommercial", str(base/"renamed"))
    with pytest.raises(SystemExit, match="synced"):
        setup.destination(base/"renamed")
    kit_fixture.folder_link(base/"link", base/"Dropbox")
    assert setup.is_link(base/"link") and not setup.is_link(base/"Dropbox")
    with pytest.raises(SystemExit, match="synced"):
        setup.destination(base/"link")
    (base/"plain").mkdir()
    kit_fixture.folder_link(base/"local", base/"plain")
    assert setup.destination(base/"local") == base/"plain/Swarmarium Contributor"  # Only where it leads matters.
    (base/"repo/.git").mkdir(parents=True)
    with pytest.raises(SystemExit, match="Git"):
        setup.destination(base/"repo")
    unc = SimpleNamespace(drive="\\\\server\\share")
    assert "network" in setup.synced(unc, {})


# Installation and update, with the real bundled wheels

def usable_python(folder):
    """An environment whose Python starts and has the kit's packages, without the slow offline install."""
    if WINDOWS:
        venv.create(folder/"env")
        places = {str(Path(importlib.util.find_spec(name).origin).parents[1]) for name in ("cryptography", "cffi", "pycparser")}
        (folder/"env/Lib/site-packages/tests.pth").write_text("\n".join(places))
        return
    # An ordinary Python symlink loses the venv packages. verify-kit.py tests imports and repairs in a real venv.
    interpreter = folder/"env/bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text('#!/bin/sh\n[ "$1" = -IBc ]\n')
    interpreter.chmod(0o700)


def installer(root, base):
    """The kit's own installer with a stand-in for the slow environment build."""
    g = runpy.run_path(str(root/"setup.py"))["install"].__globals__
    state = SimpleNamespace(builds=0, fail=False)

    def fast(folder, pins):
        state.builds += 1
        make_private_directory(folder)
        make_private_directory(folder/"kit")
        for name in [*pins, "setup.py"]:
            (folder/"kit"/name).parent.mkdir(exist_ok=True)
            shutil.copyfile(root/name, folder/"kit"/name)
        if state.fail:
            raise KeyboardInterrupt
        usable_python(folder)
        private(folder/"installed.sha256", g["release_id"](folder/"kit").encode())

    g["build"] = fast
    return SimpleNamespace(base=base, state=state, g=g, install=lambda: g["install"](base, g["PACKAGE"][1]))


@pytest.fixture
def quick(dist, tmp_path):
    return installer(extract(dist/f"swarmarium-{HERE or 'macos'}.zip", tmp_path/"kit"), tmp_path.resolve()/"Swarmarium Contributor")


def test_interrupted_installation_resumes(quick, capsys):
    quick.state.fail = True
    with pytest.raises(KeyboardInterrupt):
        quick.install()
    assert not (quick.base/"current.json").exists()
    quick.state.fail = False
    folder = quick.install()
    assert "interrupted installation" in capsys.readouterr().out
    assert quick.install() == folder and quick.state.builds == 2
    (folder/"kit/swarmarium/models.py").write_text("changed")
    assert quick.install() == folder and quick.state.builds == 3 and quick.g["sealed"](folder)


def test_interrupted_first_generation_install(quick):
    make_private_directory(quick.base)
    make_private_directory(quick.base/"kit")  # No seal: the old installer refused this forever.
    assert quick.g["sealed"](quick.install())


def test_installation_is_rebuilt_when_its_python_is_removed(quick):
    folder = quick.install()
    python = quick.g["python_in"](folder)
    if WINDOWS:  # The environment's launcher stays and names a Python that is gone.
        (folder/"env/pyvenv.cfg").write_text("home = C:\\\\absent\n")
    else:
        python.unlink()
        python.symlink_to("/absent/python3")
    assert python.is_symlink() or python.is_file()
    assert not quick.g["sealed"](folder)
    assert quick.install() == folder and quick.state.builds == 2 and quick.g["sealed"](folder)
    python.unlink()
    assert not quick.g["sealed"](folder)
    assert quick.install() == folder and quick.state.builds == 3 and quick.g["sealed"](folder)


def test_two_installers_do_not_overlap(quick):
    quick.install()
    with locked_device_key(quick.base/"install.lock"), pytest.raises(SystemExit, match="Another Start window"):
        quick.install()


# Updates over an earlier kit. It is synthetic, made from the one just built.

def paired(base, registered):
    """A device with an approved offer that nobody has agreed to yet, and its registration. Synthetic keys."""
    for name in ("device", "device/state", *(["registration"] if registered else [])):
        make_private_directory(base/name)
    private(base/"device/state/config.json", {"agent": {"text": {}, "proof_until_ms": int(time.time() * 1000) + 600000}})
    private(base/"device/state/controller.lock", b"0")
    private(base/"device/device.key", KEY.encode())
    private(base/"comparison.json", {"fingerprint": "7" * 64})
    if registered:
        private(base/"registration/answer.json", {"state": "available"})
        private(base/"registration/device.key", KEY.encode())


def records(base):
    """Everything here except the program files, the pointer to them and their lock."""
    return {p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*")
            if p.is_file() and p.relative_to(base).parts[0] not in ("releases", "current.json", "install.lock", "kit", "env", "installed.sha256")}


def test_the_earlier_kit_is_reproducible_and_intact(dist, tmp_path):
    for target in ("macos", "windows"):
        for version in (6, 7):
            first, again = (kit_fixture.prior_kit(build, dist/f"swarmarium-{target}.zip", tmp_path/f"{n}-{target}-{version}.zip", version) for n in "ab")
            assert first.read_bytes() == again.read_bytes() != (dist/f"swarmarium-{target}.zip").read_bytes()
            root = extract(first, tmp_path/f"{target}-{version}")
            kit = runpy.run_path(str(root/"setup.py"))
            setup.verify(root, kit["PACKAGE"][1])
            assert kit["VERSION"] == version and (root/"register.py").exists() == (version >= 7)


def test_this_kit_is_newer_than_every_hosted_one(dist, tmp_path):
    """Version 7 was hosted with other files. Two kits with one number would replace each other."""
    assert setup.VERSION == 8
    for target in ("macos", "windows"):
        assert runpy.run_path(str(extract(dist/f"swarmarium-{target}.zip", tmp_path/target)/"setup.py"))["VERSION"] == 8


@pytest.mark.parametrize("version", [5, 6, 7])
def test_update_keeps_a_paired_computer_and_waits_for_its_open_window(quick, dist, tmp_path, monkeypatch, capsys, version):
    base = quick.base
    old = installer(extract(kit_fixture.prior_kit(build, dist/f"swarmarium-{HERE or 'macos'}.zip", tmp_path/"prior.zip", max(version, 6)), tmp_path/"prior"), base)
    if version == 5:
        old.g["build"](base, old.g["PACKAGE"][1])  # The first kits installed straight into the base folder.
        before = base
    else:
        before = old.install()
    assert quick.g["current"](base) == (before, version)
    paired(base, version >= 7)
    kept = records(base)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("An update asks for nothing"))
    capsys.readouterr()
    with locked_device_key(base/"device/state/controller.lock"):
        assert quick.install() == before and quick.g["current"](base) == (before, version)
        assert "takes over after the open Swarmarium window closes" in capsys.readouterr().out
        with (before/"kit/swarmarium/models.py").open("ab") as f:
            f.write(b"#")
        with pytest.raises(SystemExit, match="kit in use has changed files"):
            quick.install()
        assert quick.g["current"](base) == (before, version)
        with pytest.raises(SystemExit, match="Another Swarmarium window is open"):
            quick.g["start_over"](base)
    after = quick.install()
    assert after != before and quick.g["current"](base) == (after, setup.VERSION) and quick.g["sealed"](after)
    assert "Your registration and records were kept" in capsys.readouterr().out and quick.state.builds == 1
    # Opening the older kit again never takes over, also while a window is open.
    with (before/"kit/swarmarium/models.py").open("r+b") as f:
        f.truncate(f.seek(0, 2) - 1)
    pointer, builds = (base/"current.json").read_bytes(), old.state.builds
    assert old.install() == after and "newer kit is already installed" in capsys.readouterr().out
    with locked_device_key(base/"device/state/controller.lock"):
        assert old.install() == after and "newer kit is already installed" in capsys.readouterr().out
    assert (base/"current.json").read_bytes() == pointer and old.state.builds == builds and quick.g["sealed"](after)
    assert quick.install() == after and records(base) == kept
    with pytest.raises(SystemExit, match="still active"):  # Pairing survived, and only its owner can end it.
        quick.g["start_over"](base)
    assert not quick.g["finished"](base) and not list((base/"device/state").glob("*consent*"))


@pytest.mark.skipif(not HERE, reason="No kit for this system")
@pytest.mark.parametrize("version", [6, 7])
def test_real_update_from_an_earlier_kit(dist, tmp_path, version):
    """Both real offline installations, each in its own process, with the bundled wheels."""
    new = extract(dist/f"swarmarium-{HERE}.zip", tmp_path/"new")
    old = extract(kit_fixture.prior_kit(build, dist/f"swarmarium-{HERE}.zip", tmp_path/"prior.zip", version), tmp_path/"old")
    (tmp_path/"data").mkdir()
    code = 'base=s["destination"](pathlib.Path(sys.argv[1]));f=s["install"](base,s["PACKAGE"][1]);assert s["sealed"](f);print(f)\n'

    def install(root):
        r = kit_fixture.run_kit(root, code, tmp_path/"data")
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout
    install(old)
    base = tmp_path.resolve()/"data/Swarmarium Contributor"
    before = setup.current(base)
    assert before[1] == version
    paired(base, version >= 7)
    kept = records(base)
    assert "Your registration and records were kept" in install(new)
    after = setup.current(base)
    assert after[1] == setup.VERSION and after[0] != before[0] and before[0].is_dir()
    assert records(base) == kept and not list((base/"device/state").glob("*consent*"))
    assert (after[0]/"kit/register.py").read_bytes() == (new/"register.py").read_bytes()
    pointer = (base/"current.json").read_bytes()
    assert "newer kit is already installed" in install(old)
    assert (base/"current.json").read_bytes() == pointer and setup.current(base) == after
    assert records(base) == kept and not list((base/"device/state").glob("*consent*"))


# Connection

def test_answers_and_lost_connections_are_different():
    assert link.answer(200, b'{"a":1}') == (200, b'{"a":1}')
    for status in (400, 401, 403, 404, 409, 413, 500):
        assert link.answer(status, b'{"error":{"code":"X"}}') == (status, b'{"error":{"code":"X"}}')
    status, data = link.answer(403, b"<html>")
    assert status == 403 and json.loads(data)["error"]["code"] == "ACCESS_REFUSED"
    for status, data in ((302, b""), (200, b"<html>sign in"), (502, b"{}"), (503, b"{}"), (504, b"{}"), (530, b"<html>"), (429, b"slow")):
        with pytest.raises(link.Disconnected):
            link.answer(status, data)


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    """A fake cloudflared that reports whatever curl would, and counts requests."""
    folder = tmp_path/"bin"
    folder.mkdir()
    for name in ("cloudflared", "curl"):
        kit_fixture.program(folder, name, f"""import pathlib, sys
here = pathlib.Path({str(folder)!r})
if sys.argv[1:] == ["--version"]: sys.exit()
sys.stdin.buffer.read()
with (here/"count").open("a") as f: f.write("x\\n")
sys.stdout.buffer.write((here/"body").read_bytes() + b"\\n" + (here/"status").read_bytes())
sys.stdout.flush()
sys.exit(int((here/"exit").read_text()))
""")
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setattr(link, "site", lambda: "https://example.invalid/x")
    monkeypatch.setattr(link, "HOME_SITE", tmp_path/"kit/site.json")  # Programs inside the kit or the working folder never count.
    (tmp_path/"work").mkdir()
    monkeypatch.chdir(tmp_path/"work")
    link.command.cache_clear()

    def reply(status, body="{}", code=0):
        for name, value in (("status", status), ("body", body), ("exit", code)):
            (folder/name).write_text(str(value))
        (folder/"count").write_text("")
        return folder/"count"

    yield reply
    link.command.cache_clear()


def post(port, path="/v1/scoped/peer", body=b"{}", **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.request("POST", path, body, {"Authorization": "Bearer key", **headers})
    r = c.getresponse()
    return r.status, json.loads(r.read())


@pytest.mark.parametrize("status,body,code,expected,name", [
    (200, '{"state":"idle"}', 0, 200, None), (403, "{}", 0, 403, None), (409, '{"error":{"code":"CONFLICT"}}', 0, 409, "CONFLICT"),
    ("000", "", 7, 503, "DISCONNECTED"), (200, '{"state":"start"}', 28, 503, "DISCONNECTED"), (302, "", 0, 503, "DISCONNECTED"),
])
def test_link_never_repeats_a_request(cloud, status, body, code, expected, name):
    count = cloud(status, body, code)
    with connect.link.server(0, 1000) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        got, doc = post(srv.server_port)
        assert got == expected and (name is None or doc["error"]["code"] == name)
        assert count.read_text().count("x") == 1
        assert post(srv.server_port, body=b"x" * 1001)[0] == 413
        assert post(srv.server_port, path="/v1/work-orders")[0] == 403
        assert post(srv.server_port, Host="other")[0] == 403
        assert post(srv.server_port, Origin="https://a")[0] == 403
        assert count.read_text().count("x") == 1
        srv.shutdown()
        t.join(3)


def test_relay_separates_silence_from_refusal():
    seen = []

    class Authority(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            status, body = self.server.reply
            if status is None:
                return self.connection.close()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Authority)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    end = int(time.time() * 1000) + 60000
    route = dict(review="r", expires=end, port=srv.server_port, project="p", installation="i", body_bytes=100, invite="",
                 peer=hashlib.sha256(b"key").hexdigest())
    me = SimpleNamespace(locator="r", expires=end)

    def ask(bearer=b"key", body=b"{}", **change):
        env = EnvironBuilder(path=relay.PATH, method="POST", content_type="application/octet-stream",
                             data=relay.PEER.encode() + b"\n" + bearer + b"\n" + body).get_environ()
        r = relay.relay(Request(env), me, end, dict(route, **change))
        return r.status_code, json.loads(r.get_data())

    for reply, expected in (((200, b'{"a":1}'), 200), ((409, b'{"error":{"code":"C"}}'), 409), ((401, b"{}"), 401),
                            ((503, b"{}"), 503), ((None, b""), 503), ((200, b"half"), 503)):
        srv.reply = reply
        before = len(seen)
        status, doc = ask()
        assert status == expected and len(seen) == before + 1
        assert (status == 503) == (doc.get("error", {}).get("code") == "DISCONNECTED")
    before = len(seen)
    assert ask(b"wrong")[0] == ask(expires=1)[0] == 403 and ask(body=b"x" * 2000)[0] == 413 and len(seen) == before
    srv.shutdown()
    srv.server_close()
    assert ask()[0] == 503


# Pairing recovery

PROOF = dict(harness="isolated-text-v1", version="1", binary_sha256="1" * 64, challenge="2" * 64, account_sha256="3" * 64,
             settings_sha256="4" * 64, platform="macos", model="m", effort="medium", billing="included-only", tools=[], turns=0)
KEY = "k" * 43
TASK = {"title": "Check", "description": "Say hello", "payload": {}}


@pytest.fixture
def owner(tmp_path):
    folder = tmp_path/"participant-window"
    folder.mkdir()
    end = int(time.time() * 1000) + 60000
    plan = dict(review="r", expires=end, platform="macos", model="m", effort="medium", kit="5" * 64, generation="6" * 64,
                input_sha256=hash_request(TASK), invite=hashlib.sha256(b"once").hexdigest(), project="p", installation="i")
    me = SimpleNamespace(locator="r", expires=end)
    known = {("device-1", KEY): dict(device="device-1", confirmation="c" * 64, usage="included-only", platform="macos")}
    devices = SimpleNamespace(registers=False,
                              get=lambda device, key=None: known.get((device, key or KEY)))

    def send(op, nonce, **extra):
        env = EnvironBuilder(path=enroll.PATH, method="POST", json=dict(action=op, device_request=nonce, **extra)).get_environ()
        r = enroll.exchange(Request(env), me, plan["expires"], plan, folder, devices.get if devices.registers else None)
        return r.status_code, r.get_json()

    def envelope(proof, **change):
        profile = dict(project_id="p", installation_id="i", max_requests=1, required=[],
                       text=dict(preflight=proof, input_sha256=hash_request(TASK)))
        (folder/"envelope.json").write_text(json.dumps(dict(invitation={"invitation": "once"}, profile=dict(profile, **change), task=TASK)))

    return SimpleNamespace(folder=folder, plan=plan, send=send, envelope=envelope, known=known, devices=devices)


def test_every_enrollment_step_repeats_for_the_same_device_only(owner):
    a, b = "a" * 64, "b" * 64
    first = owner.send("request", a, proof=PROOF, kit="5" * 64)
    assert first[0] == 200 and first == owner.send("request", a, proof=PROOF, kit="5" * 64)
    for nonce, proof in ((b, PROOF), (a, dict(PROOF, challenge="9" * 64))):
        assert owner.send("request", nonce, proof=proof, kit="5" * 64)[0] == 403
    assert owner.send("ready", a) == (200, {"state": "pending"})
    owner.envelope(PROOF)
    ready = owner.send("ready", a)
    assert ready[1]["state"] == "pair" and ready == owner.send("ready", a) and owner.send("ready", b)[0] == 403
    pairing = {"fingerprint": "7" * 64}
    packet = dict(state="pending", pairing=pairing, confirmation=hash_request(pairing))
    other = dict(state="pending", pairing={"x": 1}, confirmation=hash_request({"x": 1}))
    assert owner.send("status", a)[0] == 403
    assert owner.send("compare", a, packet=packet) == owner.send("compare", a, packet=packet) == (200, {"state": "compare"})
    assert owner.send("compare", a, packet=other)[0] == owner.send("compare", b, packet=packet)[0] == 403
    assert owner.send("status", a)[1] == {"state": "pending"}
    (owner.folder/"approved.json").write_text(json.dumps(dict(confirmation=packet["confirmation"], generation="6" * 64)))
    (owner.folder/"envelope.json").unlink()
    assert owner.send("status", a) == owner.send("status", a) and owner.send("status", a)[1]["state"] == "approved"
    assert owner.send("ready", a)[0] == owner.send("status", b)[0] == 403
    assert not [p for p in owner.folder.iterdir() if p.name.startswith(".")]


def test_billing_choice_is_the_participants(owner):
    bad = dict(PROOF, billing="top-up")
    assert owner.send("request", "a" * 64, proof=bad, kit="5" * 64)[0] == 403
    credits = dict(PROOF, billing="ordinary-usage-with-existing-credit-consent")
    assert owner.send("request", "a" * 64, proof=credits, kit="5" * 64)[0] == 200


def test_a_registered_device_is_matched_by_its_own_key(owner):
    owner.devices.registers = True
    assert owner.send("request", "a" * 64, proof=PROOF, kit="5" * 64)[0] == 403  # Only registered computers may ask.
    ask = lambda **change: owner.send("request", "a" * 64, **dict(dict(proof=PROOF, kit="5" * 64, device="device-1", key=KEY), **change))  # noqa: E731
    assert ask(key="x" * 43)[0] == ask(device="device-2")[0] == 403
    assert ask(proof=dict(PROOF, billing="ordinary-usage-with-existing-credit-consent"))[0] == 403  # Not the registered usage.
    assert not (owner.folder/"request.json").exists()
    assert ask()[0] == 200 and ask() == ask()
    saved = (owner.folder/"request.json").read_text()
    assert json.loads(saved)["registration"] == dict(device="device-1", confirmation="c" * 64) and KEY not in saved
    assert owner.send("ready", "a" * 64) == (200, {"state": "pending"})
    owner.known.clear()  # Paused, withdrawn or revoked. This also ends the request in progress.
    assert ask()[0] == owner.send("ready", "a" * 64)[0] == 403


def test_operator_reads_both_digests_only_for_a_registered_device(owner):
    (owner.folder/"plan.json").write_text(json.dumps(owner.plan))
    window = load("onboard_window", W/"guide/operator_window.py")
    invitation = dict(invitation="once", installation_id="i", project_id="p", member_id="b")
    owner.send("request", "a" * 64, proof=PROOF, kit="5" * 64)
    with pytest.raises(ValueError):
        window.request(owner.folder, invitation=invitation)
    plain = json.loads((owner.folder/"request.json").read_bytes())
    assert window.request(owner.folder, hash_request(plain), PROOF, invitation) == window.request(owner.folder, comparison=hash_request(plain), proof=PROOF, invitation=invitation)
    (owner.folder/"request.json").unlink()
    owner.devices.registers = True
    owner.send("request", "b" * 64, proof=PROOF, kit="5" * 64, device="device-1", key=KEY)
    assert window.request(owner.folder, invitation=invitation)["project"] == "p"
    for wrong in (dict(comparison="0" * 64), dict(proof=dict(PROOF, model="x"))):  # What the operator does give still counts.
        with pytest.raises(ValueError):
            window.request(owner.folder, invitation=invitation, **wrong)


def test_envelope_must_match_its_window(owner):
    owner.send("request", "a" * 64, proof=PROOF, kit="5" * 64)
    for change in (dict(project_id="other"), dict(max_requests=2), dict(required=["x"]), dict(text=dict(preflight=PROOF, input_sha256="0" * 64))):
        owner.envelope(PROOF, **change)
        assert owner.send("ready", "a" * 64)[0] == 403
    # Ordinary project work has no single input and must be between two owners.
    project = dict(project_id="p", installation_id="i", harness="project-stdio", request_owner="x", worker_owner="y")
    (owner.folder/"envelope.json").write_text(json.dumps(dict(invitation={"invitation": "once"}, profile=project)))
    assert owner.send("ready", "a" * 64)[0] == 403
    owner.plan["input_sha256"] = None
    assert owner.send("ready", "a" * 64)[0] == 200


CHILD = """import json, os, sys, hashlib
envelope = json.load(sys.stdin); root = sys.argv[1]
assert set(envelope) == {"invitation", "profile"}
os.mkdir(root); open(root + ".ran", "a").write("x")
if sys.argv[2] == "die": sys.exit(1)
def pin(v): return hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
pair = dict(fingerprint="7" * 64, device_id="d", peer_binding=dict(profile_sha256=pin(envelope["profile"])))
print(json.dumps(dict(state="pending", pairing=pair, confirmation=pin(pair))))
"""


class Lost(BaseException):
    pass


@pytest.fixture
def client(owner, tmp_path, monkeypatch):
    dest, app = tmp_path.resolve()/"dest", tmp_path/"app"
    make_private_directory(dest)
    app.mkdir()
    (app/"setup.py").write_text("kit")
    (app/"child.py").write_text(CHILD)
    owner.plan["kit"] = hashlib.sha256(b"kit").hexdigest()
    owner.devices.registers = True
    c = SimpleNamespace(dest=dest, owner=owner, log=[], crash=[], mode="ok", sleeps=0)

    def fetch(path, payload, mime):
        assert (dest/connect.REQUEST).exists()  # Saved before anything is sent.
        m = json.loads(payload)
        op, nonce = m.pop("action"), m.pop("device_request")
        status, doc = owner.send(op, nonce, **m)
        c.log.append((op, nonce, status))
        if op == "request" and status == 200 and not (owner.folder/"envelope.json").exists():
            owner.envelope(m["proof"])
        if op == "compare" and status == 200:
            (owner.folder/"approved.json").write_text(json.dumps(dict(confirmation=m["packet"]["confirmation"], generation="6" * 64)))
        for wanted in c.crash[:1]:
            if wanted[0] == op:
                c.crash.pop(0)
                raise wanted[1]
        return status, json.dumps(doc).encode()

    monkeypatch.setattr(link, "fetch", fetch)
    monkeypatch.setattr(connect, "time", SimpleNamespace(time_ns=time.time_ns, sleep=lambda n: setattr(c, "sleeps", c.sleeps + 1)))

    def go():
        saved = connect.pending(dest) or connect.begin(app, dest, PROOF, "device-1")
        connect.connect(app, lambda p: [sys.executable, "-IB", str(app/"child.py"), str(dest/"device"), c.mode], dest, saved, "http://127.0.0.1:5000", KEY)

    c.go = go
    return c


@pytest.mark.parametrize("step", ["request", "ready", "compare", "status"])
def test_restart_continues_the_same_request(client, step):
    client.crash = [(step, Lost())]
    with pytest.raises(Lost):
        client.go()
    assert KEY.encode() not in b"".join(p.read_bytes() for p in client.dest.iterdir() if p.is_file())
    client.go()
    assert len({nonce for _, nonce, _ in client.log}) == 1 and all(s == 200 for *_, s in client.log)
    assert (client.dest/"device.ran").read_text() == "x"
    assert not (client.dest/connect.REQUEST).exists()
    assert json.loads((client.dest/connect.COMPARISON).read_bytes())["fingerprint"] == "7" * 64
    assert json.loads((client.dest/connect.TASK).read_bytes()) == TASK


def test_lost_answers_are_asked_for_again(client, capsys):
    client.crash = [(op, link.Disconnected()) for op in ("request", "ready", "compare", "status")]
    client.go()
    assert client.sleeps == 4 and (client.dest/"device.ran").read_text() == "x"
    out = capsys.readouterr().out
    assert "No connection" in out and not re.search("[0-9a-f]{16}|ompare|fingerprint", out)  # Nothing to read out or compare.


def test_unfinished_local_pairing_is_never_repeated(client):
    client.mode = "die"
    for _ in range(2):
        with pytest.raises(connect.StartOver, match="before it finished"):
            client.go()
    assert (client.dest/"device.ran").read_text() == "x"


def test_no_open_window_means_no_offer(client):
    client.owner.known.clear()
    with pytest.raises(connect.NoOffer):
        client.go()
    assert not (client.dest/"device").exists()


def test_refusal_keeps_an_accepted_request_and_expiry_ends_it(client, monkeypatch):
    client.crash = [("ready", Lost())]
    with pytest.raises(Lost):
        client.go()
    client.owner.plan["generation"] = ""
    with pytest.raises(connect.Paused, match="Check with the owner"):
        client.go()
    saved = connect.pending(client.dest)
    assert saved["accepted"] is True
    monkeypatch.setattr(connect, "now", lambda: saved["at_ms"] + connect.WINDOW_MS)
    with pytest.raises(connect.StartOver, match="not finished in time"):
        client.go()


def test_start_over_keeps_every_record(tmp_path, monkeypatch, capsys):
    base = tmp_path.resolve()/"b"
    make_private_directory(base)
    make_private_directory(base/"device")
    make_private_directory(base/"device/state")
    config = base/"device/state/config.json"
    private(config, {"agent": {"text": {}, "proof_until_ms": int(time.time() * 1000) + 60000}})
    private(base/"device/state/journal.json", {"stage": "starting"})
    private(base/"comparison.json", {"fingerprint": "a"})
    with pytest.raises(SystemExit, match="still active"):
        setup.start_over(base)
    private(base/"device/state/STOP", b"withdraw")
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert setup.start_over(base) is False and config.exists()
    monkeypatch.setattr("builtins.input", lambda _: "RESET")
    assert setup.start_over(base)
    (kept,) = (base/"previous").iterdir()
    assert json.loads((kept/"device/state/journal.json").read_bytes()) == {"stage": "starting"} and (kept/"comparison.json").exists()
    out = capsys.readouterr().out
    assert "Do not repeat it" in out and "does not change a registration" in out and not (base/"device").exists()


# Consent

def offer(kind="test", **change):
    profile = dict(project_id="orchard", request_owner="ana", model="m", max_seconds=60, max_requests=1, required=[],
                   text=dict(preflight=PROOF, input_sha256=hash_request(TASK)))
    if kind == "project":
        profile = dict(project_id="orchard", request_owner="ana", model="m", required=[], harness="project-stdio")
    result = dict(profile=profile, device="d", worker="w", until_ms=int(time.time() * 1000) + 60000,
                  permission="project_work" if kind == "project" else "one_exact_text_input")
    if kind == "project":
        result["billing"] = "included-only"
    result.update(change)
    return (dict(state="approved", offer=result, consent=hash_request(result)),
            dict(profile=hash_request(profile), device="d"))


def test_offer_review_shows_the_actual_offer(tmp_path, monkeypatch, capsys):
    result, record = offer()
    monkeypatch.setattr("builtins.input", lambda _: "ALLOW ONE")
    assert setup.decide(tmp_path, result, record) == result["consent"]
    out = capsys.readouterr().out
    assert "SETUP TEST" in out and "'orchard'" in out and "Task text not included" in out and "Only usage included" in out
    (tmp_path/"task.json").write_text(json.dumps(TASK))
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert setup.decide(tmp_path, result, record) is None
    assert "Say hello" in capsys.readouterr().out
    (tmp_path/"task.json").write_text(json.dumps(dict(TASK, description="Something else")))
    setup.decide(tmp_path, result, record)
    assert "Something else" not in capsys.readouterr().out
    with pytest.raises(SystemExit, match="not the one prepared"):
        setup.decide(tmp_path, result, dict(record, profile="0" * 64))


def test_project_work_needs_its_own_consent(tmp_path, monkeypatch, capsys):
    result, record = offer("project")
    monkeypatch.setattr("builtins.input", lambda _: "ALLOW ONE")
    assert setup.decide(tmp_path, result, record) is None
    out = capsys.readouterr().out
    assert "PROJECT WORK" in out and "no limit set" in out and "Pause or withdraw at any time" in out
    replies = iter(["DETAILS", "ALLOW PROJECT"])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    assert setup.decide(tmp_path, result, record) == result["consent"]
    result, record = offer("project", permission="anything_else")
    with pytest.raises(SystemExit, match="does not know"):
        setup.decide(tmp_path, result, record)


def test_offer_kind_selects_the_worker(tmp_path):
    assert setup.command("py", tmp_path, "wait", {"text": {}})[2:4] == ["provision.py", "wait"]
    assert setup.command("py", tmp_path, "wait", {"harness": "project-stdio"})[2:4] == ["contribute.py", "wait"]


# Pause, withdraw, status and work around an approved offer

@pytest.fixture
def guided(tmp_path, monkeypatch):
    """The guide of a registered computer with an approved offer. The two local programs only record their calls."""
    base = tmp_path.resolve()/"b"
    for folder in (base, base/"device", base/"device/state", base/"registration"):
        make_private_directory(folder)
    private(base/"device/state/config.json", {"agent": {"text": {}, "proof_until_ms": int(time.time() * 1000) + 60000}})
    private(base/"registration/answer.json", {"state": "available"})
    g = SimpleNamespace(base=base, log=[], work=0, register=0, typed="", who=dict(device="device-1", key=KEY, usage="existing-credits"))

    def register(app, python, base, action, *options):
        g.log.append(("register", action, connect.wanted(base), *options))
        return g.register

    def work(app, python, base, action):
        g.log.append(("work", action))
        return g.work

    for name, value in (("register", register), ("work", work), ("credential", lambda *a: g.who)):
        monkeypatch.setattr(setup, name, value)
    monkeypatch.setattr(connect, "interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: g.typed)
    g.run = lambda action, *options: setup.guide(tmp_path, "python", base, action, *options)
    return g


@pytest.mark.parametrize("action", ["pause", "withdraw"])
def test_leaving_ends_approved_work_then_the_registration(guided, action):
    g = guided
    assert g.run(action) == 0
    assert g.log == [("work", action), ("register", action, action)]  # Wanted is on disk before either is told.
    assert (g.base/"device/state/STOP").read_text() == action
    g.log.clear()
    assert g.run("status") == 0 and g.log == [("register", action, action)]  # Work is settled. Only the registration is repeated.


def test_status_tells_an_unconfirmed_work_stop_again(guided):
    g = guided
    g.work = 1
    assert g.run("withdraw") == 1 and g.log == [("work", "withdraw"), ("register", "withdraw", "withdraw")]
    shutil.rmtree(g.base/"registration")  # The registration was confirmed.
    g.log.clear()
    assert g.run("status") == 1 and g.log == [("work", "withdraw")]
    g.work = 0
    assert g.run("status") == 0 and g.log == [("work", "withdraw")] * 2
    g.log.clear()
    assert g.run("status") == 0 and g.log == [("register", "status", None)]


def test_a_computer_without_registration_or_work_has_nothing_to_stop(guided, capsys):
    shutil.rmtree(guided.base/"registration")
    shutil.rmtree(guided.base/"device")
    assert guided.run("pause") == 0 and not guided.log and "not registered" in capsys.readouterr().out


def test_work_reviews_or_continues_and_needs_an_available_registration(guided, monkeypatch):
    g = guided
    assert g.run("work") == 0 and g.log == [("register", "status", None), ("work", "review")]
    private(g.base/"device/state/text-consent.json", {})
    g.log.clear()
    assert g.run("work") == 0 and g.log[-1] == ("work", "resume")
    g.register = 1
    g.log.clear()
    assert g.run("work") == 1 and len(g.log) == 1
    monkeypatch.setattr(connect, "interactive", lambda: False)
    with pytest.raises(SystemExit, match="terminal window"):
        g.run("work")


def test_work_without_an_offer_uses_the_registered_usage(guided, monkeypatch, capsys):
    g = guided
    shutil.rmtree(g.base/"device")
    (g.base.parent/"setup.py").write_text("kit")
    asked = []
    monkeypatch.setattr(connect, "check", lambda app, python, usage: asked.append(usage) or PROOF)
    monkeypatch.setattr(link, "fetch", lambda *a: (403, b'{"state":"refused"}'))
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Nothing to ask"))
    assert g.run("work") == 0 and asked == ["existing-credits"]
    assert "no offer for this computer right now" in capsys.readouterr().out and not (g.base/"setup-request.json").exists()


def test_a_double_click_shows_the_choices_of_a_registered_computer(guided, monkeypatch):
    g = guided
    assert g.run(None) == 0 and g.log == [("register", "status", None)]
    g.typed = "resume"
    assert g.run(None) == 0 and g.log[-1] == ("register", "resume", None)
    g.typed = "pair"
    with pytest.raises(SystemExit, match="not one of the choices"):
        g.run(None)
    (g.base/"registration/answer.json").unlink()  # Not finished yet, so it is the guided setup.
    assert g.run(None, "--start", "x") == 0 and g.log[-1] == ("register", "setup", None, "--start", "x")


def test_registration_is_shown_before_an_old_kit_can_update(quick, monkeypatch, capsys):
    """Status and stopping use the installed kit. Setup and work bring the new one."""
    main, g = quick.g["main"], quick.g
    calls = []
    monkeypatch.setitem(g, "verify", lambda *a: None)
    monkeypatch.setitem(g, "platform_check", lambda *a: None)
    monkeypatch.setitem(g, "load_runtime", lambda: None)
    monkeypatch.setitem(g, "guide", lambda app, python, base, action, *options: calls.append((action, app, options)) or 0)
    monkeypatch.setitem(g, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=1), dont_write_bytecode=True, executable=sys.executable))
    parent = ["--parent", str(quick.base.parent)]
    with pytest.raises(SystemExit, match="not registered"):
        main(["status", *parent])
    assert quick.state.builds == 0
    assert main([*parent, "setup", "--agree", "included-only"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Step 1 of 5: Installer verified" and out[-1] == "Step 2 of 5: Installed"
    assert calls[-1][2] == ("--start", (f'.\\Start.cmd --parent "{quick.base.parent}"' if WINDOWS else f"sh Start.command --parent {quick.base.parent}"), "--agree", "included-only")
    (quick.base/"current.json").write_text((quick.base/"current.json").read_text().replace(f'"version": {setup.VERSION}', '"version": 6'))
    install = g["install"]
    monkeypatch.setitem(g, "install", lambda *a: calls.append("install") or install(*a))
    for action, updates in (("pause", False), ("withdraw", False), ("receipt", False), ("status", True)):
        calls.clear()
        assert main([action, *parent]) == 0 and ("install" in calls) == updates, action
    assert main(["status", *parent]) == 0
    with pytest.raises(SystemExit):
        main(["status", "--agree", "included-only"])


def test_sign_in_waits_for_the_person_and_shows_nothing(cloud, tmp_path, monkeypatch, capfd):
    folder = tmp_path/"bin"
    kit_fixture.program(folder, "cloudflared", f"""import pathlib, sys
here = pathlib.Path({str(folder)!r})
if sys.argv[1:] == ["--version"]: sys.exit()
with (here/"login").open("a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
print("SECRET", flush=True)
print("SECRET", file=sys.stderr)
sys.exit(int((here/"exit").read_text()))
""")
    cloud(200)
    assert link.sign_in() is True
    cloud(200, code=1)
    assert link.sign_in() is False
    assert set((folder/"login").read_text().splitlines()) == {"access login --quiet --auto-close https://example.invalid/x"}
    out = capfd.readouterr()
    assert "SECRET" not in out.out + out.err
    # An expired sign-in during a request: wait for the person, then let the caller decide about repeating.
    calls = []

    def run(cmd, **options):
        calls.append((cmd[2], options.get("timeout")))
        if cmd[2] == "curl":
            raise subprocess.TimeoutExpired(cmd, 100)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(link, "subprocess", SimpleNamespace(run=run, DEVNULL=-3, PIPE=-1, TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError))
    with pytest.raises(link.Disconnected):
        link.fetch("/device", b"{}", "application/json")
    assert calls == [("curl", 100), ("login", None)]


# Platform guidance

def test_programs_are_found_off_path(tmp_path, monkeypatch, cloud):
    monkeypatch.setenv("PATH", "/nowhere")
    monkeypatch.setattr(link, "places", lambda name: [tmp_path/"missing", tmp_path/"bin"/(name + ".exe" * WINDOWS)])
    assert link.tool("cloudflared") == str(tmp_path/"bin"/("cloudflared" + ".exe" * WINDOWS))
    monkeypatch.chdir(tmp_path/"bin")  # A program in the working folder is not an installation.
    assert link.tool("cloudflared") is None


def test_a_program_that_does_not_count_never_hides_the_installed_one(tmp_path, monkeypatch, cloud):
    monkeypatch.setattr(link, "places", lambda name: [])
    good = tmp_path/"bin"/("cloudflared" + ".exe" * WINDOWS)
    assert Path(link.tool("cloudflared") or "") == good
    for folder in ("work", "kit/tools"):  # The working folder and the kit.
        kit_fixture.program(tmp_path/folder, "cloudflared", "raise SystemExit")
    kit_fixture.program(tmp_path/"broken", "cloudflared", "raise SystemExit(1)")
    for first in (tmp_path/"work", tmp_path/"kit/tools", tmp_path/"broken", tmp_path/"absent", ".", "", "../kit/tools"):
        monkeypatch.setenv("PATH", os.pathsep.join([str(first), str(tmp_path/"bin")]))
        assert Path(link.tool("cloudflared") or "") == good, first
        monkeypatch.setenv("PATH", str(first))
        assert link.tool("cloudflared") is None, first


def test_windows_places_simulated():
    env = {"ProgramFiles": "/pf", "ProgramFiles(x86)": "/pf86", "LOCALAPPDATA": "/local", "SystemRoot": "/win"}
    found = [p.as_posix() for p in link.places("cloudflared", "win32", env)]
    assert "/pf86/cloudflared/cloudflared.exe" in found and "/local/Microsoft/WinGet/Links/cloudflared.exe" in found
    assert "/win/System32/curl.exe" in [p.as_posix() for p in link.places("curl", "win32", env)]


def test_windows_link_types_simulated():
    ordinary = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=0o100600, st_reparse_tag=0x9000001A))  # OneDrive file
    junction = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=0o040700, st_reparse_tag=0xA0000003))
    assert not setup.is_link(ordinary) and setup.is_link(junction)


def test_project_work_from_the_built_kit(dist):
    r = subprocess.run([sys.executable, "-B", str(W/"checks/managed.py"), str(dist), "macos", "withdraw", "project"],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-3000:]
    assert "Two different project jobs ran under one consent, each started once." in r.stdout


@pytest.mark.parametrize("target", ["macos", "windows"])
@pytest.mark.parametrize("script,action", [("managed.py", "pause"), ("test_observed.py", "withdraw")])
def test_whole_flow_from_the_built_kit(dist, target, script, action):
    r = subprocess.run([sys.executable, "-B", str(W/"checks"/script), str(dist), target, action],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-3000:]
    assert "Registered once" in r.stdout and "restart after every step" in r.stdout and "reset passed" in r.stdout
