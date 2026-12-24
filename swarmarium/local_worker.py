"""One owner-controlled, pull-only worker for the private supervised exercise."""

import uuid

from . import capability, orchestration, supervised
from . import launch_authority as ledger
from .models import AuthorizationError, ConflictError, SwarmariumError


class LocalWorker:
    """The device key stays in the contributor controller. Only text enters the transform."""

    research_fixture = False

    def __init__(self, device_key, workspace):
        self._device = device_key
        self.workspace = workspace
        self._token = None
        self._attempt = None

    def _target(self, store, lid):
        with store._transaction() as conn:
            r = ledger._get(conn, lid)
            if "supervised" not in r or {"t3", "peer_id"}.intersection(r["supervised"]["route"]):
                raise AuthorizationError("WRONG_ROUTE", "Expected a controlled task")
            ledger._require(("capability" in r["supervised"]) == self.research_fixture, "WRONG_ROUTE")
            supervised.check_device(store, conn, r, self._device, "builder")
            if supervised.workspace_id(self.workspace) != supervised.effective_route(r)["workspace"]:
                raise AuthorizationError("WRONG_WORKSPACE", "Wrong local workspace")
            return r

    def claim(self, store, lid):
        if self.research_fixture:
            ledger._require(capability.refresh(store, lid, self._device), "NOT_SELECTED")
        row = self._target(store, lid)
        if self._token or row["state"] != "approved":
            raise ConflictError("NOT_AVAILABLE", "Already active or awaiting approval")
        grant = ledger.admit(
            store,
            lid,
            row["policy"],
            available_ram_mb=512 if self.research_fixture else 1,
            capable=True,
            contributor_key=self._device,
        )
        self._attempt = grant["attempt_id"]
        self._token = grant.pop("token")
        return self._attempt

    def _call(self, store, op, **args):
        return orchestration.scoped_call(store, self._token, op, args)

    def pickup(self, store, lid):
        """Reopen the database between steps or replay a lost receipt on the same delivery."""
        r = self._target(store, lid)
        key = store, lid, self._attempt
        ledger._require(self._token and self._attempt == r["attempt_id"], "WRONG_ATTEMPT")
        if r["state"] == "admitted":
            r = ledger.begin_dispatch(*key)
        if r["state"] == "dispatching":
            r = ledger.record_thread(*key, "local-" + self._attempt)
        thread = r["thread_id"]
        if r["state"] == "connected":
            me = self._call(store, "me")
            empty = self._call(store, "pickup")
            r = ledger.ready(*key, thread, r["policy"]["generation"], me, empty)
        if r["state"] == "ready":
            r = ledger.begin_hint(*key, thread, r["delivery_id"])
        ledger._require(r["state"] == "hinting", "ALREADY_STARTED")
        (msg,) = self._call(store, "pickup")["messages"]
        ledger._require(msg["message_id"] == r["delivery_id"], "WRONG_ASSIGNMENT")
        for stage in ("OBSERVED", "ACKNOWLEDGED"):
            self._call(store, "record_receipt", message_id=msg["message_id"], stage=stage)
        return msg

    def _start(self, store, lid):
        # Only this transaction may enter the transform. Never run again from a durable intent.
        with store._transaction(write=True) as conn:
            r = ledger._attempt(conn, lid, self._attempt)
            ledger._require(
                r["state"] == "hinting" and r["acknowledged_at_ms"] and not r["turn_id"],
                "ALREADY_STARTED",
            )
            ledger._runtime(store, conn, r)
            if self.research_fixture:
                r["execution_ms"] = store._now_ms()
            ledger._save(store, conn, r, "running", turn_id=uuid.uuid4().hex)

    def _transform(self, text):
        return text.upper()

    def execute(self, store, lid):
        r = self._target(store, lid)
        oid = r["request"]["work_order_id"]
        self._start(store, lid)
        task = self._call(store, "get_work_order", work_order_id=oid)["work_order"]
        answer = self._transform(task["description"])
        receipt = self._call(
            store,
            "submit_work_order",
            work_order_id=oid,
            expected_version=task["version"],
            fence_token=task["fence_token"],
            artifact_ref="inline:controlled-text",
            artifact_sha256=supervised._sha(answer),
            test_evidence={"text": answer, "digest": r["digest"]},
            idempotency_key=self._attempt,
        )
        self._token = None
        return receipt

    def poll(self, store, *, launch_id=None):
        """One bounded pickup pass. No scheduling or worker creation."""
        with store._transaction() as conn:
            project = store._project_in_txn(conn)
            grant = store._device_in_txn(conn, self._device, project["installation_id"], project)
            if not ledger._exists(conn):
                return None
            ids = (
                [(launch_id,)]
                if launch_id is not None
                else conn.execute(
                    "SELECT launch_id FROM launches WHERE unresolved=1 ORDER BY rowid"
                ).fetchall()
            )
            for (lid,) in ids:
                r = ledger._get(conn, lid)
                if (
                    "supervised" in r
                    and not {"t3", "peer_id"}.intersection(r["supervised"]["route"])
                    and ("capability" in r["supervised"]) == self.research_fixture
                    and (
                        ledger.builder_id(r) == grant["agent_id"]
                        or (
                            self.research_fixture
                            and r["state"] == "approved"
                            and capability.candidate_device(conn, r, grant["device_id"])
                        )
                    )
                    and ledger._view(store, r)["state"]
                    in {
                        "approved",
                        "admitted",
                        "dispatching",
                        "connected",
                        "ready",
                        "hinting",
                        "submitted",
                        "running",
                        "held",
                        "cancel_requested",
                    }
                ):
                    break
            else:
                return None
        if r["state"] == "approved":
            try:
                self.claim(store, lid)
            except ConflictError as exc:
                if exc.code == "NOT_SELECTED":
                    return None
                raise
        elif r["state"] == "submitted":
            return reconcile(store, lid)
        elif self._attempt != r["attempt_id"] or r["state"] in {"running", "held", "cancel_requested"}:
            # A second poller cannot take over or cancel another controller.
            return "reconcile_required"
        try:
            self.pickup(store, lid)
            self.execute(store, lid)
        except SwarmariumError:
            # No external execution. A known local stop can close the original attempt.
            self._token = None
            with store._transaction(write=True) as conn:
                current = ledger._attempt(conn, lid, self._attempt)
                if current["state"] not in ledger._FINAL and current["state"] != "held":
                    ledger._finish(store, conn, current, int(current["turn_id"] is not None))
            raise
        return reconcile(store, lid)


def reconcile(store, lid):
    """Local authority only. A crash after start leaves a held reservation, never a retry."""
    with store._transaction(write=True) as conn:
        r = ledger._get(conn, lid)
        ledger._require("supervised" in r and "t3" not in r["supervised"]["route"], "WRONG_ROUTE")
        if r["state"] in ledger._FINAL or not r["attempt_id"]:
            return ledger._view(store, r)["state"]
        if r.get("submission"):
            return ledger._finish(store, conn, r, 1)["state"]
        if not r["turn_id"]:
            return ledger._finish(store, conn, r, 0)["state"]
        if r["state"] != "held":
            ledger._revoke(store, conn, r)
            ledger._save(store, conn, r, "held", uncertain=True)
        return "held"
