"""What setup.py and registration.py share, and the separate work offer of a registered computer.

An offer request is saved before it is first sent. After a restart the same request continues, and
the workspace gives the same answers to it. See enroll.py for the other side. No work consent here.
"""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time

from . import participant_link as link
from .enrollment_cli import make_private_directory, open_new_private_file, read_private_json, replace_private_file, require_private
from .models import canonical_json, hash_request, parse_strict_json_object

WINDOW_MS = 20 * 60 * 1000  # The owner's work invitation lasts 20 minutes.
REQUEST, RESULT, COMPARISON, PORT, TASK = (
    "setup-request.json", "pairing.json", "comparison.json", "local-port.json", "task.json")
REGISTRATION, WANTED = "registration", "wanted"
INCLUDED, CREDITS = "included-only", "existing-credits"
# How the worker's own check names the same two choices.
BILLING = {"included-only": INCLUDED, "ordinary-usage-with-existing-credit-consent": CREDITS}
BILLING_TEXT = {
    INCLUDED: "Only usage included in your plan. Work stops when it runs out.",
    CREDITS: "Included usage first, then credits you already have. Nothing is ever bought or topped up.",
}


class Paused(Exception):
    """Safe to print. The saved request is still good. Opening Start again continues it."""


class StartOver(Exception):
    """Safe to print. This request cannot continue."""


class NoOffer(Exception):
    """The workspace has no open offer for this computer."""


def now():
    return time.time_ns() // 1_000_000


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def save(path, data):
    replace_private_file(path, canonical_json(data).encode())


def plain(text):
    """Workspace text as it is, unless it holds characters that a terminal would hide or act on."""
    return text if text.isprintable() else text.encode("unicode_escape").decode()


def day(ms):
    return datetime.fromtimestamp(ms / 1000).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def set_aside(base, names):
    """Move finished records to the 'previous' folder. Nothing is deleted."""
    kept = base / "previous"
    if not kept.exists():
        make_private_directory(kept)
    kept = kept / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    make_private_directory(kept)
    for name in names:
        if (base / name).exists():
            os.replace(base / name, kept / name)
    return kept


def want(base, action):
    """A pause or withdrawal counts here at once, and until the workspace has confirmed it. Withdrawing is final."""
    folder = base / REGISTRATION
    if wanted(base) != "withdraw" and (action == "withdraw" or (folder / "answer.json").exists()):
        replace_private_file(folder / WANTED, action.encode())


def wanted(base):
    path = base / REGISTRATION / WANTED
    if not path.exists():
        return None
    require_private(path)
    return path.read_text("ascii")


# The Codex check

