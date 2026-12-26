"""What a creator may know of the project's workers, as pure functions. See docs/discovery.md.

A worker's report only describes it. Nothing here grants or refuses work: `policy.py` does,
and the matching below asks it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from typing import Iterable

from .policy import Usage, execution_refusal
from .protocol import AgentScope, AgentWork, Policy, Share, Terms, canonical


def _both(*limits: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """The names that every one of these allows. None is any name."""
    named = [set(names) for names in limits if names is not None]
    return tuple(sorted(set.intersection(*named))) if named else None


def _left(share: Share, name: str, used: int) -> int | None:
    """What remains of the tighter limit of the two sides."""
    limits = [getattr(terms, name) for terms in (share.offered, share.consented or Terms())]
    return min((limit - used for limit in limits if limit is not None), default=None)


def keep(work: Iterable[AgentWork], shares: Iterable[Share]) -> str:
    """A report as it is stored: only what these shares, the worker's own live ones, cover.
    So what else its owner uses the agent for is not remembered, even if it was sent."""
    live = {share.share_id: share for share in shares}
    return canonical([
        asdict(replace(
            item, kinds=_both(item.kinds, share.offered.kinds, share.consented.kinds),
            capabilities=_both(
                item.capabilities, share.offered.capabilities, share.consented.capabilities)))
        for item in work if (share := live.get(item.share_id)) and share.consented])


def read(stored: str) -> tuple[AgentWork, ...]:
    return tuple(AgentWork(**item) for item in json.loads(stored))


def without(stored: str, share_id: str) -> str:
    return canonical([asdict(item) for item in read(stored) if item.share_id != share_id])


def scope(
    policy: Policy, share: Share, usage: Usage, work: AgentWork | None, live: bool, now: float,
    kind: str | None, needs: tuple[str, ...], units: int | None,
) -> AgentScope | None:
    """What this share allows now, or None if it does not cover what is asked. With a `kind`
    that is a whole order, so one without units does not fit a share that limits them.
    `work` is what the worker reported about it, if anything."""
    assert share.consented is not None  # the hub passes live shares only
    terms = (share.offered, share.consented)
    kinds = _both(policy.kinds, *(side.kinds for side in terms), work.kinds if work else None)
    allowed = _both(*(side.capabilities for side in terms), work.capabilities if work else None)
    if kinds == () or kind is not None and kinds is not None and kind not in kinds:
        return None
    if not set(needs) <= set(allowed):
        return None
    some_kind = kind or (kinds[0] if kinds else "any")
    if execution_refusal(policy, share, some_kind, needs, now) is not None:
        return None

    attempts = _left(share, "max_attempts", usage.attempts)
    open_now = _left(share, "max_open", usage.open)
    units_left = _left(share, "max_units", usage.units)
    if units_left is not None and (kind is not None if units is None else units > units_left):
        return None
    free = min((n for n in (work.free if work else None, attempts, open_now) if n is not None),
               default=None)
    if (attempts is not None and attempts <= 0
            or units_left is not None and units_left <= 0 and units != 0):
        state = "at_limit"
    elif work is None:
        state = "unreported"
    elif not live:
        state = "offline"
    elif not work.ready:
        state = "not_ready"
    else:
        state = "busy" if free is not None and free <= 0 else "available"
    return AgentScope(
        state, None if free is None else max(free, 0), kinds, allowed,
        None if units_left is None else max(units_left, 0),
        work.machine if work else "", work.thread if work else "")
