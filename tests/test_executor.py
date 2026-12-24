"""Exercise the owner-side receipt and admission boundary without provider calls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from swarmarium import executor
from swarmarium.client import SwarmariumAPIError
from swarmarium.enrollment_cli import make_private_directory
from swarmarium.models import ConflictError, ValidationError


class Worker:
    def __init__(self, *, actor="worker", **permit):
        self.actor = actor
        self.permit = permit
        self.requests = []

    def me(self):
        return {"actor_id": self.actor}

    def reserve_budget(self, request):
        self.requests.append(request)
        return {
            "replayed": False, "unit": "requests", "state": "held", "actor_id": self.actor,
            "expires_at_ms": time.time_ns() // 1_000_000 + 30_000,
        } | self.permit


@pytest.fixture
def operation(tmp_path):
    path = tmp_path / "input.txt"
    data = b"alpha\n\nbeta"
    path.write_bytes(data)
    request = {
        "operation_id": "test-op", "work_order_id": "order", "expected_version": 2,
        "fence_token": 1, "pool": "shared", "reset_at_ms": 1, "unit": "requests",
        "model": "approved", "amount": 1,
    }
    return request, path, hashlib.sha256(data).hexdigest(), tmp_path / "receipts"


def _must_not_run(*args):
    pytest.fail("An existing or denied operation attempted execution")


def test_execution_uses_the_verified_bytes_after_admission(operation):
    request, path, digest, _ = operation

    class ReplaceDuringAdmission(Worker):
        def reserve_budget(self, request):
            path.write_bytes(b"Changed after input verification")
            return super().reserve_budget(request)

    client = ReplaceDuringAdmission()
    assert executor.execute(client, *operation) == {
        "operation_id": "test-op", "state": "completed", "actual": 1, "replayed": False,
        "result": {"sha256": digest, "size_bytes": 11, "newline_count": 2},
    }
    assert client.requests == [request | {"input_sha256": digest}]
    assert "input_sha256" not in request


def test_rejects_tampered_input_before_reserving(operation, monkeypatch):
    _, path, _, _ = operation
    path.write_bytes(b"tampered")
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    client = Worker()
    with pytest.raises(ValidationError) as error:
        executor.execute(client, *operation)
    assert error.value.code == "EXECUTION_INPUT_MISMATCH"
    assert client.requests == []


@pytest.mark.parametrize("change", [{"unit": "tokens"}, {"amount": True}, {"amount": 2}])
def test_rejects_other_units_and_amounts(operation, change):
    request, *args = operation
    client = Worker()
    with pytest.raises(ValidationError):
        executor.execute(client, request | change, *args)
    assert client.requests == []


@pytest.mark.parametrize("permit", [
    {"replayed": True}, {"replayed": 0}, {"state": "settled"}, {"unit": "tokens"},
    {"actor_id": None}, {"actor_id": "other"}, {"expires_at_ms": None},
    {"expires_at_ms": True}, {"expires_at_ms": 1},
])
def test_no_fresh_bound_permit_fails_closed(operation, monkeypatch, permit):
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    client = Worker(**permit)
    with pytest.raises(ConflictError) as error:
        executor.execute(client, *operation)
    assert error.value.code == "EXECUTION_UNCERTAIN"
    assert len(client.requests) == 1
    with pytest.raises(ConflictError, match="Reconcile"):
        executor.execute(client, *operation)
    assert len(client.requests) == 1


def test_receipt_conflicts_on_different_request_digest_or_actor(operation, monkeypatch):
    request, path, digest, receipts = operation
    executor.execute(Worker(), *operation)
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    for client, updated_request, updated_digest in (
        (Worker(), request | {"fence_token": 2}, digest),
        (Worker(), request, "0" * 64),
        (Worker(actor="other"), request, digest),
    ):
        with pytest.raises(ConflictError) as error:
            executor.execute(client, updated_request, path, updated_digest, receipts)
        assert error.value.code == "OPERATION_CONFLICT"
        assert client.requests == []


def test_explicit_reservation_digest_must_match(operation):
    request, *args = operation
    client = Worker()
    with pytest.raises(ValidationError) as error:
        executor.execute(client, request | {"input_sha256": "0" * 64}, *args)
    assert error.value.code == "EXECUTION_INPUT_MISMATCH"
    assert client.requests == []


def test_lost_reservation_reply_stays_pending(operation, monkeypatch):
    class LostReply(Worker):
        def reserve_budget(self, request):
            super().reserve_budget(request)
            raise SwarmariumAPIError(0, "CONNECTION_ERROR", "details must stay local")

    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    client = LostReply()
    with pytest.raises(ConflictError) as error:
        executor.execute(client, *operation)
    assert error.value.code == "EXECUTION_UNCERTAIN"
    assert "details" not in str(error.value)
    assert len(client.requests) == 1
    replacement = Worker(replayed=True)
    with pytest.raises(ConflictError, match="Reconcile"):
        executor.execute(replacement, *operation)
    assert replacement.requests == []


def test_process_exit_before_completion_stays_pending(operation, monkeypatch):
    request, path, digest, receipts = operation
    code = """
