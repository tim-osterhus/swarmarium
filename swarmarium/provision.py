"""Private one-use commissioning for a fresh text assignment. No guest or shared agent."""

from hashlib import sha256
from pathlib import Path
import signal
import sys
from time import monotonic

from . import (
    billing,
    contribution,
    owner_agent as owner,
    participant,
    supervised,
    text_codex as native,
    text_policy,
)
from .enrollment_cli import (
    locked_device_key,
    make_private_directory,
    read_private_json,
    require_private,
)
from .models import hash_request, canonical_json, parse_strict_json_object
from .text_codex import need

MODE = "configured"


def commission(
    *,
    invitation,
    proof,
    verified_sha256,
    fields,
    creator_member,
    creator_grant_id,
    request_owner,
    worker_owner,
    until_ms,
    max_seconds=None,
    max_output_bytes=None,
):
    """Authority-local. Send the return value privately down stdin, never as a URL or log."""
    need(
        set(fields) == {"title", "description", "payload"}
        and isinstance(fields["description"], str)
        and fields["description"].strip()
        and isinstance(fields["title"], str)
        and isinstance(fields["payload"], dict),
        "wrong_input",
    )
    one = dict(
        input_sha256=hash_request(fields),
        creator_sha256=hash_request(creator_grant_id),
        preflight=proof,
    )
    p = dict(
        installation_id=invitation["installation_id"],
        project_id=invitation["project_id"],
        builder_member=invitation["member_id"],
        creator_member=creator_member,
        request_owner=request_owner,
        worker_owner=worker_owner,
        model=native.MODEL,
        harness=native.HARNESS,
        mode=MODE,
        required=[],
        text=one,
        configuration_sha256=hash_request(proof),
        context_sha256=hash_request(one),
        proof_sha256=verified_sha256,
        proof_until_ms=until_ms,
        max_requests=1,
        max_input_bytes=len(canonical_json(fields).encode()),
    )
    limits = dict(max_output_bytes=max_output_bytes, max_seconds=max_seconds)
    p.update({k: v for k, v in limits.items() if v is not None})
    _profile(p)
    return dict(invitation=invitation, profile=p)


def _profile(p):
    owner.profile(p)
    need(p["mode"] == MODE and p["harness"] == native.HARNESS, "wrong_harness")
    need(p["proof_until_ms"] > participant.now(), "consent_expired")
    return p


def _choice(p, option=None):
    """The owner's choice is saved in the paired profile. A different one needs a new pairing."""
    saved = p["text"]["preflight"]["billing"]
    need(option is None or billing.choice(option) == saved, "billing_choice_mismatch")
    return saved


def _check(p):
    expected = p["text"]["preflight"]
    with native.opened(expected["challenge"], _choice(p)) as host:
        need(host.proof == expected, "preflight_changed")


def _pair(root, url, envelope, choice):
    participant._endpoint(url)
    need(
        set(envelope) == {"invitation", "profile"}
        and isinstance(envelope["invitation"], dict)
        and not root.exists(),
        "fresh_root_required",
    )
    p = _profile(envelope["profile"])
    # The invitation cannot choose for the account owner.
    need(_choice(p) == choice, "billing_choice_mismatch")
    _check(p)
    make_private_directory(root)
    packet = participant.prepare(
        root / "state",
        root / "keys",
        root / "work",
        url,
        p["installation_id"],
        p["project_id"],
        envelope["invitation"],
        task=owner.TASK,
        agent_profile=p,
    )
    return dict(state="pending", pairing=packet, confirmation=hash_request(packet))


def _offer(client):
    p = _profile(client.profile)
    me = client.identity()
    end = p["proof_until_ms"]
    need(
        end <= me["expires_at_ms"]
        and me["limit"] == 1
        and supervised.workspace_id(client.workspace, configured=True)
        == me["workspace"],
        "grant_mismatch",
    )
    return dict(
        endpoint=client.config["url"],
        profile=p,
        device=me["device_id"],
        worker=me["actor_id"],
        workspace=me["workspace"],
        scope=client.scope,
        policy_revision=me["revision"],
        until_ms=end,
        slots=1,
        budget_unit="requests",
        permission="one_exact_text_input",
    )


