"""Standalone offline replay. Fresh enrolled owners and two disposable loopback listeners."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import AbstractContextManager, ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swarmarium import budgets, enrollment, orchestration, peer_secrets
from swarmarium import supervised as core
from swarmarium.client import SwarmariumClient
from swarmarium.enrollment_cli import make_private_directory, open_new_private_file
from swarmarium.http_api import create_server
from swarmarium.store import SqliteStore
from swarmarium.t3 import HINT
from tests.test_t3 import Sim, answer

TARGET = {"account": "included", "environment": "env", "project": "scratch"}
ROWS = "C:0:1,B:4:2,A:3:5"
ROLES = {
    "creator": ["work:read", "work:create"],
    "dispatcher": ["work:read"],
    "builder": ["work:read", "work:claim", "work:submit"],
    "reviewer": ["work:read", "work:review"],
}


def write(path, data):
    with open_new_private_file(path) as f:
        f.write(data if isinstance(data, bytes) else json.dumps(data).encode())


@contextmanager
def listening(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(5)
            assert not thread.is_alive()


def fake_server(sim, secret):
    """The real HTTP transport talks only to this private in-process double."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == "/mcp" and self.headers["Authorization"] == "Bearer " + secret
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            op = req["method"]
            if op == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if op == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "serverInfo": {"name": "T3 Code"},
                    "capabilities": {"tools": {}},
                }
            elif op == "tools/list":
                names = [
                    "t3_environment_read",
                    "t3_project_read",
                    "t3_thread_list",
                    "t3_thread_configure",
                    "orchestrator_capabilities",
                    "t3_thread_wait",
                    "t3_thread_read",
                    *sim.schemas,
                ]
                result = {"tools": [{"name": n, "inputSchema": sim.schemas.get(n, {})} for n in names]}
            else:
                assert op == "tools/call"
                name, args = req["params"]["name"], req["params"]["arguments"]
                if name == "t3_thread_wait" and sim.runs[-1]["status"] == "running":
                    body = sim.items[-1]["text"]
                    if len(sim.runs) == 1:
                        assert body == HINT
                        answer(SimpleNamespace(sim=sim), "pickup")
                    else:
                        assert len(sim.runs) == 2 and set(json.loads(body)) == {"assignment"}
                        payload = json.loads(body)["assignment"]
                        if hasattr(sim, "research_reply"):
                            report = sim.research_reply(payload)
                        else:
                            assert payload.endswith(ROWS) and "SKU" in payload and "NONE" in payload
                            report = "A=2,C=1"
                        answer(SimpleNamespace(sim=sim), "submit", text=report)
                try:
                    result = {
                        "structuredContent": sim.call(name, **args),
                        "isError": False,
                    }
                except TimeoutError:
                    self.close_connection = True
                    return
            payload = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return HTTPServer(("127.0.0.1", 0), Handler)


