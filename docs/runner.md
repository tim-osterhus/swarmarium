# Local runner

One runner works for one owner's machine and one project. It calls out to the hub
through `RunnerPort` ([contract.md](contract.md)), directly or over the
[loopback transport](loopback.md), and hands work to a harness. It never listens.

| File | Role |
|---|---|
| `swarm/runner.py` | The lifecycle. Knows nothing about particular harnesses |
| `swarm/journal.py` | What this machine did, in SQLite, and which step may follow which |
| `swarm/local_consent.py` | The owner's standing permission, in a local JSON file |
| `swarm/harness.py` | The protocol a harness implements |
| `swarm/model_harness.py` | The harness behind `swarm serve`. It runs a model or agent through [an adapter](service.md#your-adapter) |
| `swarm/dropbox_harness.py` | A folder handoff to a thread or person, used from your own Python |
| `swarm/manifest_harness.py` | A small confined example: it lists the length and SHA-256 of each input |
| `swarm/isolated_harness.py` | One fixed data job in a restricted Windows process. See [isolation.md](isolation.md) |

`swarm serve` and `swarm service` run all of this for you. Read on if you write a harness or call
`Runner` yourself.

## Interface

```text
Journal(path, *, runner_id, owner, clock=time.time)      # context manager; owner is the hub principal
Runner(port, journal, consent_path, harnesses, *, project, clock=time.time)
runner.tick() -> Tick(skipped, held, unknown, hub)
journal.attempts(project, *, open_only=False) -> list[LocalAttempt]
journal.events(attempt_id) -> list[(event, detail)]
```

`tick()` makes all the progress it can and returns. Call it again after a wake-up,
a delay or a restart. There is no separate recovery call. The caller chooses how
often: an idle tick makes two hub calls.

| `Tick` field | Meaning |
|---|---|
| `skipped` | Order id to the reason it was not taken |
| `held` | Attempt id to the reason it cannot move now. `uncertain`: it may not have been sent. `result_unknown`: it was sent, but the harness cannot account for the result |
| `unknown` | Attempts the hub has open for this worker that this journal has never seen |
| `hub` | Why the hub could not be used, or `None` |

`tick()` raises `OperatorRequired` if the hub was restored from an older copy. The
stop survives restarts. After reconciling by hand, the owner calls
`journal.clear_halt(project, cursor=...)`.

## Example

This block is executed by the test suite. The worker's answer is simulated.

```python
import tempfile, time
from pathlib import Path
from swarm import Hub, OrderSpec, Terms, new_token
from swarm import dropbox_harness as dropbox
from swarm.journal import Journal
from swarm.local_consent import LocalConsent, LocalShare, save
from swarm.runner import Runner

with tempfile.TemporaryDirectory() as folder:
    home = Path(folder)
    owner_token = new_token()
    with Hub.create(home / "project.db", "demo", "ana", "ana", owner_token) as hub:
        ana = hub.access(owner_token)

        def enroll(actor_id, *roles):
            code, token = new_token(), new_token()
            ana.enroll(actor_id, "ana", roles, code)
            hub.join(code, token)
            return hub.access(token)

        planner, laptop = enroll("planner", "creator"), enroll("laptop", "worker")
        ana.offer_share("share-1", "laptop", Terms())
        ana.consent("share-1", Terms())
        planner.create_order("order-1", OrderSpec("citation", "Find it.", inputs={"a.txt": b"..."}))

        # Owner's one-time local setup
        exchange = home / "exchange"
        dropbox.create_exchange(exchange, thread_ref="my-thread", ready_until=time.time() + 3600)
        save(home / "consent.json", LocalConsent("ana", (LocalShare("share-1", "demo", "handoff"),)))

        with Journal(home / "runner.db", runner_id="laptop", owner="ana") as journal:
            runner = Runner(laptop, journal, home / "consent.json",
                            {"handoff": dropbox.DropboxHarness(exchange)}, project="demo")
            runner.tick()                                    # published to the outbox

            # In the worker's thread, normally through the command line
            [attempt_id] = dropbox.pending(exchange)
            pickup_id, spec = dropbox.pickup(exchange, attempt_id, worker="session-1")
            dropbox.deliver(exchange, attempt_id, pickup_id=pickup_id, result=b"Smith, p. 4")

            runner.tick()                                    # captured, checked, submitted
            assert journal.get(attempt_id).state == "settled"
        assert planner.order("order-1").status == "in_review"
```

## Running a folder handoff with a person in the loop

The `swarm` project commands do not use this harness. A Python program of your own calls
`runner.tick()`, as in the example above. The steps below refer to those ticks.

1. The owner creates the exchange in a private folder outside any repository or
   synced location:
   `python -m swarm.dropbox_harness create --exchange DIR --thread LABEL --ready-hours 8`
2. After a tick, `python -m swarm.dropbox_harness pending --exchange DIR` lists what
   is waiting. The owner points the thread at `DIR/outbox/<attempt>/TASK.md`.
3. The worker runs the `pickup` command from `TASK.md`. It checks every byte against
   the order's digest and copies the files into a new, disposable work folder.
4. The worker runs `deliver` with one result file. The next tick picks it up.

`TASK.md` holds the instructions, acceptance text and file names, and no expected
answer. For a fresh worker, start a new thread and keep the hub's files out of it.

**Text answers.** The result file is submitted byte for byte. A trailing line
break added by an editor is part of the answer.

**Project changes.** The result is one patch. In the work folder, before editing:

```text
git init -q
git -c core.autocrlf=false add -A
git -c core.autocrlf=false -c user.name=w -c user.email=w@invalid commit -qm snapshot
```

After editing, write `git -c core.autocrlf=false diff --binary --no-ext-diff --output=FILE`
outside the work folder, and deliver that file. `--output` avoids PowerShell
re-encoding it. Nothing here applies the patch to a real project.

## What the runner promises

| Situation | Outcome |
|---|---|
| Answer to `claim` or `report` is lost | The same call is repeated with the same id |
| Answer to `submit` is lost | If the hub closed the attempt, its receipt is read and checked, and no bytes are sent, whatever happened to permission since. If the attempt is still open, the same bytes are sent again, if still permitted |
| The hub closed the attempt but has no receipt | Held as `submission_unproven`. Nothing is sent or settled |
| Answer to `begin` is lost, or the process stops before "sending" is recorded | Reported `unsent`. New work needs a new attempt |
| Process stops, or the harness fails, after "sending" is recorded | `lookup` decides. Found continues, proven absent is `unsent`, anything else is `uncertain`, reported once and never resent |
| An uncertain attempt later shows evidence | The same attempt continues |
| A send is confirmed, then the harness loses track of it | Held as `result_unknown` on every tick that finds it so. Nothing is resent, reported or settled. A later result is delivered normally |
| Consent, limits or readiness change while `begin` is in flight | Everything is decided again before sending. A refusal is `unsent` |
| Permission ends at the hub or here | Permanently recorded for that attempt and share. If no result has been captured yet, the harness is asked to withdraw, again for each share that ends. A late result is kept as `withheld` and not submitted |
| The owner recovers the attempt onto a new share | It is delivered only once this machine's consent also covers the new share, even if the old one still stands |
| Two processes open one journal | The second gets `JournalBusy`. The lease ends with the process |
| One attempt is stuck | Others continue |

Result bytes leave through one method, `Runner._export`, right after a fresh check
of both permissions. The hub checks again as it accepts them.

## One worker, several shares

One worker can have a share for each of its harnesses. If several cover an order, the hub offers
it once per share and the runner picks one:

1. **Every share is judged in full**, by the same rules as a single share: identity, the local
   share, its limits, and the harness's readiness, kinds, capabilities and confinement. One that
   fails any of them is out.
2. **Among the rest, the most direct match wins.** A local share whose `kinds` names the order's
   kind comes first. Next comes one whose harness names it. Last come shares where neither does.
3. **A tie goes to the share offered first at the hub.** The order of the local file does not
   matter.

An order is claimed at most once per tick. If that claim or send is refused, a later tick chooses
again from fresh offers. `Tick.skipped` gives the first share's reason if no share fits.

**An unavailable harness does not hold its orders back.** Its orders go to another share that
allows them. To keep a kind away from a share, leave it out of that share's `kinds`. The hub
sends no terms, so only the local `kinds` can express a preference. The hub still enforces its own.

## Local consent

A missing file means no consent. An unreadable one pauses everything without
deciding anything. The runner only reads the file, and re-reads it at each decision.

`LocalShare(share_id, project, harness)` is enough for ordinary own work. `kinds`,
`expires_at`, `max_open`, `max_total`, `max_input_bytes` and `own_work_only` are
optional and off by default. Which of them also govern a finished result, and how to
change them while the runner runs, is in [consent-change.md](consent-change.md). `revoke(path, owner, project, share_id)` ends a share here. It does not
tell the hub, so also call the hub's `withdraw`.

**Another person's work.** An order is the owner's own when `requester_principal`,
`worker_principal` and the journal's owner are the same. Otherwise every capability,
including reading the packet and returning a result, must be in the harness's
`confined` set. No setting waives this. The folder handoff confines nothing, so **it
never accepts another person's order**. Missing identity fields are refused.

## Adding a harness

Implement the five methods of `Harness` and pass the object in `harnesses`. No other
file changes. The rules that matter:

- `start` causes at most one effect for an `attempt_id`. Raise `NotSent` only with
  proof. A timeout is not proof.
- If a harness starts a local thread before it knows whether the provider accepted the
  work, it can declare `may_refuse_late = True`. The runner delays the irreversible
  `sent` report. A later failure releases the attempt only when `lookup` proves absence.
- `lookup` never causes an effect. Return `ABSENT` only with proof, otherwise
  `UNKNOWN`. A provider with no lookup returns `UNKNOWN` every time. That is a
  supported harness: its interrupted sends simply stay uncertain.
- `probe` checks the real account, executable or thread now. A process being alive
  is not readiness.
- `confined` lists only what the harness demonstrably enforces.
- `kinds` lists the order kinds the harness can do. Others are then skipped as
  `unsupported_kind` before a claim. `None` means it does not say.
- `observe` returns `UNKNOWN`, not `RUNNING`, when it has lost track of a run.
- `start` should return once the work is under way. It blocks the tick.
- The value of `"run"` in the returned identifiers is sent to the hub. The rest stay
  in the journal.

## Limits and tradeoffs

- **A handoff is not inference and not isolation.** Publishing an order proves only
  that it is in the folder. The worker's other files, tools, accounts and earlier
  context are not confined, and thread availability is the owner's statement.
- `pickup` and `deliver` prove which session label and pickup were used, not which
  model or person did the work. Anything able to write to the folder can forge them.
- The folder uses the parent folder's Windows permissions. On other systems it is
  created with mode 0700.
- A handoff stopped in the instant before staging begins leaves no trace, so it is
  reported uncertain although nothing was sent. The safe direction was chosen.
- Files are flushed, but Python cannot flush a folder rename on Windows. After a
  power failure, look at the folder before trusting a "still in staging" answer.
- **What withdrawing a handoff guarantees.** It takes effect when a tick posts
  `withdrawn/<attempt>`, not when the share ends. While that marker stands:
  - `withdrawn_before_pickup`: no `pickup` command had succeeded, and none will. No
    files are copied to a work folder. The order stays readable in the outbox.
  - `withdrawal_posted_after_pickup`: a pickup was on file. The worker may have the
    files and may be working, or its `pickup` was refused at the last moment. The
    thread is not stopped. Only a later `deliver` is refused.
  - A `deliver` already past its own check may still leave a result in the inbox. The
    runner keeps it as `withheld` and does not submit it.
- A pickup refused at the last moment stays in `pickup/<attempt>`. After a recovery
  only the same worker label can take it up again.
- If an attempt is recovered with no result delivered yet, the owner must remove
  `withdrawn/<attempt>` by hand. Do it once `journal.events(attempt)` ends with
  `recovered`. Earlier, the runner would not post it again. If `denied` follows
  `recovered`, the marker belongs to a new withdrawal and must stay. The earlier
  denial and withdrawal remain in the events. Nothing is sent again.
- Offers carry the total input size so a share with room can take the work. The
  runner checks again against the actual bytes before sending. Input names are
  labels until an adapter writes them to a filesystem.
- An order proven unsent is eligible on a later tick. A timeout or an unknown
  provider outcome never authorizes another send.
- Journals and exchanges keep full inputs and results until the owner deletes them.
  Never delete a journal with open attempts. Copying one is unsafe: `begin` then
  protects against a second send, but the copy cannot tell what happened.
- `max_input_bytes` counts input bytes. The folder handoff reads a result into memory
  and imposes no separate size limit.
- Pass `min_free_bytes` to `DropboxHarness` to stop taking work when the disk is low.
