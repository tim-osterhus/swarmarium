"""Register this computer for one project. A registration is only a record. It never runs or accepts a task.

The person sees the facts and agrees before anything about them is sent. The key and the agreed record are saved before
the first send, and the workspace gives the same answer to the same record, so an interruption continues where it was.
"""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import sys
import time

from . import connect, participant_link as link, peer_secrets
from .auth import hash_token
from .connect import BILLING_TEXT, CREDITS, INCLUDED, REGISTRATION, WANTED, day, now, plain
from .enrollment_cli import (EnrollmentFileError, locked_device_key, make_private_directory, open_new_private_file,
                             read_private_json, require_private, write_durable)
from .models import canonical_json, hash_request
from .participant import _keys

APP = Path(__file__).resolve().parents[1]
SYSTEM = "windows" if sys.platform == "win32" else "macos"
KEYS, KEY, RECORD, ANSWER = "keys", "key", "record.json", "answer.json"
SHOWN = "shown-offer.json"  # The facts this computer last displayed.
UNREACHED = "The workspace could not be reached, or the sign-in did not finish."


class Stop(Exception):
    """Safe to print. Nothing was lost."""


class Changed(Exception):
    """The workspace offers something else than what was agreed."""


class Ended(Exception):
    """The workspace no longer knows this registration."""


# Files on this computer

def folder_of(root):
    return root/REGISTRATION


def save(root, record):
    """Key and record are complete and on disk before the folder gets its real name, and before anything is sent."""
    fresh = root/(REGISTRATION + ".new")
    if fresh.exists():
        shutil.rmtree(fresh)  # Interrupted before its name, so nothing was ever sent from it.
    make_private_directory(fresh)
    peer_secrets.create_keys(fresh/KEYS)
    _keys(fresh/KEYS)
    sealed = peer_secrets.seal("device", secrets.token_urlsafe(32), link.site())
    for name, data in ((KEY, sealed), (RECORD, canonical_json(record).encode())):
        with open_new_private_file(fresh/name) as stream:
            write_durable(stream, data)
    os.replace(fresh, folder_of(root))
    if os.name == "posix":
        parent = os.open(root, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def load(root):
    """(record, answer or None), or (None, None). An expired registration has ended on both sides."""
    folder = folder_of(root)
    if not folder.exists():
        return None, None
    require_private(folder, directory=True)
    record = read_private_json(folder/RECORD)
    if record["offer"]["expires"] <= now():
        connect.set_aside(root, [REGISTRATION])
        print("Your registration ended on", day(record["offer"]["expires"]) + ". Its record is in the 'previous' folder.")
        return None, None
    return record, read_private_json(folder/ANSWER) if (folder/ANSWER).exists() else None


def key_of(root):
    require_private(folder_of(root)/KEY)
    _keys(folder_of(root)/KEYS)
    return peer_secrets.unseal("device", (folder_of(root)/KEY).read_text("ascii").strip(), link.site())


def device_id(key):
    """The workspace names the device the same way, so a withdrawal works even when its first answer was lost."""
    return "device-" + hash_request(["registration", hash_token(key)])[:32]


# The workspace

def post(**message):
    status, data = link.fetch("/device", canonical_json(message).encode(), "application/json")
    answer = json.loads(data)
    if status == 200:
        return answer
    state = answer.get("state")
    if status in (401, 403):
        raise Stop(link.NOT_INVITED)
    if (status, state) == (409, "update"):
        raise Stop("This installer is out of date. Get the current one from the workspace and run setup there.")
    if (status, state) == (409, "changed"):
        raise Changed
    if status == 410:
        raise Ended
    if status == 404:
        raise Stop("The workspace is not registering computers right now. Ask the workspace owner.")
    raise Stop(f"The workspace did not accept this request ({status}). Ask the workspace owner.")


def patiently(stopped=lambda: False, **message):
    """Ask until the workspace answers. None when the person stopped it in another window."""
    lost = False
    while not stopped():
        try:
            return post(**message)
        except link.Disconnected:
            if not lost:
                print("No connection to the workspace. Trying again. You can also close this and run it later.", flush=True)
            lost = True
        time.sleep(4)


def sign_in():
    print("Signing in. If your browser opens, use the address that was invited.", flush=True)
    return link.sign_in()


# Setup

def device_name():
    name = ""
    if SYSTEM == "macos":  # The host name changes with the network. This one is the person's own.
        try:
            name = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=10).stdout.decode("utf8", "replace").strip()
        except (OSError, subprocess.SubprocessError):
            pass
    name = plain(name or platform.node().split(".")[0]).strip()
    return name or {"macos": "Mac", "windows": "Windows PC"}[SYSTEM]


