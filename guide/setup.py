"""Install or update the contributor kit, register this computer, and control the work it accepts."""
import argparse
import ast
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import sysconfig
import time

PACKAGE = None  # The builder writes the target platform and the digest of every file here.
VERSION = 8
ROOT = Path(__file__).resolve().parent
STRAY = {".DS_Store", "desktop.ini", "Thumbs.db"}
WINDOWS = sys.platform == "win32"
PYTHON_HELP = """Get one from https://www.python.org/downloads/ or run
  Mac:      brew install python@3.14
  Windows:  winget install --id Python.Python.3.14
Your current Python can stay installed. Then open Start again."""
USAGE = ("included-only", "existing-credits")


def require(ok, message):
    if not ok:
        raise SystemExit("Stopped. " + message)


# Files and platform

def is_link(path):
    """Links only. Cloud folders mark ordinary files with other reparse tags."""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (0xA000000C, 0xA0000003)


def verify(root, pins):
    """Every listed file is exact. Unlisted code beside the runtime could be loaded, so none is allowed."""
    for name, pin in pins.items():
        path = root/name
        require(path.is_file() and not any(is_link(root/p) for p in (name, *map(str, Path(name).parents[:-1]))),
                "The kit is incomplete. Extract the ZIP again.")
        require(hashlib.sha256(path.read_bytes()).hexdigest() == pin,
                "A kit file changed. Download the ZIP again from the workspace.")
    for path in (root/"swarmarium").rglob("*"):
        require(path.relative_to(root).as_posix() in pins or path.name in STRAY or path.name.startswith("._"),
                "There are extra files in the swarmarium folder. Extract the ZIP again.")


def platform_check(target, pins):
    machine = platform.machine().lower()
    native = machine == "arm64" if target == "darwin" else (
        machine in ("amd64", "x86_64") and os.environ.get("PROCESSOR_ARCHITEW6432", "").lower() != "arm64")
    require(sys.platform == target, "This is the kit for the other system. Download the one for this computer.")
    require(native and sys.maxsize > 2**32, "This kit needs an Apple silicon Mac or a 64-bit x64 Windows PC, with native Python.")
    fits = sorted({int(v) for v in re.findall(r"-cp3(\d+)-cp3\1-", " ".join(pins))})  # Versions with their own wheel here.
    free = "free-threaded " if sysconfig.get_config_var("Py_GIL_DISABLED") else ""
    require(sys.implementation.name == "cpython" and sys.version_info[1] in fits and not free,
            f"This kit has no matching wheel for {free}{platform.python_implementation()} {platform.python_version()}. "
            f"It has wheels for the standard 64-bit CPython {', '.join(f'3.{v}' for v in fits)}. {PYTHON_HELP}")
    require(all(map(importlib.util.find_spec, ("ensurepip", "venv"))) and sqlite3.sqlite_version_info >= (3, 35),
            f"This Python lacks venv, ensurepip or SQLite 3.35. {PYTHON_HELP}")


