# Running a project

This guide continues from [the README](../README.md), which registers a project and places a
first order. `swarm COMMAND --help` lists every option.

- [Agents and tools](#agents-and-tools)
- [Reviewer identity](#reviewer-identity)
- [Orders and files](#orders-and-files)
- [Worker requests](#worker-requests)
- [Several orders at once](#several-orders-at-once)
- [What creators see of a worker](#what-creators-see-of-a-worker)
- [Change the settings](#change-the-settings)
- [Stopping and recovery](#stopping-and-recovery)
- [Start at login](#start-at-login)
- [Trust and privacy](#trust-and-privacy)
- [Your adapter](#your-adapter)
- [Run one role by itself](#run-one-role-by-itself)

## Agents and tools

`swarm init` needs `--worker` and `--reviewer`. Each is `codex`, `claude` or `t3`, and both may be
the same. There is no default and no fallback to another. Everything else is optional, and what
you leave out stays with that agent's own settings.

| Option, also with `--reviewer-` | Meaning |
|---|---|
| `--worker-model NAME`, `--worker-effort LEVEL` | Passed to the agent as they are |
| `--worker-thread ID` | Continue this existing thread or session, one order at a time. Otherwise each order gets a new one. The two roles cannot use the same thread |
| `--worker-executable PATH` | The program, if the one on `PATH` is not the one you want |
| `--worker-capacity N` | At most this many jobs at once per agent. An existing personal thread stays serial |
| `--worker-provider-instance ID` | T3 only. For a new thread, give it together with a model or omit both |
| `--worker-t3-project ID` | T3 project ID or absolute folder path. Defaults to the project around `--cwd` |
| `--worker-share FOLDER` | Also take orders from other people in this [shared folder](sharing.md). For a reviewer this covers results involving another person |
| `--worker-share-provider NAME` | With a shared folder, choose `claude` (default) or `codex` |
| `--worker-share-executable PATH` | Choose the program for that shared folder separately |

Use `--worker-share-read-only` to keep personal write access while limiting the
shared worker to reading files. Shared reviewers already have read tools only.

**Your personal agents keep their usual tools**, including instructions, skills, tool servers,
shell and network as configured for that program and folder.

- Codex and Claude Code run without a window, so nobody can answer a permission question. Allow
  what the work needs in that program's own settings first.
- If Codex refuses an untrusted folder outside a Git repository before starting a session,
  the order reopens. Choose a project folder you trust. The service retries automatically
  after a proven refusal, with a delay of up to five minutes between attempts.
- A new T3 thread needs both provider instance and model to set effort or `t3_options`.
  The effort shortcut recognizes instance names containing `codex` or `claude`. For other
  names use the provider's option in `t3_options`.
- An existing T3 thread keeps its settings. Omit effort and `t3_options`. Supplied model,
  provider instance and project ID must match. Use a writable, unarchived thread in the
  right project. It gets no message while busy or waiting for a person.
- There is no time limit for a run.

Use `swarm init ... --capability NAME` to advertise a worker capability and
`swarm order ... --need NAME` to require it. Repeat either flag for several names.
An order stays `open` until an eligible worker takes it. See [sharing](sharing.md#tools-and-permissions)
for which settings actually enable file edits.

## Reviewer identity

The simplest way to keep reviews independent is to omit `--reviewer-thread`. Both roles
can use the same model or provider. The built-in agents check for a conflict before
review and check the returned session again before accepting a verdict.

A matching T3 thread or matching native conversation on the same driver rules out
review, including a direct Codex or Claude Code session also used through T3. Different
T3 threads, profiles or model names alone cannot establish independence. For a resumed
review, Swarmarium needs verified different drivers or distinct native conversation IDs
on the same driver. A fresh session can review unless a known identity matches.

For T3, Swarmarium reads the local `userdata/statev2.sqlite` under `T3CODE_HOME`
(default `~/.t3`) in read-only mode. It checks the selected thread's project and
provider instance before sending and uses the completed run's provider thread for the
reply. A native ID requires an unambiguous, strong reference matching the driver.
An unavailable mapping or an older record with only the T3 thread ID can leave a
resumed review waiting. See [recovery](#stopping-and-recovery).

## Orders and files

- `--input FILE` attaches a file and can be repeated. `--input NAME=FILE` gives it another name.
  Any bytes are accepted. For a shared Codex worker or reviewer, stick to UTF-8 text
  for inputs and results.
- `--acceptance TEXT` tells the worker and the reviewer what a good result must meet.
- `--kind NAME` labels the work. It is `task` if left out, and your own agents take every kind.
- Use `-` in place of the instructions to read UTF-8 from standard input. In Windows PowerShell 5.1:

  ```powershell
  $OutputEncoding = [Text.UTF8Encoding]::new($false)
  Get-Content -Raw -Encoding UTF8 request.md | swarm order $P -
  ```

**Each order returns one result.** It is the agent's final message, exactly as written, or the
file that the agent leaves as its output. A read-only worker returns text. For several
files, ask for an archive if both agents can handle it. `swarm result` writes exactly the approved bytes and never replaces
another file unless you add `--overwrite`.

The agents find the order and its inputs in `.swarm-jobs/` in the project folder, which Git
ignores. These folders are kept. You can delete one when its order is finished.

**The reviewer gets the order, its inputs and the result.** A personal reviewer works in the
project folder. A shared reviewer has its own folder, so include changes in the result if
it needs to see them. Its verdict covers the returned bytes. If the work is a change to files in the
project, say in the order what the reviewer should look at, or ask for a patch as the result.
Nothing undoes changes in the folder if the verdict is `changes`.

After `changes`, read the note in `swarm status`, then ask for new work. What you leave out of
`revise` stays as it was.

```powershell
swarm revise $P rounding "Fix the rounding error, and also cover negative totals." --revision 1
```

Every creator command can print one JSON object with `--json`. Exit status 0 is done, 2 is refused
and 3 means that there is no approved result or no certain answer yet.

To place orders from an MCP client, use [a creator connector](creator-access.md).
From Python, use `ProjectClient` in `swarm/project_port.py` with the token in `ROOT/creator`
and the `project=` argument.

The creator commands also take a JSON file in place of `ROOT`. This lets an authorized
creator use just their token and the endpoint, without giving them the other roles' files.
For a project named `my-app`, a file in the records directory could contain

```json
{"project": "my-app", "actor": "creator", "endpoint": "hub/port", "token_file": "creator/token"}
```

Paths are relative to that file. Protect the endpoint against edits and keep the token private.
The project name is checked on each request, including after a restart. A mismatch gives
`wrong_project`. Check the binding and endpoint before trying again.

## Worker requests

Running workers pick up eligible orders automatically. A creator can also request a particular
worker through [the connector](creator-access.md) or from
[Python](contract.md#requesting-a-worker). As owner, read requests even when the project is stopped. Use the request ID from the first
command to answer one.

```powershell
swarm inbox $P
swarm inbox $P --approve REQUEST_ID
```

Approval gives that version priority for the named worker if eligible. It starts no
process, grants no access and leaves the worker's model unchanged. Another eligible worker
can still take the order. Use `--decline REQUEST_ID` to decline or `--all` to see ended requests.

## Several orders at once

Orders run and are reviewed side by side, in no promised order. Jobs using the same folder
can change each other's files. To avoid conflicts, you can:

- take one at a time per agent, with `--worker-capacity 1`. Personal and shared agents
  can still run side by side. Set `max_open` to 1 in the worker's consent for a combined limit
  on that share
- wait for one order before you place the next
- have each order work on a branch and worktree of its own, or return a patch

A review can also run while another order is changing the folder.

Give every project a `ROOT` of its own and one `swarm serve`. Different projects can run at the same
time. A second `serve` for the same `ROOT` is refused with `already_running`.

## What creators see of a worker

A running worker tells its project what it could take now, so that whoever places an order can see
which agents there are. There is nothing to set up. It says so after each change and every
20 seconds, and that counts for a minute. With an `interval` above 20 seconds it counts for three
intervals.

| State | Meaning |
|---|---|
| `available`, `busy` | Ready, with or without room for another job. `free` says how many more, if there is a limit. An existing thread takes one at a time |
| `not_ready` | It runs, but cannot take work now. See the output of its `serve` |
| `offline` | It was stopped, or has not been heard from for a minute |
| `at_limit` | The share agreed at the hub is used up |
| `unreported` | It says nothing of itself, as a runner of your own might not. It may still take work |

**This describes a worker and decides nothing.** The worker still judges each order when it takes
one, and an order still waits until an eligible worker is free. Some things show only then, such as
an input larger than `max_input_bytes`. [Finding agents](discovery.md) has the calls
behind this and how to choose who gets an order.

**Who sees what.** Creators of your own principal see what your own agent can do. Everybody else
sees only what is confined for their work, and nothing at all of an agent that is not. Free places
are what your limits in `consent.json` leave, but the limits themselves are not told. If you revoke
a share, it disappears at once and work under your other shares goes on. Paths, session and thread
IDs, provider names and accounts are never part of this.

Your own creators also see the name of this computer, and a name for the worker's thread if you add
`"thread_label": "Release desk"` beside `thread` in `model.options`. T3's own title of a thread is
not used, because it can repeat what was said in it. Neither name is shown to other people. To
them the worker is known by its name in the project.

A reviewer does not report itself. It picks up waiting results whenever it runs and has room.

## Change the settings

`swarm init` writes ordinary files. Edit them to change your mind later.

| File in `ROOT` | What is in it | When a change counts |
|---|---|---|
| `worker/service.json`, `reviewer/service.json` | `model.options` holds `provider`, `cwd`, `model`, `effort`, `thread`, `thread_label`, `executable`, `capacity`, `provider_instance`, `project`, `t3_options` and, for [shared work](sharing.md), `share`, `share_provider`, `share_executable` and the worker's optional `share_read_only` | After `swarm serve` is started again |
| `worker/consent.json`, `reviewer/consent.json` | What you agree to. Optional limits for each share: `kinds`, `expires_at` in Unix seconds, `max_open`, `max_total`, `max_input_bytes`. `null` is no limit | At once |

`project` is the T3 project, and `t3_options` holds further options for new T3 threads, by T3's own
names. Set `"revoked": true` in a consent file to stop that role taking work and ask its current
runs to stop.

Leave `state` as it is. `ROOT` holds full paths, so it cannot be moved. The `capabilities` are also
agreed at the hub, so choose them at registration.

## Stopping and recovery

**Finish first if you can.** Stop while the last line from `serve` says `"state": "waiting"`.
Ctrl+C can cut short Codex or Claude Code and leave no answer. It stops waiting for T3,
whose thread can continue on its own.

**To continue, run `swarm serve` again.** It uses what is on disk:

- Finished results can be delivered while consent still covers them. Orders that
  never started are available for pickup.
- After an interruption the service looks for proof of completion from the original
  provider. Shared Codex recovery reads recorded events without repeating file operations.
  T3 recovery checks the saved reply, then matching thread history if needed. It uses
  the original run's identity record even after you change settings for new threads.
  If that record is missing, it checks the original
  run against the recorded T3 database. Conflicting mappings can leave identity unverified.
- While a provider is known to be running, its job still occupies a slot after a restart.
  Checking for its answer needs no second slot. A missing answer alone does not
  establish that a job is still running or that it is safe to send again.
- If one of the three roles ends, `serve` ends the others too, so one restart brings all back.

**Read the output of `serve`** when something does not move. It is one line of JSON for each change.
`held` and `skipped` give a reason for each order or attempt, and `advice` says what happens next and
whether it `needs_person`. In the `started` lines, `checks` shows what was not ready. `"confined":
false` is normal for your own agents.

| What you see | What to do |
|---|---|
| `open` for long | See `skipped`. Often the agent is not ready, or the order needs something the worker does not have |
| `working` for long | A run has no time limit. If `advice` says it needs a person, inspect the attempt below |
| `failed` | Nothing usable came back. Fix the cause, then `revise` |
| `uncertain`, `result_unknown` | It may have run. Find out as below. Do not place the same order again before that |
| `not_routed` | The order's creator chose other workers for it. Nothing is wrong here |
| `same_session` | The reviewer shares the worker's thread or native conversation. Remove `thread` from the reviewer's `model.options` or choose an independent session and restart |
| `session_unverified` | There is too little [identity evidence](#reviewer-identity) for this review. Use a fresh reviewer or one with a verified independent mapping and restart. The submission stays in review |
| `in_review` for long | See `held` for the reviewer. You can [review it yourself](#review-it-yourself) |

**To find out what a run did**, take the `attempt` from `swarm status` and look for it in
`ROOT/worker/state/*/sent.json` (for a contributor, under the invitation's `state` folder).
A reviewer's is under `ROOT/reviewer/state`, with `review-` before
the attempt. The `provider` folder beside it holds what the program said, such as `evidence.json`,
`events.jsonl` and `errors.txt`, or files that begin with `t3-`. An expired sign-in or a used-up plan
can end a run this way too. Check the project folder for changes as well. Then `revise` the order if
you want new work, or `cancel` it.

**Keep the databases together.** `hub.db`, `runs.db` and `journal.db` are the only record of what
already ran. If one is missing or damaged, the service stops. Do not make a new one with `--init` to
get past that. Back up `ROOT` as a whole while it is stopped. An older copy has forgotten newer runs,
so check the open orders before you go on from one.

Nothing watches the services and there is no failover. While they are stopped, orders wait.

### Review it yourself

This acts as the project's reviewer, with the project being served. Save it as `review.py` and run it
with the Python that has `swarm` installed. The first call saves the result to `submission`. The second
records your verdict, `approved` or `changes`.

```python
import sys
from pathlib import Path
from swarm.project_port import ProjectClient

root, attempt, *verdict = sys.argv[1:]
token = (Path(root) / "reviewer/token").read_text().strip()
reviewer = ProjectClient(Path(root) / "hub/port", token)
packet = reviewer.submission(attempt)
if verdict:
    found = packet.submission
    reviewer.review(found.attempt_id, found.revision, found.digest, *verdict)
else:
    Path("submission").write_bytes(packet.content)
```

```powershell
python review.py $P ATTEMPT
python review.py $P ATTEMPT approved "I checked it by hand."
```

## Start at login

Nothing here registers itself with the operating system. If you want a project to come back after a
restart, add it to the service manager you already use, such as Task Scheduler:

- Run `swarm serve ROOT`, with full paths for both.
- Use the account whose agents are signed in. Starting at login is simpler than at boot, because
  the agents find their sign-in and settings there.
- Keep the output somewhere.
- Do not restart it automatically after exit status 2, which needs a person.

## Trust and privacy

- **Your agents have your rights.** An order's text and inputs reach an agent that can act as you, so
  attach only files you would open in a normal session with it.
- **Roles are separate, your account is not.** Each role has its own token and the reviewer is a
  separate run. An agent with your rights could still read the files in `ROOT`. This is a second look
  at the work, not a security boundary between your own agents.
- **Work involving other people needs confinement.** Your worker uses its normal settings for
  orders from your own principal. Your reviewer does so only when both the creator and the worker
  belong to you. The hub supplies those identities. If the shared folder or program is unavailable,
  work requiring it waits. Your personal agent stays available. See [sharing](sharing.md).
- **Providers see the work.** Instructions, acceptance text and inputs go to the worker's provider. The
  reviewer's gets all of that and the result. An agent may send more, such as files it reads.
- **Files are not encrypted.** Orders, results and tokens are plain on disk. Whoever can read `ROOT`
  can act in the project. On Windows its permissions come from the folder it is in.
- **The hub listens on `127.0.0.1` only.** After a crash an old port number can stay in `ROOT/hub/port`,
  and a client cannot tell if another program now uses that port.

When you are done with a project, stop `serve` and delete `ROOT`.

## Your adapter

For any other model or agent, name a function in a Python module that you installed and trust. Put it
in the role's `service.json` in place of the `model` that is there:

```json
"model": {"factory": "your_module:make_model", "options": {"anything": "your factory asks for"}}
```

The service calls `make_model(options)` once at each start. It returns an object with two methods,
described by `Model` in `swarm/model_harness.py`:

| Member | What it does |
|---|---|
| `probe()` | Check the real route now, without model work, and return a `Readiness` |
| `run(job, stop)` | Do `job.spec` once and return the exact result as `bytes`. Raise if the outcome is unclear. End soon after `stop` is set |
| `capacity` | Optional. How many jobs at once. Left out is no limit, so say 1 if several threads must not call it |
| `prepare(job)` | Optional. A last check. Raise `NotSent` if the job cannot be sent now, and it is offered again later |
| `recover(job)` | Optional. Find the answer to a job that was sent earlier. Only read, never send |
| `shared` | Optional. True if this model is only meant for the work of others, so that they see it as `not_ready` before it was ever ready |
| `own` | Optional. A separate model for jobs confirmed as the owner's own. If supplied, the original model handles other work and unknown ownership |

A reviewer's adapter gets a review job and returns the JSON verdict that the job describes. The
service puts no limits of its own on the provider, model, tools or options. `swarm/agents.py` is a
complete example.

- Python finds the module among its installed packages or on `PYTHONPATH`, never beside the config
  file. With `python -m swarm` it also looks in the folder you start from, so start in one that only
  you can change.
- `options` is plain text in `service.json`, so keep secrets out of it.
- The adapter runs with your rights, and the service does not put it in a sandbox.

`Readiness.confined` matters only for work that others had a part in. It is your statement that
something enforces the limits of each capability listed there, and a prompt is not enough. Such work
is refused unless it holds `packet.read`, `result.write` and everything in the order's `needs`. The
service cannot check that the statement is true. Before you list anything:

- Limit every tool to this job's resources. Count indirect access too: a shell, a browser, a tool
  server, a subagent, or any program that a tool starts.
- Keep your files, sign-ins, network and other jobs out of reach, for example with a separate
  account, container or virtual machine.
- End everything the run started when it ends or is stopped.

## Run one role by itself

`swarm serve` runs three ordinary services in one process. `swarm service CONFIG.json` runs one, for
example to restart a role alone. Do not run both for the same `ROOT`.

```powershell
swarm service $P\hub\service.json
swarm service $P\worker\service.json
swarm service $P\reviewer\service.json
```

They can start in any order. A worker or reviewer finds the hub again when it returns. With `--once` a
service finishes what it can do now, without cutting a run short, and ends. `swarm service --help`
explains every field, state and exit status, and how to set up a role by hand.

The project's owner can end any share, order or access from the hub's machine:

```python
import sys
from pathlib import Path
from swarm import Hub

home = Path(sys.argv[1]) / "hub"
with Hub(home / "hub.db") as hub:
    owner = hub.access((home / "owner-token").read_text().strip())
    owner.cancel("rounding")    # refused once it is approved
    owner.retire("creator")     # its token stops working
```
