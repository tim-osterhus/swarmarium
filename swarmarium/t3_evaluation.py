"""Private T3 lifecycle evaluation. No live writer or deployment entry point."""
from __future__ import annotations

from dataclasses import dataclass
import json
import uuid
from typing import Protocol

from . import launch_authority as ledger, orchestration as auth
from .models import AuthorizationError, SwarmariumError, hash_request
from .t3_mcp import EFFORT, MODEL, MODE, PROVIDER, Hold, Outside, lookup, probe, require, scope, selection

_FINAL = {"declined", "expired", "cancelled", "closed"}
_ENDED = {"completed", "failed", "interrupted", "cancelled"}
_HINT = "Check your scoped Swarmarium pickup for the authorized assignment."
_CHECK = "Recheck your scoped Swarmarium assignment before continuing."


@dataclass(frozen=True)
class Target:
    environment: str
    project: str
    account: str
    session: str  # owner-assigned opaque binding to this outside OAuth session, never its token

    def policy(self, launch):
        require(all(isinstance(x, str) and x.strip() for x in
                    (self.environment, self.project, self.account, self.session)), "missing_target")
        require(launch["request"]["model"] == MODEL, "wrong_model")
        return {
            "profile": "t3-execution", "daemon": "t3-outside-0.1.17", "workspace": self.project,
            "account": self.account, "tools": list(auth.EXECUTION),
            "generation": hash_request({"request": launch["digest"], "session": self.session,
                                        "environment": self.environment, "project": self.project,
                                        "account": self.account, "model": MODEL, "effort": EFFORT}),
        }


class Boundary(Protocol):
    """Missing host guarantees. Only the isolated test fixture implements these.

    Verification must cover the current session and project, included account,
    one bounded turn, exclusive writer, complete tool surface and disabled title
    inference. Binding is local to the worker. Never send a grant via T3.
    """
    def verify(self, target: Target, launch: dict) -> bool: ...
    def bind(self, thread: str, token: str): ...
    def send_if_current(self, thread: str, run: str | None, payload: dict) -> dict: ...
    def run_for_delivery(self, thread: str, delivery: str) -> str | None: ...
    def closed(self, attempt: str, thread: str, run: str | None, requests: int) -> bool: ...


def _id(value):
    require(isinstance(value, str) and value.strip() == value and 0 < len(value) <= 128, "bad_t3_id")
    return value


def _view(row):
    return {k: row.get(k) for k in ("launch_id", "state", "actual", "submission")}


