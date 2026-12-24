# Run your own agents and one-order trials

This page is for a project owner. It covers three separate tools:

| Tool | Use it to | Runs on |
| --- | --- | --- |
| `owned/` | Let one creator submit orders that your own existing Codex threads pick up, with a separate reviewer | macOS or Linux |
| `owner/` | Show your private dashboard and accept registered computers behind Cloudflare Access | macOS or Linux |
| `operator/` | Run one exact text order under supervision, from a check without a turn to a review | macOS, Linux or Windows |

The first two refuse to start on Windows. A Windows computer can still host a registered thread over SSH.
Release checks for this page ran offline with fake providers. Test with a harmless order before relying on a new setup.

Install the source checkout with its extras in a virtual environment:

```
python -m pip install -e ".[owner,peer,mcp,activation]" tzdata
```

## 1. Pick up orders with your own threads

### Set up the private home

Everything lives in one folder that only your account can read. The default is
`~/Library/Application Support/Swarmarium/owned` on macOS and `~/.local/share/swarmarium/owned` on Linux.
Set `SWARMARIUM_OWNER_HOME` to an absolute path to choose another, and set it for every command below.

```
python owned/owner.py init --owner alex --creator planner --timezone Europe/Paris
python owned/owner.py create my-project
```

The names become part of the enrollment, so `init` runs once. The daily allowance resets at midnight in that timezone.

### State your policy

Write the policy as a JSON file. These values are examples:

```json
{
  "usage": "existing-credits",
  "daily_limit": 5,
  "hosts": {
    "laptop": {"os": "macos", "cli": "/opt/codex/bin/codex"},
    "desktop": {"os": "windows", "ssh": "my-desktop", "cli": "C:/Codex/bin/*/codex.exe"}
  },
  "reviewer": {
    "host": "laptop",
    "thread": "11111111-1111-4111-8111-111111111111",
    "account": "reviewer@example.com"
  }
}
```

