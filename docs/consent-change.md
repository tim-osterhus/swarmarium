# Changing standing consent, and recovering afterwards

Two different things. A **consent change** alters what this machine may do from now
on. **Recovery** finds out, or finishes, what already happened. Neither needs a restart
of the runner. How the runner works otherwise is in [runner.md](runner.md).

## Change: "from now on, only my own work"

`own_work_only` is an optional field of a local share. It is `false` unless set.
When it is `true`, orders requested by anyone but the owner are skipped with
`local_own_work_only`. It only narrows. Another person's order still needs a harness
that confines everything when it is `false`.

This block is executed by the test suite.

```python
import tempfile
from dataclasses import replace
from pathlib import Path
from swarm.local_consent import LocalConsent, LocalShare, load, save

with tempfile.TemporaryDirectory() as folder:
    path = Path(folder) / "consent.json"
    save(path, LocalConsent("ana", (LocalShare("share-1", "demo", "handoff"),)))

    # The whole change. A running runner reads it at its next decision.
    now = load(path, "ana")
    save(path, replace(now, shares=tuple(
        replace(s, own_work_only=True) if s.share_id == "share-1" else s for s in now.shares)))

    assert load(path, "ana").find("demo", "share-1").own_work_only
```

Use `load` and `replace` when editing an existing consent. If someone else changed the file,
`save` raises `ConsentChanged`. Read it again and apply only the change you still intend.
Creating a fresh `LocalConsent` replaces the whole policy, including any earlier withdrawals.

The helpers serialize writers using an empty lock file beside the consent file. Leave that file
in place. A busy reader can delay an update on Windows. If saving fails, check the current
consent before assuming a withdrawal took effect.

Editing the JSON by hand works too. Anything but `true` or `false`, or a half-written
file, makes the consent unreadable: nothing is claimed, sent or submitted until it is
fixed.

**It also covers work in progress.** If another person's order is already running,
its result is kept here as `withheld` and not submitted. To let running work finish
first, wait for it, or set `max_total` to 0, which stops new work only.

## When each term is applied

| Term | Before claim, before `begin`, and after `begin` | Before a result leaves |
|---|---|---|
| Share present, not revoked, not expired | yes | yes |
| `harness` is the one the attempt is bound to | after claim | yes |
| `kinds`, `own_work_only` | yes | yes |
| `max_total`, `max_open`, `max_input_bytes` | yes, size once it is known | no |
| Harness readiness, kinds, capabilities, confinement | yes | no |

The check after `begin` runs the harness probe first and reads the owner's file
second, so a slow hub or a slow probe cannot stretch an old permission. A refusal
there is reported `unsent` and the order opens again.

The limits do not apply to delivery on purpose: `max_total=0` is how a delivery-only
share is written.

A term that governs delivery and stops applying is recorded permanently for that
attempt and share, as revocation already was. That includes pointing the share at
another harness or narrowing its `kinds` while something is running.

## Recovery

| Situation | What `Tick.held` says | What the owner does |
|---|---|---|
| `submit` was recorded, its answer was lost | nothing; it settles on the next tick | nothing, even if both consents have ended |
| `submit` never arrived, still permitted | nothing; it is sent again | nothing |
| `submit` never arrived, permission ended | the denial | the four steps below, or nothing |
| The hub closed the attempt but has no receipt | `submission_unproven` | look at the hub. Nothing is sent or settled |
| It may or may not have been sent | `uncertain` | look at the provider |
| It was sent, but the harness cannot account for the result | `result_unknown` | look at the harness, or `revise` or `cancel` the order |
| The hub moved a finished result to a share this machine has not agreed to | `local_recovery_not_agreed` | add that share here |

To deliver a withheld result without permitting another send:

1. Project owner: `offer_share(new, worker, Terms(max_attempts=0))`
2. Worker's owner: `consent(new, Terms())`
3. Project owner: `recover(attempt_id, new)`
4. Worker's owner: add `LocalShare(new, project, harness, max_total=0)` to the local file

The new local share must name the harness that did the work, and its `kinds` and
`own_work_only` must cover the order. Otherwise the result stays withheld under its
old reason.

## Limits

- The hub is not told. It keeps offering other people's orders to this worker, which
  skips them, and they stay open for other workers. To stop the offers, withdraw the
  hub share.
- "Own" means the order's requester has the same principal as this journal's owner.
  The hub supplies both names.
- Run the same version of the hub and the runner.
- `result_unknown` appears only while a tick finds it so. The journal and the hub
  still say `running` and `working`, because the send itself is not in doubt.