def synced(path, env=None):
    """Why a folder is unsuitable for private keys, or None."""
    env = os.environ if env is None else env
    if path.drive.startswith("\\\\"):
        return "is on a network drive"
    clouds = [Path(env[k]).resolve() for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial") if env.get(k)]
    if (any(path.is_relative_to(c) for c in clouds)
            or any(p.casefold().startswith(("onedrive", "dropbox", "icloud", "google drive", "googledrive"))
                   or p in ("Mobile Documents", "CloudStorage") for p in path.parts)):
        return "is synced to a cloud service"
    if any((p/".git").exists() for p in (path, *path.parents)):
        return "is inside a Git repository"
    return None


def destination(parent=None):
    """Keys and state live here. The extracted download can be anywhere."""
    if parent is None:
        if WINDOWS:
            require(os.environ.get("LOCALAPPDATA"), "Windows did not report your local application data folder.")
            parent = Path(os.environ["LOCALAPPDATA"])
        else:
            parent = Path.home()/"Library"/"Application Support"
    parent = parent.resolve()
    base = parent/"Swarmarium Contributor"
    require(parent.is_dir(), f"The folder {parent} does not exist.")
    reason = synced(base.resolve())
    require(not reason, f"{parent} {reason}, so it cannot hold private keys. "
            "Open Start from a terminal with --parent and a folder that stays on this computer. Use the same one each time.")
    return base


# Installation. Each release has its own folder and is complete once sealed. One small file says which is in use.

def release_id(folder):
    return hashlib.sha256((folder/"setup.py").read_bytes()).hexdigest()


def python_in(folder):
    return folder/"env"/("Scripts/python.exe" if WINDOWS else "bin/python")


CHECK_IMPORTS = "import cryptography.fernet, cffi, pycparser"


def sealed(folder):
    """An intact, finished installation, checked against the list inside its own setup.py."""
    from swarmarium.enrollment_cli import require_private
    app, seal = folder/"kit", folder/"installed.sha256"
    if not seal.is_file() or not (app/"setup.py").is_file():
        return False
    for path, directory in ((folder, True), (app, True), (seal, False)):
        require_private(path, directory=directory)
    package = re.search("^PACKAGE = (.*)", (app/"setup.py").read_text("utf8"), re.M)
    if not package or seal.read_bytes() != release_id(app).encode():
        return False
    try:
        verify(app, ast.literal_eval(package[1])[1])
        # An interpreter can still start even after a package has gone missing.
        return subprocess.run([str(python_in(folder)), "-IBc", CHECK_IMPORTS], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
    except (SystemExit, OSError):
        return False


def current(base):
    """(folder, version) in use, or None. The first kits installed straight into the base folder."""
    from swarmarium.enrollment_cli import read_private_json
    pointer = base/"current.json"
    if pointer.exists():
        saved = read_private_json(pointer)
        require(re.fullmatch("[0-9a-f]{16}", saved["release"]), "The installation record is damaged. Open Start from the extracted kit.")
        return base/"releases"/saved["release"], saved["version"]
    if (base/"installed.sha256").is_file():
        return base, 5
    return None


def running(base):
    """A worker or offer on this computer that is using the current installation."""
    from swarmarium.enrollment_cli import EnrollmentFileError, locked_device_key, read_private_json, require_private
    lock = base/"device"/"state"/"controller.lock"
    if lock.exists():
        require_private(lock)
        try:
            with locked_device_key(lock):
                pass
        except EnrollmentFileError:
            return True
    if (base/"local-port.json").exists():
        import socket
        with socket.socket() as probe:
            probe.settimeout(1)
            return probe.connect_ex(("127.0.0.1", read_private_json(base/"local-port.json")["port"])) == 0
    return False


def build(folder, pins):
    from swarmarium.enrollment_cli import make_private_directory, open_new_private_file, write_durable
    app, python = folder/"kit", python_in(folder)
    make_private_directory(folder)
    make_private_directory(app)
    for name in [*pins, "setup.py"]:
        (app/name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT/name, app/name)
    verify(app, pins)
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATH", "USERPROFILE",
           "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432", "LOCALAPPDATA", "APPDATA", "HOME", "LANG") if k in os.environ}
    env.update(PIP_CONFIG_FILE=os.devnull, TMP=str(folder), TEMP=str(folder), TMPDIR=str(folder))

    def run(exe, *args):
        result = subprocess.run([str(exe), "-IB", *args], cwd=app, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=900)
        why = re.findall("^ERROR.*", result.stderr.decode("utf8", "replace"), re.M)[-1:]
        require(result.returncode == 0, f"The offline installation did not finish ({' '.join([*args[:2], *why])}). "
                "Your registration and settings are untouched. Open Start again to retry.")

    run(sys.executable, "-m", "venv", str(folder/"env"))
    pip = ("-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir")
    # pip picks the wheels for this Python and system, and only with the recorded hashes.
    run(python, *pip, "install", "--no-input", "--no-index", "--find-links", "wheels", "--only-binary=:all:",
        "--require-hashes", "-r", "requirements.txt")
    run(python, *pip, "check")
    run(python, "-c", CHECK_IMPORTS)
    run(python, "provision.py", "--help")
    run(python, "contribute.py", "--help")
    run(python, "register.py", "--help")
    with open_new_private_file(folder/"installed.sha256") as stream:
        write_durable(stream, release_id(app).encode())


