"""Execute on an owner-selected thread via its existing, authenticated transport."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from time import monotonic
from uuid import UUID

from . import owner_agent as owner
from .codex_activation import Busy, Hold as Hold, connect
from .codex_app_server import canonical_uuid
from .launch_authority import _require as require
from .models import SwarmariumError, hash_request, validate_sha256
from .review_stream import TurnStream, conclude, unreturned


class ConfiguredThread:
    """Subscribe on a fresh WebSocket. Never spawn, reconfigure or close the selected thread."""

    def __init__(self, transport, *, thread_id, verify, observations):
        self.transport = transport
        self.thread_id = canonical_uuid(thread_id)
        self.verify = verify
        self.observations = observations
        self.stream = None
        self.used = set()
        self.subscribed = not getattr(transport, "persistent", False)
        transport.watch_notifications(self._notify)

    def _notify(self, method, params):
        if self.stream is not None:
            self.stream(method, params)

    def _verified(self, p, thread, context):
        metadata = {k: v for k, v in thread.items() if k not in {"turns", "preview"}}
        return self.verify(deepcopy(p), deepcopy(metadata), deepcopy(context))

    def _environment(self, p):
        require(owner.scope(p) == "owner", "PROJECT_ENVIRONMENT_REQUIRED")

    def _current(self, p, context, *, turns=False):
        """Read the pinned thread and prove whose it is, whether or not it is busy.

        The approved model qualifies a send, in _ready. A later switch cannot undo a finished answer.
        """
        self._environment(p)
        if context is not None:
            require(
                context["project_id"] == p["project_id"]
                and context["installation_id"] == p["installation_id"]
                and context["context_sha256"] == p["context_sha256"]
                and context["profile"] == owner.profile(p),
                "PROJECT_BOUNDARY",
            )
        thread = self.transport.rpc("thread/read", threadId=self.thread_id, includeTurns=turns)["thread"]
        require(
            thread["id"] == self.thread_id and self._verified(p, thread, context) is True,
            "HOST_CONTROL_UNPROVEN",
        )
        return thread

    def _ready(self, p, context):
        """WRITER_BUSY means try later. It is only raised before anything is sent."""
        self._environment(p)
        require(self.stream is None, "WRITER_BUSY")
        thread = self._current(p, context)
        require(thread["model"] == p["model"], "HOST_CONTROL_UNPROVEN")
        require(
            thread["status"]["type"] == "idle"
            and thread.get("canAcceptDirectInput") is True
            and not thread["status"].get("activeFlags")
            and not thread.get("pendingRequestCount")
            and not thread.get("pendingQuestionRequestIds"),
            "WRITER_BUSY",
        )
        queued = self.transport.rpc("thread/queue/list", threadId=self.thread_id, limit=1)
        require(queued["data"] == [] and not queued.get("nextCursor"), "WRITER_BUSY")
        # A turn without overrides runs with these. They are observations, not identity.
        self.settings = dict(model=thread["model"], reasoning_effort=thread.get("reasoningEffort"))
        return owner.profile(p)

    def probe(self, p):
        return self._ready(p, None)

    def reconcile(self, p, context, guard, deadline, settings=None):
        """Recover a completed request once. Never infer absence from an empty history."""
        guard()
        require(monotonic() < deadline, "WINDOW_EXPIRED")
        request = str(UUID(context["request"]))
        self.used.add(request)
        thread = self._current(p, context, turns=True)
        matches = [
            t
            for t in thread["turns"]
            if any(
                item.get("clientId") == request and item.get("type") == "userMessage"
                for item in t.get("items", [])
            )
        ]
        require(len(matches) == 1, "UNCONFIRMED_DELIVERY")
        turn = matches[0]
        run = canonical_uuid(turn["id"])
        require(turn["status"] != "inProgress", "TURN_IN_PROGRESS")
        require(turn["status"] not in ("failed", "interrupted") and not turn.get("error"), "TURN_UNSUCCESSFUL")
        items = turn["items"]
        require(
            turn["status"] == "completed"
            and turn.get("itemsView", "full") == "full"
            and not turn.get("truncated")
            and len({i["id"] for i in items}) == len(items),
            "UNCONFIRMED_DELIVERY",
        )
        try:
            text, final = conclude(items, request)
        except Hold:
            require(False, "UNCONFIRMED_DELIVERY")
        require(sha256(text.encode()).hexdigest() == context["input_sha256"], "STALE_INPUT")
        guard()
        # History does not record the settings of an old turn. None means not observed.
        settings = settings or dict(model=None, reasoning_effort=None)
        return self._result(context, run, final["text"], {i["id"]: i["type"] for i in items}, p, settings,
                            unreturned(final))

    @staticmethod
    def _observed(settings, stream, whole):
        """A reported reroute names the model that ran. With events missing, silence proves nothing."""
        if stream.rerouted:
            return dict(settings, model=stream.rerouted[-1]["to"], rerouted=stream.rerouted)
        return dict(settings) if whole else dict(settings, model=None)

    def _result(self, context, run, answer, items, p, settings, missing):
        actions = self.observations(deepcopy(context), run, items)
        require(isinstance(actions, list), "TOOL_EVIDENCE_REQUIRED")
        return answer, dict(
            context=context,
            run=run,
            mode=p["mode"],
            complete=True,
            actions=actions,
            output_sha256=sha256(answer.encode()).hexdigest(),
            settings=settings,
            **(dict(unreturned=missing) if missing else {}),
        )

    def run(self, p, context, text, guard, progress, deadline):
        require(self._ready(p, context) == context["profile"], "PROFILE_MISMATCH")
        require(context["input_sha256"] == sha256(text.encode()).hexdigest(), "STALE_INPUT")
        request = str(UUID(context["request"]))
        require(request not in self.used, "ALREADY_STARTED")
        if not self.subscribed:
            # A fresh WebSocket can send into a loaded thread without receiving its events.
            # Subscribe only after proving ownership and readiness, never during recovery.
            guard()
            require(monotonic() < deadline, "WINDOW_EXPIRED")
            resumed = self.transport.rpc("thread/resume", threadId=self.thread_id, excludeTurns=True)
            require(resumed["thread"]["id"] == self.thread_id, "WRONG_THREAD")
            require(self._ready(p, context) == context["profile"], "PROFILE_MISMATCH")
            self.subscribed = True
        inputs = [dict(type="text", text=text, text_elements=[])]
        stream = TurnStream(self.thread_id, request, inputs, progress)
        guard()
        require(monotonic() < deadline, "WINDOW_EXPIRED")
        self.stream = stream
        self.used.add(request)
        settings = self.settings
        try:
            try:
                reply = self.transport.rpc(
                    "turn/start", threadId=self.thread_id, clientUserMessageId=request, input=inputs
                )
            except Busy:
                self.used.discard(request)  # Refused before the send.
                raise
            stream.accepted(reply)
            check_at = 0
            while not stream.ended:
                if monotonic() >= check_at:
                    guard()
                    check_at = monotonic() + 1.0
                require(monotonic() < deadline, "WINDOW_EXPIRED")
                self.transport.pump_notification(deadline)
            try:
                answer, items = stream.finish()
            except Hold:
                if stream.failure:
                    raise
                # The turn completed but its events are incomplete. Read it back, never resend.
                return self.reconcile(p, context, guard, deadline, self._observed(settings, stream, False))
            guard()
        except (TimeoutError, OSError):
            return self.reconcile(p, context, guard, deadline, self._observed(settings, stream, False))
        except Exception as exc:
            if stream.turn and not stream.ended:
                # Exact owned run only. An interruption never releases an uncertain reservation.
                try:
                    self.transport.rpc("turn/interrupt", threadId=self.thread_id, turnId=stream.turn)
                except (Hold, SwarmariumError, OSError):
                    pass  # Report the original reason. The run stays uncertain.
            if isinstance(exc, Busy) and request in self.used:
                raise Hold(str(exc)) from exc  # Our turn went out. Busy would mean that it may be tried again.
            raise
        finally:
            self.stream = None
        # Confirm the owner and thread. Later activity in the thread does not undo a finished answer.
        self._current(p, context)
        return self._result(context, stream.turn, answer, items, p, self._observed(settings, stream, True),
                            stream.unreturned)


@contextmanager
def connected(target, *, verify, observations):
    """Use the owner's existing local app server with a pinned thread, home, account and cwd."""
    target = deepcopy(target)
    require(isinstance(target["user_id"], str) and target["user_id"].strip(), "HOST_CONTROL_UNPROVEN")
    with connect(target, persistent=True) as client:

        def checked(p, thread, context):
            from pathlib import Path
            from .codex_activation import check_owner

            check_owner(client.rpc("account/read", refreshToken=False), thread, target)

            # Never forward private conversation history to a verifier.
            return (
                p["model"] == target["model"]
                and Path(thread["cwd"]).samefile(target["cwd"])
                and p["context_sha256"] == target["context_sha256"]
                and p["installation_id"] == target["installation_id"]
                and p["project_id"] == target["project_id"]
                and verify(p, thread, context) is True
            )

        yield ConfiguredThread(
            client, thread_id=target["thread"], verify=checked, observations=observations
        )