def current_facts():
    kit = sha256((APP/"setup.py").read_bytes()).hexdigest()
    offer = patiently(action="offer", platform=SYSTEM, kit=kit).get("offer")
    if not (isinstance(offer, dict) and set(offer) == {"project", "title", "permission", "kit", "platform", "expires"}
            and offer["permission"] == "registration" and offer["kit"] == kit and offer["platform"] == SYSTEM
            and all(isinstance(offer[k], str) for k in ("project", "title")) and type(offer["expires"]) is int):
        raise Stop("The workspace sent an offer that this kit does not know. Get the current installer from the workspace.")
    if offer["expires"] <= now():
        raise Stop("Your access has ended. Ask the workspace owner.")
    return dict(offer=offer, device=dict(name=device_name(), platform=SYSTEM))


def named(offer):
    """The project itself, with the assignment's own title when that says more."""
    title, project = plain(offer["title"]), plain(offer["project"])
    return project if title.casefold() == project.casefold() else f"{project} ({title})"


def show(facts):
    offer, device = facts["offer"], facts["device"]
    print()
    print("Please decide about this registration.")
    print("  This computer ", device["name"], "(Mac)" if device["platform"] == "macos" else "(Windows)")
    print("  Project       ", named(offer))
    print("  Allows         Registration only. No task runs. Every task offer needs its own approval.")
    print("  Usage          Your choice for later work:")
    print(f"                 {INCLUDED}: {BILLING_TEXT[INCLUDED]}")
    print(f"                 {CREDITS}: {BILLING_TEXT[CREDITS]}")
    print("  Shares         This computer's name, your Codex version, and fingerprints of your Codex sign-in and settings.")
    print("  Ends          ", day(offer["expires"]) + ". You can pause or withdraw at any time.")
    print()


def decide(root, facts, agree, start):
    """The person's usage choice for facts this computer has displayed, or None."""
    path = root/SHOWN
    if agree:
        if path.exists() and read_private_json(path) == facts:
            return agree
        print("These facts were not shown on this computer before, or they changed. Nothing was agreed or sent.")
    show(facts)
    connect.save(path, facts)
    if connect.interactive() and not agree:
        print(f"Type 1 to agree with {INCLUDED}, or 2 to agree with {CREDITS}.")
        choice = {"1": INCLUDED, "2": CREDITS}.get(input("1, 2, or Enter to cancel: ").strip())
        if not choice:
            print("Not registered. Nothing about you or this computer was sent. Run setup again whenever you like.")
        return choice
    print("Not registered yet. Nothing about you or this computer was sent. This is the decision of the person who uses")
    print("this computer. After they decide, run one of these in the kit folder:")
    for usage in (INCLUDED, CREDITS):
        print(f"  {start} setup --agree {usage}")
    return None


def finish(root, record):
    """Send the saved record until the workspace has answered it. Repeats never make a second registration."""
    key = key_of(root)
    answer = patiently(lambda: connect.wanted(root), action="register", record=record, key=key)
    if answer is None:
        return
    device = device_id(key)
    if (answer.get("device") != device or answer.get("expires") != record["offer"]["expires"]
            or answer.get("state") not in ("available", "paused")
            or answer.get("confirmation") != hash_request([device, hash_token(key), record])):
        raise Stop("The workspace confirmed something else than what you agreed to. Ask the workspace owner.")
    connect.save(folder_of(root)/ANSWER, answer)


def setup(root, agree, start):
    if not sign_in():
        raise Stop("The sign-in did not finish. Check your connection, then run setup again. Nothing was lost.")
    print("Step 3 of 5: Signed in", flush=True)
    while True:
        record, answer = load(root)
        if answer or (record and connect.wanted(root)):
            if act(root, "status", signed_in=True):
                return 1
            record, answer = load(root)
            if record and answer["state"] == "available":
                if agree and agree != record["usage"]:
                    print("The usage choice did not change. To change it, withdraw and run setup again.")
                print("Ready. This computer is registered and available.")
            return 0
        if record:
            print("Continuing the registration you already agreed to, with", record["usage"] + ".")
            print("Step 4 of 5: You agreed")
            print("Step 5 of 5: Codex checked", flush=True)
        else:
            facts = current_facts()
            usage = decide(root, facts, agree, start)
            if not usage:
                return int(bool(agree))
            print("Step 4 of 5: You agreed", flush=True)
            agreed = now()
            proof = connect.check(APP, sys.executable, usage)
            print("Step 5 of 5: Codex checked", flush=True)
            record = dict(facts, usage=usage, proof=proof, agreed_ms=agreed)
            save(root, record)
            (root/SHOWN).unlink(missing_ok=True)  # Used once. A later registration shows its facts again.
        try:
            finish(root, record)
        except Changed:
            connect.set_aside(root, [REGISTRATION])
            print("The offer changed before this computer was registered, so nothing was registered. Please decide again.")
            agree = None
            continue
        if connect.wanted(root):  # Withdrawn in another window meanwhile.
            return act(root, "status", signed_in=True)
        state = load(root)[1]["state"]
        print("Ready. This computer is registered and available." if state == "available" else
              "This computer is registered and paused. Choose resume to make it available.")
        return 0