def install(base, pins):
    """Finish or update the installation. Returns the folder to use. Never touches device state."""
    from swarmarium.enrollment_cli import (EnrollmentFileError, locked_device_key, make_private_directory, open_new_private_file,
                                           replace_private_file, require_private)
    lock = base/"install.lock"
    try:
        for folder in (base, base/"releases"):
            if not folder.exists():
                make_private_directory(folder)
            require_private(folder, directory=True)
        if not lock.exists():
            with open_new_private_file(lock) as stream:
                stream.write(b"0")
    except EnrollmentFileError as exc:
        require("already exists" not in str(exc), "Another Start window is installing. Let it finish.")
        raise
    release = release_id(ROOT)[:16]
    target = base/"releases"/release
    changed = "The kit in use has changed files. Close its window, then open Start again."
    try:
        with locked_device_key(lock):
            used = current(base)
            ready = sealed(target)
            if used and used[0] == target and ready:
                return target
            if used and used[1] > VERSION and sealed(used[0]):
                print("A newer kit is already installed, so this one uses it.")
                return used[0]
            busy = bool(used) and running(base)
            if not ready:
                require(not (busy and used[0] == target), changed)
                if target.exists():
                    print("Rebuilding an interrupted installation, or one whose files or Python changed.")
                    shutil.rmtree(target)  # Program files only. Keys, pairing and records are elsewhere.
                print("Installing. This can take a few minutes.", flush=True)
                build(target, pins)
            if busy:
                require(sealed(used[0]), changed)
                print("The new version is ready. It takes over after the open Swarmarium window closes.")
                return used[0]
            replace_private_file(base/"current.json", json.dumps(dict(release=release, version=VERSION)).encode())
            if used:
                print("Kit updated. Your registration and records were kept.")
            return target
    except EnrollmentFileError as exc:
        require("lock" not in str(exc), "Another Start window is installing. Let it finish.")
        raise


# The separate work offer. One at a time, in the device folder. Registration has its own folder and never starts work.

def profile_of(base):
    """The profile saved with the offer, or None while there is no complete one."""
    from swarmarium.enrollment_cli import read_private_json
    path = base/"device"/"state"/"config.json"
    return read_private_json(path).get("agent") if path.exists() else None


def command(python, base, action, profile):
    """One-text setup test or ordinary project work, as the owner's own offer says."""
    entry = "contribute.py" if profile.get("text") is None else "provision.py"
    return [str(python), "-IB", entry, action, "--root", str(base/"device")]


def show_task(base, digest):
    """Print the owner's text only when it is exactly the agreed input."""
    from swarmarium.models import hash_request, parse_strict_json_object
    path = base/"task.json"
    task = parse_strict_json_object(path.read_bytes().decode("utf8")) if path.is_file() else None
    if task is None or hash_request(task) != digest:
        print("Task text not included. Ask the owner for it before you agree.")
        return
    print("Title        ", ascii(task["title"]))
    print("Task")
    for line in task["description"].splitlines():
        print("  |", line.encode("unicode_escape").decode() if not line.isprintable() else line)
    if task["payload"]:
        print("Extra data   ", json.dumps(task["payload"], ensure_ascii=True))


def limit(profile, name, unit):
    return f"at most {profile[name]:,} {unit}" if profile.get(name) is not None else "no limit set"


