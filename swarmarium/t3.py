"""Optional trusted-host integration with T3 Code's outside-agent MCP.

The operator owns the entire T3 environment. Only a single new workspace
and an approved, enrolled Codex route are eligible for this adapter.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path

from . import launch_authority as ledger
from . import orchestration as auth
from .models import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    SwarmariumError,
    hash_request,
    parse_strict_json_object,
)
from .t3_mcp import MODE, MODEL, Hold, Outside, require, selection

PROFILE = "t3-local-v1"
FINAL = {"closed", "cancelled", "expired", "declined"}
ENDED = {"completed", "interrupted", "cancelled", "failed"}
HINT = (
    "You are a Swarmarium worker. Use ONLY the following single-line JSON message protocol. "
    "No tools, shell, other agents, files or markdown. To request your assignment, respond now "
    'with exactly {"op":"pickup"} and end your turn. You will receive the assignment only after pickup. '
    'In your next turn, return exactly {"op":"submit","text":"YOUR RESULT"} with the requested '
    "answer in text. Honor any operator update for that assignment."
)


class NotDelivered(Hold):
    """A recognized 0.1.5 pre-dispatch refusal, never a general transport error."""


class Operator(Outside):
    """Separate from the read-only diagnostic. No adjacent settings, approval or reply tools."""

    def call(self, name, **args):
        if name not in {"t3_project_read", "t3_thread_launch", "t3_thread_send", "t3_thread_interrupt"}:
            return super().call(name, **args)
        require(name in self.schemas and "environmentId" not in args, "unsupported_t3")
        reply = self._rpc("tools/call", {"name": name, "arguments": args})
        if name == "t3_thread_send" and reply.get("isError") is True:
            parts = reply.get("content")
            if isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict):
                text = parts[0].get("text")
                prefix = "Unable to send to thread " + args["threadId"] + ": "
                if isinstance(text, str) and text.startswith(prefix):
                    no_run = re.fullmatch(
                        r"Target run ([!-~]+) is (?:completed|interrupted|failed|cancelled) "
                        r"and cannot be steered\.",
                        text[len(prefix) :],
                    )
                    if no_run:
                        raise NotDelivered(no_run[1])
        require(
            reply.get("isError") is False and isinstance(reply.get("structuredContent"), dict),
            "unconfirmed_t3_operation",
        )
        return reply["structuredContent"]


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class T3:
    """One private scratch project, one owner-approved launch, one in-memory execution grant."""

    def __init__(self, store, client, *, environment, project, workspace, account):
        self.store, self.client = store, client
        self.folder = Path(workspace)
        require(self.folder.is_absolute() and self.folder.resolve() == self.folder, "workspace_path")
        require(
            all(type(v) is str and v.strip() for v in (environment, project, account)), "missing_target"
        )
        self.environment, self.project, self.account = environment, project, account
        self._token = None

    def binding(self, row):
        """Merge these fields into a launch policy before the local approval decision."""
        require(row["request"]["model"] == MODEL, "wrong_model")
        return {
            "profile": PROFILE,
            "daemon": "t3-outside-0.1.5",
            "account": self.account,
            "workspace": str(self.folder),
            "tools": list(auth.EXECUTION),
            "generation": hash_request(
                [
                    row["digest"],
                    self.environment,
                    self.project,
                    self.account,
                    str(self.folder),
                    selection(),
                    _digest(HINT),
                ]
            ),
        }

    def _owned(self, lid):
        row = auth.inspect_launch(self.store, lid)
        require(row["policy"] and self.binding(row).items() <= row["policy"].items(), "wrong_approval")
        return row

    def _scope(self, thread=None):
        c = self.client
        env = c.call("t3_environment_read")
        require(
            env["environmentId"] == self.environment and env["serverVersion"] == "0.1.5",
            "environment_changed",
        )
        info = c.call("t3_project_read", projectId=self.project)
        require(
            info["id"] == self.project
            and info["workspaceRoot"] == str(self.folder)
            and info["deletedAt"] is None
            and not info["scripts"]
            and not info.get("trackedFolders"),
            "project_changed",
        )
        require(self.folder.is_dir() and self.folder.resolve() == self.folder, "workspace_changed")
        if os.name == "posix":
            meta = self.folder.stat()
            require(meta.st_uid == os.getuid() and not meta.st_mode & 0o077, "private_workspace_required")
        page = c.call("t3_thread_list", projectId=self.project, limit=2)
        expected = [thread] if thread else []
        require(
            page["projectId"] == self.project
            and page["nextCursor"] is None
            and page["currentThreadId"] is None
            and page["total"] == len(expected)
            and [x["threadId"] for x in page["threads"]] == expected,
            "unexpected_writer",
        )

    def _preflight(self, row):
        self._scope()
        require(not any(self.folder.iterdir()), "fresh_workspace_required")
        with self.store._transaction() as conn:
            ledger._route(self.store, conn, row)
            (caps,) = conn.execute(
                "SELECT capabilities_json FROM worker_sessions WHERE agent_id=?",
                (row["request"]["builder_id"],),
            ).fetchone()
            require(PROFILE in json.loads(caps)["tools"], "session_opt_in_required")
        caps = self.client.call("orchestrator_capabilities", search=MODEL)
        require(caps["runtimeMode"] == MODE and caps["parentThreadId"] is None, "unsupervised")
        instances = [p for p in caps["providers"] if p["providerInstanceId"] == "codex"]
        require(
            len(instances) == 1
            and instances[0]["driverKind"] == "codex"
            and instances[0]["constraints"] == [],
            "provider_unavailable",
        )
        matches = [m for m in instances[0]["models"] if m["id"] == MODEL]
        require(
            len(matches) == 1
            and any(
                o["id"] == "reasoningEffort" and "medium" in o["values"] for o in matches[0]["options"]
            ),
            "model_unavailable",
        )
        for tool, fields in {
            "t3_thread_launch": {"modelSelection", "projectId", "title", "clientRequestId"},
            "t3_thread_send": {"threadId", "message", "mode", "clientRequestId"},
            "t3_thread_interrupt": {"threadId", "runId", "clientRequestId"},
        }.items():
            schema = self.client.schemas.get(tool, {})
            require(fields <= schema.get("properties", {}).keys(), "unsupported_t3")
            if tool == "t3_thread_launch":
                require(
                    not {"message", "attachments"}.intersection(schema.get("required", [])),
                    "no_idle_creation",
                )

    def _read(self, row, *, recover=False):
        if not recover and row.get("t3_sends"):
            require(row["t3_sends"][-1].get("run"), "delivery_pending")
        tid = row["thread_id"]
        require(tid, "unknown_thread")
        self._scope(tid)
        cfg = self.client.call("t3_thread_configure", threadId=tid)
        require(
            cfg["threadId"] == tid
            and cfg["runtimeMode"] == MODE
            and cfg["interactionMode"] == "default"
            and cfg["modelSelection"] == selection(),
            "configuration_changed",
        )
        r = self.client.call("t3_thread_read", threadId=tid, limit=16, runLimit=4)
        x = r["thread"]
        require(
            x["threadId"] == tid
            and x["projectId"] == self.project
            and x["title"] == "Swarmarium " + row["attempt_id"]
            and x["model"] == MODEL
            and x["providerInstanceId"] == "codex"
            and x["runtimeMode"] == MODE
            and x["interactionMode"] == "default"
            and not x["archived"]
            and x["parentThreadId"] is None
            and x["titleRegeneration"] is None
            and x.get("worktreePath") is None,
            "wrong_thread",
        )
        require(
            row["state"] == "cancel_requested"
            or (x["pendingRequestCount"] == 0 and not x.get("pendingQuestionRequestIds")),
            "pending_request",
        )
        runs = r["recentRuns"]
        require(
            len(runs) == x["runCount"]
            and not r["hasMore"]
            and all(
                y["providerInstanceId"] == "codex"
                and y["model"] == MODEL
                and y.get("executedModel", MODEL) == MODEL
                for y in runs
            ),
            "run_changed",
        )
        if not recover:
            known = {s["run"] for s in row.get("t3_sends", []) if s.get("run")}
            require({y["runId"] for y in runs} == known, "unattributed_run")
            # An ordinary update by a second operator can steer the same run.
            # A matching run ID alone cannot establish exclusive authorship.
            sent = {s["message"]: s for s in row.get("t3_sends", []) if s.get("run")}
            users = [i for i in r["items"] if i["type"] == "user_message"]
            require(
                len(users) == len(sent) and {i["messageId"] for i in users} == sent.keys(),
                "unexpected_sender",
            )
            for i in users:
                delivery = sent[i["messageId"]]
                require(
                    i["sourceThreadId"] == tid
                    and i["runId"] == delivery["run"]
                    and not i["textTruncated"]
                    and _digest(i["text"]) == delivery["digest"],
                    "message_changed",
                )
            if not known:
                require(
                    x["status"] == "idle"
                    and x["activeRunId"] is None
                    and x["latestRunId"] is None
                    and x["itemCount"] == 0
                    and not r["items"],
                    "nonempty_thread",
                )
            else:
                require(
                    x["latestRunId"] == row["t3_sends"][-1]["run"]
                    and x["activeRunId"] in {None, x["latestRunId"]},
                    "run_changed",
                )
        return r

    def start(self, lid, *, available_ram_mb):
        row = self._owned(lid)
        require(2 <= row["policy"]["max_turns"] <= 3, "pickup_and_submit_budget_required")
        if row["state"] != "approved":
            return row["state"]
        self._preflight(row)
        grant = auth.admit(self.store, lid, row["policy"], available_ram_mb=available_ram_mb, capable=True)
        key = self.store, lid, grant["attempt_id"]
        self._token = grant.pop("token")
        try:
            auth.begin_dispatch(*key)
            result = self.client.call(
                "t3_thread_launch",
                projectId=self.project,
                title="Swarmarium " + key[2],
                modelSelection=selection(),
                runtimeMode=MODE,
                interactionMode="default",
                clientRequestId=key[2],
            )
            require(
                result["projectId"] == self.project
                and result["runId"] is None
                and result["status"] is None,
                "unexpected_launch",
            )
            tid = result["threadId"]
            row = auth.record_thread(*key, tid)
            self._read(row)
            auth.authorize_runtime(*key, tid)
            require(not any(self.folder.iterdir()), "workspace_changed")
            me = self._call("me")
            pickup = self._call("pickup")
            oid = row["request"]["work_order_id"]
            self._deny("get_work_order", oid, "NOT_READY")
            self._deny("work_status", oid, "PERMISSION_DENIED")
            ready = auth.ready(*key, tid, row["policy"]["generation"], me, pickup)
            self._deny("get_work_order", "wo-" + uuid.uuid4().hex, "NOT_FOUND")
            row = auth.begin_hint(*key, tid, ready["delivery_id"])
            self._send(row, "initial", HINT)
            return self._owned(lid)["state"]
        except Exception:
            self._token = None
            auth.hold(*key)
            raise

    def _call(self, op, **args):
        return auth.scoped_call(self.store, self._token, op, args)

    def _deny(self, op, oid, code):
        try:
            self._call(op, work_order_id=oid)
        except (AuthorizationError, NotFoundError) as e:
            require(e.code == code, "wrong_denial")
        else:
            raise Hold("scope_failure")

    def message(self, lid, key, text):
        """Send an ordinary, turn-independent update. The operator supplies a stable key."""
        require(
            isinstance(key, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key)
            and key not in {"initial", "assignment"}
            and isinstance(text, str)
            and text.strip() == text
            and 0 < len(text) <= 2048,
            "invalid_message",
        )
        row = self._owned(lid)
        for s in row.get("t3_sends", []):
            if s["key"] == key:
                require(s["digest"] == _digest(text) and s.get("run"), "conflict_or_unknown")
                return dict(s)
        require(row["state"] == "running" and row.get("acknowledged_at_ms"), "not_running")
        return self._send(row, key, text)

    def _send(self, row, key, text):
        lid, tid = row["launch_id"], row["thread_id"]
        before = self._read(row)["thread"]
        entry = {
            "key": key,
            "digest": _digest(text),
            "request": uuid.uuid4().hex,
            "active": before["activeRunId"],
        }
        with self.store._transaction(write=True) as conn:
            current = ledger._attempt(conn, lid, row["attempt_id"])
            ledger._runtime(self.store, conn, current)
            sends = current.get("t3_sends", [])
            require(
                current["state"] == ("hinting" if key == "initial" else "running")
                and sends == row.get("t3_sends", [])
                and all(s.get("run") for s in sends)
                and not any(s["key"] == key for s in sends),
                "send_conflict",
            )
            require(len(sends) < current["policy"]["max_turns"], "message_budget")
            ledger._save(self.store, conn, current, current["state"], t3_sends=sends + [entry])
        try:

            def dispatch():
                auth.authorize_runtime(self.store, lid, row["attempt_id"], tid)
                return self.client.call(
                    "t3_thread_send",
                    threadId=tid,
                    message=text,
                    mode="auto",
                    clientRequestId=entry["request"],
                )

            try:
                sent = dispatch()
            except NotDelivered as exc:
                # Only a proven rejection for this specific run can reach the second send.
                require(key != "initial" and entry["active"] and str(exc) == entry["active"], "unconfirmed")
                now = self._read(row)["thread"]
                require(
                    now["status"] == "completed"
                    and now["activeRunId"] is None
                    and now["latestRunId"] == entry["active"],
                    "not_idle",
                )
                with self.store._transaction(write=True) as conn:
                    current = ledger._attempt(conn, lid, row["attempt_id"])
                    ledger._runtime(self.store, conn, current)
                    last = current["t3_sends"][-1]
                    require(last == entry, "send_conflict")
                    entry.update(rejected=entry["request"], request=uuid.uuid4().hex)
                    last.update(entry)
                    ledger._save(self.store, conn, current, current["state"])
                sent = dispatch()
            require(sent["threadId"] == tid, "wrong_thread")
            return self._confirm(row, entry, sent["messageId"], sent["runId"], sent["delivery"])
        except Exception:
            auth.hold(self.store, lid, row["attempt_id"])
            self._token = None
            raise

    def _confirm(self, row, entry, mid, run, delivery):
        require(
            isinstance(mid, str)
            and mid.startswith("message:mcp:")
            and mid.endswith(":thread-send:" + entry["request"])
            and isinstance(run, str)
            and 0 < len(run) <= 128
            and delivery in {"started", "queued", "steered", "recovered"},
            "unconfirmed",
        )
        with self.store._transaction(write=True) as conn:
            current = ledger._attempt(conn, row["launch_id"], row["attempt_id"])
            last = current["t3_sends"][-1]
            require(last == entry and not last.get("run"), "send_conflict")
            last.update(message=mid, run=run, delivery=delivery)
            if entry["key"] == "initial":
                require(
                    delivery in {"started", "recovered"}
                    and current["hint_intent"]
                    and not current["turn_id"],
                    "wrong_first_delivery",
                )
                current["turn_id"] = run
                if current["state"] == "hinting":
                    current["state"] = "running"
            ledger._save(self.store, conn, current, current["state"])
            return dict(last)

    def service(self, lid, *, expected_sends=None):
        """Accept only a completed, attributable worker RPC on the bound thread.

        A pickup call releases exactly the pinned assignment into this thread.
        A submit call commits the exact worker-supplied string. Neither call
        can be inferred from status, the operator's messages or other text.
        """
        row = self._owned(lid)
        sends = row.get("t3_sends", [])
        if expected_sends is not None and (row["state"] != "running" or sends != expected_sends):
            return None
        require(self._token and row["state"] == "running", "not_bound")
        if not sends or not sends[-1].get("run"):
            return None
        try:
            view = self._read(row)
        except Hold:
            # A newly delivered message can be visible in T3 before the
            # local receipt commits. Only a changed journal warrants a recheck.
            if self._owned(lid)["t3_sends"] != sends:
                return None
            raise
        if self._owned(lid)["t3_sends"] != sends:
            return None
        state = view["thread"]
        if state["activeRunId"] is not None:
            return None
        rid, tid = state["latestRunId"], row["thread_id"]
        require(
            state["status"] == "completed" and rid and row["t3_sends"][-1]["run"] == rid,
            "unfinished_worker",
        )
        messages = [
            i
            for i in view["items"]
            if i["runId"] == rid and i["type"] in {"user_message", "assistant_message"}
        ]
        require(messages and messages[-1]["type"] == "assistant_message", "no_worker_message")
        item = messages[-1]
        require(
            item["sourceThreadId"] == tid
            and item["visibility"] == "local"
            and item["status"] == "completed"
            and not item["textTruncated"]
            and item["itemId"]
            and not item.get("subagentId")
            and not item.get("senderThreadId")
            and isinstance(item["text"], str)
            and len(item["text"]) <= 16384,
            "untrusted_message",
        )
        raw = item["text"]
        command = parse_strict_json_object(raw)
        first = not row.get("t3_pickup")
        if first:
            require(command == {"op": "pickup"} and rid == row["turn_id"], "pickup_required")
        else:
            require(
                rid != row["turn_id"]
                and set(command) == {"op", "text"}
                and command["op"] == "submit"
                and any(s["key"] == "assignment" and s.get("run") for s in row["t3_sends"])
                and type(command["text"]) is str
                and 0 < len(command["text"].encode()) <= 8192,
                "submission_required",
            )
        me = self._call("me")
        require(me == row["expected_me"], "wrong_identity")
        (msg,) = self._call("pickup")["messages"]
        oid = row["request"]["work_order_id"]
        require(
            msg
            == {
                "work_order_id": oid,
                "version": row["version"],
                "fence_token": row["fence_token"],
                "message_id": row["delivery_id"],
            },
            "wrong_assignment",
        )
        proof = {"operation": command["op"], "item": item["itemId"], "digest": _digest(raw), "run": rid}
        if first:
            self._call("record_receipt", message_id=msg["message_id"], stage="OBSERVED")
            order = self._call("get_work_order", work_order_id=oid)["work_order"]
            payload = json.dumps(
                {"assignment": order, "actor": me["actor_id"], "execution": me["execution_id"]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            with self.store._transaction(write=True) as conn:
                current = ledger._attempt(conn, lid, row["attempt_id"])
                ledger._runtime(self.store, conn, current)
                require(
                    not current.get("t3_pickup") and current["t3_sends"] == row["t3_sends"],
                    "duplicate_pickup",
                )
                ledger._save(self.store, conn, current, current["state"], t3_pickup=proof)
            self._send(self._owned(lid), "assignment", payload)
            self._call("record_receipt", message_id=msg["message_id"], stage="ACKNOWLEDGED")
        else:
            require(row["acknowledged_at_ms"] is not None, "unacknowledged")
            text = command["text"]
            proof["send_history"] = hash_request({"sends": sends})
            try:
                self._call(
                    "submit_work_order",
                    work_order_id=oid,
                    expected_version=row["version"],
                    fence_token=row["fence_token"],
                    artifact_ref="inline:t3-text",
                    artifact_sha256=_digest(text),
                    test_evidence={"text": text, "worker": proof},
                    idempotency_key=_digest(raw),
                )
            except ConflictError as exc:
                if exc.code != "T3_SEND_CHANGED":
                    raise
                return None
            self._token = None
        return proof

    def cancel(self, lid):
        self._owned(lid)
        auth.cancel_local(self.store, lid)
        self._token = None
        return self.reconcile(lid)

    def reconcile(self, lid):
        """Observe the journal after reconnect. Never dispatch, relaunch or reissue a token."""
        row = self._owned(lid)
        if row["state"] in FINAL or not row.get("dispatched"):
            return auth.reconcile_launch(self.store, lid)["state"]
        key = self.store, lid, row["attempt_id"]
        if row["state"] in ("running", "hinting", "ready", "connected", "dispatching"):
            try:
                auth.authorize_runtime(*key, row["thread_id"])
            except SwarmariumError:
                row = auth.cancel_local(self.store, lid)
        if not row["thread_id"]:
            return "unconfirmed_creation"
        tid = row["thread_id"]
        sends = row.get("t3_sends", [])
        if sends and not sends[-1].get("run"):
            last = sends[-1]
            matches = [
                i
                for i in self._read(row, recover=True)["items"]
                if i["type"] == "user_message"
                and i["sourceThreadId"] == tid
                and i["messageId"]
                and i["messageId"].endswith(":thread-send:" + last["request"])
                and not i["textTruncated"]
                and _digest(i["text"]) == last["digest"]
            ]
            require(len(matches) == 1, "delivery_unknown")
            self._confirm(row, last, matches[0]["messageId"], matches[0]["runId"], "recovered")
            row = self._owned(lid)
        view = self._read(row)
        x = view["thread"]
        if row["state"] not in ("submitted", "held", "cancel_requested"):
            return row["state"]
        # Every T3 send has a durable entry before transport. An empty journal
        # on a verified empty thread is no delivery, even after begin_hint.
        if x["activeRunId"]:
            if row["state"] == "cancel_requested" and not row.get("t3_interrupt"):
                run = x["activeRunId"]
                request = uuid.uuid4().hex
                with self.store._transaction(write=True) as conn:
                    current = ledger._attempt(conn, lid, row["attempt_id"])
                    require(
                        current["state"] == "cancel_requested"
                        and not current.get("t3_interrupt")
                        and current["t3_sends"] == row["t3_sends"],
                        "interrupt_conflict",
                    )
                    ledger._save(self.store, conn, current, current["state"], t3_interrupt=request)
                result = self.client.call(
                    "t3_thread_interrupt", threadId=tid, runId=run, clientRequestId=request
                )
                require(
                    result["threadId"] == tid
                    and result["runId"] == run
                    and result["status"] == "interrupt_requested",
                    "interrupt_unknown",
                )
            return row["state"]
        for run in view["recentRuns"]:
            require(run["status"] in ENDED, "writer_not_closed")
            wait = self.client.call("t3_thread_wait", threadId=tid, runId=run["runId"], timeoutMs=1)
            require(
                wait["threadId"] == tid
                and wait["runId"] == run["runId"]
                and wait["status"] == run["status"]
                and wait["timedOut"] is False,
                "writer_not_closed",
            )
        return auth.close_launch(*key, tid, actual=len(sends))["state"]
