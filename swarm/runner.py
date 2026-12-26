"""One owner's outbound runner for one project.

`tick()` makes all the progress currently possible and returns. Call it again
after a wake-up, a delay or a restart: there is no other recovery entry point.
All state lives in the journal. The hub decides the project outcome, the owner's
local consent decides what this machine does, and the harness only reports what
it can prove. See docs/runner.md.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Callable, Mapping

from . import local_consent as consent
from .agents import producer_mark
from .harness import (Check, Harness, Job, Lookup, NotSent, Observation, Presence, Progress,
                      Readiness, decode_spec, encode_spec)
from .journal import OPEN, UNUSED, Journal, LocalAttempt
from .protocol import Attempt, Conflict, NotFound, Offer, Receipt, RunnerPort, Stale, SwarmError

View = Mapping[str, Attempt]  # the hub's unresolved attempts for this worker

# Refusals about the connection or login. They say nothing about the attempt.
NO_DECISION = frozenset({"unauthenticated", "bad_host", "bad_request"})


# The harness proved that it did not send. The other ways not to send say nothing about it.
HARNESS_REFUSED = ("harness_not_sent", "proven_absent")


class HubUnreachable(Exception):
    """The call's outcome is unknown. It may have been recorded."""


class OperatorRequired(Exception):
    """Continuing could repeat work. A person must reconcile first."""


# What each code means. These wait for something that changes by itself, or have ended.
_PASSES = {
    "harness_not_ready": "The harness is busy or not ready. It is checked again on each tick."
                         " If this stays, look at the harness.",
    "harness_not_sent": "The harness proved that it sent nothing. The order is tried again.",
    "proven_absent": "The harness proved that nothing was sent. The order is tried again.",
    "interrupted_before_send": "The runner stopped before sending. The order is tried again.",
    "begin_unacknowledged": "The hub's permission to send was lost, so nothing was sent. The"
                            " order is tried again.",
    "permit_expired": "The permission to send ended before it was used. Nothing was sent.",
    "permit_mismatch": "The hub's permission was for other work. Nothing was sent.",
    "local_busy": "This share has as many attempts open as its owner allows.",
    "open_limit": "This share has as many attempts open as the project allows.",
    "already_claimed": "Another attempt holds this order.",
    "not_routed": "Its creator chose other workers for this order.",
    "begin_late": "The claim was not begun in time. Nothing was sent.",
    "released": "The hub took the claim back. Nothing was sent.",
    "withdrawal_not_confirmed": "The harness has not confirmed the request to stop. It is"
                                " asked again on each tick.",
    "superseded": "The order has a newer revision, so this one is no longer wanted.",
    "cancelled": "The order was cancelled, so its result is no longer wanted.",
}
# These stay as they are until somebody does something.
_PERSON = {
    "local_consent_unreadable": "Repair this machine's consent file. Nothing is decided until"
                                " then.",
    "local_share_missing": "This machine's consent file does not name this share.",
    "local_share_revoked": "The share was revoked on this machine.",
    "local_share_expired": "The share has expired on this machine.",
    "local_harness_changed": "The share now names another harness than this attempt uses.",
    "local_kind_not_shared": "The owner of this machine does not share this kind of work.",
    "local_own_work_only": "The owner of this machine shares it for their own work only.",
    "local_total_reached": "The share has used the total its owner set on this machine.",
    "local_input_too_large": "The input is larger than the share's max_input_bytes. Raise it,"
                             " or allow another share.",
    "local_recovery_not_agreed": "The result was recovered onto a share that this machine does"
                                 " not allow. Allow it here too.",
    "unsupported_kind": "The harness cannot do this kind of work.",
    "capability_unavailable": "The harness lacks something that the order needs.",
    "unconfined_cross_owner": "This is another person's work, and the harness does not confine"
                              " it. No setting waives that.",
    "harness_not_configured": "Start the runner with the harness that this attempt uses.",
    "offer_identity_missing": "The hub did not say whose work this is.",
    "wrong_project": "The hub offered work of another project.",
    "wrong_worker_principal": "The hub offered work meant for another owner's machine.",
    "input_mismatch": "The hub's order is not the one it offered. Look at the hub.",
    "withdrawn": "The share was withdrawn. Agree a new one. The project owner can recover a"
                 " kept result onto it.",
    "expired": "The share has expired. Agree a new one. The project owner can recover a kept"
               " result onto it.",
    "not_consented": "The share still needs its worker's consent at the hub.",
    "kind_not_in_policy": "The project's policy does not allow this kind of work.",
    "kind_not_shared": "The share does not cover this kind of work.",
    "capability_not_shared": "The share does not cover something that the order needs.",
    "attempt_limit": "The share has used all the attempts agreed for it.",
    "unit_limit": "The order needs more units than the share has left.",
    "units_unknown": "The share limits units, and the order does not say how many it needs.",
    "already_handled": "An attempt at this revision in this journal was sent, or may have been."
                       " It is never sent again. Revise the order to have it done again.",
    "uncertain": "This may have been sent, and is never sent again. The harness is asked on"
                 " each tick. If it cannot tell, a person must find out.",
    "result_unknown": "This was started, but the harness cannot account for the result. It is"
                      " asked again on each tick and nothing is resent.",
    "submission_unproven": "The hub closed this attempt and has no receipt for the result. The"
                           " result is kept here.",
    "receipt_mismatch": "The hub's receipt is not for this result. The result is kept here.",
    "not_open_at_hub": "The hub closed this attempt without this result. The result is kept"
                       " here.",
    "still_open_at_hub": "This attempt ended here, and the hub refused that report. Look for a"
                         " copied journal.",
    "already_begun": "Something else began this attempt, perhaps a copy of this journal. This"
                     " runner sent nothing, and takes the order again if the hub offers it.",
    "wrong_state": "Something else began this attempt. Look for a copied journal.",
    "late_claim_mismatch": "The hub holds a claim that is not the one this journal made.",
    "bad_outcome": "The hub is too old to take this claim back.",
    "hub_restored_from_older_copy": "The hub was restored from an older copy. Reconcile, then"
                                    " call Journal.clear_halt.",
    "unauthenticated": "The hub does not accept this runner's token.",
}


