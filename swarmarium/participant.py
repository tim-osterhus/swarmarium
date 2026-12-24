"""Outbound peer controller. One consent window, serial assignments and no authority DB."""

import argparse
from copy import deepcopy
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import agent_review, enrollment, lot_plan, peer_secrets, supervised, owner_agent as owner
from .auth import hash_token
from .client import SwarmariumAPIError, SwarmariumClient, read_private_credential
from .enrollment_cli import (
    locked_device_key,
    make_private_directory,
    open_new_private_file,
    read_private_json,
    replace_private_file,
    require_private,
    write_durable,
)
from .models import SwarmariumError, canonical_json, hash_request, parse_strict_json_object

# A gateway accepts 1 MiB per request unless its owner raised that. Larger results travel in parts.
BODY_BYTES = 900_000
PART_CHARS = 192 * 1024  # At most four bytes each on the wire.


def now():
    return time.time_ns() // 1_000_000


def check(ok):
    if not ok:
        raise ValueError("Peer boundary not satisfied")


def emit(**event):
    print(canonical_json(event), flush=True)


def _create(path, data):
    with open_new_private_file(path) as stream:
        write_durable(stream, data)


def _endpoint(url):
    check(re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url) and int(url.rsplit(":", 1)[1]) <= 65535)
    return url


def _keys(directory):
    require_private(directory, directory=True)
    for role in ("device", "worker"):
        os.environ[f"SWARMARIUM_{role.upper()}_WRAP_FILE"] = str(directory / (role + ".wrap"))


def prepare(
    state,
    keys,
    workspace,
    url,
    installation,
    project,
    invite_file=None,
    *,
    task=lot_plan.TASK,
    agent_profile=None,
):
    """Participant initiates binding. Only a verifier and opaque workspace pin leave this machine."""
    _endpoint(url)
    if task == owner.TASK:
        pin = owner.profile(agent_profile)
        check(
            invite_file
            and agent_profile["installation_id"] == installation
            and agent_profile["project_id"] == project
        )
    else:
        check(agent_profile is None)
    for path in (state, keys, workspace):
        check(path.is_absolute() and path.resolve() == path)
        check(not path.exists() or (task == owner.TASK and path == workspace and path.is_dir()))
        check(not any(path.is_relative_to(p) for p in (state, keys, workspace) if p != path))
    check(len({state, keys, workspace}) == 3)
    make_private_directory(state)
    if not workspace.exists():
        make_private_directory(workspace)
    peer_secrets.create_keys(keys)
    _keys(keys)
    token = secrets.token_urlsafe(32)
    config = {
        "url": url,
        "installation_id": installation,
        "project_id": project,
        "directory": str(workspace),
        "workspace": supervised.workspace_id(workspace, configured=task == owner.TASK),
    }
    _create(state / "peer.token", peer_secrets.seal("device", token, url))
    public = {"workspace": config["workspace"], "peer_token_sha256": hash_token(token)}
    if invite_file is not None:
        check(task in (lot_plan.TASK, owner.TASK, *agent_review.PROFILES))
        # A local commissioning pipe can supply the invitation directly, without a token file.
        invite = invite_file if isinstance(invite_file, dict) else read_private_json(invite_file)
        check(
            invite["project_id"] == project
            and invite["installation_id"] == installation
            and set(invite["permissions"]) == {"work:read", "work:claim", "work:submit"}
        )
        if task == owner.TASK:
            check(agent_profile["builder_member"] == invite["member_id"])
            config["agent"] = agent_profile
            public["profile_sha256"] = pin
        device, worker = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        pin = enrollment.fingerprint(invite, device, worker)
        reply = SwarmariumClient(url, timeout=3).pair_device(
            invite["invitation"], installation_id=installation, device_key=device, agent_token=worker
        )
        check(reply["status"] == "pending" and reply["fingerprint"] == pin)
        config.update(
            task=task,
            actor_id=invite["agent_id"],
            device_id=invite["device_id"],
            member_id=invite["member_id"],
        )
        public = dict(
            fingerprint=pin,
            device_id=invite["device_id"],
            peer_binding=dict(public, peer_task=task),
        )
    _create(state / "config.json", canonical_json(config).encode())
    _create(state / "controller.lock", b"0")
    return public