def decide(base, result, record):
    """Show the owner's actual offer. Returns the consent digest, or None."""
    from swarmarium.connect import BILLING, BILLING_TEXT, verify_proof
    from swarmarium.models import hash_request
    offer = result["offer"]
    profile = offer["profile"]
    test = offer["permission"] == "one_exact_text_input"
    require(result["state"] == "approved" and hash_request(offer) == result["consent"]
            and record["profile"] == hash_request(profile) and record["device"] == offer["device"],
            "The offer is not the one prepared for this computer. Do not continue. Check with the owner.")
    require(test or offer["permission"] == "project_work", "This kit does not know this kind of offer. Ask the owner for a newer kit.")
    end = datetime.fromtimestamp(offer["until_ms"]/1000, timezone.utc)
    require(end > datetime.now(timezone.utc), "The offer has expired.")
    print()
    print("SETUP TEST. One made-up text task. No project files or tools." if test else
          "PROJECT WORK. Real tasks for one project, using the tools in its separate project environment.")
    print("Project      ", ascii(profile["project_id"]))
    print("Requested by ", ascii(profile["request_owner"]), "  Your worker", ascii(offer["worker"]))
    print("Model        ", ascii(profile["model"]))
    print("Ends         ", end.astimezone().strftime("%Y-%m-%d %H:%M %Z"))
    if test:
        require(profile["max_requests"] == 1 and re.fullmatch("[0-9a-f]{64}", profile["text"]["input_sha256"]),
                "This setup test is not limited to one task.")
        verify_proof(profile["text"]["preflight"])
        billing = BILLING[profile["text"]["preflight"]["billing"]]
        show_task(base, profile["text"]["input_sha256"])
    else:
        billing = offer.get("billing")
        billing = BILLING.get(billing, billing)
        print("Tools        ", ", ".join(map(ascii, profile["required"])) or "the project environment's ordinary tools")
        print("Tasks        ", limit(profile, "max_requests", "in total") + ", under this one approval")
    print("Time per task", limit(profile, "max_seconds", "seconds"))
    print("Usage        ", BILLING_TEXT.get(billing, ascii(billing)))
    if not test:
        print("Tasks arrive without asking again until the end time. Pause or withdraw at any time from Start.")
    word = "ALLOW ONE" if test else "ALLOW PROJECT"
    reply = input(f"If this is what you agreed, type {word}. To see every field, type DETAILS. Enter cancels. ").strip()
    if reply == "DETAILS":
        print(json.dumps(offer, indent=2, ensure_ascii=True))
        reply = input(f"Type {word} to agree. Enter cancels. ").strip()
    return result["consent"] if reply == word else None


# Starting over keeps every record. It never deletes keys, journals or receipts.

def journal(base):
    """The worker's own record. Empty before any work."""
    from swarmarium.models import parse_strict_json_object
    path = base/"device"/"state"/"journal.json"
    return parse_strict_json_object(path.read_bytes().decode("utf8")) if path.is_file() else {}


def stage(base):
    return journal(base).get("stage")