class _One(contribution._ConsentedParticipant):
    def call(self, op, **fields):
        reply = super().call(op, **fields)
        if op == "poll" and reply["state"] == "assigned":
            need(
                reply["ticket"]["input_sha256"] == self.profile["text"]["input_sha256"],
                "wrong_input",
            )
        return reply


class TextWorker:
    """One ephemeral writer. A durable starting record always precedes possible delivery."""

    def __init__(self, profile):
        self.profile = _profile(profile)
        self.used = self.sent = False
        self.pipe = None

    def project_binding(self):
        return owner.project_binding(_profile(self.profile))

    def probe(self, p):
        need(not self.used and p == self.profile, "changed_or_spent")
        return owner.profile(_profile(p))

    def run(self, p, context, text, guard, progress, deadline):
        need(
            context["profile"] == self.probe(p)
            and context["input_sha256"]
            == p["text"]["input_sha256"]
            == sha256(text.encode()).hexdigest()
            and context["context_sha256"] == p["context_sha256"]
            and context["project_id"] == p["project_id"]
            and context["installation_id"] == p["installation_id"],
            "wrong_input",
        )
        req = text_policy.request_id(context)
        seconds = owner.limit(p, "max_seconds")
        if seconds is not None:
            deadline = min(deadline, monotonic() + seconds)
        self.used = True
        guard(dict(context=context, action="read_assignment", children=[]))
        proof = p["text"]["preflight"]
        with native.opened(proof["challenge"], _choice(p)) as host:
            self.pipe = host.pipe
            need(host.proof == proof, "preflight_changed")
            host.pipe.deadline = deadline
            host.ready()
            stream = host.pipe.stream
            inputs = [dict(type="text", text=text, text_elements=[])]
            stream.begin(req, inputs)
            guard()
            need(monotonic() < deadline, "window_expired")
            host.sent = self.sent = True
            reply = host.rpc(
                "turn/start",
                threadId=host.tid,
                clientUserMessageId=req,
                input=inputs,
                approvalPolicy="never",
                environments=[],
                serviceTierForTurn="default",
                model=native.MODEL,
                effort=native.EFFORT,
            )
            stream.accepted(reply)
            check_at = 0
            while not stream.ended:
                if monotonic() >= check_at:
                    guard()
                    check_at = monotonic() + 1
                need(monotonic() < deadline, "window_expired")
                host.pipe.pump_notification(deadline)
            # The answer is complete. Time and usage can no longer take it back.
            # The participant records it before asking whether it may be returned.
            host.pipe.deadline = float("inf")
            usage = host.confirm()
        answer, facts = stream.finish()
        need(answer.strip(), "native_answer_empty")
        return answer, dict(
            context=context,
            mode=p["mode"],
            complete=True,
            run=stream.turn,
            actions=[],
            output_sha256=sha256(answer.encode()).hexdigest(),
            text_meter=text_policy.meter(
                p,
                context,
                stream.turn,
                answer,
                host.tid,
                facts,
                usage=usage,
                ignored=sorted(host.pipe.ignored),
            ),
        )


def _hold(client, worker, exc):
    # Keep the durable starting fence. Never store wire payloads, exception
    # text from the provider, raw identifiers or unvalidated token counters.
    pipe = worker.pipe
    details = pipe.diagnostic() if pipe else getattr(exc, "text_diagnostic", {})
    stream = pipe.stream if pipe else None
    record = client.record
    reason = (
        str(exc) if isinstance(exc, native.Hold) else "local_or_authority_check_failed"
    )
    correlation = hash_request(
        [
            record["ticket"]["order"],
            record["ticket"]["version"],
            record.get("context", {}).get("request"),
            stream.thread if stream else None,
            stream.turn if stream else None,
        ]
    )
    diagnostic = dict(
        details,
        reason=reason,
        sent=worker.sent,
        correlation_sha256=correlation,
        usage=stream.counts if stream else None,
    )
    client.save(diagnostic=diagnostic)
    return dict(state="held", reason=reason, diagnostic=diagnostic)


