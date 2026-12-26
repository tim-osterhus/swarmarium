# The isolated harness

`swarm/isolated_harness.py` does one useful data job for an order in a new Windows process
that cannot reach the owner's files, network, accounts or other programs. One person can
therefore run it for another, unattended. The `swarm` project commands do not use it. Pass it to
[`Runner`](runner.md) from your own Python, as below. It needs Windows 10 or later and an installed
Node.js, tested with 24.15. Nothing is installed, registered or given new permissions.

It runs one fixed, reviewed program. **It does not run a model, and it does not accept
programs from orders.**

## The work

Kind `record-extract`. It selects records, keeps the named fields and hides some of them.
An order has exactly two inputs:

| Input | Content |
|---|---|
| `records.jsonl` | One JSON object per line, UTF-8 |
| `request.json` | `where`, `keep` and `redact`, all required, and nothing else |

- `where` maps a field to its allowed simple values. A record must match every field. `{}`
  selects all.
- `keep` lists the fields to return, in that order. A field that a record lacks is left out.
- `redact` lists the kept fields to replace with `redacted-1`, `redacted-2` and so on. Equal
  values get equal labels, across fields too. The numbers follow first appearance and say
  nothing about the value. A field in `redact` that is not in `keep` is refused, so a
  misspelling cannot reveal a value. The same text inside another kept field is not hidden.
- Numbers are matched and returned exactly as written, so `1` and `1.0` differ and a long id
  is never rounded.

Equal orders give equal bytes. The instructions and acceptance text are never sent to the
process. At most 8 MiB in and 16 MiB out.

## Example

The test suite runs this block. Ana owns the project, and Ben's machine does the work.

```python
import shutil, tempfile
from pathlib import Path
from swarm import Hub, OrderSpec, Policy, Terms, new_token
from swarm.isolated_harness import IsolatedHarness, installation_digest
from swarm.journal import Journal
from swarm.local_consent import LocalConsent, LocalShare, save
from swarm.runner import Runner

node = Path(shutil.which("node"))
pin = installation_digest(node)     # Ben reviews the files once, then stores this value
harness = IsolatedHarness(node, pin=pin)
assert harness.probe().ready, harness.probe().checks

spec = OrderSpec("record-extract", "List north's open tickets without addresses.", inputs={
    "request.json": b'{"where":{"team":["north"],"status":["open"]},'
                    b'"keep":["id","email"],"redact":["email"]}',
    "records.jsonl": b'{"id":1,"team":"north","status":"open","email":"a@example.invalid"}\n'
                     b'{"id":2,"team":"south","status":"open","email":"b@example.invalid"}\n'
                     b'{"id":3,"team":"north","status":"open","email":"a@example.invalid"}\n'})
expected = ('{"format":"swarm-record-extract/1","input_digest":"' + spec.digest + '",'
            '"read":3,"selected":2,"records":[\n'
            '{"id":1,"email":"redacted-1"},\n'
            '{"id":3,"email":"redacted-1"}\n'
            ']}\n').encode()

with tempfile.TemporaryDirectory() as folder:
    home, owner_token = Path(folder), new_token()
    with Hub.create(home / "project.db", "demo", "ana", "ana", owner_token,
                    policy=Policy(separate_principals=True)) as hub:
        ana = hub.access(owner_token)

        def enroll(by, actor_id, principal, *roles):
            code, token = new_token(), new_token()
            by.enroll(actor_id, principal, roles, code)
            hub.join(code, token)
            return hub.access(token)

        planner = enroll(ana, "planner", "ana", "creator")
        cara = enroll(ana, "cara", "cara", "reviewer")
        ben = enroll(ana, "ben", "ben", "participant")
        laptop = enroll(ben, "ben-laptop", "ben", "worker")
        terms = Terms(kinds=("record-extract",))
        ana.offer_share("s-ben", "ben-laptop", terms)
        ben.consent("s-ben", terms)
        save(home / "ben.json", LocalConsent("ben", (
            LocalShare("s-ben", "demo", "isolated", kinds=("record-extract",)),)))
        planner.create_order("tickets", spec)

        with Journal(home / "ben.db", runner_id="ben-laptop", owner="ben") as journal:
            Runner(laptop, journal, home / "ben.json", {"isolated": harness},
                   project="demo").tick()
            [attempt] = journal.attempts("demo")
            assert attempt.state == "settled"

        found = cara.submission(attempt.attempt_id)
        assert found.content == expected
        cara.review(attempt.attempt_id, 1, found.submission.digest, "approved")
        assert planner.result("tickets", 1).content == expected
```

