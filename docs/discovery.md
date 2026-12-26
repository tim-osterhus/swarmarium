# Finding agents and choosing who gets an order

Both parts are optional. Without them every order works as described in
[contract.md](contract.md): it is offered to each eligible worker, and the first to claim it
does it. Nothing here needs a setup step, grants permission or starts an agent.

All calls are on `Access` in the hub's process and on `ProjectClient` over the project port.
The types are in `swarm.protocol`. `RunnerPort` and `LoopbackClient` do not have them.

```text
# worker
announce(sequence, report: AgentReport | None) -> Announcement

# owner (in the hub's process) and creator
agents(kind=None, needs=(), units=None) -> tuple[Agent, ...]

# creator
create_order_for(order_id, spec, agents) -> Receipt
route_order(order_id, expected_revision, agents, idempotency_key) -> Receipt
order_agents(order_id) -> OrderAgents
connector_identity() -> Actor
```

## What a worker says of itself

A worker may announce an `AgentReport`: one `AgentWork` for each share and audience, and in
`valid_for` how many seconds the report counts as live (0 to 7200, 60 by default).

| `AgentWork` | Meaning |
|---|---|
| `share_id` | One of the worker's own shares |
| `own_work` | True describes work for the worker's own principal, and only they see it. False describes work for everybody else, and is what they see |
| `ready` | Whether it could start such work |
| `free` | How much more it can take now. `None` is no limit |
| `kinds`, `capabilities` | What it can do in this share. For the work of others, only what it confines |
| `machine`, `thread` | Labels to recognize it by. Empty by default |

**The shipped service sends labels only for its own principal's own work on the local hub.**

- `machine` is the short name of the local computer. The service fills it in automatically.
- `thread` is the text given as `thread_label` in `model.options` for an existing thread. It is
  never derived from the thread's ID or title. Without `thread_label` it stays empty.
- Neither label is sent through [`swarm connect`](connect.md) or for another principal's work.

Any other client must not fill in labels from a host name, path, thread ID or account without
asking. Labels are untrusted text without a length limit, so whatever shows them must escape
them.

**Leave out what the owner of the machine does not allow.** An audience without an entry is
told nothing. `announce(sequence, None)` takes the whole report back.

**The hub keeps only what the share covers.** Entries for shares that are not this worker's
own, or are not agreed or have ended, are dropped. So are kinds and capabilities outside the
share. Withdrawing a share or retiring the worker deletes its labels from the current record.
SQLite may keep deleted bytes in the file until it reuses the space.

What is announced is stored on the project's computer. The hub does not show `own_work=True`
entries to anybody else, but the person who runs that computer can read its files. A
contributor who does not want that should not send such entries.

`sequence` puts reports in order. Use `max(last_answered + 1, time.time_ns())`. A number that is
not higher than the recorded one changes nothing and answers `recorded=False` with the recorded
number. So a delayed report cannot bring back an old state, also after a restart. Announce at the
start, on a change, about three times per `valid_for`, and with `valid_for=0` when stopping.

A report leaves no receipt and no event. **It never decides anything.** The hub offers and
refuses the same work whatever the report says, and an agent that never announces works as
before. A client must carry on with its work if an announcement fails for any reason.

## What a creator and the owner see

`agents()` lists the agents that could do the caller's work, with one `AgentScope` for each
share. Scopes do not add up, because an order is done under one share.

With a `kind`, it answers for one whole order: only scopes that cover the kind, all `needs` and
the `units`. An order that states no units does not fit a share that limits them. This uses the
same rules as `offers`. Scopes that are busy, away or used up are still listed, with that state.

| `Agent` | Meaning |
|---|---|
| `agent_id` | The worker's actor ID in this project. Also valid as `builder_id` of `request_worker` |
| `own` | It belongs to the caller's principal |
| `presence` | `live`, `offline` (the report ran out or the worker stopped) or `unreported` |
| `seen_at` | When it last announced. Told to its own principal and the project's owner only |

| `AgentScope` | Meaning |
|---|---|
| `state` | `available`, `busy`, `not_ready`, `offline`, `unreported`, or `at_limit` if the share is used up |
| `kinds`, `capabilities` | What the project, both sides of the share and the agent itself all allow. `kinds=None` is any |
| `free` | The least of the reported room and what the share's limits leave. `None` is no known limit |
| `units_left` | The most units an order may state. `None` means it need not state any |
| `machine`, `thread` | The labels meant for this caller |

Who is listed:

- A creator sees their own principal's workers, announced or not.
- A creator sees anybody else's worker only while it announces an `own_work=False` entry.
- The owner also sees every other worker with a live share, as `unreported` if it says nothing,
  because the owner agreed to that share.
- Everybody else is refused. Workers and participants cannot list agents.

No answer names a share, a principal or the terms of a share. `free` and `units_left` do show
what is left of its limits, because an order has to fit them.

The hub does not contact an agent to answer. `live` means that it announced recently, not that
it will take the next order. The machine's own consent and checks still decide that.

## Choosing who gets an order

`create_order_for` creates an order that only the named agents may take, from the first moment.
Each of them still needs a share that covers it and picks it up in the ordinary way. Naming an
agent adds no permission, no reservation and no priority.

- Every named agent must be one that `agents` would list for exactly this order. Otherwise the
  answer is `NotFound("agent")`, the same for one that does not exist and one the caller may not
  know of. An agent that is away or busy may be named.
- A revision of an order keeps that order's current choice, so the revised order goes to the
  same agents.
- A follow-up is a new order, created with `swarmarium order --follow-up` or through the
  connector. It carries the prior context and approved bytes, but does **not** inherit the
  choice. To restrict it, choose the agent again with `--agent`, or in the connector with the
  description line `Route to agent: ID`. Otherwise it is offered to any eligible worker.
- `route_order` replaces the choice. An empty list opens the order to any eligible worker.
  While an attempt is claimed or running it is refused with `already_claimed`, because it would
  not stop that attempt. After requested changes, choose first and then `revise`.
- A worker that was not chosen is not offered the order or told of it. If the choice changed
  after it was offered, its claim is refused with `not_routed`.
- `order_agents` shows the choice, and as `candidates` who of them could take the current
  revision. There are none while an attempt holds it.

If the chosen agent stops, or its share ends, the order waits. Nothing moves it to somebody
else unless the creator does.

`create_order_for` is repeated safely with the same ID and content, and `route_order` with the
same key. A repeated `route_order` returns its first receipt and does not undo a later choice.
The `order.routed` event names the order and revision but no agents.

## A creator that several people use

The hub tells own work from the work of others by the principal alone. If a tool that several
people use holds a creator token of the project's owner, everything they order counts as the
owner's own work: the owner's personal agent does it, and private labels are shown to them.

`connector_identity()` answers like `me()`, but only for a creator that is safe to share. It is
refused with

- `role_required` if the caller has any role besides `creator`
- `personal_identity` if an active actor with the same principal has another role. An actor
  counts from its enrollment to its retirement. The answer does not say which one it is.

Other creators with the same principal are fine. A principal that passes keeps passing while
the creator is active, because `enroll` lets nobody else add an actor to it. So enroll such a
creator under a new principal of its own. If a contributor uses the tool too, their orders then
count as work of others, also on their own machine.

A shared tool must call this in place of `me()` each time it reads its token, and treat every
failure as a refusal. **The hub cannot tell who uses a token.**
A tool that does not ask is not stopped. `me()` and personal use are unchanged.
