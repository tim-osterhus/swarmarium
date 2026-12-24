"""Private protocol for an individually approved contributor to a single shared project."""

import argparse
from pathlib import Path
import signal
import sys
from time import monotonic

from . import billing, owner_agent as owner, participant, project_worker, supervised
from .client import SwarmariumAPIError
from .codex_activation import Hold
from .enrollment_cli import (
    locked_device_key,
    make_private_directory,
    open_new_private_file,
    read_private_json,
    require_private,
    write_durable,
)
from .models import canonical_json, hash_request, parse_strict_json_object
from .text_codex import MESSAGES as CODEX

MESSAGES = {
    **CODEX,
    "project_environment_unproven": "The separate project environment could not be verified. Nothing ran.",
    "MODEL_REROUTED": "Codex switched to a different model. The answer is saved here and was not submitted.",
    "source_witness_required": "This kind of research task needs a separate source check.",
}
RECHECK_SECONDS = 30


def check(value, reason="scope_changed"):
    if not value:
        raise Hold(reason)


def _profile(p):
    owner.profile(p)
    check(owner.scope(p) == "project", "distinct_owners_required")
    check(p["harness"] == "project-stdio", "wrong_harness")
    check(
        p["creator_member"] != p["builder_member"]
        and p["proof_until_ms"] > participant.now()
    )
    # Native item kinds support ordinary tasks. They cannot establish citation provenance.
    check(
        "research" not in p and not owner.RESEARCH_TOOLS.intersection(p["required"]),
        "source_witness_required",
    )
    return p


def pair(args):
    if args.root:
        # As in provision.py, one private envelope arrives on protected stdin.
        check(not sys.stdin.isatty(), "private_pipe_required")
        check(not args.root.exists(), "fresh_root_required")
        envelope = parse_strict_json_object(sys.stdin.buffer.read().decode("utf8"))
        check(set(envelope) == {"invitation", "profile"}, "wrong_input")
        invitation, p = envelope["invitation"], envelope["profile"]
    else:
        check(args.workspace and args.invite and args.profile, "wrong_input")
        invitation, p = args.invite, read_private_json(args.profile)
    p = _profile(p)
    choice = billing.choice(args.billing)
    # The guest pin is the contributor's own file. Check it before using the invitation.
    pins = project_worker.pinned(read_private_json(args.runtime), p) if args.runtime else None
    if args.root:
        make_private_directory(args.root)
    packet = participant.prepare(
        args.state,
        args.keys,
        args.workspace,
        args.url,
        p["installation_id"],
        p["project_id"],
        invitation,
        task=owner.TASK,
        agent_profile=p,
    )
    participant._create(args.state / "billing.json", canonical_json(dict(billing=choice)).encode())
    if pins:
        participant._create(args.keys / "runtime.json", canonical_json(pins).encode())
    # Fingerprint binds enrollment. The second comparison also binds the scoped verifier.
    return dict(state="pending", pairing=packet, confirmation=hash_request(packet))


def saved_choice(state, option=None):
    path = state / "billing.json"
    # A device paired before this choice existed never agreed to spend credits.
    saved = read_private_json(path)["billing"] if path.exists() else billing.INCLUDED_ONLY
    check(saved in billing.CHOICES.values(), "billing_choice_invalid")
    check(option is None or billing.choice(option) == saved, "billing_choice_mismatch")
    return saved


def approve(store, packet, *, fingerprint, confirmation, profile):
    """Authority-local only. Both comparisons must arrive over an authenticated channel."""
    if profile.get("harness") == "isolated-text-v1":
        owner.profile(profile)
        check(profile["proof_until_ms"] > participant.now(), "consent_expired")
    else:
        _profile(profile)
    check(
        set(packet) == {"device_id", "fingerprint", "peer_binding"}
        and fingerprint == packet["fingerprint"]
        and confirmation == hash_request(packet),
        "pairing_changed",
    )
    binding = packet["peer_binding"]
    check(
        binding["peer_task"] == owner.TASK
        and binding["profile_sha256"] == owner.profile(profile)
    )
    check(
        any(
            req["fingerprint"] == fingerprint
            and req["device_id"] == packet["device_id"]
            and req["member_id"] == profile["builder_member"]
            and req["installation_id"] == profile["installation_id"]
            and req["project_id"] == profile["project_id"]
            for req in store.pending_devices()
        ),
        "pending_device_mismatch",
    )
    owner.authorize(store, profile)
    return store.decide_device(
        packet["device_id"], fingerprint, approve=True, peer_binding=binding
    )