def finished(base):
    """True when the saved offer cannot bring work any more."""
    profile = profile_of(base)
    return (profile is None or (base/"device"/"state"/"STOP").exists() or stage(base) == "closed"
            or profile["proof_until_ms"] <= time.time_ns()//1_000_000)


def start_over(base):
    """Set the old offer aside to make room for a new one. Returns False when declined. The registration stays."""
    from swarmarium.connect import set_aside
    require(not running(base), "Another Swarmarium window is open. Close it first.")
    if profile_of(base) is not None and not (base/"setup-request.json").exists():
        require(finished(base), "This offer is still active. Choose pause or withdraw first.")
    if stage(base) not in (None, "consenting", "waiting", "closed"):
        print("A task may have started and its outcome is not settled. Its record is kept. Settle it with the owner. Do not repeat it.")
    print("This makes room for a new offer. The old records move to the 'previous' folder. This does not change a registration.")
    if input("Type RESET to continue. Enter cancels. ").strip() != "RESET":
        return False
    kept = set_aside(base, ("device", "comparison.json", "local-port.json", "task.json", "pairing.json", "setup-request.json"))
    print("Done. Old records are in", kept)
    return True


def open_offer(app, python, base, who):
    """Ask for the workspace's offer to this registered device, and review it. Continues an interrupted request."""
    from swarmarium import connect
    saved = connect.pending(base)
    if saved and (connect.expired(saved) or saved.get("device") != who["device"]):
        if (base/"device").exists():
            print("The earlier offer was not finished in time.")
            if not start_over(base):
                return 1
        else:
            (base/"setup-request.json").unlink()
        saved = None
    if saved:
        print("Continuing the offer you opened earlier.")
    else:
        print("Checking Codex. This runs no task.", flush=True)
        saved = connect.begin(app, base, connect.check(app, python, who["usage"]), who["device"])

    def pair_command(profile):
        cmd = command(python, base, "pair", profile) + ["--billing", who["usage"]]
        if profile.get("text") is None:
            print("The owner offers ordinary project work. It runs only in the separate project environment prepared on this computer.")
            answer = input("Path of that environment's private settings file. Enter stops here. ").strip().strip("'\"")
            if not answer or not Path(answer).is_file():
                raise connect.Paused("Project work needs that settings file. Nothing was accepted.")
            cmd += ["--runtime", str(Path(answer).resolve())]
        return cmd

    try:
        with connect.transport(base, resume=(base/"device").exists()) as endpoint:
            connect.connect(app, pair_command, base, saved, endpoint, who["key"])
            return work(app, python, base, "review")
    except connect.NoOffer:
        if not (base/"device").exists():
            (base/"setup-request.json").unlink()
        print("There is no offer for this computer right now. Nothing was started. Your registration stays as it is.")
        return 0
    except connect.Paused as exc:
        raise SystemExit(f"Paused. {exc} Your request is saved.") from None
    except connect.StartOver as exc:
        print("This offer cannot continue.", exc)
        if start_over(base):
            print("Choose work again when the owner has a new offer ready.")
        return 1


def project_record(base):
    record = journal(base)
    print("State", ascii(record.get("stage", "no work yet")))
    for item in record.get("completed", []):
        print("Submitted", ascii(item["work_order_id"]), "revision", item["revision"], "SHA-256", item["artifact_sha256"])
    return 0


def work(app, python, base, action):
    """Run one worker command. The local connection must already be open."""
    profile = profile_of(base)
    cmd = lambda name: command(python, base, name, profile)
    if action == "receipt":
        print("Local record only. The owner reviews and accepts results separately.", flush=True)
        if profile.get("text") is None:
            return project_record(base)
        return subprocess.call(cmd("receipt"), cwd=app, stdin=subprocess.DEVNULL)
    if action == "review":
        from swarmarium import connect
        from swarmarium.enrollment_cli import read_private_json
        record = read_private_json(base/"comparison.json")
        offered = connect.local(app, cmd("inspect"))
        digest = decide(base, offered, record)
        if not digest:
            print("Nothing accepted. You can choose work again until the offer ends.")
            return 0
        args = cmd("wait") + ["--consent", digest]
        if profile.get("text") is None:
            args += ["--until-ms", str(offered["offer"]["until_ms"])]
    elif action == "resume":
        print("This continues the window you already approved. If a task may have started, it is not sent again.")
        if input("Type RESUME to continue. Enter cancels. ").strip() != "RESUME":
            return 0
        args = cmd("resume")
    else:
        args = cmd(action)
    if action in ("review", "resume"):
        print("Keep this window open. 'idle' means waiting for work. To stop, open Start again and choose pause or withdraw.", flush=True)
    return subprocess.call(args, cwd=app, stdin=subprocess.DEVNULL)


def stop(app, python, base, action):
    """Stop approved work on this computer first, then tell the owner's side."""
    import errno
    from swarmarium import connect
    from swarmarium.enrollment_cli import open_new_private_file, replace_private_file, require_private
    state = base/"device"/"state"
    require_private(state, directory=True)
    replace_private_file(state/"STOP", action.encode())
    print("Work stopped on this computer. Telling the owner's side.", flush=True)
    unconfirmed = "Work stopped on this computer. The owner's side has not confirmed it. Run status to tell it again."
    with ExitStack() as stack:
        if (base/"local-port.json").exists():
            end = time.monotonic() + 45  # Let the worker finish its current call and release the port.
            while True:
                try:
                    stack.enter_context(connect.transport(base, resume=True))
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EADDRINUSE, errno.EACCES) or time.monotonic() >= end:
                        raise SystemExit(unconfirmed + " Close any other Swarmarium window first.") from None
                    time.sleep(.4)
        require(work(app, python, base, action) == 0, unconfirmed)
    if not (state/"STOPPED").exists():
        open_new_private_file(state/"STOPPED").close()
    print("The owner's side confirmed the stop. Work that was already sent cannot be undone.")
    return 0


