"""Tells a reviewer about submissions waiting for them. A signal to look, never permission.

A read-only consumer of `Access`: it stores nothing, sends nothing and changes nothing.
See docs/notifications.md.
"""

from __future__ import annotations

from dataclasses import dataclass

from .hub import Access
from .protocol import Submission


@dataclass(frozen=True, slots=True)
class ReviewNotice:
    submission: Submission

    @property
    def notice_id(self) -> str:
        """The same for every read of this submission, by any reviewer. Unique in one project."""
        return f"review-requested:{self.submission.attempt_id}"


@dataclass(frozen=True, slots=True)
class NoticePage:
    """An empty page can still move the cursor. You are caught up when the cursor stops moving."""

    notices: tuple[ReviewNotice, ...]
    cursor: int


def review_notices(access: Access, after: int = 0, limit: int = 500) -> NoticePage:
    """Submissions recorded after your cursor that you may decide now. `limit` counts events."""
    # Events first: a submission recorded between the two reads is then left for the next page.
    # The other order would move the cursor past it unannounced.
    page = access.events(after, limit)
    waiting = {found.attempt_id: found for found in access.review_queue()}
    return NoticePage(
        tuple(
            ReviewNotice(waiting[event.data["attempt_id"]]) for event in page.events
            if event.kind == "submission.recorded" and event.data["attempt_id"] in waiting
        ),
        page.cursor,
    )
