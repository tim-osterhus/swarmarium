# Hub contract

The hub is the only authority for one project. It decides who may do what, and
records it. It never contacts a provider, runs a harness or guesses what a
runner did. Import `Hub` from `swarm`. The types, including `Launch` and
`LaunchRequest`, live in `swarm.protocol`.

One SQLite file holds one project. Several `Hub` objects, threads or processes
may open the same file.

## Rules a runner must follow

1. **Journal before you act.** Choose `attempt_id` yourself (`new_id()`), write it
   down, then call `claim`. Every later call is keyed on it.
2. **`begin` is the only permission to send, and it is granted once.** Record
   "sending" locally after `begin` returns and before contacting the provider.
   Any second `begin` raises `Denied("already_begun")`, even if the first
   response was lost.
3. **After a crash or lost response, your journal decides:**

   | Journal says | Do this |
   |---|---|
   | `begin` was called, no "sending" record | `report(id, "unsent")`, then claim again with a new id |
   | "sending", provider lookup finds the run | `report(id, "sent")` and carry on |
   | "sending", provider proves it never arrived | `report(id, "unsent")` |
   | "sending", cannot tell | `report(id, "uncertain")`. Never resend |

4. **A timeout proves nothing.** The hub never expires an attempt that has begun.
5. **Permission can end at any time.** `begin`, `brief` and `submit` re-check it.
   `report` does not, because it only describes the past. If `submit` is refused,
   keep the bytes locally and `report(id, "finished", digest=...)`.
6. **Check your own side too.** Your owner's local consent, the account, the
   executable and the workspace are yours to verify before `begin`.
   Stop at the hub's `Permit.send_before` deadline. `Permit.capabilities` contains
   the intersection of the offer and the contributor's consent for this attempt.
   The runner releases the attempt without sending if any required capability is missing.
   Shared file tools also obey the contributor's local settings. Run matching hub
   and worker versions because the loopback codec checks the exact permit fields.

Everything except `begin` can be retried unchanged: you get the original receipt
back with `replayed=True`. Reusing an id with different arguments raises
`Conflict`. A receipt describes a past decision and never grants permission.

## Runner interface

`Access` satisfies `RunnerPort`. A transport should expose exactly this and
authenticate every call.

```text
offers() -> tuple[Offer, ...]
claim(attempt_id, order_id, revision, input_digest, share_id) -> Receipt
brief(order_id, revision) -> OrderSpec
begin(attempt_id) -> Permit
report(attempt_id, outcome, *, units=None, digest=None, evidence=None) -> Receipt
submit(attempt_id, content: bytes, digest, *, units=None) -> Receipt
submission_receipt(attempt_id) -> Receipt
resume(after=0, limit=500) -> Resume
```

An `Offer` has `order_id`, `revision`, `input_digest`, `share_id`, `kind`, `needs`,
`units`, `project_id`, `requester_principal` and `worker_principal`. The last three
come from the hub's own records, never from the order's text, so a runner can use
them to tell its owner's own work (`requester_principal == worker_principal`) from
shared work and apply its local rules. They never change for an order, but `offers`
stops listing an order once it is claimed, so journal them with the attempt.
Principals are names the project owner enrolled, unique within this project only:
compare them together with `project_id` and the hub you connected to.

The hub also supplies `input_bytes`, the total size of the attached files. This lets a worker
select a share that fits before claiming. The worker checks the actual brief after claiming.

