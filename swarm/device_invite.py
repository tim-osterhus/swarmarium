"""More computers for a contributor who was already invited with `swarm share`.

`swarm share-device` makes another folder like that first one, for `swarm accept` or for
pairing. It has a worker and a share of its own, so the owner can end one computer with
`swarm withdraw-device` and leave the others at work. A worker sees only its own work.

The hub lets a contributor's devices in only on that contributor's own authority. So the
first folder's participant-token enrolls the worker here, and the new folder has a copy of it.
That token speaks for the person on every one of their computers, and ending one computer does
not end it. Whatever hands these folders out to other computers must keep each to its own share.

Only the project's owner can run either command. Both need the hub's own files.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from . import sharing
from .harness import UnsafeInput, check_input_names
from .hub import Hub
from .protocol import Conflict, Denied, SwarmError, Terms, check_id, new_id
from .sharing import SharingError

FIRST = "first"  # the computer that `swarm share` invited
# Without a dot, so that everything before the last one in an actor's id is the principal, as
# in the "NAME.worker" of `swarm share`. In one case, because some file systems ignore it.
_DEVICE = re.compile(r"[a-z0-9][a-z0-9_-]*")


def device_actor(principal: str, device: str) -> str:
    check_id(principal, "principal")
    if not _DEVICE.fullmatch(device):
        raise SharingError("name the device with lowercase letters, digits, - or _, beginning with"
                           " a letter or digit")
    return check_id(f"{principal}.worker" if device == FIRST else f"{principal}.device-{device}",
                    "the principal and device together")


def invite_device(root: Path, principal: str, device: str, first: Path | None = None,
                  folder: Path | None = None) -> dict[str, Any]:
    """Offer `principal` a share for one more computer. Nothing is shared until they accept.
    Repeating it finishes what was cut short, or offers a new share after a withdrawal."""
    root = Path(root).resolve()
    actor = device_actor(principal, device)
    if device == FIRST:
        raise SharingError(f"{FIRST} is the computer invited by swarm share; choose another name")
    if folder is None:
        try:
            check_input_names([actor])
        except UnsafeInput:
            raise SharingError("that name cannot be a folder here; choose one with --folder"
                               ) from None
        folder = root / "shared" / actor
    folder = Path(folder).resolve()
    first, given = _invitation(root, principal, first or root / "shared" / principal)
    if given["actor"] != device_actor(principal, FIRST):
        raise SharingError(f"the invitation in {first} is not the one made by swarm share")
    if sharing._within(folder, root / "hub") or sharing._overlap(folder, first):
        raise SharingError("keep the new folder apart from the hub's and from the first invitation")

    with sharing._authority(root) as (hub, owner):
        participant = _token(first, "participant-token")
        person = _known(hub, participant, first)
        if person.principal != principal or "participant" not in person.roles:
            raise SharingError(f"the participant-token in {first} is not that of {principal}")
        # Never more than the first invitation has.
        offer = {**given, "actor": actor, "share_id": f"shared-{new_id()}"}
        made = sharing._make_folder(folder)
        try:
            if (folder / "offer.json").exists():
                _, known = _invitation(root, principal, folder)
                if known["actor"] != actor:
                    raise SharingError(f"another invitation is in {folder}")
                offer = known
            else:
                sharing._write_json(folder / "offer.json", offer)
            try:
                sharing._write_new(folder / "participant-token", participant)
            except FileExistsError:
                if _token(folder, "participant-token") != participant:
                    raise SharingError(f"another participant-token is in {folder}") from None
            worker = sharing._token(folder / "token")
            # The code comes from the token, so that a repeat makes the same request.
            hub.access(participant).enroll(actor, principal, ["worker"], sharing._code(worker))
        except SwarmError as error:  # refused, so this token is of no use
            if made:
                shutil.rmtree(folder, ignore_errors=True)
            if isinstance(error, Conflict) and error.code in ("different_request", "id_taken"):
                raise SharingError(f"{device} is already a device of {principal}, with a token"
                                   " that is kept somewhere else") from None
            raise
        hub.join(sharing._code(worker), worker)
        shares = [share for share in owner.shares() if share.worker == actor]
        if any(share.share_id == offer["share_id"] and share.withdrawn_by for share in shares):
            offer = {**offer, "share_id": f"shared-{new_id()}"}  # that one has ended for good
            sharing._write_json(folder / "offer.json", offer, replace_it=True)
        if any(share.share_id != offer["share_id"] and not share.withdrawn_by for share in shares):
            raise SharingError(f"{device} already has another open share; withdraw it first")
        owner.offer_share(offer["share_id"], actor,
                          Terms(capabilities=tuple(offer["capabilities"])))
    return {**offer, "folder": folder}


def end_device(root: Path, principal: str, device: str | None = None,
               folder: Path | None = None) -> list[str]:
    """The operator's own end of every share of one computer, named by `device` or by its
    invitation `folder`. Needs no running service, and is safe to repeat."""
    root = Path(root).resolve()
    sharing._project(root)
    if (device is None) == (folder is None):
        raise SharingError("name either the device or its folder")
    if folder is None:
        actor = device_actor(principal, device)
    else:
        folder, offer = _invitation(root, principal, folder)
        actor = offer["actor"]
    with sharing._authority(root) as (hub, owner):
        # Others can write in the folder, so its word alone does not choose whose work ends.
        if folder is not None:
            known = _known(hub, _token(folder, "token"), folder)
            if (known.actor_id, known.principal) != (actor, principal):
                raise SharingError(f"the token in {folder} is not that of its offer.json;"
                                   " use --device")
        shares = [share for share in owner.shares() if share.worker == actor]
        if not shares:
            raise SharingError(f"{principal} has no such device here")
        live = [share.share_id for share in shares if share.withdrawn_by is None]
        for share_id in live:
            owner.withdraw(share_id)
    return live


def _invitation(root: Path, principal: str, folder: Path) -> tuple[Path, dict[str, Any]]:
    """The offer in `folder`, if it is one of this project to this principal."""
    folder, offer = sharing._offer(folder)
    if (offer["project"], offer["principal"], offer["endpoint"]) != (
            sharing._project(root), principal, str(root / "hub/port")):
        raise SharingError(f"the invitation in {folder} is for another project or person")
    return folder, offer


def _token(folder: Path, name: str) -> str:
    try:
        return (folder / name).read_text("ascii").strip()
    except (FileNotFoundError, UnicodeDecodeError):
        raise SharingError(f"no usable {name} is in {folder}") from None


def _known(hub: Hub, token: str, folder: Path) -> Any:
    try:
        return hub.access(token).me()
    except Denied:
        raise SharingError(f"the hub does not know the tokens in {folder}; if that invitation was"
                           " cut short, repeat the command that made it") from None


# --- command line ---


def _share_device(args: argparse.Namespace) -> None:
    made = invite_device(args.root, args.principal, args.device, args.invite, args.folder)
    print(f"{args.principal} may now also work for {made['project']} on {args.device}, once they"
          f" accept there.\nThe folder for that computer, with its tokens: {made['folder']}\n"
          f"Only {args.principal} should be able to open it. End this computer alone with:\n"
          f'  swarm withdraw-device "{args.root}" --principal {args.principal}'
          f" --device {args.device}")


def _withdraw_device(args: argparse.Namespace) -> None:
    ended = end_device(args.root, args.principal, args.device, args.folder)
    name = args.device or args.folder
    print(f"The hub now refuses work by {args.principal} on {name}. Their other computers are not"
          " affected." if ended else f"{args.principal} had no open share on {name}.")


def add_commands(subparsers: Any) -> None:
    """Add `share-device` and `withdraw-device`, in the way of `sharing.add_commands`."""

    def add(name: str, run: Any, text: str, more: str) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(name, help=text, description=f"{text[0].upper()}{text[1:]}."
                                       f" {more}")
        parser.set_defaults(func=sharing._command(run))
        parser.add_argument("root", type=Path, metavar="ROOT", help="your project's folder")
        parser.add_argument("--principal", required=True, metavar="NAME", help="the other person")
        return parser

    parser = add("share-device", _share_device, "invite one more computer of a contributor",
                 "Makes another folder like that of swarm share, which has to come first, with a"
                 " worker and a share of its own. Nothing is shared before they accept it.")
    parser.add_argument("--device", required=True, metavar="NAME",
                        help="your name for that computer, such as laptop")
    parser.add_argument("--invite", type=Path, metavar="FOLDER",
                        help="the folder made by swarm share, ROOT/shared/NAME if left out")
    parser.add_argument("--folder", type=Path, metavar="FOLDER",
                        help="where to make the new one, in ROOT/shared if left out")

    parser = add("withdraw-device", _withdraw_device, "end the share of one contributor's computer",
                 "The contributor's other computers stay at work. To end them all, use swarm"
                 " withdraw ROOT --principal NAME.")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--device", metavar="NAME",
                       help=f"its name, or {FIRST} for the one invited by swarm share")
    which.add_argument("--folder", type=Path, metavar="FOLDER", help="its invitation folder")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a folder's name may not fit a redirected one
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="python -m swarm.device_invite")
    add_commands(parser.add_subparsers(metavar="COMMAND", required=True))
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