- `usage` is optional. Pickup runs in your ordinary threads under your account's own settings, so it can use whatever the account allows,
  including credits you already have. Leaving `usage` out or setting `existing-credits` accepts that. See
  [Stay within included usage](#stay-within-included-usage) for `included-only`. Any other value holds pickup.
  Nothing here buys credits or changes an account setting.
- `daily_limit` is optional. Without it there is no limit, and `0` allows nothing. It counts every attempt that may have been sent.
- `ssh` is a host alias from your own SSH configuration. Sign-in must work without a prompt. One `*` in `cli` may stand for a folder that updates rename.
- The reviewer is a different thread and never builds. Its Codex daemon runs on the listener's computer.
- Optional: `max_seconds`, `max_input_bytes`, `max_output_bytes`, and `separate_authority`, a list of projects that are never picked up here.

```
python owned/activation/listener.py init policy.json
```

### Register a thread

`identify.py` reads one thread without running a turn. It prints a candidate that pins the account, project, folder and thread.

```
python owned/activation/identify.py my-project "Core" laptop THREAD_ID core /path/of/the/thread > core.json
python owned/activation/listener.py register core.json
```

If something does not fit, `identify.py` prints one line that says what to change and registers nothing. Read `core.json` before registering it. `"aliases": ["builder"]` adds more names.

### Start it

```
python owned/activation/listener.py enable
python owned/activation/listener.py serve
```

Keep `serve` running with your own service manager. Run `python owned/service.py` regularly, for example every 15 minutes.
It renews the creator's access before it ends and writes `inbox.json`. If it stops, orders wait and nothing is lost.

Connect the creator's client to `python owned/creator_mcp.py` over stdio. That client can create orders, read its own orders and
request or cancel a worker. It cannot approve, review or change this policy. Order titles start with a registered name:
`Core: Update the notes`. An order without one stays open and says why.

### See why an order waits

The listener records its view of every open order in that project. The creator's reads, its `pickup` text and your dashboard show that same record:

| State | Meaning | Who acts |
| --- | --- | --- |
| `unrouted` | The title names no registered thread, or the order is older than its route | You |
| `waiting` | It is next, or its thread, host or retry is not ready yet | The listener |
| `held` | Your allowance or usage choice, access that ended, a reviewer that cannot be used, or a requirement its thread has not shown | You |
| `paused` | You paused the project or all pickup | You |
| `awaiting approval` | The thread asks you something | You |
| `uncertain` | It was sent and its result is not confirmed | The listener, or you with `reconcile` |
| `offline` | No report for 75 seconds | You |

- A thread that is missing or no longer matches its registration holds only its own orders. A host that is out of reach holds only the threads on it
  and is tried again every 15 seconds. If threads make Codex stop answering while another thread on that host works, only those wait once
  the working one has answered. With two or more of them, each further try takes one thread, so the working one may first wait a few tries.
- An order that was already sent is only read back, never sent again. While its host is out of reach or its turn still runs, this is tried every
  15 seconds, with one try at a time for each absent host. If the thread itself is the problem, the wait doubles up to 15 minutes.
- New work still starts while the reviewer is out of reach. The finished result is kept and its review request goes out when the reviewer answers.
  Every result still needs that review. A reviewer that does not match its registration, that Codex refuses to open, or whose settings do not work
  stops new work until a check succeeds.
- A creator can list `required_capabilities` in an order's payload, for example `["live_search"]`. See
  [Orders that ask for proof](#orders-that-ask-for-proof). An order without the list needs no proof.

### Orders that ask for proof

The listener confirms two capabilities from what Codex itself reports about a finished turn:

| Name | What counts |
| --- | --- |
| `live_search` | A completed web search with result addresses, while that thread's effective `web_search` setting is `live`. A cached or unset mode does not count |
| `playwright` | A completed click, typing, selection, key press or drag through the published `@playwright/mcp` server, started with `npx` or `bunx` in that thread's settings, with the web page it ended on |

A title, a prompt, a claim in an answer or a shell command never counts, also not a shell command that runs Playwright. Native Browser Control
is not reported in a form the listener can confirm, so `browser_control` stays on hold. Playwright is never shown as native control.

1. Let the registered thread finish one ordinary order that uses the tool, without `required_capabilities`. The listener watches the run,
   reads that exact turn back from the thread and keeps the proof if the tool settings were the same before and after it.
2. Orders that require it are then picked up. An order that was already waiting for it needs no change.
3. `listener.py witness` lists what each thread has shown, with the order, run, dates and source addresses. `witness ORDER` inspects the
   run of that exact finished order again. It sends nothing and refuses if the thread changed since.

A proof belongs to one project, thread, account, host entry, model, Codex program and set of tool settings. The live connection is compared before
every start. A change holds the order and says which one. The proof ends after 7 days. A later run on an unbroken connection renews it.

A run with requirements must also prove itself. Its receipt lists the tool event, the time it was seen, the source address and digests of the
query or interaction and of the result. Addresses are kept without their query part. `inspect` shows them to the reviewer. If a finished run does not show what was required, its answer is
not recorded, the order stays `uncertain` with the reason, and it is not sent again. For an event the listener did not see itself, for example after a
lost connection, the end time that Codex reports for the turn is used. If that time is missing or before the start, nothing is filled in. Other orders continue.

### Stay within included usage

With `"usage": "included-only"` the listener asks Codex for the thread's own account usage before each start. Work starts only when Codex reports
that included usage is available, that no spending limit is reached and that the account has no credits. An account with credits, an exhausted
allowance or a missing or unreadable report holds its own orders and says why. Other accounts continue.

While a turn runs, usage reports are followed and read again every minute. The turn is stopped when included usage is used up, credits appear, the
report cannot be read or Codex moves the turn to another model. An answer that finished is still returned and reviewed. After an unbroken run `inspect`
shows the state before and after, without amounts.

This is an observation, not a spending control at the provider. Codex has no setting that forbids credits for one turn, which is why an account
that has any is refused. Credits bought, or added automatically by the account, during a turn are noticed only at the next report. Turn off automatic
top-ups in the account yourself if you need to rule that out.

### Pick up an order that exists already

An order created before its thread was registered is not picked up by itself. Choose exactly one:

```
python owned/owner.py inbox my-project
python owned/activation/listener.py select ORDER VERSION SHA256
```

`inbox` shows the ID, version and digest. If the title names no thread, add a registered name at the end. `select` creates no new order and leaves
every other old order alone. All other checks still apply. A selection is for that exact input and that exact registered
thread. If the order changes before it starts, or its thread or start time is changed later, select it again. An order from access that has ended stays on hold.

### While it runs

```
python owned/activation/listener.py status
python owned/activation/listener.py answer ORDER REQUEST accept
python owned/activation/listener.py inspect ORDER
python owned/activation/listener.py decide ORDER SHA256 APPROVE "What you checked"
```

- The thread keeps its usual tools, instructions and permissions. When it asks for approval, the order shows `awaiting approval`.
  Each `answer` applies to that one request.
- `decide` records the review of one exact revision. `REQUEST_CHANGES` sends the notes back to the same thread as a new attempt.
- `uncertain` means the order was sent and its result is not confirmed. It is never sent again. The listener reads it back when it can.
  `reconcile ORDER` tries now, except during a pause.
- A review has no deadline. The reviewer's access for an order lasts a day and is renewed when a later review needs it, as long as the creator's
  access to that order is current. During a pause, or once that access or the reviewer was revoked, it is not renewed.
- If this computer sleeps past the listener's half-hour lease, the turn is not interrupted. The listener watches it to its end, reads the answer back
  and sends it to the review. Your pause, a withdrawn thread, your usage choice and `max_seconds` still stop it. So does the end of the access it
  started under, 12 to 24 hours after its start.
- If the last check before a send fails and the listener itself saw that nothing left, the attempt ends without using a unit and a new one can follow.
  After a crash at that point nobody can tell, so the order stays `uncertain`.
- After a restart the listener continues from its saved state.

### Stop it

| Command | Effect |
| --- | --- |
| `listener.py pause` and `resume` | All projects. Running work is interrupted at its next check |
| `owner.py pause PROJECT` and `resume PROJECT` | One project. Its creator can still read status and reasons, but cannot create, request or cancel anything. Access is not renewed during the pause, so those reads end when it expires, at most 24 hours later |
| `listener.py disable` | Pickup stays off until `enable` |

`register`, `enable` and `disable` keep the previous policy beside the new one as `policy.before-TIME.json`.

### Update and roll back

1. Let running work finish and run `listener.py reconcile ORDER` for each `uncertain` order. Do this before pausing, because `reconcile` records
   nothing during a pause. Then run `listener.py pause` and wait until `status` shows nothing running. Stop the listener,
   the scheduled `service.py`, the connector and the dashboard.
2. Back up the installed software and the whole owner home together. Copy each SQLite file with its `-wal` and `-shm` files, or after every process has ended cleanly.
3. Update, but stay paused. The new version may recognize a title that the old one did not, or free an order whose manual worker request was cancelled.
   Such an older order would start on `resume`. To start only what you choose:
   - Before you start the listener, set `after_ms` in `activation/state/policy.json` of the owner home to the current time in milliseconds, as printed by
     `python -c "import time; print(time.time_ns() // 1000000)"`. Never lower a value that is already later. A thread in `targets` can have its own
     `after_ms`. The later of the two applies to it, so leave that one as it is.
   - Start the listener, still paused. Wait until `at` in `listener.py status` is 15 seconds past the new `after_ms`. Orders and selections from before
     that time no longer start, also not for requested changes. Only an order whose work had already begun may still show `paused`. It goes on from
     there and is not sent twice. If one that never began shows `paused`, do not resume. Check `after_ms` first.
   - Leave an order that is still `uncertain` as it is and compare it with its thread. It is never sent again. The listener reads it back after `resume`.
   - For each older order you do want, run `owner.py inbox PROJECT` and then `listener.py select ORDER VERSION SHA256` with exactly the values shown.
     Only the orders you selected should then change to `paused`. `select` is refused while a cutoff lies in the future.
   - Run `listener.py resume`, start the other services again and check one harmless new order.

The settings of a thread stay its own. An update changes no model, tool, permission or account setting. Existing registrations, policy values, orders
and reviews are kept, and no usage choice or daily limit is added. After an update a thread has to show `live_search` or `playwright` once
before orders that require them start.

To go back, stop everything again and restore the software and the owner home from the same backup. Never mix them:

- Do not open a newer home with older software. The older version neither checks nor refuses it. Version 0.3.0 does not know the restrictions on participants
  that joined with newer software and would treat such a participant as an ordinary project worker.
- If you must fall back while such participants have access, revoke them with the newer software first and confirm that none remains.
- Orders, results and reviews created after the backup are not in it, but work that was already sent stays sent. The restored home can list such an
  order as open. It is still paused, so nothing starts yet. Set `after_ms` in `policy.json` to the current time in milliseconds before you resume.
  Every older order then waits until you `select` it, and selections from before that time no longer count. Compare it with its thread first. Reconcile an attempt that was already sent and never send it again.

## 2. The private dashboard

`owner/` is separate from the public dashboard. It needs:

- a Cloudflare Access application for your own hostname, forwarding to loopback on this computer,
- a state folder with mode `0700` whose files have mode `0600`.

`site.json` in the state folder names the site. The port is optional:

```json
{"host": "owner.example.com", "port": 8789}
```

`storage.json` contains `{"storage": "local"}`. The dashboard then keeps its own records in `dashboard.json` beside it. An existing installation
with `spacetime.json` keeps using its database. The matching procedure is in `spacetime/module/src`. See
[Dashboard build](dashboard-build.md) for the origin build and the database option. It has not been tested against a live database.

Enter commands with JSON on standard input:

```
python -m owner.owner_origin /absolute/state init < identity.json
python -m owner.owner_origin /absolute/state enable
python -m owner.owner_origin /absolute/state add < assignment.json
python -m owner.owner_origin /absolute/state serve
```

`identity.json` has your Access `issuer`, `audience`, `email` and `subject`. `assignment.json` has `project`, `brief` and `criterion`.
Sign-in must match all four identity values. `disable` ends every session and review.

`review-stage`, `review-enable`, `review-suspend` and `review-revoke` manage a reviewer's own time-limited view.
`devices` lists registered computers and `device-revoke` ends one. A registration never grants work.
To show orders from section 1, put `{"project": "my-project", "creator_orders": true}` in `operator.json` and restart. For several projects use
`{"projects": ["one", "two"], "creator_orders": true}`. The picker shows the project and title of each order.

Run `python guide/build.py` before offering participant downloads. The dashboard source has empty package digests and
refuses every package until the build fills them in.

## 3. One supervised text order

`operator/run.py` runs one exact text order with the participant command on this computer. It opens a private authority on loopback,
releases one attempt for at most five minutes, then closes everything that could run work. The review can happen up to 14 days later.
For someone else's computer, use the participant setup in `guide/` instead.

`order.json`:

```json
{
  "project": "demo",
  "fields": {"title": "Check", "description": "Return only the word blue.", "payload": {}},
  "input_sha256": "DIGEST",
  "expected_result": "RESULT",
  "expected_text": "blue",
  "model": "MODEL",
  "effort": "EFFORT",
  "approver": "alex",
  "reviewer": "sam",
  "request_owner": "alex-team",
  "worker_owner": "kim"
}
```

The approver, reviewer and worker owner must differ. These are names you assign, not verified sign-ins, so keep the folder private.
Print the remaining values from the checkout:

```
python -c "import json;from swarmarium import owner_agent as o,text_codex as t;from swarmarium.models import hash_request as h;print(h(json.load(open('order.json'))['fields']),repr(o.TASK),t.MODEL,t.EFFORT)"
```

`worker.json` describes an extracted participant kit and what its owner expects:

```json
{
  "name": "this-computer",
  "kit": "/absolute/kit",
  "state": "/absolute/private/worker",
  "binary_sha256": "DIGEST",
  "version": "VERSION",
  "platform": "macos",
  "account_email": "kim@example.com"
}
```

Run `python /absolute/kit/provision.py check` for the digest, version and platform. Confirm them before you copy them. The `state` folder must exist and
must be outside the kit. Then:

```
python operator/run.py check order.json worker.json
python operator/run.py run order.json worker.json trial
python operator/run.py approve order.json trial --as alex --sha256 DIGEST
python operator/run.py verdict order.json trial --as sam --sha256 DIGEST APPROVE "What you checked"
```

`check` uses no turn. `run` prints the digest to approve and waits. Read `trial/order.json`, then approve from another terminal.
Afterwards the reviewer reads `trial/for-review.json` and records the verdict.

- Billing is `included-only` unless the account owner passes `--billing existing-credits` to `check`, `run` and `recover`.
- `python operator/run.py stop trial` stops the run at its next check.
- After a crash use `recover`. It rebuilds the review request or reports what the worker saved, and never sends the order again.
- A trial folder is used once. A new attempt needs a new folder and a new decision.

## Check a change offline

```
python checks/test.py
python checks/integration.py
python -m pytest checks/test_owner_setup.py checks/test_owner_dashboard.py checks/test_operator.py checks/test_selected.py
```

These use temporary folders, loopback and scripted threads. They never start Codex, open SSH or use a real owner home.