class _ConsentedParticipant(participant.Participant):
    """Keep the inspected authority grant fixed even on a new connection."""

    expected_scope = None

    def serve(self, until, **kwargs):
        try:
            return super().serve(until, **kwargs)
        except (ValueError, SwarmariumAPIError):
            # A separate stop command can invalidate an idle probe in flight.
            # Never obscure a claimed job or a turn needing reconciliation.
            if (
                getattr(self, "record", {}).get("stage") == "waiting"
                and "ticket" not in self.record
            ):
                if self.stopped or self.stop_file.exists():
                    return "stopped"
            raise

    def identity(self):
        me = super().identity()
        check(self.expected_scope in (None, self.scope))
        return me

    def call(self, op, **fields):
        result = super().call(op, **fields)
        if op == "check":
            self.guard()  # A local pause can race the authority reply.
        return result


class Contributor(_ConsentedParticipant):
    """Take ordinary project tasks one after another while the owner's usage can pay for them."""

    paused = None
    recheck = 0

    def call(self, op, **fields):
        if op == "poll" and not self._payable():
            return {"state": "idle"}  # Nothing is claimed, so nothing needs reconciling.
        return super().call(op, **fields)

    def _payable(self):
        if self.paused and monotonic() < self.recheck:
            return False
        reason = self.host.unpaid()
        if reason and "ticket" in self.record:
            raise Hold(reason)  # Claimed but not started. Resume continues it.
        if reason != self.paused:
            participant.emit(
                **dict(state="usage_paused", reason=reason, message=MESSAGES.get(reason))
                if reason
                else dict(state="usage_available")
            )
        self.paused, self.recheck = reason, monotonic() + RECHECK_SECONDS
        return not reason

    def save(self, **fields):
        usage = getattr(self.host, "usage", None) if fields.get("stage") == "return" else None
        super().save(**fields, **({"usage": usage} if usage else {}))
        if usage and usage["choice"] == billing.INCLUDED_ONLY and (
            usage["after"] != "included" or usage["credit_balance"] == "decreased"
        ):
            participant.emit(state="usage_notice", billing=usage)


def consent(client, keys, until=None):
    p = _profile(client.profile)
    me = client.identity()
    if until is None:
        until = me["expires_at_ms"]
    check(
        type(until) is int
        and participant.now() < until <= min(me["expires_at_ms"], p["proof_until_ms"]),
        "consent_expired",
    )
    check(supervised.workspace_id(client.workspace, configured=True) == me["workspace"])
    target = (
        project_worker.runtime(keys, p)["thread"] if p["mode"] == "configured" else None
    )
    return dict(
        profile=p,
        thread=target,
        endpoint=client.config["url"],
        scope=hash_request(me),
        device=me["device_id"],
        worker=me["actor_id"],
        policy_revision=me["revision"],
        workspace=me["workspace"],
        until_ms=until,
        slots=1,
        budget_unit="requests",
        task=owner.TASK,
        billing=saved_choice(client.state),
        permission="project_work",
    )