@dataclass(frozen=True)
class Reason:
    text: str
    needs_person: bool  # nothing here will change it


def explain(code: str) -> Reason:
    """Any code of a `Tick` in words, for whoever reads it."""
    kind, _, cause = code.partition(":")
    if kind == "hub_unreachable" and cause not in NO_DECISION:
        return Reason("The hub gave no answer. It is asked again on each tick.", False)
    code = cause or code
    if code in _PASSES:
        return Reason(_PASSES[code], False)
    return Reason(_PERSON.get(code, f"Not expected here: {code}. Look into it."), True)


@dataclass
class Tick:
    """What did not move, and why. Codes are stable, and `explain` puts them in words.
    Nothing here is an error."""

    skipped: dict[str, str] = field(default_factory=dict)  # order id -> code
    held: dict[str, str] = field(default_factory=dict)  # attempt id -> code
    unknown: list[str] = field(default_factory=list)  # hub attempts absent from the journal
    hub: str | None = None  # why the hub could not be used, if it could not

    def needs_person(self) -> dict[str, str]:
        """Order or attempt id -> what a person has to know. The rest sorts itself out."""
        found = {key: explain(code) for key, code in {**self.skipped, **self.held}.items()}
        return {key: reason.text for key, reason in found.items() if reason.needs_person}