def local(app, cmd):
    """One local command of this kit that answers in JSON."""
    response = subprocess.run(cmd, cwd=app, stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
    result = parse_strict_json_object(response.stdout.decode("utf8"))
    if response.returncode or result.get("state") == "held":
        raise SystemExit(f"On hold. {result.get('message') or 'Ask the owner before continuing.'} ({result.get('reason')})")
    return result


def verify_proof(proof):
    if not (isinstance(proof, dict) and proof.get("harness") == "isolated-text-v1" and proof.get("tools") == []
            and type(proof.get("turns")) is int and proof["turns"] == 0 and proof.get("billing") in BILLING
            and proof.get("model") and proof.get("effort")):
        raise SystemExit("Stopped. The Codex check did not confirm an isolated, unused session.")


def check(app, python, usage):
    """Codex is compatible and signed in. This runs no task and changes no setting."""
    result = local(app, [str(python), "-IB", "provision.py", "check", "--billing", usage])
    if result.get("state") != "ready" or result.get("turns") != 0:
        raise SystemExit("Stopped. Codex compatibility could not be checked.")
    verify_proof(result.get("proof"))
    if BILLING[result["proof"]["billing"]] != usage:
        raise SystemExit("Stopped. The check used a different usage choice. Nothing was sent.")
    return result["proof"]


# The work offer

def pending(dest):
    """The unfinished offer request on this computer, or None."""
    return read_private_json(dest / REQUEST) if (dest / REQUEST).exists() else None


def expired(request):
    return now() >= request["at_ms"] + WINDOW_MS


def exchange(op, nonce, **extra):
    status, data = link.fetch("/setup", canonical_json(dict(action=op, device_request=nonce, **extra)).encode(),
                              "application/json")
    if status != 200:
        raise link.Refused(status)
    return json.loads(data)


def ask(request, op, **extra):
    """Every step is repeatable, so a lost answer is simply asked for again."""
    lost = False
    while not expired(request):
        try:
            result = exchange(op, request["nonce"], **extra)
            if result.get("state") != "pending":
                return result
            lost = False
        except link.Disconnected:
            if not lost:
                print("No connection to the workspace. Trying again. If your browser asks, sign in there.", flush=True)
            lost = True
        except link.Refused:
            raise Paused("The workspace stopped this offer. Check with the owner, then choose work again.") from None
        time.sleep(4)
    raise StartOver("The offer was not finished in time.")


@contextmanager
def transport(dest, resume=False):
    port = read_private_json(dest / PORT)["port"] if resume else 0
    if type(port) is not int or not (1024 <= port <= 65535 if resume else port == 0):
        raise StartOver("The saved local connection is not usable.")
    with link.server(port, 1048576) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(http.server_port)
        finally:
            http.shutdown()
            thread.join(2)


def begin(app, dest, proof, device):
    """Save the request before anything is sent. The device key stays out of it."""
    request = dict(nonce=secrets.token_hex(32), proof=proof, at_ms=now(), device=device,
                   kit=hashlib.sha256((app / "setup.py").read_bytes()).hexdigest())
    save(dest / REQUEST, request)
    return request


def _result(dest):
    """The finished local pairing, or None. The child writes the file itself, so it outlives this guide."""
    path = dest / RESULT
    if not path.exists():
        return None
    require_private(path)
    try:
        packet = parse_strict_json_object(path.read_bytes().decode("utf8"))
    except ValueError:
        return None
    if packet.get("state") != "pending" or hash_request(packet["pairing"]) != packet["confirmation"]:
        return packet if packet.get("state") == "held" else None
    return packet


def _pair(app, cmd, dest, request, url):
    envelope = ask(request, "ready")
    if envelope.get("state") != "pair":
        raise StartOver("The workspace sent an unexpected answer.")
    envelope = envelope["envelope"]
    task, profile = envelope.pop("task", None), envelope["profile"]
    text = profile.get("text")
    if text is not None and (text["preflight"] != request["proof"] or profile["max_requests"] != 1 or profile["required"]):
        raise StartOver("The offer does not match the check from this computer.")
    if task is not None:
        if text is None or hash_request(task) != text["input_sha256"]:
            raise StartOver("The task text is not the one in the offer.")
        save(dest / TASK, task)
    save(dest / PORT, dict(port=int(url.rsplit(":", 1)[1])))
    (dest / RESULT).unlink(missing_ok=True)
    with open_new_private_file(dest / RESULT) as out:
        subprocess.run(cmd(profile) + ["--url", url], cwd=app, input=canonical_json(envelope).encode(),
                       stdout=out, stderr=subprocess.DEVNULL, timeout=180)


def connect(app, cmd, dest, request, url, key):
    """Continue the saved request to a prepared offer. `cmd(profile)` is the local pairing command.

    The registered device's own key proves who asks, so there is nothing for people to compare."""
    try:
        sent = ask(request, "request", proof=request["proof"], kit=request["kit"], device=request["device"], key=key)
    except Paused:
        if request.get("accepted"):
            raise
        raise NoOffer from None
    if sent.get("state") != "requested":
        raise StartOver("The workspace sent an unexpected answer.")
    if not request.get("accepted"):
        request["accepted"] = True
        save(dest / REQUEST, request)
    if not (dest / "device").exists():
        print("Waiting for the workspace to prepare the offer. Keep this window open.", flush=True)
        _pair(app, cmd, dest, request, url)
    packet = _result(dest)
    if packet is None or packet["state"] != "pending":
        # The one-use invitation may be spent. Never guess, and never pair twice.
        reason = packet.get("reason") if packet else None
        raise StartOver("The offer stopped before it finished on this computer." + (f" ({reason})" if reason else ""))
    pair = packet["pairing"]
    comparison = dict(fingerprint=pair["fingerprint"], confirmation=packet["confirmation"],
                      profile=pair["peer_binding"]["profile_sha256"], device=pair["device_id"])
    save(dest / COMPARISON, comparison)
    if ask(request, "compare", packet=packet).get("state") != "compare":
        raise StartOver("The workspace sent an unexpected answer.")
    answer = ask(request, "status")
    if answer.get("state") != "approved" or answer.get("confirmation") != comparison["confirmation"]:
        raise StartOver("The workspace approved something else.")
    # Prepared. The one-time request has no further use.
    (dest / REQUEST).unlink()
    (dest / RESULT).unlink()