def _run(args, client):
    stop = client.stop_file
    check(not stop.exists(), "stopped")
    path = args.state / "consent.json"
    choice = saved_choice(args.state, args.billing)
    if args.action == "resume":
        saved = read_private_json(path)
        digest, until = saved["consent"], saved["until_ms"]
    else:
        digest, until = args.consent, args.until_ms
        check(not path.exists(), "use_resume")
    scope = consent(client, args.keys, until)
    check(hash_request(scope) == digest, "consent_mismatch")
    client.expected_scope = scope["scope"]
    if client.journal.exists():
        require_private(client.journal)
        journal = parse_strict_json_object(client.journal.read_bytes().decode("utf8"))
        if journal["stage"] in ("starting", "closing", "closed"):
            raise Hold("reconcile_before_resume")
        check(
            journal["scope"] == client.scope and journal["proof"]["until_ms"] == until
        )
    guest = project_worker.ProjectGuest(args.keys, client.profile)
    with project_worker.connected(guest, choice) as host:
        check(
            not stop.exists()
            and not client.stopped
            and hash_request(consent(client, args.keys, until)) == digest
        )
        if args.action == "wait":
            with open_new_private_file(path) as stream:
                write_durable(
                    stream,
                    canonical_json(dict(until_ms=until, consent=digest)).encode(),
                )
        return client.serve(until, owner_host=host)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Contribute one project worker for ordinary tasks over a private tunnel."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        (
            "pair",
            "Create an outbound pending pairing. Confirm both digests separately.",
        ),
        ("inspect", "Print the approved identity, scope, limits and consent digest."),
        ("wait", "Approve this exact window once and wait for work."),
        (
            "resume",
            "Continue the original opt-in after disconnect or controller restart.",
        ),
        (
            "pause",
            "Stop locally and close this offer. A fresh grant is required to contribute again.",
        ),
        ("withdraw", "Stop locally and revoke this peer window."),
    ):
        cmd = actions.add_parser(name, help=help_text)
        cmd.add_argument("--root", type=Path, help="Private folder holding state, keys and work.")
        cmd.add_argument("--state", type=Path)
        cmd.add_argument("--keys", type=Path)
        if name == "pair":
            cmd.add_argument("--workspace", type=Path)
            cmd.add_argument("--url", required=True)
            cmd.add_argument("--invite", type=Path)
            cmd.add_argument("--profile", type=Path)
            cmd.add_argument("--runtime", type=Path, help="Your own private guest pin.")
        if name in ("pair", "wait", "resume"):
            cmd.add_argument(
                "--billing",
                choices=billing.CHOICES,
                help="Your own choice. Default included-only. Saved when pairing.",
            )
        if name in ("inspect", "wait"):
            cmd.add_argument("--until-ms", type=int, required=name == "wait")
        if name == "wait":
            cmd.add_argument("--consent", required=True)
    args = parser.parse_args(argv)
    try:
        if args.root:
            check(args.root.is_absolute() and args.root.resolve() == args.root, "private_absolute_root_required")
            args.state, args.keys = args.root / "state", args.root / "keys"
            args.workspace = args.root / "work"
        check(
            args.state and args.keys and args.state.is_absolute() and args.keys.is_absolute(),
            "private_absolute_root_required",
        )
        if args.action == "pair":
            participant.emit(**pair(args))
            return 0
        client = Contributor(args.state, args.keys)
        check(client.normal)
        if args.action in ("pause", "withdraw"):
            participant.emit(state=client.stop(args.action))
            return 0
        if args.action == "inspect":
            scope = consent(client, args.keys, args.until_ms)
            participant.emit(
                state="approved",
                runtime_checked=False,
                offer=scope,
                consent=hash_request(scope),
            )
            return 0
        with locked_device_key(args.state / "controller.lock"):
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: setattr(client, "stopped", True))
            try:
                status = _run(args, client)
            finally:
                if (
                    client.stopped
                    or getattr(client, "record", {}).get("stage") == "starting"
                ):
                    client.stop("withdraw")
        held = getattr(client, "record", {}).get("held") if status == "held" else None
        participant.emit(state=status, **({"reason": held, "message": MESSAGES.get(held)} if held else {}))
        return 0 if status in ("stopped", "expired", "closed") else 1
    except Exception as exc:
        # Keep commands, account metadata, paths, task bytes and credentials out of logs.
        reason = str(exc) if isinstance(exc, Hold) else "check_local_setup_or_authority"
        participant.emit(
            state="held",
            reason=reason,
            message=MESSAGES.get(reason, "The local check stopped. Ask the owner before continuing."),
        )
        return 1
