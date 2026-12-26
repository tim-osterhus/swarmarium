# Loopback transport

Lets a runner in one process use a hub in another process on the same machine.
It exposes exactly `RunnerPort` (see [contract.md](contract.md)), so runner code
takes either an `Access` or a `LoopbackClient`. It is a local path, not a public
API: there is no TLS, no remote address and no stable wire format. Run the same
version on both sides.

```text
serve(authenticate) -> context manager yielding the port number    # hub process
LoopbackClient(port, token, *, timeout=60.0)                       # runner process
```

`authenticate(token) -> RunnerPort` runs on every request. Pass `hub.access`.
Creator, owner, participant and reviewer operations are not reachable; use
`hub.access(...)` in the hub's process for those.

## Example

This block is executed by the test suite. In real use the runner half lives in
its own process. Hand it the port number and let it read its token from a private
file or standard input, never from the command line.

```python
import tempfile
from pathlib import Path
from swarm import Hub, OrderSpec, Terms, new_id, new_token, sha256_hex
from swarm.loopback import LoopbackClient, serve

owner_token, code, worker_token = new_token(), new_token(), new_token()
planner_code, planner_token = new_token(), new_token()

with (
    tempfile.TemporaryDirectory() as folder,
    Hub.create(Path(folder) / "project.db", "demo", "ana", "ana", owner_token) as hub,
    serve(hub.access) as port,
):
    # Local only
    ana = hub.access(owner_token)
    ana.enroll("laptop", "ana", ["worker"], code)
    hub.join(code, worker_token)
    ana.enroll("planner", "ana", ["creator"], planner_code)
    hub.join(planner_code, planner_token)
    ana.offer_share("share-1", "laptop", Terms())
    ana.consent("share-1", Terms())
    hub.access(planner_token).create_order("order-1", OrderSpec("note", "Say hello."))

    # The runner
    runner = LoopbackClient(port, worker_token)
    offer = runner.offers()[0]
    attempt_id = new_id()                      # journal this first
    runner.claim(attempt_id, offer.order_id, offer.revision, offer.input_digest, offer.share_id)
    assert runner.brief(offer.order_id, offer.revision).digest == offer.input_digest
    runner.begin(attempt_id)                   # journal "sending", then send
    runner.report(attempt_id, "sent")
    runner.submit(attempt_id, b"hello", sha256_hex(b"hello"))
    assert runner.resume().unresolved == ()
```

Keep `serve` inside the hub's `with`, as above: it finishes requests in progress
before it exits, and they need the hub open.

## Large content

Order inputs, submissions, review packets and results may hold any number of bytes. The
transport sets no limit on them, in one call or for one file, and callers do nothing special:

- Up to 64 KiB of content per message travels inside the JSON as base64, as always.
- Anything beyond that travels after the JSON in the same HTTP body, as plain bytes. The JSON
  holds only each piece's length. `Control-Length` says where the JSON ends.
- The JSON itself is limited to 64 MiB each way. Names, instructions and other text count
  towards that; content beside it does not.

A request is judged only once it is complete. The lengths in the JSON, before each piece and
of the whole body must all agree, or the hub never sees the call. Memory is taken as bytes
arrive, not for what a header announces. Content is reachable only through the same
authenticated calls as before; nothing is written to a file or given an address of its own.

The lengths guard the framing, not the content. What proves the content is its digest: the
hub checks it on `submit`, and a worker or reviewer compares `spec.digest` and
`sha256_hex(content)` with the digests it was given.

## What can go wrong

| Raised | Meaning |
|---|---|
| `SwarmError` subclasses | A decision, with the hub's class, code and message. The call changed nothing beyond what the hub's contract says |
| `NotDelivered` | No connection was made. The hub never saw the call |
| `AnswerLost` | The hub may or may not have carried out the call |

The last two derive from `LoopbackError`, a `ConnectionError` and deliberately not
a `SwarmError`, so a lost answer cannot be read as a refusal. **The transport never
retries.** What to do next is the runner's decision, from its journal and the
contract. In particular, `AnswerLost` from `begin` is not permission to send.
After `AnswerLost` from `submit`, `submission_receipt` tells whether it was recorded.

The transport itself refuses, before the hub acts:

| Error | When |
|---|---|
| `Denied("unauthenticated")` | Missing or malformed credentials (the hub uses the same code for unknown ones) |
| `Denied("bad_host")` | The request was addressed to a name other than `127.0.0.1:port` |
| `NotFound("unknown_operation")` | Not one of the eight operations |
| `Invalid("bad_arguments")` | Wrong types. The client raises this without sending |
| `Invalid("too_large")` | Over 64 MiB of JSON. The client raises this without sending |
| `Invalid("bad_request")` | Broken framing, or a truncated body or content |

An answer with over 64 MiB of JSON, such as a brief with that much text, is
`AnswerLost("answer_too_large")` and will be so every time. A truncated or inconsistent answer
is `AnswerLost("bad_answer")`. An unexpected exception in the hub is
`AnswerLost("hub_failure")`; the hub process logs only the exception's type.

## Limits to know about

- Content is held in memory whole on both sides, because `RunnerPort` passes `bytes`. A caller
  with a valid token can therefore use as much of the hub's memory as it sends. The hub's
  storage has its own limit: SQLite's, by default 1,000,000,000 bytes for one piece.
- A caller without a valid token is refused after everything it announced has been read and
  thrown away, so that the refusal reaches it. Until then it can delay the end of `serve`.
- There is no resuming. A call that breaks off partway starts again from the beginning.
- Harnesses keep their own limits on inputs and results, which can be much lower.
- Any enrolled actor's token is accepted, not only a worker's. The hub then decides:
  for example, an owner or creator can read a `brief` they may already read, and gets
  no offers. To admit fewer actors, pass a stricter `authenticate`.
- Wrongly typed arguments are always `Invalid("bad_arguments")` here, where the hub called
  directly has more specific codes such as `bad_revision`. Wrong values of the right
  type get the hub's own code.
- Other programs on the machine can connect, but need a token. Programs that can
  read this user's memory or files can take one.
- The client cannot prove that the hub is what is listening. If the hub exits and
  another local program gets the same port number, a client still using the old
  number sends it the token. Give runners the new port whenever the hub restarts.
- `timeout` bounds each wait for the hub, not the whole call. The hub may
  still finish a call after the client gives up. The hub's own lock wait is up to
  30 seconds, so a much shorter timeout creates needless `AnswerLost`.
- Tokens must be 32 to 512 visible ASCII characters. `new_token()` always is.
- There is no limit on the number of simultaneous connections. Up to 128 more can wait
  to be accepted; beyond that, or if the hub's process is stalled, a caller may get
  `NotDelivered`.
- After an answer the server waits up to 2 seconds for the caller to hang up, discarding
  anything it still sends, so that closing does not destroy the answer. The client hangs up
  at once. A caller that does not can delay the end of `serve` by that long.
- Tuples inside `Receipt.result` or `Event.data` would arrive as lists. The hub
  stores both as JSON, so it never returns any.