import json
import os
from pathlib import Path
import sys
from swarmarium import executor
from tests.test_executor import Worker

calculate = executor._calculate

def interrupt(*args):
    calculate(*args)
    os._exit(73)

executor._calculate = interrupt
request, path, digest, receipts = sys.argv[1:]
executor.execute(Worker(), json.loads(request), Path(path), digest, Path(receipts))
"""
    process = subprocess.run(
        [sys.executable, "-B", "-c", code, json.dumps(request), str(path), digest, str(receipts)],
        cwd=Path(__file__).resolve().parents[1], timeout=15,
    )
    assert process.returncode == 73
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    client = Worker()
    with pytest.raises(ConflictError, match="Reconcile"):
        executor.execute(client, *operation)
    assert client.requests == []


def test_other_process_recovers_stored_result(operation):
    request, path, digest, receipts = operation
    result = executor.execute(Worker(), *operation)
    path.unlink()
    code = """
import json
from pathlib import Path
import sys
from swarmarium.executor import execute

class Worker:
    def me(self):
        return {"actor_id": "worker"}

    def reserve_budget(self, request):
        raise AssertionError("Receipt recovery reserved another unit")

request, path, digest, receipts = sys.argv[1:]
print(json.dumps(execute(Worker(), json.loads(request), Path(path), digest, Path(receipts))))
"""
    stdout = subprocess.check_output(
        [sys.executable, "-B", "-c", code, json.dumps(request), str(path), digest, str(receipts)],
        cwd=Path(__file__).resolve().parents[1], text=True, timeout=15,
    )
    assert json.loads(stdout) == result | {"replayed": True}


def test_competing_calls_cannot_execute_twice(operation, monkeypatch):
    clients = (Worker(), Worker())
    barrier = threading.Barrier(2)
    read_input = executor._read_input

    def concurrent_read(*args):
        # Both callers have observed that no receipt exists before either inserts.
        data = read_input(*args)
        barrier.wait(5)
        return data

    def run(client):
        try:
            return executor.execute(client, *operation)
        except ConflictError as error:
            assert error.code == "EXECUTION_UNCERTAIN"
            return None

    # Separate clients and separate SQLite connections share only the receipt directory.
    monkeypatch.setattr(executor, "_read_input", concurrent_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, clients))
    (winner,) = [result for result in results if result is not None and not result["replayed"]]
    assert sum(len(client.requests) for client in clients) == 1
    assert executor.execute(Worker(), *operation) == winner | {"replayed": True}


def test_corrupt_receipt_cannot_authorize_retry(operation, monkeypatch):
    _, _, _, receipts = operation
    executor.execute(Worker(), *operation)
    with closing(sqlite3.connect(receipts / "operations.sqlite3")) as conn, conn:
        conn.execute("UPDATE execution_receipts SET result='{}'")
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    client = Worker()
    with pytest.raises(ConflictError, match="Reconcile"):
        executor.execute(client, *operation)
    assert client.requests == []


def test_input_above_the_old_checkpoint_cap_executes_once_and_replays(operation, monkeypatch):
    request, path, _, receipts = operation
    data = b"\x00binary\xff\n" * 300_000
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    client = Worker()
    first = executor.execute(client, request, path, digest, receipts)
    assert first["result"] == {"sha256": digest, "size_bytes": len(data), "newline_count": 300_000}
    path.unlink()
    monkeypatch.setattr(executor, "_calculate", _must_not_run)
    assert executor.execute(client, request, path, digest, receipts) == first | {"replayed": True}
    assert len(client.requests) == 1


def test_private_receipt_directory_can_be_provided(operation):
    _, _, _, directory = operation
    make_private_directory(directory)
    result = executor.execute(Worker(), *operation)
    assert result["state"] == "completed"
