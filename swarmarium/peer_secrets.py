"""Authenticated local storage. Keep wrapping keys out of portable identity directories."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .enrollment_cli import (
    EnrollmentFileError, make_private_directory, open_new_private_file, require_private, write_durable,
)

PREFIX = "swarmarium-v1:"


def _library():
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        raise EnrollmentFileError("Install the swarmarium[peer] extra for protected credentials") from None
    return Fernet, InvalidToken


def create_keys(directory: Path) -> None:
    fernet, _ = _library()
    make_private_directory(directory)
    for role in ("device", "worker"):
        with open_new_private_file(directory / (role + ".wrap")) as stream:
            write_durable(stream, fernet.generate_key() + b"\n")


def _key(role: str) -> bytes:
    name = f"SWARMARIUM_{role.upper()}_WRAP_FILE"
    path = Path(os.environ.get(name, ""))
    if not path.is_absolute():
        raise EnrollmentFileError(f"Set {name} to the absolute path of the private wrapping key")
    require_private(path)
    try:
        key = path.read_bytes().strip()
        if len(key) == 44:
            return key
    except OSError:
        pass
    raise EnrollmentFileError("Cannot load private wrapping key")


def seal(role: str, token: str, authority: str) -> bytes:
    fernet, _ = _library()
    key = _key(role)
    if key == _key("worker" if role == "device" else "device"):
        raise EnrollmentFileError("Separate device and worker wrapping keys are required")
    try:
        wrapped = fernet(key).encrypt(json.dumps([role, authority, token]).encode("ascii"))
    except ValueError:
        raise EnrollmentFileError("Invalid wrapping key") from None
    return PREFIX.encode() + wrapped + b"\n"


def unseal(role: str, value: str, authority: str) -> str:
    if not value.startswith(PREFIX):
        # Existing grants still accept their original private token files.
        return value
    fernet, invalid = _library()
    try:
        raw = fernet(_key(role)).decrypt(value[len(PREFIX):].encode("ascii")).decode("ascii")
        stored_role, endpoint, secret = json.loads(raw)
        if stored_role == role and endpoint == authority.strip().rstrip("/") and isinstance(secret, str):
            return secret
    except (ValueError, TypeError, invalid):
        pass
    raise EnrollmentFileError("Cannot unlock the credential for this role")