def _run(client, args):
    path = client.state / "text-consent.json"
    need(not client.stop_file.exists(), "stopped")
    _choice(client.profile, args.billing)
    offer = _offer(client)
    digest = hash_request(offer)
    client.expected_scope = offer["scope"]
    if args.action == "resume":
        need(read_private_json(path) == dict(consent=digest), "consent_mismatch")
    else:
        need(not path.exists() and not client.journal.exists(), "use_resume")
        need(args.consent == digest, "consent_mismatch")
    stage = None
    if client.journal.exists():
        record = read_private_record(client.journal)
        stage = record["stage"]
        need(
            stage in ("consenting", "waiting", "claimed", "picked", "return")
            and record["proof"]["until_ms"] == offer["until_ms"]
            and record["scope"] == client.scope,
            "reconcile_before_resume",
        )
    if stage != "return":
        _check(client.profile)
    need(
        not client.stopped
        and not client.stop_file.exists()
        and hash_request(_offer(client)) == digest,
        "consent_changed",
    )
    if args.action == "wait":
        participant._create(path, canonical_json(dict(consent=digest)).encode())
    worker = TextWorker(client.profile)
    try:
        status = client.serve(offer["until_ms"], owner_host=worker)
    except Exception as exc:
        if getattr(client, "record", {}).get("stage") != "starting":
            raise
        return _hold(client, worker, exc)
    if status == "closed":
        return dict(
            state=status,
            submission=client.record["receipt"],
            receipt_sha256=hash_request(client.record["provider_receipt"]),
            billing=client.record["provider_receipt"]["text_meter"].get("allowance"),
        )
    return dict(state=status)


def read_private_record(path):
    require_private(path)
    return parse_strict_json_object(path.read_bytes().decode("utf8"))


def _receipt(root):
    # Available to a separate operator read before the authority accepts the return.
    state = root / "state"
    require_private(state, directory=True)
    record = read_private_record(state / "journal.json")
    need(record["stage"] in ("return", "closing", "closed"), "no_confirmed_result")
    r = record["provider_receipt"]
    p = read_private_json(state / "config.json")["agent"]
    need(
        owner.profile(p) == r["context"]["profile"]
        and p["harness"] == native.HARNESS
        and record["sha256"]
        == r["output_sha256"]
        == sha256(record["text"].encode()).hexdigest()
        and r["context"] == record["context"]
        and r["mode"] == p["mode"]
        and r["complete"] is True,
        "receipt_mismatch",
    )
    text_policy.verify(p, r, record["text"])
    return dict(
        state="recorded",
        stage=record["stage"],
        profile_sha256=owner.profile(p),
        input_sha256=p["text"]["input_sha256"],
        output_sha256=r["output_sha256"],
        receipt_sha256=hash_request(r),
        usage=r["text_meter"]["stream"]["usage"],
        billing=r["text_meter"].get("allowance"),
    )


def dispatch(args):
    root = args.root
    need(
        root.is_absolute()
        and root.resolve() == root
        and not root.is_relative_to(Path(__file__).resolve().parents[1]),
        "private_absolute_root_required",
    )
    if args.action == "pair":
        need(not sys.stdin.isatty(), "private_pipe_required")
        return _pair(
            root,
            args.url,
            parse_strict_json_object(sys.stdin.buffer.read().decode("utf8")),
            billing.choice(args.billing),
        )
    require_private(root, directory=True)
    if args.action == "receipt":
        return _receipt(root)
    client = _One(root / "state", root / "keys")
    need(
        client.normal and client.profile.get("harness") == native.HARNESS,
        "wrong_harness",
    )
    if args.action in ("pause", "withdraw"):
        return dict(state=client.stop(args.action))
    if args.action == "inspect":
        need(not client.stop_file.exists(), "stopped")
        offer = _offer(client)
        return dict(state="approved", offer=offer, consent=hash_request(offer))
    with locked_device_key(client.state / "controller.lock"):
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: setattr(client, "stopped", True))
        try:
            return _run(client, args)
        finally:
            if client.stopped:
                client.stop("withdraw")