## The boundary

Each attempt gets its own process, created suspended by `swarm/_isolated_windows.py`:

| Layer | Effect |
|---|---|
| App container token, new identity, no capabilities | Windows refuses files, processes and network unless they are open to packaged apps |
| Token without privileges | No shutdown, debugging or similar rights |
| Job object | One process, 512 MiB, ends with the runner. Clipboard and desktop limits are set too, but not tested |
| Handles and environment | Three pipe ends, and `SystemRoot` as the only variable |
| Bounds kept by the runner's side | 15 seconds, 16 MiB of output |
| Node `--permission`, a second layer | The program's own file, process, worker and addon calls are off |

Before the process may run, the parent reads back the child's real token and job. If it is not
in this container with zero capabilities, it is ended and the attempt is proven unsent.

`probe` needs all of these, in order, every time. It takes about 0.6 seconds:

1. **windows.** The system is Windows.
2. **installation.** The three source files and `node.exe` match the owner's pin, and the
   sources match what was loaded. Otherwise Node is not run at all.
3. **boundary.** A process in the container tries to read an existing file, signal its
   parent, start a system program and connect to an open port on `127.0.0.1`. All must be
   refused, and the port must see nothing. The runner listens on that port only for this check.
4. **known_answer.** The real program returns the expected bytes for a fixed order.

`start` checks the installation again, and every process is verified as above. Only
`packet.read` and `result.write` are advertised. **There is no unconfined fallback.**

### What is trusted, and what is not covered

- **Trusted:** Windows, Node and its JavaScript engine, Python, the three source files, and
  every program that already runs as the owner. The input is data that Node parses.
- **Readable by design of Windows:** files open to all packaged apps, mainly Windows' own files
  and installed programs, and facts such as the computer's name. Project and user files are
  not, unless someone has opened them to packaged apps. Node's flag stops file reads by this program, but a flaw in Node could bypass the flag.
- **Drives without file permissions,** such as FAT memory sticks, were not tested.
- **Network:** refusal was demonstrated on loopback for TCP and UDP. For other addresses it
  rests on Windows' rule for containers without network capabilities. No outside address was
  tried. Node's flag does not cover the network.
- **The container call.** Windows' documented way to start such a container needs it registered
  in the owner's profile. To avoid changing the host, the token comes from `NtCreateLowBoxToken`,
  which Microsoft does not document. If an update changes it, the check above
  fails and work stops.
- The pin is checked just before Node starts, not while it starts. Someone who can replace
  `node.exe` in that moment is already an administrator in a normal installation.

## What it can prove

| Situation | Answer |
|---|---|
| Wrong kind, extra `needs`, too large, not ready, or stopped before it ran | `NotSent` |
| Ran and gave a result | `FOUND`, and `observe` returns the exact bytes |
| Ran without a result | `FOUND` and `FAILED`. The hub shows `failed` |
| The end of the process could not be confirmed | `UNKNOWN`, so `uncertain`. Never run again |
| The runner restarted, or 16 newer attempts are held | `UNKNOWN`. Never `ABSENT` |
| `withdraw` | `already_ended` or `unknown_if_run`. A finished result stays here as `withheld` |

The reason for a failure is `failure` in the attempt's local `refs`, and is not sent to the hub:
`bad_inputs`, `bad_request`, `bad_records`, `time_limit`, `result_too_large` or `worker_failed`.

`start` blocks the tick until the process ends. A runner probes three times per order it takes,
so expect about 2 seconds each. Name the kind in both shares, as in the example. Otherwise
every other open order costs a probe on each tick.

## Changing it

To add another fixed job, change `WORKER`, `KIND`, `RESULT_FORMAT` and the sample order in
`isolated_harness.py`, then review and make a new pin. The launcher does not know what it runs. Offer a new
capability only with a test that shows it is confined.

```text
python -B -m unittest discover -s tests -p "test_isolated_harness.py"
```

The tests run a program that tries to get out, inside the container and then outside it. Inside,
every attempt is refused. Outside, the same attempts succeed, so the refusals come from the
boundary. All data is synthetic.
