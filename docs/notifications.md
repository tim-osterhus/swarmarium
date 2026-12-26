# Review notices

`swarm/notifications.py` tells a reviewer which submissions are newly waiting for
them. **It reads the hub's own records when you call it, and sends nothing.** There is no
email, desktop alert, webhook or hosted notification service in 0.5.0. A reviewer that runs
under `swarm serve` finds its work without this.

It is one read-only function on top of `Access`:

```text
review_notices(access, after=0, limit=500) -> NoticePage(notices, cursor)
ReviewNotice(submission)      .notice_id, .submission (ids, digests, worker, time)
```

It joins two things the hub already has: the durable `submission.recorded` events
after your cursor, and `review_queue()` at the time of the read. Work that has been
decided, revised or cancelled, or that this reviewer may not decide, is left out.
A caller without the reviewer role gets `Denied("role_required")`, and a retired
one `Denied("unauthenticated")`.

**A notice is not permission or approval.** It can be out of date as soon as you
have it. Open the work with `access.submission(attempt_id)` and decide with
`access.review(...)`. Both check again, and `review` refuses superseded, cancelled
or already decided work.

## Consuming it

- **Save the cursor after handling the page**, and pass it back to reconnect. If
  you crash in between, the same notices come again.
- **Drop repeats by `notice_id`.** It is the same on every read and after a restart,
  and unique within one project. Keep a separate cursor and list of seen ids for
  each project and reviewer.
- **Read until the cursor stops moving.** `limit` counts events, not notices, so a
  page can be empty while more follow.

## Example

This block is executed by the test suite. It uses a throwaway synthetic project.
`check` is the whole consumer: run it whenever you want to look. Its state is one
JSON file, replaced in one step, so the cursor and the seen ids always agree.

```python
import json
import os
import tempfile
from pathlib import Path
from swarm import Hub, OrderSpec, Terms, new_id, new_token, sha256_hex
from swarm.notifications import review_notices

def check(access, state_file, show):
    state = {"cursor": 0, "seen": []}
    if state_file.exists():
        state = json.loads(state_file.read_text(encoding="utf-8"))
    while True:
        page = review_notices(access, state["cursor"])
        for notice in page.notices:
            if notice.notice_id not in state["seen"]:
                show(notice)
                state["seen"].append(notice.notice_id)
        if page.cursor == state["cursor"]:
            return
        state["cursor"] = page.cursor
        draft = state_file.with_suffix(".tmp")
        draft.write_text(json.dumps(state), encoding="utf-8")
        os.replace(draft, state_file)

folder = tempfile.TemporaryDirectory()
owner_token = new_token()
hub = Hub.create(Path(folder.name) / "project.db", "demo", "owner", "person-a", owner_token)
owner = hub.access(owner_token)

def enroll(actor_id, role):
    code, token = new_token(), new_token()
    owner.enroll(actor_id, "person-a", [role], code)
    hub.join(code, token)
    return hub.access(token)

planner, worker, checker = (enroll(f"{role}-1", role) for role in ("creator", "worker", "reviewer"))
owner.offer_share("share-1", "worker-1", Terms())
owner.consent("share-1", Terms())
planner.create_order("order-1", OrderSpec("note", "Write one line."))
offer, attempt_id = worker.offers()[0], new_id()
worker.claim(attempt_id, offer.order_id, offer.revision, offer.input_digest, offer.share_id)
worker.begin(attempt_id)
worker.submit(attempt_id, b"one line", sha256_hex(b"one line"))

shown = []
state_file = Path(folder.name) / "checker-1.json"
check(checker, state_file, shown.append)
check(checker, state_file, shown.append)                 # nothing new, nothing shown
assert [notice.submission.order_id for notice in shown] == ["order-1"]

found = checker.submission(shown[0].submission.attempt_id).submission   # permission is checked here
checker.review(found.attempt_id, found.revision, found.digest, "approved")

hub.close()
folder.cleanup()
```

## Limits

- **Local only.** The caller must be able to open the project file. The loopback
  transport carries only the runner's operations, so it cannot serve this.
- **It does not push.** Nothing happens until you call it, and nothing runs in the background.
- **No exactly-once promise.** `check` shows a notice before saving it, so a crash
  between the two shows it again. Notices passed to any outside system can also
  repeat. Deduplicate there by `notice_id`.
- **One consumer per state file.** Two running at once can show a notice twice.
  The `seen` list in the example grows with every notice.
- **Becoming eligible later is not an event.** If the owner relaxes
  `separate_principals` after your cursor has passed a submission, no notice
  appears for it. Read again from cursor 0 (repeats are dropped by `notice_id`) or
  look at `review_queue()`, which is always the full current answer.
- **No retraction.** A notice already shown is not withdrawn when the work is
  decided or superseded.
- `Conflict("cursor_ahead")` is passed on unchanged: the hub was restored from an
  older copy, so get a person involved, as in [the contract](contract.md).