def optimize(text, workspace):
    # Execute only the installed stdlib-only planner in the pinned workspace.
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-S", str(Path(lot_plan.__file__).resolve())],
        cwd=workspace,
        env=env,
        input=text.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        timeout=5,
        check=True,
    )
    return run.stdout.decode("utf-8")


class Participant:
    renew = None
    renew_at = 0
    horizon = None

    def __init__(self, state, keys):
        require_private(state, directory=True)
        _keys(keys)
        self.state = state
        self.config = read_private_json(state / "config.json")
        self.task = self.config.get("task", supervised.RESULT)
        check(self.task in (supervised.RESULT, lot_plan.TASK, owner.TASK, *agent_review.PROFILES))
        self.normal = self.task == owner.TASK
        self.profile = self.config.get("agent")
        self.model = (
            self.profile["model"] if self.normal else supervised.local_model({"peer_task": self.task})
        )
        self.review = None
        self.fixture = None
        self.workspace = Path(self.config["directory"])
        url = _endpoint(self.config["url"])
        wrapped = read_private_credential(state / "peer.token")
        check(wrapped.startswith(peer_secrets.PREFIX))
        self.client = SwarmariumClient(
            url, peer_secrets.unseal("device", wrapped, url), timeout=30 if self.normal else 2
        )
        self.journal = state / "journal.json"
        self.stop_file = state / "STOP"
        self.stopped = False

    def identity(self):
        me = self.client.scoped_call("me", {})
        check(
            me["profile"] == "participant"
            and me["tools"] == ["me", "peer"]
            and me["active"] is True
            and me["model"] == self.model
            and me["task"] == self.task
            and me["slots"] == 1
            and type(me["revision"]) is int and me["revision"] > 0
            and me["limit"] == (owner.limit(self.profile, "max_requests") if self.normal else 1)
            and (not self.normal or me["profile_sha256"] == owner.profile(self.profile))
            and all(me[key] == self.config[key] for key in ("installation_id", "project_id", "workspace"))
        )
        if me["task"] in (lot_plan.TASK, owner.TASK, *agent_review.PROFILES):
            check(all(self.config[k] == me[k] for k in ("actor_id", "device_id", "member_id")))
        self.revision = me["revision"]
        self.scope = hash_request(me)
        return me

    def _extend(self):
        """Ask for a later end while this lease is still live. The authority decides."""
        if self.renew is None or not self.renew_at <= now() < self.until:
            return
        try:
            until = self.renew()
        except (SwarmariumError, SwarmariumAPIError, OSError):
            until = None  # The current lease still ends on time.
        if until is not None and until > self.until:
            self.until = until
            self.deadline = time.monotonic() + (until - now()) / 1000
        self.renew_at = (now() + self.until) // 2

    def guard(self):
        self._extend()
        check(
            not self.stopped
            and not self.stop_file.exists()
            and now() < self.until
            and time.monotonic() < self.deadline
        )
        if not self.normal:
            require_private(self.workspace, directory=True)
        check(supervised.workspace_id(self.workspace, configured=self.normal) == self.config["workspace"])

    def call(self, op, **fields):
        if op not in {"withdraw", "pause"}:
            self.guard()
        return self.client.scoped_call("peer", dict(scope=self.scope, action=op, **fields))

    def _persist(self, op, **fields):
        """Repeat an idempotent call through a lost connection, never past the lease or a local stop."""
        delay = 0.25
        while True:
            try:
                return self.call(op, **fields)
            except SwarmariumAPIError as exc:
                if not exc.disconnected:
                    raise
            time.sleep(delay)
            delay = min(2, delay * 2)
            self.guard()

    def stop(self, action):
        replace_private_file(self.stop_file, action.encode())
        self.identity()
        return self.call(action)["state"]

    def save(self, **fields):
        self.record.update(fields)
        replace_private_file(self.journal, canonical_json(self.record).encode())

    def _finish(self, receipt, limit=None):
        ticket = self.record["ticket"]
        check(
            set(receipt) == {"work_order_id", "revision", "artifact_sha256"}
            and receipt["work_order_id"] == ticket["order"]
            and receipt["artifact_sha256"] == self.record["sha256"]
            and type(receipt["revision"]) is int
            and receipt["revision"] >= 1
        )
        if self.normal:
            completed = self.record.get("completed", []) + [receipt]
            own = owner.limit(self.profile, "max_requests")
            check(limit is None or (type(limit) is int and len(completed) <= limit))
            check(own is None or (limit is not None and limit <= own))
            if limit is None or len(completed) < limit:
                self.record = dict(scope=self.scope, proof=self.record["proof"], completed=completed)
                self.save(stage="waiting")
                emit(state="submitted", revision=receipt["revision"], sha256=receipt["artifact_sha256"])
                return "idle"
        self.save(stage="closing", receipt=receipt)
        try:
            check(self.call("withdraw") == {"state": "stopped"})
        except SwarmariumAPIError as exc:
            if not exc.disconnected:
                raise
            try:
                self._persist("withdraw")
            except SwarmariumAPIError as again:
                if again.status_code != 401:  # The lost request already ended this grant.
                    raise
        self.save(stage="closed")
        return "closed"

    def step(self):
        if self.record["stage"] == "reconciling":
            # No probe. It asks whether a new turn may start, and this only reads back a sent one.
            check(self.host is not None)
            return self.run_owner(self.record["ticket"],self.record["context"],None)
        if self.record["stage"] == "return":
            return self._submit()
        if self.normal:
            self._probe()
            if self.call("listen")["state"] == "idle":
                check("ticket" not in self.record)
                return "idle"
        request = self.call("poll")
        if request["state"] == "idle":
            check("ticket" not in self.record)
            return "idle"
        if request["state"] != "assigned":
            return "held"
        ticket = request["ticket"]
        check(
            ticket == self.record.get("ticket", ticket)
            and ticket.get("expected_result") == self.task
            and type(ticket["version"]) is int and ticket["version"] >= 1
            and type(ticket["until_ms"]) is int
        )
        self.save(stage="claimed", ticket=ticket)
        (msg,) = self.call("pickup", ticket=ticket)["messages"]
        check(
            msg["work_order_id"] == ticket["order"]
            and msg["version"] == ticket["version"] + 1
            and msg == self.record.get("message", msg)
        )
        self.save(stage="picked", message=msg)
        key = {"ticket": ticket, "delivery": msg["message_id"]}
        self.call("observe", **key)
        task = self.call("ack", **key)["work_order"]
        text = task["description"]
        check(
            all(task[k] == v for k, v in msg.items())
            and isinstance(text, str)
            and text.strip()
            and (
                not self.normal
                or (size := owner.limit(self.profile, "max_input_bytes")) is None
                or len(text.encode()) <= size
            )
            and supervised._sha(text) == ticket["input_sha256"]
        )
        if self.task == lot_plan.TASK:
            lot_plan.validate(text)
        if self.task in agent_review.PROFILES:
            self.review.ready()
        if self.normal:
            self._probe()
        self.save(stage="starting")
        # Within this process nothing has run yet, so a lost start reply can be asked for again.
        reply = (self._persist if self.normal else self.call)("start", **key)
        context = reply.pop("context") if self.normal else None
        request = reply.pop("request_id") if self.task in agent_review.PROFILES else None
        check(reply == {"state": "start", "ticket": ticket})
        self.guard()
        if self.normal:
            return self.run_owner(ticket, context, text)
        if self.task in agent_review.PROFILES:
            request = agent_review.canonical_uuid(request)
            self.save(request_id=request)
            deadline = min(self.deadline, time.monotonic() + (ticket["until_ms"] - now()) / 1000)
            answer, receipt = self.review.execute(text, request, self.guard, deadline)
            self.save(stage="return", text=answer, sha256=supervised._sha(answer), provider_receipt=receipt)
            return self._submit()
        if self.task == lot_plan.TASK:
            answer = optimize(text, self.workspace)
        else:
            check(self.task == supervised.RESULT and self.fixture is not None)
            answer = self.fixture(text, self.workspace)
            check(answer == text.upper())
        self.save(stage="return", text=answer, sha256=supervised._sha(answer))
        return self._submit()

    def _probe(self):
        p = self.profile
        check(self.host is not None)
        if owner.scope(p) == "project":
            # A general host has no such capability. Only a project-bound runner
            # can present the independent, local environment binding.
            check(self.host.project_binding() == owner.project_binding(p))
        check(self.host.probe(deepcopy(p)) == owner.profile(p))

    def run_owner(self, ticket, context, text):
        check(
            context["profile"] == owner.profile(self.profile)
            and context["context_sha256"] == self.profile["context_sha256"]
            and context["project_id"] == self.config["project_id"]
            and context["installation_id"] == self.config["installation_id"]
            and context["policy"] == self.revision
            and context["request"]
            and context["digest"] == ticket["approval"]
            and all(context[k] == ticket[k] for k in ("attempt", "order", "version", "input_sha256"))
        )
        self.save(context=dict(context))
        # Every guard asks the authority, which ends the assignment with its lease. A renewable
        # lease can move, so the host gets the outer end that no renewal can pass.
        deadline = self.horizon or self.deadline

        def guard(operation=None):
            self.guard()
            check(time.monotonic() < deadline)
            if owner.scope(self.profile) == "project":
                check(self.host.project_binding() == owner.project_binding(self.profile))
            if operation is not None:
                owner.project_guard(context, operation)
            check(self._persist("check", ticket=ticket) == {"state": "running"})

        def progress():
            try:
                reply = self.call("progress", ticket=ticket)
            except SwarmariumAPIError as exc:
                if not exc.disconnected:
                    raise
                reply = self._persist("check", ticket=ticket)  # The count may already be recorded.
            check(reply == {"state": "running"})

        guard()
        if text is None:
            answer,receipt=self.host.reconcile(deepcopy(self.profile),context.copy(),guard,deadline)
        else:
            if isinstance(self.host,agent_review.ConfiguredThread):
                # From this durable point forward only exact readback is legal on restart.
                self.save(stage="reconciling")
            delay = 0.25
            while True:
                try:
                    answer, receipt = self.host.run(
                        deepcopy(self.profile), context.copy(), text, guard, progress, deadline
                    )
                    break
                except Exception as exc:
                    # Busy is only raised before a send. Anything else may have started the turn.
                    if getattr(exc, "code", None) != "WRITER_BUSY":
                        raise
                time.sleep(delay)
                delay = min(2, delay * 2)
                guard()
        check(
            receipt["context"] == context
            and receipt["complete"] is True
            and answer
            and receipt["output_sha256"] == supervised._sha(answer)
        )
        # Keep a finished answer before asking anyone again. Lost authority blocks acceptance only.
        self.save(stage="return", text=answer, sha256=supervised._sha(answer), provider_receipt=receipt)
        guard()
        return self._submit()

    def _submit(self):
        ticket, digest = self.record["ticket"], self.record["sha256"]
        body = {"text": self.record["text"]}
        if self.normal or self.task in agent_review.PROFILES:
            body["receipt"] = self.record["provider_receipt"]
        raw = canonical_json(body)
        if self.normal and len(raw.encode()) > BODY_BYTES:
            pieces = [raw[i : i + PART_CHARS] for i in range(0, len(raw), PART_CHARS)]
            for index, piece in enumerate(pieces):
                reply = self.call("part", ticket=ticket, index=index, text=piece)
                check(reply == {"state": "stored", "index": index})
            body = {"parts": len(pieces)}
        reply = self.call("return", ticket=ticket, sha256=digest, **body)
        if reply.get("state") == "held":
            self.save(held=reply["reason"])
            return "held"
        return self._finish(reply["receipt"], reply.get("limit"))

    def serve(self, until, renew=None, *, review_child=None, owner_host=None):
        """renew() returns a later end already granted by the authority, or None."""
        self.host = owner_host
        # A contributor's own consent end is fixed. Only same-owner work has a renewable lease.
        check(renew is None or (self.normal and owner.scope(self.profile) == "owner"))
        self.renew = renew
        try:
            return self._serve(until, review_child)
        finally:
            if self.review:
                self.review.close()

    def _transient(self, exc):
        """Trouble that leaves the assignment intact: no connection, or the owner's thread is in use."""
        stage = self.record.get("stage")
        if stage == "reconciling":  # Only readback can follow, never another send.
            return getattr(exc, "code", None) in {"TURN_IN_PROGRESS", "WRITER_BUSY"}
        lost = isinstance(exc, SwarmariumAPIError) and exc.disconnected
        busy = getattr(exc, "code", None) == "WRITER_BUSY"  # From a probe, before any assignment runs.
        return (lost or busy) and stage not in {"starting", "closing", "closed"}

    def _settle(self):
        """Do no more work, and report the end only once the wall clock shows it too.

        Windows moves its two clocks in separate steps of about 16 ms, so either can be first. The
        wait covers those steps and no more: a wall clock set back cannot prolong it.
        """
        steps = sum(time.get_clock_info(name).resolution for name in ("time", "monotonic"))
        end = max(self.deadline, time.monotonic()) + steps + 0.001  # now() drops part of a millisecond.
        while now() < self.until and time.monotonic() < end:
            time.sleep(0.001)

    def _serve(self, until, review_child):
        check(now() < until and (not self.normal or until <= self.profile["proof_until_ms"]))
        self.until = until
        self.deadline = time.monotonic() + (until - now()) / 1000
        self.renew_at = (now() + until) // 2
        if self.renew:
            self.horizon = time.monotonic() + (self.profile["proof_until_ms"] - now()) / 1000
        self.record = {}
        if self.journal.exists():
            require_private(self.journal)
            self.record = parse_strict_json_object(self.journal.read_text(encoding="utf-8"))
        stage = self.record.get("stage")
        if stage in {"starting", "closing", "closed"}:
            return "closed" if stage == "closed" else "held"
        me = None
        delay = 0.25
        idle = False
        while now() < self.until and time.monotonic() < self.deadline:
            if self.stopped or self.stop_file.exists():
                return "stopped"
            try:
                self.guard()
                if me is None:
                    me = self.identity()
                    check(self.until <= me["expires_at_ms"])
                    # With a renewable lease the owner's consent lasts as long as this grant can.
                    consent = me["expires_at_ms"] if self.renew else until
                    if self.task in agent_review.PROFILES and stage != "return":
                        # Legacy offline transcript harnesses are supplied only by tests.
                        if self.record:
                            return "held"
                        if review_child is None:
                            raise agent_review.Hold("missing_executor")
                        check(review_child.task == self.task)
                        self.review = review_child
                        review_probe = self.review.prepare()
                if not self.record:
                    if self.normal:
                        self._probe()
                    proof = {
                        "at_ms": now(),
                        "until_ms": consent,
                        "model": self.model,
                        "workspace": self.config["workspace"],
                        "probe": {"profile": owner.profile(self.profile), "mode": self.profile["mode"]}
                        if self.normal
                        else review_probe
                        if self.task in agent_review.PROFILES
                        else (
                            optimize(lot_plan.PROBE, self.workspace)
                            if self.task == lot_plan.TASK
                            else me["window"].upper()
                        ),
                    }
                    self.save(stage="consenting", proof=proof, scope=self.scope)
                check(self.record["scope"] == self.scope and self.record["proof"]["until_ms"] == consent)
                if self.record["stage"] == "consenting":
                    check(self.call("offer", proof=self.record["proof"]) == {"state": "offered"})
                    self.save(stage="waiting")
                state = self.step()
                if state != "idle":
                    return state
                if not idle:
                    emit(state="idle", model=self.model, slots=1, limit=me["limit"], until_ms=self.until)
                    idle = True
            except (SwarmariumAPIError, SwarmariumError, agent_review.Hold) as exc:
                if not self._transient(exc):
                    raise
            left = self.deadline - time.monotonic()
            time.sleep(max(0, min(delay, left)))
            if left <= delay:
                break  # Slept to the end. A coarse clock may not show it yet.
            delay = min(2, delay * 2)
        self._settle()
        return "expired"