class Runner:
    def __init__(self, port: RunnerPort, journal: Journal, consent_path: Path,
                 harnesses: Mapping[str, Harness], *, project: str,
                 clock: Callable[[], float] = time.time):
        """`journal.owner` is the owner's principal at the hub. A revision proven unsent
        is tried again on each tick that finds a harness ready for it, without limit."""
        self._port, self._journal, self._consent_path = port, journal, Path(consent_path)
        self._harnesses, self._project = dict(harnesses), project
        self._clock = clock
        self._steps = {
            "claiming": self._claim, "claimed": self._begin, "beginning": self._never_sent,
            "sending": self._reconcile, "uncertain": self._reconcile, "running": self._observe,
            "captured": self._export, "submitting": self._export, "withheld": self._recovered,
        }

    def tick(self) -> Tick:
        halted = self._journal.halted(self._project)
        if halted:
            raise OperatorRequired(halted)
        tick = Tick()
        view: View | None = None
        try:
            view = self._resume()
        except (HubUnreachable, SwarmError) as exc:
            tick.hub = getattr(exc, "code", None) or str(exc)
        known = self._journal.known(self._project, view or ())
        tick.unknown = sorted(set(view or ()) - {a.attempt_id for a in known})
        self._return_late_claims(known, view or {}, tick)
        self._hold_contradicted(known, tick)
        for attempt in self._journal.attempts(self._project, open_only=True):
            self._advance(attempt, view or {}, tick)
        if view is not None:
            self._flush_quietly(tick)  # first, so work proven unsent can be offered again
            self._accept(tick)
            self._flush_quietly(tick)
        return tick

    # --- taking work ---

    def _accept(self, tick: Tick) -> None:
        try:
            offers = self._hub(self._port.offers)
        except (HubUnreachable, SwarmError) as exc:
            tick.hub = getattr(exc, "code", None) or str(exc)
            return
        orders: dict[str, list[Offer]] = {}
        for offer in offers:
            orders.setdefault(offer.order_id, []).append(offer)
        for order_id, options in orders.items():
            # Decided in turn, because taking one order uses up limits for the next.
            attempt = denial = None
            try:
                offer, harness = self._choose(options)
            except consent.ConsentUnreadable:
                denial = "local_consent_unreadable"
            except _Held as exc:
                denial = str(exc)
            else:
                attempt = self._journal.intend(
                    project=self._project, order_id=order_id, revision=offer.revision,
                    input_digest=offer.input_digest, kind=offer.kind, needs=offer.needs,
                    requester=offer.requester_principal, share_id=offer.share_id,
                    harness=harness)
            if attempt is None:
                tick.skipped[order_id] = denial or self._occupied(order_id, offer.revision, tick)
                continue
            self._advance(attempt, {}, tick)
            attempt = self._journal.get(attempt.attempt_id)
            if attempt.state in UNUSED:  # nothing was sent, so a later tick tries again
                tick.skipped[order_id] = attempt.reason

    def _occupied(self, order_id: str, revision: int, tick: Tick) -> str:
        """Why the attempt that this journal already has does not make room for another."""
        for a in self._journal.attempts(self._project, open_only=True):
            if (a.order_id, a.revision) == (order_id, revision) and a.attempt_id in tick.held:
                return tick.held[a.attempt_id]
        return "already_handled"

    def _choose(self, options: list[Offer]) -> tuple[Offer, str]:
        """One of the shares offered for one order, and the harness it names. Every share
        is judged in full. Among those allowed, a harness that refused this revision less
        often comes first, so none that keeps refusing stands before one that might not.
        Then the best fit wins, and the hub's order breaks ties. If none is allowed, the
        first share's reason is raised."""
        terms = consent.load(self._consent_path, self._journal.owner)
        probe = cache(self._probe)  # one fresh check per harness and owner, for this order only
        refusals = self._journal.non_sends(
            self._project, options[0].order_id, options[0].revision, HARNESS_REFUSED)
        best, denials = None, []
        for offer in options:
            share = terms.find(self._project, offer.share_id)
            denial = self._offer_denial(offer, share, probe)
            if denial:
                denials.append(denial)
                continue
            readiness = probe(share.harness, self._own(offer.requester_principal))
            fit = -refusals.get(share.harness, 0), consent.fit(share, readiness)
            if best is None or fit > best[0]:
                best = fit, offer, share.harness
        if best is None:
            raise _Held(denials[0])
        return best[1:]

    def _offer_denial(self, offer: Offer, share: consent.LocalShare | None,
                      probe: Callable[[str, bool], Readiness]) -> str | None:
        identity = [getattr(offer, name, None)
                    for name in ("project_id", "requester_principal", "worker_principal")]
        if not all(isinstance(v, str) and v for v in identity):
            return "offer_identity_missing"
        project, requester, worker = identity
        if project != self._project:
            return "wrong_project"
        if worker != self._journal.owner:
            return "wrong_worker_principal"
        # What was measured here comes first. The hub may not say, and then the size is
        # found out once, after a claim. `_begin` checks the real input in any case.
        size = self._journal.input_bytes(
            self._project, offer.order_id, offer.revision, offer.input_digest)
        if size is None:
            size = getattr(offer, "input_bytes", None) or 0
        return self._work_denial(offer.share_id, share, offer.kind, offer.needs, requester,
                                 probe, input_bytes=size)

    def _send_denial(self, a: LocalAttempt, input_bytes: int = 0) -> str | None:
        # Checking a harness can be slow, so read the owner's terms after it.
        readiness = self._probe(a.harness, self._own(a.requester))
        return self._work_denial(a.share_id, self._share(a.share_id), a.kind, a.needs,
                                 a.requester, lambda *_: readiness, a, input_bytes)

    def _work_denial(self, share_id: str, share: consent.LocalShare | None, kind: str,
                     needs: tuple[str, ...], requester: str,
                     probe: Callable[[str, bool], Readiness],
                     a: LocalAttempt | None = None, input_bytes: int = 0) -> str | None:
        """The whole local decision to send, made fresh each time it matters."""
        own_work = self._own(requester)
        open_now, used = self._journal.usage(
            self._project, share_id, excluding=a.attempt_id if a else "")
        return consent.scope_denial(
            share, self._clock(), kind=kind, own_work=own_work, harness=a and a.harness,
        ) or consent.work_denial(
            share, kind=kind, needs=needs, own_work=own_work, open_now=open_now, used=used,
            probe=lambda: probe(share.harness, own_work), input_bytes=input_bytes)

    def _delivery_denial(self, a: LocalAttempt, share_id: str) -> str | None:
        """The local decision to let this attempt's result leave under one share."""
        return consent.scope_denial(
            self._share(share_id), self._clock(), kind=a.kind, harness=a.harness,
            own_work=self._own(a.requester))

    def _own(self, requester: str) -> bool:
        return requester == self._journal.owner

    def _share(self, share_id: str) -> consent.LocalShare | None:
        return consent.load(self._consent_path, self._journal.owner).find(self._project, share_id)

    def _probe(self, name: str, own_work: bool) -> Readiness:
        harness = self._harnesses.get(name)
        if harness is None:
            return Readiness((Check("configured", False),))
        try:
            return harness.probe(own_work) if getattr(
                harness, "by_owner", False) else harness.probe()
        except Exception as exc:
            return Readiness((Check("probe", False, type(exc).__name__),))

    def _return_late_claims(self, known: list[LocalAttempt], view: View, tick: Tick) -> None:
        """Give back a claim that the hub took from a delayed request after refusing the
        repeat. This journal closed it as refused, so it never asked to begin it and never
        will. Only the hub can rule out that a copy of this journal did, so it is asked to
        end the claim only if nobody has begun it."""
        for a in known:
            late = view.get(a.attempt_id)
            if a.state != "refused" or late is None:
                continue
            if (late.order_id, late.revision, late.input_digest, late.share_id) != (
                    a.order_id, a.revision, a.input_digest, a.share_id):
                tick.held[a.attempt_id] = "late_claim_mismatch"
                continue
            try:
                self._hub(self._port.report, a.attempt_id, "unbegun")
            except HubUnreachable as exc:
                tick.held[a.attempt_id] = f"hub_unreachable:{exc}"
            except SwarmError as exc:
                tick.held[a.attempt_id] = exc.code

    def _hold_contradicted(self, known: list[LocalAttempt], tick: Tick) -> None:
        """Name the attempts that ended here and that the hub still has open, although it
        was told. Nothing here can close them."""
        untold = {a.attempt_id for _, _, a in self._journal.pending_reports(self._project)}
        for a in known:
            if a.state == "conflict":
                tick.held[a.attempt_id] = a.reason
            elif a.state not in (*OPEN, "refused") and a.attempt_id not in untold:
                tick.held[a.attempt_id] = "still_open_at_hub"

    # --- one attempt ---

    def _advance(self, attempt: LocalAttempt, view: View, tick: Tick) -> None:
        """Step until nothing changes. One attempt's trouble never stops another's.
        Journal failures do propagate: without a journal nothing may continue."""
        try:
            while attempt.state in self._steps:
                before = attempt.state
                attempt = self._steps[before](attempt, view)
                # `_export` withholds on a newer view than this one, which may still name
                # an earlier share. Only a later tick's view can show a new recovery.
                if attempt.state in (before, "withheld"):
                    if attempt.denied or attempt.state == "uncertain":
                        tick.held[attempt.attempt_id] = attempt.denied or "uncertain"
                    return
            if attempt.state == "conflict":
                tick.held[attempt.attempt_id] = attempt.reason
        except HubUnreachable as exc:
            tick.held[attempt.attempt_id] = f"hub_unreachable:{exc}"
        except SwarmError as exc:
            tick.held[attempt.attempt_id] = exc.code
        except consent.ConsentUnreadable:
            tick.held[attempt.attempt_id] = "local_consent_unreadable"
        except _Held as exc:
            tick.held[attempt.attempt_id] = str(exc)

    def _claim(self, a: LocalAttempt, view: View) -> LocalAttempt:
        try:  # unchanged arguments, so a lost answer is replayed rather than repeated
            self._hub(self._port.claim, a.attempt_id, a.order_id, a.revision, a.input_digest,
                      a.share_id)
        except SwarmError as exc:
            return self._journal.move(a, "refused", reason=exc.code)
        return self._journal.move(a, "claimed")

    def _begin(self, a: LocalAttempt, view: View) -> LocalAttempt:
        denial = self._send_denial(a)
        if denial:
            return self._release(a, denial)
        try:
            spec = self._hub(self._port.brief, a.order_id, a.revision)
        except SwarmError as exc:
            return self._release(a, exc.code)
        share, size = self._share(a.share_id), sum(map(len, spec.inputs.values()))
        fault = None
        if (spec.digest, spec.kind, spec.needs) != (a.input_digest, a.kind, a.needs):
            fault = "input_mismatch"
        elif share and not share.fits(size):
            fault = "local_input_too_large"
            self._journal.note_input_bytes(a, size)  # so the next choice can pass this share by
        if fault:
            return self._journal.move(a, "rejected", reason=fault, report="unsent")

        a = self._journal.move(a, "beginning", spec=encode_spec(spec))
        try:
            permit = self._hub(self._port.begin, a.attempt_id)
        except HubUnreachable:
            return self._release(a, "begin_unacknowledged")
        except SwarmError as exc:
            if exc.code == "already_begun":
                # Only another holder of this id could have begun it, so this
                # journal cannot claim that nothing was sent.
                return self._journal.move(a, "conflict", reason=exc.code)
            return self._release(a, exc.code)
        if ((permit.attempt_id, permit.order_id, permit.revision, permit.input_digest) !=
                (a.attempt_id, a.order_id, a.revision, a.input_digest)
                or not permit.capabilities.issuperset(a.needs)):
            return self._release(a, "permit_mismatch")
        # The hub may have been slow to answer, so decide again before sending.
        denial = self._send_denial(a, size)
        if denial or permit.send_before is not None and self._clock() >= permit.send_before:
            return self._release(a, denial or "permit_expired")
        harness = self._harness(a)

        a = self._journal.move(a, "sending")
        try:
            refs = harness.start(self._job(a, granted=permit.capabilities))
        except NotSent:
            return self._release(a, "harness_not_sent")
        except Exception:
            return self._reconcile(a, view)
        return self._running(a, refs)

    def _running(self, a: LocalAttempt, refs: Mapping[str, str]) -> LocalAttempt:
        """The hub never takes "sent" back. So a harness that may still prove that it sent
        nothing gets that report only once there is a result, which proves the send."""
        late = getattr(self._harness(a), "may_refuse_late", False)
        return self._journal.move(a, "running", refs=refs, report=None if late else "sent")

    def _never_sent(self, a: LocalAttempt, view: View) -> LocalAttempt:
        return self._release(a, "interrupted_before_send")

    def _release(self, a: LocalAttempt, reason: str) -> LocalAttempt:
        return self._journal.move(a, "released", reason=reason, report="unsent")

    def _reconcile(self, a: LocalAttempt, view: View) -> LocalAttempt:
        """A send may have happened. Only the harness's evidence can settle it."""
        found = self._lookup(a)
        if found.presence is Presence.FOUND:
            return self._running(a, found.refs)
        if found.presence is Presence.ABSENT:
            return self._release(a, "proven_absent")
        if a.state == "sending":
            a = self._journal.move(a, "uncertain", report="uncertain")
        return self._stop_if_denied(a, view)

    def _lookup(self, a: LocalAttempt) -> Lookup:
        try:
            return self._harness(a).lookup(self._job(a))
        except _Held:
            raise
        except Exception as exc:
            return Lookup(Presence.UNKNOWN, detail=type(exc).__name__)

    def _observe(self, a: LocalAttempt, view: View) -> LocalAttempt:
        """Keep the result first, whatever the permissions. Keeping is not exporting."""
        try:
            seen = self._harness(a).observe(self._job(a))
        except _Held:
            raise
        except Exception as exc:
            seen = Observation(Progress.UNKNOWN, detail=type(exc).__name__)
        if seen.progress is Progress.RESULT and isinstance(seen.result, bytes):
            return self._journal.move(a, "captured", result=seen.result, units=seen.units,
                                      refs=seen.refs, report="sent")  # if not reported yet
        if seen.progress is Progress.FAILED:
            if not self._journal.reported(a, "sent"):
                # Failing is no proof that nothing was sent. Only `lookup` can say that, and
                # while it cannot answer, the attempt must not end one way or the other.
                presence = self._lookup(a).presence
                if presence is Presence.ABSENT:
                    return self._release(a, "harness_not_sent")
                if presence is Presence.UNKNOWN:
                    raise _Held("result_unknown")
            return self._journal.move(a, "failed", units=seen.units, report="failed")
        a = self._stop_if_denied(a, view)
        if seen.progress is not Progress.RUNNING:
            # It was started, but the harness has no account of it now. Unlike
            # "uncertain" this is not journaled: a later look may find it.
            raise _Held("result_unknown")
        return a

    def _stop_if_denied(self, a: LocalAttempt, view: View) -> LocalAttempt:
        a = self._standing(a, view)
        if a.denied and not a.withdrawal:
            try:
                a = self._journal.note_withdrawal(a, self._harness(a).withdraw(self._job(a)))
            except _Held:
                raise
            except Exception:
                raise _Held("withdrawal_not_confirmed") from None
        return a

    def _standing(self, a: LocalAttempt, view: View) -> LocalAttempt:
        """Record, permanently, that this share stopped covering the attempt."""
        hub = view.get(a.attempt_id)
        if hub is not None and hub.share_id != a.share_id:
            # The owner recovered it at the hub. This machine must agree as well.
            if self._delivery_denial(a, hub.share_id) is None:
                a = self._journal.rebind(a, hub.share_id)
        if a.denied is None:
            denial = self._delivery_denial(a, a.share_id) or (
                hub.blocked if hub is not None else None)
            if denial:
                a = self._journal.deny(a, denial)
        return a

    def _export(self, a: LocalAttempt, view: View) -> LocalAttempt:
        """The only place result bytes leave this machine."""
        self._flush()
        view = self._resume()  # permission as of now, not as of the start of the tick
        if self._may_be_submitted(a, view):
            return self._already_submitted(a)
        a = self._standing(a, view)
        if a.attempt_id not in view:
            return self._journal.move(a, "conflict", reason="not_open_at_hub")
        if a.denied:
            return self._journal.move(a, "withheld", reason=a.denied, report="finished")
        if view[a.attempt_id].share_id != a.share_id:
            # The hub would deliver under a share this machine has not agreed to.
            raise _Held("local_recovery_not_agreed")
        # Still open, so an earlier submit has not been recorded and may be repeated.
        if a.state == "captured":
            a = self._journal.move(a, "submitting")
        try:
            receipt = self._hub(self._port.submit, a.attempt_id, a.result, a.result_digest,
                                units=a.units)
        except SwarmError as exc:
            if isinstance(exc, Conflict) and not isinstance(exc, Stale):
                return self._journal.move(a, "conflict", reason=exc.code)
            a = self._journal.deny(a, exc.code)
            return self._journal.move(a, "withheld", reason=exc.code, report="finished")
        return self._settle(a, receipt)

    def _may_be_submitted(self, a: LocalAttempt, view: View) -> bool:
        """Not open at the hub, and this journal tried to submit it at some point. It may
        since have been withheld and recovered, so its state alone does not tell."""
        return a.attempt_id not in view and (
            "submitting", None) in self._journal.events(a.attempt_id)

    def _already_submitted(self, a: LocalAttempt) -> LocalAttempt:
        """The hub closed an attempt whose `submit` went unanswered. Read the receipt.
        That sends no result bytes, so it needs no permission to send them."""
        try:
            receipt = self._hub(self._port.submission_receipt, a.attempt_id)
        except NotFound:
            raise _Held("submission_unproven") from None
        return self._settle(a, receipt)

    def _settle(self, a: LocalAttempt, receipt: Receipt) -> LocalAttempt:
        if not self._proves(receipt, a):
            return self._journal.move(a, "conflict", reason="receipt_mismatch")
        return self._journal.move(a, "settled", receipt_id=str(receipt.receipt_id))

    @staticmethod
    def _proves(receipt: Receipt, a: LocalAttempt) -> bool:
        """Is this the hub's record of exactly these bytes for exactly this attempt?"""
        expected = {"attempt_id": a.attempt_id, "order_id": a.order_id, "revision": a.revision,
                    "input_digest": a.input_digest, "digest": a.result_digest}
        return (receipt.op, receipt.subject) == ("submit", a.attempt_id) and all(
            receipt.result.get(name) == value for name, value in expected.items())

    def _recovered(self, a: LocalAttempt, view: View) -> LocalAttempt:
        """A withheld result moves only if the hub names a new share for it, or
        turns out to have taken an earlier submit after all."""
        if self._may_be_submitted(a, view):
            view = self._resume()  # the given view may be missing or older than this attempt
            if a.attempt_id not in view:
                return self._already_submitted(a)
        a = self._standing(a, view)
        return a if a.denied else self._journal.move(a, "captured")

    def _harness(self, a: LocalAttempt) -> Harness:
        harness = self._harnesses.get(a.harness)
        if harness is None:
            raise _Held("harness_not_configured")
        return harness

    def _job(self, a: LocalAttempt, *, granted: frozenset[str] | None = None) -> Job:
        return Job(a.attempt_id, decode_spec(a.spec), a.refs, own_work=self._own(a.requester),
                   granted=granted)

    # --- the hub ---

    def _hub(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """`SwarmError` is the hub's definite answer. Anything else is no answer."""
        try:
            return call(*args, **kwargs)
        except SwarmError as exc:
            if exc.code in NO_DECISION:
                raise HubUnreachable(exc.code) from exc
            raise
        except Exception as exc:
            raise HubUnreachable(getattr(exc, "code", type(exc).__name__)) from exc

    def _resume(self) -> View:
        """Unresolved attempts as the hub sees them now. Events are only a signal to
        look, and this looks at everything, so none need separate handling."""
        try:
            page = self._hub(self._port.resume, self._journal.cursor(self._project))
        except SwarmError as exc:
            if exc.code == "cursor_ahead":
                self._journal.halt(self._project, "hub_restored_from_older_copy")
                raise OperatorRequired("hub_restored_from_older_copy") from exc
            raise
        self._journal.save_cursor(self._project, page.cursor)
        return {a.attempt_id: a for a in page.unresolved}

    def _flush(self) -> None:
        """Deliver reports in the order things happened. Repeats are replayed."""
        for seq, outcome, a in self._journal.pending_reports(self._project):
            facts: dict[str, Any] = {}
            if outcome == "sent":
                facts["evidence"] = {"harness": a.harness, "run": str(a.refs.get("run", ""))}
                if session := a.refs.get("session"):  # known here only, so just its mark leaves
                    facts["evidence"]["session"] = producer_mark(a.attempt_id, str(session))
            elif outcome == "finished":
                facts = {"digest": a.result_digest, "units": a.units}
            elif outcome == "failed":
                facts["units"] = a.units
            try:
                self._hub(self._port.report, a.attempt_id, outcome, **facts)
                answer = "recorded"
            except SwarmError as exc:
                answer = f"refused:{exc.code}"
            self._journal.close_report(seq, answer)

    def _flush_quietly(self, tick: Tick) -> None:
        try:
            self._flush()
        except HubUnreachable as exc:
            tick.hub = str(exc)


class _Held(Exception):
    """This order or attempt cannot move now, for a local reason."""
