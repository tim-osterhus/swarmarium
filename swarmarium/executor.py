"""Owner-local execution of one admitted, digest-pinned byte calculation."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .client import SwarmariumAPIError, SwarmariumClient
from .enrollment_cli import (
    EnrollmentFileError, make_private_directory, open_new_private_file, require_private,
)
from .models import ConflictError, ValidationError, hash_request, validate_actor_id, validate_sha256
from .workspace import MAX_BYTES


def _uncertain() -> ConflictError:
    return ConflictError("EXECUTION_UNCERTAIN", "Reconcile the existing operation before attempting execution")


def _database(directory: Path) -> Path:
    if not directory.exists():
        try:
            make_private_directory(directory)
        except EnrollmentFileError:
            pass  # Another process may have created it.
    require_private(directory, directory=True)
    database = directory / "operations.sqlite3"
    if not database.exists():
        try:
            with open_new_private_file(database):
                pass
        except EnrollmentFileError:
            pass
    require_private(database)
    return database


def _read_input(path: Path, digest: str) -> bytes:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValidationError("EXECUTION_INPUT_INVALID", "Select a regular local input file")
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValidationError("EXECUTION_INPUT_INVALID", "Input changed before it was read")
            data = stream.read(MAX_BYTES + 1)
    except OSError:
        raise ValidationError("EXECUTION_INPUT_INVALID", "Could not read the local input file") from None
    if len(data) > MAX_BYTES:
        raise ValidationError("EXECUTION_INPUT_INVALID", "Input exceeds the 512 KiB checkpoint limit")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValidationError("EXECUTION_INPUT_MISMATCH", "Local input digest does not match the checkpoint")
    return data


def _calculate(data: bytes, digest: str) -> dict:
    return {"sha256": digest, "size_bytes": len(data), "newline_count": data.count(b"\n")}


def _recover(row: tuple | None, binding: str, operation_id: str, digest: str) -> dict:
    if row is None:
        raise _uncertain()
    previous_binding, raw_result = row
    if previous_binding != binding:
        raise ConflictError("OPERATION_CONFLICT", "Operation receipt belongs to different execution inputs")
    if not isinstance(raw_result, str):
        raise _uncertain()
    result = json.loads(raw_result)
    if not isinstance(result, dict) or set(result) != {"sha256", "size_bytes", "newline_count"}:
        raise _uncertain()
    size, newlines = result["size_bytes"], result["newline_count"]
    if result["sha256"] != digest or type(size) is not int or type(newlines) is not int:
        raise _uncertain()
    if not 0 <= newlines <= size <= MAX_BYTES:
        raise _uncertain()
    return _outcome(operation_id, result, replayed=True)


def _outcome(operation_id: str, result: dict, *, replayed: bool) -> dict:
    return {"operation_id": operation_id, "state": "completed", "result": result, "actual": 1, "replayed": replayed}


def execute(
    client: SwarmariumClient, request: dict, input_path: Path, expected_sha256: str, receipt_dir: Path,
) -> dict:
    """Run only with a fresh permit, or recover the same terminal receipt without running again.

    An owner supplies a private receipt directory for this project. A pending row
    consumes the local attempt before the HTTP call, so interruptions require
    reconciliation even if the authority did not receive the request.
    """
    request = dict(request)
    digest = validate_sha256(expected_sha256, "input_sha256")
    if request.get("input_sha256", digest) != digest:
        raise ValidationError("EXECUTION_INPUT_MISMATCH", "Reservation digest does not match the checkpoint")
    request["input_sha256"] = digest
    operation_id = request.get("operation_id")
    if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", operation_id):
        raise ValidationError("VALIDATION_ERROR", "Invalid budget operation ID")
    if request.get("unit") != "requests" or type(request.get("amount")) is not int or request["amount"] != 1:
        raise ValidationError("VALIDATION_ERROR", "Execution requires one synthetic request unit")

    actor_id = validate_actor_id(client.me().get("actor_id"))
    binding = hash_request({"harness": "byte-count-v1", "actor_id": actor_id, "reservation": request})
    database = _database(receipt_dir)
    try:
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("PRAGMA synchronous = EXTRA")
            conn.execute("""CREATE TABLE IF NOT EXISTS execution_receipts (
                operation_id TEXT PRIMARY KEY, binding TEXT NOT NULL, result TEXT)""")

            def receipt() -> tuple | None:
                return conn.execute(
                    "SELECT binding, result FROM execution_receipts WHERE operation_id=?", (operation_id,),
                ).fetchone()

            if (row := receipt()) is not None:
                return _recover(row, binding, operation_id, digest)
            data = _read_input(input_path, digest)
            with conn:
                pending = conn.execute(
                    "INSERT OR IGNORE INTO execution_receipts VALUES (?, ?, NULL)", (operation_id, binding),
                )
            if pending.rowcount != 1:
                return _recover(receipt(), binding, operation_id, digest)

            try:
                permit = client.reserve_budget(request)
            except SwarmariumAPIError as exc:
                if exc.code == "INVALID_RESPONSE" or exc.status_code == 408 or not 400 <= exc.status_code < 500:
                    raise _uncertain() from None
                raise SwarmariumAPIError(exc.status_code, exc.code, "Budget reservation denied") from None
            except (OSError, UnicodeError):
                raise _uncertain() from None
            if (not isinstance(permit, dict) or permit.get("replayed") is not False
                    or permit.get("unit") != "requests" or permit.get("state") != "held"
                    or permit.get("actor_id") != actor_id or type(permit.get("expires_at_ms")) is not int
                    or permit["expires_at_ms"] <= time.time_ns() // 1_000_000):
                raise _uncertain()

            result = _calculate(data, digest)
            with conn:
                completed = conn.execute(
                    "UPDATE execution_receipts SET result=? WHERE operation_id=? AND binding=? AND result IS NULL",
                    (json.dumps(result), operation_id, binding),
                )
                if completed.rowcount != 1:
                    raise _uncertain()
            return _outcome(operation_id, result, replayed=False)
    except (sqlite3.Error, json.JSONDecodeError):
        raise _uncertain() from None
