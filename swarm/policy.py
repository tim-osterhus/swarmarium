"""Every permission rule, as pure functions. Each returns a reason to refuse, or None."""

from __future__ import annotations

from dataclasses import dataclass

from .protocol import Actor, Policy, Share, Terms


@dataclass(frozen=True, slots=True)
class Usage:
    """What a share has already committed. Released attempts do not count."""

    attempts: int
    open: int
    units: int


def execution_refusal(
    policy: Policy, share: Share, kind: str, needs: tuple[str, ...], now: float
) -> str | None:
    """Does the project, the owner and the participant all allow this work right now?"""
    if policy.kinds is not None and kind not in policy.kinds:
        return "kind_not_in_policy"
    if share.withdrawn_by is not None:
        return "withdrawn"
    if share.consented is None:
        return "not_consented"
    for terms in (share.offered, share.consented):
        if terms.expires_at is not None and now >= terms.expires_at:
            return "expired"
        if terms.kinds is not None and kind not in terms.kinds:
            return "kind_not_shared"
        if not set(needs) <= set(terms.capabilities):
            return "capability_not_shared"
    return None


def limit_refusal(share: Share, usage: Usage, units: int | None) -> str | None:
    """Would one more reservation exceed a limit either side chose to set?"""
    for terms in (share.offered, share.consented or Terms()):
        if terms.max_attempts is not None and usage.attempts >= terms.max_attempts:
            return "attempt_limit"
        if terms.max_open is not None and usage.open >= terms.max_open:
            return "open_limit"
        if terms.max_units is not None:
            if units is None:
                return "units_unknown"
            if usage.units + units > terms.max_units:
                return "unit_limit"
    return None


def expiry(share: Share) -> float | None:
    both = (share.offered, share.consented)
    return min((t.expires_at for t in both if t and t.expires_at is not None), default=None)


def review_refusal(policy: Policy, reviewer: Actor, worker: Actor, creator: str) -> str | None:
    if reviewer.actor_id in (worker.actor_id, creator):
        return "not_independent"
    if policy.separate_principals and reviewer.principal == worker.principal:
        return "same_principal"
    return None


def enroll_refusal(
    actor: Actor, principal: str, roles: frozenset[str], principal_exists: bool
) -> str | None:
    if "worker" in roles and roles & {"owner", "participant"}:
        return "worker_cannot_authorize"
    if "owner" in actor.roles:
        # An existing person enrolls their own devices; the owner cannot impersonate them.
        if principal_exists and principal != actor.principal:
            return "principal_taken"
        return None
    if "participant" in actor.roles and principal == actor.principal and roles == {"worker"}:
        return None
    return "role_required"


def speaks_for(actor: Actor, worker: Actor) -> bool:
    """May this actor consent, or manage the device, on the worker's side?"""
    return actor.principal == worker.principal and bool(actor.roles & {"owner", "participant"})