**One order can be offered several times, once for each of the worker's shares that
covers it.** Orders with a current owner approval for this worker come first. Both
groups use oldest order first, with each order's shares oldest first. The hub does
not say which share is best, because it does not know what stands behind each one. Read
all of an order's offers, choose one by your own rules, and claim it once. A share that
may not take the order, or has reached a limit, is not listed. If you claim twice anyway,
the second claim is refused as `already_claimed`. How the bundled runner chooses is in
[runner.md](runner.md#one-worker-several-shares).

`outcome` is one of:

| Outcome | Meaning | Allowed from | Becomes | Reservation |
|---|---|---|---|---|
| `unbegun` | Give back a claim you will not begin | claimed | released | returned |
| `unsent` | Proven that nothing was sent | claimed, started, uncertain | released | returned |
| `sent` | Provider has it. Put its ids in `evidence` | started, uncertain | running | held |
| `uncertain` | May have been sent, cannot tell | started | uncertain | held |
| `finished` | Result exists locally. `digest` required | started, running, uncertain | finished | settled |
| `failed` | Ran, no usable result | started, running, uncertain | failed | settled |

Both of the first two are also accepted, without effect, for an attempt that is already
released. `unbegun` is the safe one when something else might hold the same attempt id: if
it has begun, the hub answers `Conflict("wrong_state")` and changes nothing.

`submit` works from started, running, uncertain or finished. It settles if nothing
has yet, so the normal path is `claim`, `brief`, `begin`, `report("sent")`,
`submit`. If `finished` was reported, only bytes with that digest are accepted.
`units` is measured use. When omitted, the reserved amount is charged.

`submission_receipt` answers "was my `submit` recorded?" after a lost response. It
returns the caller's own original receipt with `replayed=True`, also after the share
was withdrawn or expired, and changes nothing. Compare its `result["digest"]` with
your journal. `NotFound("receipt")` means no `submit` by this caller is recorded for that
id, whether or not the attempt exists. A `submit` still in progress may yet be
recorded, so `NotFound` right after a timeout is not final. A retired worker is refused
like any unknown caller.

**A refused claim can still be recorded later.** Refusals leave no record, so if a `claim`
timed out and its repeat was refused, the first request may yet arrive and succeed. The
order is then held by an attempt you have written off. It shows up as `claimed` in
`resume`. If your journal says the claim was refused, you never called `begin` for it, so
`report(id, "unbegun")` frees the order. This needs no live permission and allows no send.
Never use `unsent` here, because it would also end work begun by a copy of your journal.

The bundled runner does this at the start of each tick, if the order, revision, digest and
share all match its journal. Otherwise it leaves the claim alone and says why in `Tick.held`:

| Code | Meaning |
|---|---|
| `wrong_state` | Something else has begun this attempt. Look for a copied journal |
| `late_claim_mismatch` | The hub's claim is not the one this journal made |
| `bad_outcome` | The hub is a different version that does not know `unbegun`. The claim stays |

What remains: only the worker that claimed can do this, so the order stays `claimed` until
that runner connects again with the same journal. A claim missing from the journal is
listed in `Tick.unknown` and never released. Until then the creator can `revise` or
`cancel`, either side can withdraw the share, and `Policy.begin_within` sets a limit in
advance.

An order revision gets at most one attempt that is not `released`. After `failed`
or requested changes, the creator must `revise` to authorize more work.

`resume` returns events after your cursor, the next cursor, and your unresolved
attempts, all from one snapshot. `Attempt.blocked` says why an attempt has no
remaining authority, or is `None`. Store the cursor after handling the events.
`Conflict("cursor_ahead")` means the hub was restored from an older copy: stop
and get a person involved.

## Everyone else

```text
Hub.create(path, project_id, owner_id, principal, token, *, policy=Policy(), clock=time.time) -> Hub
Hub(path, *, clock=time.time)                     # existing project only
hub.join(code, token) -> Actor
hub.access(token) -> Access                       # all methods below are on Access

me() -> Actor
events(after=0, limit=500) -> EventPage

# owner
enroll(actor_id, principal, roles, code) -> Receipt      # participants: own workers only
retire(actor_id) -> Receipt                              # participants: own workers only
set_policy(expected_version, policy) -> Receipt
policy() -> tuple[int, Policy]
offer_share(share_id, worker_id, terms) -> Receipt
recover(attempt_id, share_id) -> Receipt
launch_requests() -> tuple[LaunchRequest, ...]
decide_launch(launch_id, decision, note="") -> Launch     # "approved" | "declined"

# participant, or the owner for their own workers
consent(share_id, terms) -> Receipt
withdraw(share_id) -> Receipt                            # also the owner, or the worker itself
shares() -> tuple[Share, ...]
attempts() -> tuple[Attempt, ...]

# creator
create_order(order_id, spec) -> Receipt
revise(order_id, expected_revision, spec) -> Receipt
cancel(order_id) -> Receipt                              # also the owner
order(order_id) -> Order
orders() -> tuple[Order, ...]
result(order_id, revision) -> Result                     # approved, current revision only
request_worker(work_order_id, expected_version, builder_id, model,
               idempotency_key, expires_at_ms=None) -> Launch
launch_status(launch_id) -> Launch                       # also the owner
cancel_launch(launch_id, idempotency_key) -> Launch

# reviewer
review_queue() -> tuple[Submission, ...]
submission(attempt_id) -> ReviewPacket                   # brief plus exact bytes
review(attempt_id, revision, digest, verdict, note="") -> Receipt   # "approved" | "changes"
```

Each review queue entry includes the order's `kind` and the hub's `own_work` decision for
this reviewer. Both the creator and the submitting worker must have the reviewer's principal
for `own_work` to be true. A reviewer can check local consent before fetching the packet.
The packet repeats that decision. The hub still enforces actor independence and the project's
review policy when it records the verdict.

When a worker knows the provider session that produced the result, it includes a mark
specific to this attempt in the `sent` receipt. The reviewer compares `Submission.producer`
with its own session's mark before dispatch when possible and again before using the verdict.
Changing a configured thread after submission does not change the recorded producer.
This check depends on what the adapters report. An old submission or an adapter without
sessions may have no mark. The hub's actor and principal rules apply in either case.

**Identity.** Callers generate their own secrets (`new_token()`); the hub stores
only hashes. Identity always comes from the token, never from an argument.
A `principal` is the person accountable for an actor. Once a principal exists,
the owner cannot create more actors under it, so give someone all their roles
(for example participant and reviewer) in one enrollment. A worker cannot also be an owner
or participant, so it cannot authorize itself.

**Permission.** An execution needs the project policy, the owner's share and the
participant's consent to all cover it. Both sides use `Terms`:

| Field | Default | Meaning |
|---|---|---|
| `kinds` | `None` | Order kinds covered. `None` is any |
| `capabilities` | `()` | What the work may use. An order's `needs` must be granted by both sides |
| `expires_at` | `None` | Unix time |
| `max_attempts`, `max_open`, `max_units` | `None` | Optional limits per share. `None` is no limit |

`Policy` has `kinds=None`, `begin_within=None` (seconds an unbegun claim may be
held) and `separate_principals=False` (reviewer and worker must answer to
different people). Decisions are in one place, `swarm/policy.py`.

**Withdrawal** is permanent for that share. Claims that have not begun are
released. Attempts that have begun stay visible until the runner reports what
happened. Other shares are unaffected. Work already submitted stays reviewable.
To accept a result stranded by withdrawal or expiry, both sides agree a new share
(`max_attempts=0` makes it delivery-only), then the owner calls `recover`. That
permits delivery, never another send. Use `withdraw` rather than `retire` while
an attempt is unresolved: a retired worker can no longer report.

**Review.** The reviewer cannot be the worker or the order's creator, and must
name the exact revision and digest. The first verdict is final. A new revision
needs new work and a new review, and `result` stops serving the old one.

**Digests.** `sha256_hex(content)` for bytes. `OrderSpec.digest` covers kind,
instructions, acceptance, needs, units and every input's name and bytes.

**Events** commit with the change they describe, carry ids and digests but no
content, and are filtered per actor. They are a signal to look, not proof.

**Errors** all derive from `SwarmError` and have a stable `code`: `Invalid` (bad
arguments), `Denied` (not permitted), `NotFound` (missing or not yours to see),
`Conflict` (contradicts what is recorded), `Stale` (superseded revision).

## Requesting a worker

The creator of an open order can ask for a worker on its exact current revision.
Use the three creator calls above through `Access` or `ProjectClient` bound to the
project. Save the returned `launch_id`. Only the requester and project owners can
read the request or its note. Only the requester can cancel it.

As the owner, use the registered project folder, even while the hub is stopped.
The two owner operations are local. They are never served on the project port.

```text
swarm inbox ROOT
swarm inbox ROOT --approve ID --note "Please use the usual worker"
swarm inbox ROOT --decline ID --note "Withdrawing priority"
swarm inbox ROOT --all --json
```

`builder_id` names a worker actor in this project (`worker` for the built-in
worker). The inbox shows who asked, the order and version, and whether a share
currently covers the work. A missing worker or share is reported to the owner.
The hub cannot check the runner's local consent, availability or model. Treat the
requested model and notes as untrusted text. No request selects a model, starts
a program, enrolls a worker, creates a share or changes permissions.

Approval moves this version into the first group of the named worker's **already
eligible offers** on its next poll. That includes a worker that becomes eligible
later while the approval still applies. The bundled runner considers offers in
order. Other runners may choose differently. Any eligible worker can still claim
the order immediately, even before a decision or after a decline. There is no
reservation, separate queue or guarantee of pickup. A decline is final and can
withdraw an approval. Each request is independent. Withdrawing one preference
leaves other approvals in force.

`launch_status` reports the current state and keeps the latest owner decision
separately. `requested` and `approved` await pickup. `picked_up` identifies the
actual worker and attempt, which may differ from the request. A released or
lapsed claim makes the request applicable again if still current. A finished,
failed or submitted attempt closes it (`closed`). Check `order` for the result of
review. After `changes`, revise first and use a new request key for the new
version. No approval carries over.

Cancellation (`cancelled`) or refusal (`declined`) ends the request alone. Neither
stops an attempt or cancels the order. Order cancellation (`order_cancelled`),
revision (`superseded`), retirement of the requester (`requester_retired`) and
the optional deadline (`expired`, Unix milliseconds, exclusive) also end priority.
Share withdrawal and expiry still govern execution independently. Use `--all`
to include ended requests.

Use a nonempty idempotency key per creator and operation. Retrying the same call
after a lost answer or restart returns the same request with its **current**
status and `replayed=True`. Changed arguments under a used key conflict. Owner
decisions use the request ID and decision as their key, so repeat the same note.
The hub records the request, receipt and event together. Request and decision
events carry IDs and revision only. Poll status for changes due to time or work.

## Storage boundary

The hub reaches its records only through two private interfaces in `swarm/_storage.py`.
`ProjectStore` opens transactions. `ProjectTransaction` holds the reads and writes, each
named for what it means to the project. SQLite is the only implementation and lives in
`swarm/_store.py`. None of this is public. Runners and transports use `Access`.

**The hub decides and storage remembers.** Identity checks, permission, limits, allowed
state changes, audiences and errors belong to `swarm/hub.py` and `swarm/policy.py`. Storage
filters by what the hub asks for and must never grant or refuse on its own judgement. The
hub also checks digests again when it reads bytes back, so storage is not trusted for that.

Storage must keep these promises, because the hub relies on them.

- A write transaction excludes every other writer, in any process, before its first read.
  The caller, the clock, the decision, the changes, the event with its audience and the
  receipt all belong to that one transaction.
- Leaving a transaction normally makes all of it durable before the caller gets an answer.
  Any exception, or a killed process, leaves none of it.
- A read transaction sees one committed state from start to finish.
- An order revision has at most one attempt that is not `released`. An attempt has at most
  one settlement, one submission and one review. An actor has at most one receipt for each
  operation and subject. Ids and secret hashes are unique.
- Contents, revisions, settlements, submissions, reviews, events and receipts never change.
- Event numbers rise in commit order and are never reused. Other lists come oldest first.

Another kind of storage would implement both interfaces, and its store class would be named
in `Hub._store_class`. That class is called with the path, and with `create=True` for a new
project. It must keep the promises itself. In SQLite the schema enforces the uniqueness and
history rules, so a mistake in the hub fails instead of corrupting the record.

There are limits to this seam. Every change to a project waits for the one before it, so
storage that cannot serialize writers does not fit. Nothing here selects storage at run
time or copies a project between kinds of storage. Failures of the
database itself, such as a full disk or a lock held too long, reach the caller as they are
and are not turned into a `SwarmError`.

### Running the shared tests

Run `python -B -m unittest discover -s tests -p hub_contract.py` from the repository root.
The fixture in `tests/hub_contract.py` creates a fresh project per case and opens a
separate handle for every contender. To run the same cases with another project factory,
pass it to `contract(loader, factory)` as shown in that file. Normal discovery runs
the shared cases once and includes the SQLite file, row and crash checks in
`tests/test_hub_sqlite.py`.

## Example

This block is executed by the test suite.

```python
import tempfile
from pathlib import Path
from swarm import Hub, OrderSpec, Terms, new_id, new_token, sha256_hex

folder = tempfile.TemporaryDirectory()
owner_token = new_token()
hub = Hub.create(Path(folder.name) / "project.db", "demo", "ana", "ana", owner_token)
ana = hub.access(owner_token)

def enroll(by, actor_id, principal, *roles):
    code, token = new_token(), new_token()   # code goes to the invitee, token stays with them
    by.enroll(actor_id, principal, roles, code)
    hub.join(code, token)
    return hub.access(token)

planner = enroll(ana, "planner", "ana", "creator")
checker = enroll(ana, "checker", "ana", "reviewer")
ben = enroll(ana, "ben", "ben", "participant")
laptop = enroll(ben, "ben-laptop", "ben", "worker")

ana.offer_share("share-1", "ben-laptop", Terms(kinds=("citation",)))
ben.consent("share-1", Terms(max_open=1))
planner.create_order("order-1", OrderSpec("citation", "Find the source.", inputs={"a.txt": b"..."}))

# The runner
offer = laptop.offers()[0]
attempt_id = new_id()                                   # journal this first
laptop.claim(attempt_id, offer.order_id, offer.revision, offer.input_digest, offer.share_id)
spec = laptop.brief(offer.order_id, offer.revision)
assert spec.digest == offer.input_digest
permit = laptop.begin(attempt_id)                       # journal "sending", then send
laptop.report(attempt_id, "sent", evidence={"run": "provider-run-7"})
answer = b"Smith 1998, p. 4"
laptop.submit(attempt_id, answer, sha256_hex(answer), units=12)

# Review and exact readback
packet = checker.submission(checker.review_queue()[0].attempt_id)
checker.review(packet.submission.attempt_id, packet.submission.revision,
               packet.submission.digest, "approved")
assert planner.result("order-1", 1).content == answer

hub.close()
folder.cleanup()
```