# After registration

def act(root, action, signed_in=False):
    """One step at the workspace. A pause or withdrawal already counts here and is sent again until it is confirmed."""
    record, answer = load(root)
    if not record:
        print("This computer is not registered. Run setup to register it.")
        return 0 if action == "withdraw" else 1
    if not answer and action != "withdraw" and connect.wanted(root) != "withdraw":
        print("The registration is not finished. Run setup to continue it, or withdraw to cancel it.")
        return 1
    if action in ("pause", "withdraw"):
        connect.want(root, action)
    wanted = connect.wanted(root)
    if wanted == "withdraw" and action == "resume":
        print("This computer was withdrawn, which is final. Run status to finish it, then setup to register again.")
        return 1
    if wanted and action != "resume":
        action = wanted
        print("Paused on this computer." if wanted == "pause" else "Withdrawn on this computer.", flush=True)
    key = key_of(root)
    try:
        if not (signed_in or sign_in()):
            raise link.Disconnected
        state = post(action=action, device=device_id(key), key=key)["state"]
    except link.Disconnected:
        print(UNREACHED, "Run status to tell it." if action in ("pause", "withdraw") else
              f"The last known state is {answer['state']}." if action == "status" else "Nothing changed. Try again.")
        return 1
    if state == "withdrawn":
        connect.set_aside(root, [REGISTRATION])
        print("The workspace confirmed it. This computer is no longer registered. Run setup if you want to register again.")
        return 0
    connect.save(folder_of(root)/ANSWER, dict(answer, state=state))
    (folder_of(root)/WANTED).unlink(missing_ok=True)
    print(f"This computer is registered and {state}.")
    print("  Project ", named(record["offer"]))
    print("  Usage   ", BILLING_TEXT[record["usage"]])
    print("  Ends    ", day(record["offer"]["expires"]))
    return 0


def credential(root):
    """For setup.py only, over a private pipe: who asks for a work offer."""
    if sys.stdout.isatty():
        raise Stop("This is an internal step. Choose work instead.")
    record, answer = load(root)
    if not answer or answer["state"] != "available" or connect.wanted(root):
        return dict(state="held", reason="registration", message="This computer is not registered and available.")
    key = key_of(root)
    return dict(state="ready", device=device_id(key), key=key, usage=record["usage"])


@contextmanager
def alone(root):
    """One window at a time works on the registration."""
    lock = root/"registration.lock"
    held = ExitStack()
    try:
        if not lock.exists():
            with open_new_private_file(lock) as stream:
                stream.write(b"0")
        held.enter_context(locked_device_key(lock))
    except EnrollmentFileError:
        raise Stop("Another Swarmarium window is working on this registration. Finish or close it first.") from None
    with held:
        yield


def run(args):
    root = args.root
    if not root.is_absolute() or root.resolve() != root:
        raise Stop("Run this through Start.")
    require_private(root, directory=True)
    with alone(root):
        if args.action == "credential":
            print(canonical_json(credential(root)))
            return 0
        help_text = link.missing()
        if help_text:
            if args.action in ("pause", "withdraw") and folder_of(root).exists():
                connect.want(root, args.action)
                print("Stopped on this computer. The workspace does not know yet.")
            raise Stop(help_text)
        try:
            return setup(root, args.agree, args.start) if args.action == "setup" else act(root, args.action)
        except Ended:
            leaving = connect.wanted(root) == "withdraw"
            connect.set_aside(root, [REGISTRATION])
            print("This computer is no longer registered." if leaving else "This registration has ended in the workspace.",
                  "Its record is in the 'previous' folder. You can run setup again.")
            return int(not leaving)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register this computer. Start runs this for you.")
    parser.add_argument("action", choices=["setup", "status", "pause", "resume", "withdraw", "credential"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--agree", choices=[INCLUDED, CREDITS])
    parser.add_argument("--start", default="Start")
    args = parser.parse_args(argv)
    if argv is None:
        # A pipe gets the same bytes on every system, line by line.
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    try:
        return run(args)
    except (Stop, EnrollmentFileError) as exc:
        if args.action == "credential":
            print(canonical_json(dict(state="held", reason="registration", message=str(exc))))
        else:
            print("Stopped.", exc)
    except EOFError:
        print("\nNot registered. Nothing was sent.")
    except KeyboardInterrupt:
        return 130  # setup.py says what is kept.
    except Exception as exc:
        print(f"Stopped ({type(exc).__name__}). Your files are kept. Run it again, or tell the workspace owner this message.")
    return 1
