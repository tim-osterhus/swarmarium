"""The operator run with the real participant command, authority and loopback gateway. Only the provider is fake.

Synthetic names and text. No outside traffic, credentials or model. Run from the repository root:
    python -m pytest checks/test_operator.py
"""
from pathlib import Path
import json
import subprocess
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "operator"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
import authority  # noqa: E402
import run  # noqa: E402
import worker  # noqa: E402
from swarmarium import billing, owner_agent, provision, text_codex as native  # noqa: E402
from swarmarium.models import hash_request  # noqa: E402
from swarmarium.store import SqliteStore  # noqa: E402
from tests import test_provision  # noqa: E402

FIELDS = dict(title="Check", description="Synthetic label", payload={"tag": "blue"})
SPEC = dict(project="demo", fields=FIELDS, input_sha256=hash_request(FIELDS), expected_result=owner_agent.TASK, expected_text="Checked blue",
            model=native.MODEL, effort=native.EFFORT, approver="approver", reviewer="reviewer", request_owner="owner-a", worker_owner="owner-b")


class Bench(test_provision.Local, worker.Machine):
    """worker.Machine with the shipped command in front of tests/text_peer.py."""

    def __init__(self, base, choice="included-only"):
        base.mkdir()
        test_provision.Local.__init__(self, base)
        worker.Machine.__init__(self, dict(name="bench", kit=str(ROOT), state=str(self.base), binary_sha256="d" * 64, version="0.179.0",
                                           platform="linux", account_email="worker@example.invalid"), choice)
        self.calls = []

    def command(self, verb, *args):
        shipped = worker.Machine.command(self, verb, *args)
        assert shipped[2] == str(ROOT / "provision.py")
        shipped[2] = str(ROOT / "tests/text_cli.py")
        return shipped

    def run(self, verb, *args, data=None):
        self.calls.append(verb)
        done = subprocess.run(self.command(verb, *args), input=data or b"", timeout=30, **self.opts)
        assert not done.stderr
        reply = json.loads(done.stdout.splitlines()[-1])
        if verb == "check":
            self.proof = reply.get("proof")
        return reply

    def compare(self, proof):
        assert proof == self.proof
        return dict(proof=proof, account=True, allowance="included", empty=True)

    def wait(self, consent):
        return subprocess.Popen(self.command("wait", "--consent", consent), stdin=subprocess.DEVNULL, **self.opts)


@pytest.fixture
def go(tmp_path, monkeypatch):
    monkeypatch.setattr(provision, "MODE", "simulation")
    root, order = tmp_path / "order", tmp_path / "order.json"
    order.write_text(json.dumps(SPEC))

    def start(machine, change=lambda a, w: None, *, name="approver", sha256=None):
        real = run.pilot

        def pilot(a, m, proof, w, view, packet):
            change(a, w)
            done = threading.Event()

            def decide():
                while not (root / "order.json").exists():
                    if done.wait(.05):
                        return
                digest = sha256 or hash_request(authority.load(root / "order.json"))
                try:
                    run.main(["approve", str(order), str(root), "--as", name, "--sha256", digest])
                except AssertionError:
                    run.main(["stop", str(root)])

            thread = threading.Thread(target=decide)
            thread.start()
            try:
                return real(a, m, proof, w, view, packet)
            finally:
                done.set()
                thread.join()

        with monkeypatch.context() as patch:
            patch.setattr(run, "pilot", pilot)
            return run.start(root, machine, SPEC)

    start.root, start.order = root, order
    return start


def judge(go, decision="APPROVE", name="reviewer", sha256=None):
    sha256 = sha256 or authority.load(go.root / "for-review.json")["evidence"]["sha256"]
    run.main(["verdict", str(go.order), str(go.root), "--as", name, "--sha256", sha256, decision, "Read and compared"])