def main(*, review_child=None, owner_host=None, fixture=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "run", "withdraw", "pause"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--keys", type=Path, required=True)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--url")
    parser.add_argument("--installation")
    parser.add_argument("--project")
    parser.add_argument("--until-ms", type=int)
    parser.add_argument("--consent", action="store_true")
    invitations = parser.add_mutually_exclusive_group()
    parser.add_argument("--profile", type=Path)
    invitations.add_argument("--agent-invite", type=Path)
    invitations.add_argument("--lot-invite", type=Path)
    invitations.add_argument("--review-invite", type=Path)
    invitations.add_argument("--text-invite", type=Path)
    parser.add_argument(
        "--task",
        choices=(supervised.RESULT, lot_plan.TASK, owner.TASK, *agent_review.PROFILES),
        default=owner.TASK if fixture is None else supervised.RESULT,
    )
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            check(args.installation and args.project and args.workspace and args.url)
            emit(
                **prepare(
                    args.state,
                    args.keys,
                    args.workspace,
                    args.url,
                    args.installation,
                    args.project,
                    args.agent_invite or args.text_invite or args.review_invite or args.lot_invite,
                    agent_profile=read_private_json(args.profile) if args.profile else None,
                    task=owner.TASK
                    if args.agent_invite
                    else agent_review.GENERAL
                    if args.text_invite
                    else (agent_review.TASK if args.review_invite else lot_plan.TASK),
                )
            )
            return 0
        client = Participant(args.state, args.keys)
        client.fixture = fixture
        if args.action != "run":
            status = client.stop(args.action)
        else:
            check(args.consent and args.until_ms and client.task == args.task)
            check(client.task != supervised.RESULT or fixture is not None)
            with locked_device_key(args.state / "controller.lock"):
                for sig in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(sig, lambda *_: setattr(client, "stopped", True))
                try:
                    status = client.serve(args.until_ms, review_child=review_child, owner_host=owner_host)
                finally:
                    # Revoke the one-use offer on ambiguous execution, but never
                    # release its reservation as unused or retry the turn.
                    uncertain = (client.normal or client.review is not None) and client.record.get(
                        "stage"
                    ) == "starting"
                    if uncertain or client.stopped or now() >= args.until_ms:
                        client.stop("withdraw")
        emit(state=status)
        return 0 if status in {"closed", "stopped", "expired"} else 1
    except agent_review.Hold as exc:
        reason = "missing_executor" if str(exc) == "missing_executor" else "provider_unconfirmed"
        emit(state="held", reason=reason)
        return 1
    except Exception:  # noqa: BLE001 - never expose credentials, task content or local paths on stderr
        emit(state="held")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