# Immutable identifiers for legacy offline receipts. The original harness lives under tests.
TASK = "codex-text-review-offline-v1"
GENERAL = "codex-text-offline-v1"
PROFILES = {
    TASK: "f78605c32c98e3668eafd87a719a0df324edac66daa229889280a56758b6c202",
    GENERAL: "f019eaaae07177f56ca58572b13135ad6d9e55cec47eb6a4037e50e43dd7cd59",
}


def profile(task):
    return PROFILES[task]


def check_probe(value, task):
    require(
        isinstance(value, dict)
        and value.get("mode") == "simulation"
        and value.get("profile") == profile(task)
        and set(value) == {"mode", "profile", "thread"},
        "INVALID_QUALIFICATION",
    )
    return canonical_uuid(value["thread"])


def verify(row, text):
    """Legacy simulation only. Submission evidence also pins the complete original receipt."""
    r = row.get("review_receipt")
    spec = row["supervised"]
    require(
        isinstance(r, dict)
        and isinstance(text, str)
        and text.strip()
        and r.get("mode") == "simulation"
        and r.get("profile") == profile(spec["result"])
        and r.get("thread") == row["thread_id"]
        and r.get("request") == row["turn_id"]
        and r.get("input_sha256") == sha256(spec["input"].encode()).hexdigest()
        and r.get("artifact_sha256") == sha256(text.encode()).hexdigest()
        and r.get("requests") == 1
        and r.get("paid_units") == 0
        and r.get("auxiliary") == 0
        and r.get("retries") == 0,
        "ARTIFACT_MISMATCH",
    )
    validate_sha256(r["prompt_sha256"])
    if "stream" in r or row.get("state") != "closed":
        base = {k: v for k, v in r.items() if k not in ("stream", "stream_sha256")}
        require(
            r.get("stream") and hash_request([base, r["stream"]]) == r.get("stream_sha256"),
            "STREAM_REQUIRED",
        )
    return text