def test_run_then_a_later_independent_review(go, tmp_path, monkeypatch):
    machine = Bench(tmp_path / "host")
    report = go(machine)
    assert report["accounting"] == [1, 1, 1] and report["billing"]["choice"] == "included-only"
    with SqliteStore(go.root / "private.db") as store, store._transaction() as db:
        live = {r[0] for r in db.execute("select device_id from enrolled_devices where device_revoked_at_ms is null")}
    assert live == {"device-creator", "device-reviewer"}  # Nothing left that can run work.
    later = SqliteStore._now_ms
    monkeypatch.setattr(SqliteStore, "_now_ms", lambda self: later(self) + 5 * 24 * 3600 * 1000)
    judge(go)
    assert authority.load(go.root / "approved.json")["readback"]["evidence"]["text"] == "Checked blue"
    assert (go.root / "cleanup.json").exists() and not (go.root / "review-access.json").exists()
    assert machine.starts() == 1
    with pytest.raises(Exception, match="exists"):
        go(machine)
    assert machine.starts() == 1


def test_changes_requested_is_recorded(go, tmp_path):
    go(Bench(tmp_path / "host"))
    judge(go, "REQUEST_CHANGES")
    assert authority.load(go.root / "changes-requested.json")["readback"]["status"] == "CHANGES_REQUESTED"


@pytest.mark.parametrize("change", [dict(name="approver"), dict(name="owner-b"), dict(sha256="0" * 64)])
def test_wrong_reviewer_or_answer_records_nothing(go, tmp_path, change):
    go(Bench(tmp_path / "host"))
    with pytest.raises(AssertionError):
        judge(go, **change)
    assert not (go.root / "verdict.json").exists() and not (go.root / "approved.json").exists()
    judge(go)


@pytest.mark.parametrize("change", [dict(name="reviewer"), dict(sha256="0" * 64)])
def test_wrong_approver_or_order_never_starts(go, tmp_path, change):
    machine = Bench(tmp_path / "host")
    with pytest.raises(RuntimeError, match="Stopped"):
        go(machine, **change)
    assert machine.starts() == 0 and (go.root / "cleanup.json").exists()


def test_unauthorized_credits_stop_before_any_order(go, tmp_path):
    machine = Bench(tmp_path / "host")
    (machine.base / "fault").write_text("credit-steady")
    with pytest.raises((AssertionError, KeyError)):
        go(machine)
    assert not go.root.exists() and machine.starts() == 0


def test_the_account_owners_credits_choice_is_kept(go, tmp_path):
    machine = Bench(tmp_path / "host", "existing-credits")
    (machine.base / "fault").write_text("credit-steady")
    assert go(machine)["billing"]["choice"] == billing.WITH_CREDITS


def test_a_saved_answer_survives_a_refused_return(go, tmp_path):
    machine = Bench(tmp_path / "host")

    def refuse_once(a, w):
        real, calls = a.s.owner_witness, []

        def witness(p, receipt):
            if receipt is not None and not calls:
                calls.append(1)
                return None
            return real(p, receipt)

        a.s.owner_witness = witness

    assert go(machine, refuse_once)["controller"]["state"] == "closed"
    assert "resume" in machine.calls and machine.starts() == 1


def test_recover_after_the_operator_dies(go, tmp_path, monkeypatch):
    machine = Bench(tmp_path / "host")
    with monkeypatch.context() as patch:
        patch.setattr(run, "report", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            go(machine)
    sent = list(machine.calls)
    assert run.recover(go.root, machine, SPEC)["evidence"]["text"] == "Checked blue"
    assert machine.calls == sent and machine.starts() == 1
    judge(go)


def test_a_lost_answer_is_held_and_not_repeated(go, tmp_path):
    machine = Bench(tmp_path / "host")
    with pytest.raises(RuntimeError, match="Reconcile"):
        go(machine, lambda a, w: (machine.base / "fault").write_text("lost"))
    value = run.recover(go.root, machine, SPEC)
    assert value["state"] == "not_accepted" and run.recover(go.root, machine, SPEC) == value
    assert machine.starts() == 1 and "resume" not in machine.calls and not (go.root / "for-review.json").exists()


@pytest.mark.parametrize("change", [dict(reviewer="owner-b"), dict(reviewer="approver"), dict(approver="owner-b"), dict(input_sha256="0" * 64),
                                    dict(project="../x"), dict(extra=1)])
def test_an_order_without_separate_roles_or_agreed_text_is_refused(change):
    assert authority.verified(SPEC) is SPEC
    with pytest.raises(AssertionError):
        authority.verified(dict(SPEC, **change))