def stopping(base):
    """The stop of this offer that the owner's side has not confirmed yet, or None."""
    path = base/"device"/"state"/"STOP"
    if not path.exists() or (path.parent/"STOPPED").exists() or stage(base) == "closed" or profile_of(base) is None:
        return None
    return path.read_text("ascii") if profile_of(base)["proof_until_ms"] > time.time_ns()//1_000_000 else None


def register(app, python, base, action, *options):
    """The registration client, in the installed environment and this window."""
    sys.stdout.flush()
    result = subprocess.call([str(python), "-IB", "register.py", action, "--root", str(base), *options], cwd=app)
    if result == 130:
        raise KeyboardInterrupt
    return result


def credential(app, python, base):
    from swarmarium import connect
    return connect.local(app, [str(python), "-IB", "register.py", "credential", "--root", str(base)])


def leave(app, python, base, action):
    """Pause or withdraw. It counts on this computer at once. Approved work ends first, then the registration."""
    from swarmarium import connect
    registered = (base/"registration").exists()
    if registered:
        connect.want(base, action)
    approved = (base/"device").exists() and not (base/"setup-request.json").exists() and not finished(base)
    if not (registered or approved or stopping(base)):
        print("This computer is not registered and accepts no work.")
        return 0
    problem = None
    if approved or stopping(base):
        try:
            stop(app, python, base, action)
        except SystemExit as exc:  # The registration still ends below. Status tries this part again.
            problem = exc.code
    result = register(app, python, base, action) if registered else 0
    if problem:
        print(problem)
    return 1 if problem else result


def contribute(app, python, base):
    """Review or continue a separate work offer."""
    from swarmarium import connect
    require(connect.interactive(), "A work offer can only be reviewed in a terminal window on this computer. Open Start there and choose work.")
    require(not running(base), "Work is already open in another window. Continue there.")
    paired = (base/"device").exists() and not (base/"setup-request.json").exists()
    who = None
    if (base/"registration").exists() or not paired:
        if register(app, python, base, "status"):
            return 1
        who = credential(app, python, base)
    if paired and finished(base):
        print("The last offer has ended. Choose receipt to see its record.")
        if not start_over(base):
            return 0
        paired = False
    if not paired:
        require(who, "This computer is not registered. Run setup to register it.")
        return open_offer(app, python, base, who)
    state = base/"device"/"state"
    agreed = any((state/name).exists() for name in ("consent.json", "text-consent.json", "journal.json"))
    action = "resume" if agreed else "review"
    if not (base/"local-port.json").exists():
        return work(app, python, base, action)
    with connect.transport(base, resume=True):
        return work(app, python, base, action)