class Evaluation:
    def __init__(self, store, target: Target, client, boundary: Boundary | None = None):
        self.store, self.target, self.client, self.host = store, target, client, boundary

    def _owned(self, lid):
        row = auth.inspect_launch(self.store, lid)
        expected = self.target.policy(row)
        require(row["policy"] and expected.items() <= row["policy"].items(), "wrong_approval")
        return row

    def _host(self, row):
        require(self.host is not None and not isinstance(self.client, Outside)
                and self.host.verify(self.target, row) is True, "t3_binding_unproven")

    def _read(self, row):
        """Check the same environment, request, project, exact thread and model."""
        t = self.target
        self._host(row)
        scope(self.client, t.environment, t.project)
        thread = _id(row["thread_id"])
        require(lookup(self.client, t.project, row["attempt_id"]) == thread, "request_mismatch")
        cfg = self.client.call("t3_thread_configure", threadId=thread)
        require(cfg["threadId"] == thread and cfg["modelSelection"] == selection()
                and cfg["runtimeMode"] == MODE and cfg["interactionMode"] == "default", "configuration_changed")
        read = self.client.call("t3_thread_read", threadId=thread, limit=1, runLimit=1)
        state = read["thread"]
        require(state["threadId"] == thread and state["projectId"] == t.project
                and state["providerInstanceId"] == PROVIDER and state["model"] == MODEL
                and state["runtimeMode"] == MODE and state["interactionMode"] == "default"
                and state["archived"] is False and state["parentThreadId"] is None and not state.get("readOnly")
                and not state.get("delegatedFrom") and not state.get("pendingBackgroundTasks")
                and not state.get("blockedOnThreadWait")
                and state["titleRegeneration"] is None and not state.get("lastTitleRegeneration"), "thread_changed")
        require(state["pendingRequestCount"] == 0 and not state.get("pendingQuestionRequestIds"),
                "pending_request")
        run = row["turn_id"]
        if run is None:
            require(state["status"] == "idle" and state["activeRunId"] is None and state["latestRunId"] is None
                    and state["runCount"] == state["itemCount"] == 0 and read["recentRuns"] == []
                    and read["items"] == [] and read["hasMore"] is False, "thread_not_empty")
        else:
            require(state["runCount"] == 1 and state["latestRunId"] == run and len(read["recentRuns"]) == 1,
                    "wrong_run")
            latest = read["recentRuns"][0]
            require(latest["runId"] == run and latest["status"] == state["status"]
                    and latest["model"] == MODEL and latest["providerInstanceId"] == PROVIDER
                    and latest.get("executedModel") == MODEL, "wrong_execution")
            require((state["activeRunId"] == run and state["status"] == "running")
                    or (state["activeRunId"] is None and state["status"] in _ENDED), "run_ambiguous")
        return state["status"]

    def start(self, lid, *, available_ram_mb):
        row = self._owned(lid)
        if row["state"] != "approved":
            return _view(row)
        self._host(row)
        # The approved binding pins this exact session, checked again by admit.
        with self.store._transaction() as conn:
            ledger._route(self.store, conn, row)
            caps, = conn.execute("SELECT capabilities_json FROM worker_sessions WHERE agent_id=?",
                                 (row["request"]["builder_id"],)).fetchone()
            require("t3-evaluation" in json.loads(caps)["tools"], "session_opt_in_required")
        info = probe(self.client, self.target.environment, self.target.project)
        require(all(info[k] for k in ("supervised", "model_listed", "medium_listed",
                                      "idle_contract", "interrupt_by_run")), "unsupported_t3")
        grant = auth.admit(self.store, lid, row["policy"], available_ram_mb=available_ram_mb, capable=True)
        token = grant.pop("token")
        attempt = grant["attempt_id"]
        key = self.store, lid, attempt
        entered = False
        try:
            self._host(grant)
            auth.begin_dispatch(*key)
            entered = True
            result = self.client.call(
                "t3_thread_launch", projectId=self.target.project, title="Swarmarium isolated evaluation",
                generateTitle=False, modelSelection=selection(), runtimeMode=MODE, interactionMode="default",
                clientRequestId=attempt, notifyOnCompletion=False,
            )
            require(result["projectId"] == self.target.project and result["modelSelection"] == selection()
                    and result["runId"] is None and result["status"] is None, "unexpected_launch")
            thread = _id(result["threadId"])
            row = auth.record_thread(*key, thread)
            self._read(row)
            auth.authorize_runtime(*key, thread)
            channel = self.host.bind(thread, token)
            require(channel.thread == thread and channel.tools == list(auth.EXECUTION), "extra_tools")
            me = channel.call("me", {})
            require(me == row["expected_me"], "wrong_me")
            pickup = channel.call("pickup", {})
            require(pickup == {"messages": []}, "unexpected_pickup")
            # Actual negative authorization probes through the new worker, before release.
            for operation, body, code in (
                ("get_work_order", {"work_order_id": row["request"]["work_order_id"]}, "NOT_READY"),
                ("work_status", {"work_order_id": row["request"]["work_order_id"]}, "PERMISSION_DENIED"),
            ):
                try:
                    channel.call(operation, body)
                except AuthorizationError as exc:
                    require(exc.code == code, "unexpected_denial")
                else:
                    raise Hold("early_access")
            self._read(row)
            ready = auth.ready(*key, thread, row["policy"]["generation"], me, pickup)
            delivery = ready["delivery_id"]
            row = auth.begin_hint(*key, thread, delivery)
            self._read(row)
            auth.authorize_runtime(*key, thread)
            # The host must atomically require idle and no pending request.
            # Stock t3_thread_send provides no such condition.
            sent = self.host.send_if_current(thread, None, {
                "threadId": thread, "clientRequestId": delivery, "message": _HINT, "mode": "queue",
            })
            require(sent["threadId"] == thread and sent["delivery"] == "started", "send_unconfirmed")
            run = _id(sent["runId"])
            require(self.host.run_for_delivery(thread, delivery) == run, "unbound_run")
            row = auth.record_turn(*key, thread, delivery, run)
            self._read(row)
            return _view(row)
        except Exception:
            if entered:
                auth.hold(*key)
            else:
                auth.abort(*key)
            raise

    def _intent(self, row, action):
        """Consume a single steering or stop right before external I/O."""
        with self.store._transaction(write=True) as conn:
            current = ledger._attempt(conn, row["launch_id"], row["attempt_id"])
            require(current["turn_id"] == row["turn_id"] and current["thread_id"] == row["thread_id"]
                    and current["turn_id"] and not current.get(action), "signal_already_handled")
            if action == "t3_steer":
                require(current["state"] == "running", "inactive_launch")
                ledger._runtime(self.store, conn, current)
            else:
                require(current["state"] in ("cancel_requested", "held"), "stop_not_requested")
            request = uuid.uuid4().hex
            ledger._save(self.store, conn, current, current["state"], **{action: request})
            return request

    def steer(self, lid):
        row = self._owned(lid)
        require(row["state"] == "running" and not row.get("t3_steer"), "inactive_or_already_steered")
        try:
            require(self._read(row) == "running", "inactive_launch")
            request = self._intent(row, "t3_steer")
            thread, run = row["thread_id"], row["turn_id"]
            reply = self.host.send_if_current(thread, run, {
                "threadId": thread, "message": _CHECK, "mode": "steer", "clientRequestId": request,
            })
            require(reply["threadId"] == thread and reply["runId"] == run and reply["delivery"] == "steered",
                    "steer_unconfirmed")
            return "steered"
        except Exception:
            auth.hold(self.store, lid, row["attempt_id"])
            raise

    def cancel(self, lid):
        self._owned(lid)
        auth.cancel_local(self.store, lid)
        return self.reconcile(lid)

    def reconcile(self, lid):
        """Read back the original operation. Never launch again or replay a send."""
        row = self._owned(lid)
        if row["state"] in _FINAL or not row.get("dispatched"):
            return _view(auth.reconcile_launch(self.store, lid))
        try:
            return self._reconcile(row)
        except Exception:
            if row["state"] not in ("cancel_requested", "submitted", "held"):
                auth.hold(self.store, lid, row["attempt_id"])
            raise

    def _reconcile(self, row):
        lid = row["launch_id"]
        key = self.store, lid, row["attempt_id"]
        if row["state"] in ("dispatching", "connected", "ready", "hinting", "running"):
            try:
                auth.authorize_runtime(*key, row["thread_id"])
            except SwarmariumError:
                row = auth.cancel_local(self.store, lid)
        self._host(row)
        if not row["thread_id"]:
            scope(self.client, self.target.environment, self.target.project)
            found = lookup(self.client, self.target.project, row["attempt_id"])
            if not found or row["state"] not in ("held", "cancel_requested"):
                return _view(row)
            row = auth.record_thread(*key, _id(found))
        thread = row["thread_id"]
        if row.get("hint_intent") and not row["turn_id"]:
            if row["state"] not in ("held", "cancel_requested", "submitted"):
                return _view(row)
            found = self.host.run_for_delivery(thread, row["delivery_id"])
            if not found:
                return _view(row)
            row = auth.record_turn(*key, thread, row["delivery_id"], _id(found))
        status = self._read(row)
        run = row["turn_id"]
        if run is None:
            if row["state"] not in ("held", "cancel_requested"):
                return _view(row)
        else:
            wait = self.client.call("t3_thread_wait", threadId=thread, runId=run, timeoutMs=1)
            require(wait["threadId"] == thread and wait["runId"] == run and wait["status"] == status
                    and not wait.get("pendingQuestionRequestIds"), "run_changed")
            if status == "running":
                if row["state"] in ("held", "cancel_requested") and not row.get("t3_interrupt"):
                    request = self._intent(row, "t3_interrupt")
                    reply = self.client.call("t3_thread_interrupt", threadId=thread, runId=run,
                                             clientRequestId=request)
                    require(reply["threadId"] == thread and reply["runId"] == run
                            and reply["status"] == "interrupt_requested", "unconfirmed_interrupt")
                return _view(row)
            require(wait["timedOut"] is False, "pending_run")
        actual = int(run is not None)
        require(self.host.closed(row["attempt_id"], thread, run, actual) is True, "closure_unproven")
        return _view(auth.close_launch(*key, thread, actual=actual))