class Lab(AbstractContextManager):
    """A disposable authority using the normal single-use approval APIs, never DB seeds."""

    def __init__(self, stock=True, *, installed=False, lifetime=90):
        self.stock, self.installed, self.lifetime = stock, installed, lifetime
        self.stack = ExitStack()

    def __enter__(self):
        try:
            self.setup()
            return self
        except BaseException:
            self.stack.close()
            raise

    def setup(self):
        enter = self.stack.enter_context
        root = Path(enter(tempfile.TemporaryDirectory())).resolve() / "private"
        make_private_directory(root)
        self.root = root
        self.workspace = root / "empty"
        self.identity = root / "identity"
        make_private_directory(self.identity)
        make_private_directory(self.workspace)
        self.db = root / "authority.db"
        write(self.db, b"")
        s = self.store = enter(SqliteStore(self.db))
        info = s.initialize_project("owner", "sandbox")
        self.installation = info["installation_id"]
        port = enter(listening(create_server(s, host="127.0.0.1", port=0, quiet=True)))
        self.url = f"http://127.0.0.1:{port}"
        self.devices, self.tokens = {}, {}
        for role, permissions in ROLES.items():
            invitation = s.create_invitation(
                member_id="member-" + role,
                device_id="device-" + role,
                agent_id=role,
                permissions=permissions,
            )
            d = self.devices[role] = secrets.token_urlsafe(32)
            w = self.tokens[role] = secrets.token_urlsafe(32)
            fp = enrollment.fingerprint(invitation, d, w)
            paired = s.pair_device(
                invitation["invitation"],
                installation_id=self.installation,
                device_key=d,
                agent_token=w,
            )
            assert paired["status"] == "pending" and paired["fingerprint"] == fp
            s.decide_device(invitation["device_id"], fp, approve=True)
        peer_secrets.create_keys(root / "keys")
        env = {
            f"SWARMARIUM_{role.upper()}_WRAP_FILE": str(root / "keys" / (role + ".wrap"))
            for role in ("device", "worker")
        }
        enter(patch.dict(os.environ, env))
        write(self.identity / "identity.json", dict(info, authority=self.url))
        for role, values in (("device", self.devices), ("worker", self.tokens)):
            write(
                self.identity / (role + ".token"),
                peer_secrets.seal(role, values["builder"], self.url),
            )
        self.creator = orchestration.issue_orchestrator(s, "creator", supervised_only=True)
        self.client = SwarmariumClient(self.url, self.creator["token"])
        self.input = ROWS if self.stock else "lot 17"
        self.want = "A=2,C=1" if self.stock else "LOT 17"
        self.units = 2 if self.stock else 1
        now = s._now_ms()
        self.until = now + 1000 * self.lifetime
        self.window = core.configure(
            s,
            **{role: role for role in ROLES},
            workspace=self.workspace,
            reset_at_ms=now + 600000,
            t3_target=TARGET if self.stock else None,
        )
        budgets.configure(s, "requests", self.units)
        self.sim = Sim(self.workspace)
        if self.stock:
            secret = secrets.token_urlsafe(32)
            local = enter(listening(fake_server(self.sim, secret)))
            write(
                root / "operator.json",
                dict(TARGET, workspace=str(self.workspace), port=local, bearer=secret),
            )

    def __exit__(self, *_):
        self.stack.close()

    def start(self, *extra, launched=True):
        cmd = [sys.executable, "-I", "-B"]
        if self.installed:
            cmd += ["-m", "swarmarium.supervised_worker"]
        else:
            src = str(Path(__file__).resolve().parents[1])
            cmd += [
                "-c",
                "import sys;sys.path.insert(0," + repr(src) + ");"
                "from swarmarium.supervised_worker import main;sys.exit(main())",
            ]
        cmd += [
            "--db",
            self.db,
            "--identity",
            self.identity,
            "--workspace",
            self.workspace,
            "--until-ms",
            str(self.until),
            "--opt-in",
        ]
        if self.stock:
            cmd += [
                "--t3-registration",
                self.root / "operator.json",
                "--available-ram-mb",
                "512",
                "--confirm-included",
            ]
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "TEMP",
                "TMP",
                "TMPDIR",
                "SWARMARIUM_DEVICE_WRAP_FILE",
                "SWARMARIUM_WORKER_WRAP_FILE",
            }
        }
        proc = subprocess.Popen(
            [*cmd, *extra],
            cwd=self.root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def close():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            proc.stdout.close()
            proc.stderr.close()

        self.stack.callback(close)
        if launched:
            q = queue.Queue()
            thread = threading.Thread(target=lambda: q.put(proc.stdout.readline()), daemon=True)
            thread.start()
            event = json.loads(q.get(timeout=15))
            thread.join(2)
            assert event["state"] == "ready" and event["slots"] == 1 and event["limit"] == self.units, event
            assert proc.pid != os.getpid() and proc.poll() is None
            self.ready = event
        return proc

    @staticmethod
    def finish(proc, expected="closed", code=0):
        out, err = proc.communicate(timeout=30)
        assert not err and proc.returncode == code and json.loads(out) == {"state": expected}, (out, err)

    def intake(self, key="case-17"):
        return self.client.scoped_call(
            "supervised_intake",
            {
                "project_id": "sandbox",
                "input_text": self.input,
                "idempotency_key": key,
            },
        )

    def approve(self, request):
        return core.dispatch(self.store, self.devices["dispatcher"], request, approve=True)

    def review(self, receipt):
        oid = receipt["work_order_id"]
        token = self.tokens["reviewer"]
        (msg,) = self.store.list_pending_inbox(token)["messages"]
        assert msg["work_order_id"] == oid
        self.store.record_receipt(token, msg["message_id"], "OBSERVED")
        pin = core.inspect_evidence(self.store, token, project_id="sandbox", work_order_id=oid)
        digest = hashlib.sha256(self.want.encode()).hexdigest()
        assert pin["revision"] == msg["submission_revision"] == 1
        assert pin["sha256"] == digest == msg["artifact_sha256"] and pin["text"] == self.want
        self.store.review_work_order(
            token,
            oid,
            expected_version=3,
            submission_revision=1,
            artifact_sha256=digest,
            verdict="APPROVE",
            idempotency_key="review-" + oid,
        )
        self.store.record_receipt(token, msg["message_id"], "ACKNOWLEDGED")
        (completion,) = self.store.list_pending_inbox(self.tokens["builder"])["messages"]
        for stage in ("OBSERVED", "ACKNOWLEDGED"):
            self.store.record_receipt(self.tokens["builder"], completion["message_id"], stage)

    def cleanup(self):
        orchestration.revoke_grant(self.store, self.creator["grant_id"])
        for role in ROLES:
            self.store.revoke_access(device_id="device-" + role)
        with self.store._transaction() as conn:
            return {
                "active_devices": conn.execute(
                    "SELECT count(*) FROM enrolled_devices WHERE device_revoked_at_ms IS NULL"
                ).fetchone()[0],
                "active_grants": conn.execute(
                    "SELECT count(*) FROM scoped_grants WHERE revoked_ms IS NULL"
                ).fetchone()[0],
                "sessions": conn.execute("SELECT count(*) FROM worker_sessions").fetchone()[0],
                "reservations": conn.execute(
                    "SELECT count(*) FROM budget_operations WHERE actual IS NULL"
                ).fetchone()[0],
                "settlements": conn.execute(
                    "SELECT count(*) FROM budget_operations WHERE actual IS NOT NULL"
                ).fetchone()[0],
            }


def replay(stock=True, *, installed=False):
    with Lab(stock, installed=installed) as d:
        process = d.start()
        with d.store._transaction() as conn:
            assert not conn.execute("SELECT 1 FROM work_orders").fetchone()
        request = d.intake()
        assert request == d.intake()
        scope = {"project_id": "sandbox", "work_order_id": request["work_order_id"]}
        before = d.client.scoped_call("supervised_read", dict(scope, operation="get_briefing", options={}))
        assert before["waiting_on"] == "dispatcher"
        assert d.approve(request) == d.approve(request)
        d.finish(process)
        # A new process sees the one committed result, with no new offer, attempt or send.
        d.finish(d.start(launched=False))
        assert d.client.scoped_call("supervised_outcome", scope)["evidence"] is None
        d.review(request)
        client = SwarmariumClient(d.url, d.creator["token"])
        result = client.scoped_call("supervised_outcome", scope)
        assert result["settled_units"] == d.units and result["review_state"] == "APPROVED"
        assert result["evidence"]["text"] == d.want
        brief = client.scoped_call(
            "supervised_read",
            dict(scope, operation="get_briefing", options={"since": before["cutoff"]}),
        )
        events = client.scoped_call("supervised_read", dict(scope, operation="list_activity", options={}))[
            "events"
        ]
        assert [e["units"] for e in events if e["kind"] == "settled"] == [d.units]
        assert len(d.sim.runs) == (2 if stock else 0)
        assert "token" not in d.creator["me"]
        assert not any(
            k in json.dumps([result, events, brief, request, d.ready])
            for k in [
                *d.tokens.values(),
                *d.devices.values(),
                d.creator["token"],
                str(d.root),
            ]
        )
        cleanup = d.cleanup()
        assert cleanup == {
            "active_devices": 0,
            "active_grants": 0,
            "sessions": 0,
            "reservations": 0,
            "settlements": 1,
        }
        return {
            "transport": "simulated-t3" if stock else "local",
            "ready": d.ready,
            "orders_at_ready": 0,
            "separate_process": True,
            "restart_checked": True,
            "intake": request,
            "outcome": result,
            "events": events,
            "briefing": brief,
            "cleanup": cleanup,
            "calls": [op for op, _ in d.sim.calls],
        }


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:] not in ([], ["--installed"]):
        raise SystemExit("Use normal Python with optional --installed")
    print(json.dumps([replay(stock, installed="--installed" in sys.argv) for stock in (False, True)]))