def guide(app, python, base, action, *options):
    from swarmarium import connect
    if action is None and (base/"registration"/"answer.json").exists():
        result = register(app, python, base, "status")
        if not connect.interactive() or not (base/"registration").exists():
            return result
        action = input(f"Choose {', '.join(CHOICES[:-1])} or {CHOICES[-1]}. Enter exits. ").strip().lower()
        if not action:
            return result
        require(action in CHOICES, "That is not one of the choices.")
    if action in (None, "setup"):
        return register(app, python, base, "setup", *options)
    if action == "status" and (connect.wanted(base) or stopping(base)):
        # Not confirmed last time. The registration may already have ended with an earlier withdrawal.
        action = connect.wanted(base) or ("status" if (base/"registration").exists() else stopping(base))
        if action == "status":
            stop(app, python, base, stopping(base))
    if action in ("pause", "withdraw"):
        return leave(app, python, base, action)
    if action in ("status", "resume"):
        return register(app, python, base, action)
    if action == "work":
        return contribute(app, python, base)
    if action == "reset":
        start_over(base)
        return 0
    require(profile_of(base) is not None, "There is no work record on this computer.")
    return work(app, python, base, "receipt")


CHOICES = ("work", "pause", "resume", "withdraw", "receipt", "reset")


def load_runtime():
    """Import only this kit's verified package, whatever else is in the folder or the Python installation."""
    spec = importlib.util.spec_from_file_location("swarmarium", ROOT/"swarmarium"/"__init__.py",
                                                  submodule_search_locations=[str(ROOT/"swarmarium")])
    sys.modules["swarmarium"] = module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def quoted(place, target):
    """A folder as one word of a printed command."""
    if target == "darwin":
        return shlex.quote(place)
    return '"' + place + "\\" * place.endswith("\\") + '"'  # The last backslash would escape the quote.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=["setup", "status", *CHOICES, "verify"],
                        help="Without one, Start guides you through setup, or shows the choices of a registered computer.")
    parser.add_argument("--agree", choices=USAGE, help="With setup: agree to the facts it showed, with this usage choice.")
    parser.add_argument("--parent", type=Path, help="Another private folder on this computer for keys and records. Use the same one each time.")
    args = parser.parse_args(argv)
    if args.agree and args.action != "setup":
        parser.error("--agree belongs to setup")
    require(PACKAGE and sys.flags.isolated and sys.dont_write_bytecode, "Open Start, or run this file with -IB.")
    target, pins = PACKAGE
    verify(ROOT, pins)
    platform_check(target, pins)
    if args.action == "verify":
        print("Verified the platform, Python and kit files. Nothing was installed or connected.")
        return 0
    load_runtime()
    base = destination(args.parent)
    used = current(base) if base.exists() else None
    guided = args.action == "setup" or (args.action is None and not (base/"registration"/"answer.json").exists())
    if guided:
        print("Step 1 of 5: Installer verified", flush=True)
    elif args.action not in (None, "work"):
        require(used, "This computer is not registered. Run setup to register it.")
    # Status and stopping should not wait for an update, unless this is the first kit that registers.
    keep = (used and args.action not in (None, "setup", "work") and sealed(used[0])
            and (used[1] >= 7 or args.action not in ("status", "resume")))
    folder = used[0] if keep else install(base, pins)
    options = []
    if guided:
        print("Step 2 of 5: Installed", flush=True)
        start = "sh Start.command" if target == "darwin" else ".\\Start.cmd"
        if args.parent:
            start += " --parent " + quoted(str(args.parent.resolve()), target)
        options = ["--start", start, *(["--agree", args.agree] if args.agree else [])]
    return guide(folder/"kit", python_in(folder), base, args.action, *options)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # A pipe gets the same bytes on every system, line by line.
        stream.reconfigure(encoding="utf-8", line_buffering=True)
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Interrupted. Your files are kept. Open Start again to continue.") from None
    except Exception as exc:
        safe = str(exc) if type(exc).__name__ in ("EnrollmentFileError", "Paused", "StartOver") else type(exc).__name__
        raise SystemExit(f"Stopped ({safe}). Your files are kept. Open Start again, or tell the owner this message.") from None
