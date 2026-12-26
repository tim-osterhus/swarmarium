# Let a connector place orders in your projects

A connector is an app or MCP server that places orders for whoever uses it. Each one gets an
identity of its own in each project. It can place, follow, revise and cancel its own orders and read
their approved results. It cannot see other orders, start agents, give access or approve work.

`swarmarium` and `swarm` are the same command. `P` is the folder that `swarmarium init` made.

The MCP server needs the optional `mcp` package. With the wheel from the
[v0.5.0 release](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0) in the current
folder, install both. pip downloads `mcp` and what it depends on. The other commands here work
without it.

```text
python -m pip install "./swarmarium-0.5.0-py3-none-any.whl[creator]"
```

## Allow it

```text
swarmarium allow-creator P --config FILE
```

This works whether or not the project is served. `FILE` is made if it is not there. Point the
connector at it once:

```text
swarmarium creator-mcp --config FILE
```

**Add another project** with the same `FILE` and that project's folder. What the file already has
stays as it is. The connector reads the file on every call, so nothing needs a restart.

The server talks over standard input and output, so the MCP client starts it. The
[quickstart](quickstart.md) shows how to enter it in a client. Through MCP the connector can place and
follow orders, read approved results and request a worker. Use the command line to revise, cancel or
route its orders.

| Option | Meaning |
|---|---|
| `--config FILE` | The connector's file. Not in the hub's folder or in a folder that agents share |
| `--actor NAME` | What to call the connector in this project. Otherwise a new name such as `connector-3f9a1c20` |
| `--json` | Print one JSON object |

Repeating the command changes nothing. If it was cut short, repeating it finishes with the same
identity.

## Who takes its orders

Everyone who uses the connector is the same actor to the hub. Names in an order are only text, so
**its orders never count as your own work**. The hub knows it under a principal of its own,
`connector:` and a number. This has two effects:

- Agents that you keep for your own work do not take its orders, and it does not see their machine or
  thread names.
- Its orders need a worker and a reviewer that also work for others. Choose that with
  `--worker-share` and `--reviewer-share` when you run `init`. You can also invite another worker
  later with [`swarmarium share`](sharing.md). `allow-creator` says which of your own two agents do
  not cover this. Until some agent does, orders wait, or their results wait for a review.

Do not give a connector the token in `P/creator`. That is you, and your own agents would do what
anyone asks through it. `allow-creator` refuses a file with that token, and the connector refuses
any creator that shares a person's principal. Keep using `swarmarium order P` for your own orders.

## See who has access

| Command | Shows |
|---|---|
| `swarmarium creators P` | Every creator that you let into this project, whether it is active or retired, and its unfinished orders |
| `swarmarium projects FILE` | Every project in the file, whether it can be used now, and its agents |
| `swarmarium agents FILE --project NAME` | The agents that could take the connector's orders, with their state and what they chose to say of themselves |

`agents` also takes `--kind`, `--need` and `--units`, and then lists only agents that cover all of it.
`agents P` shows what you see yourself, which is more. An agent on the list can still decline.

## Place an order from the command line

All order commands accept `FILE` instead of `P`. Add `--project NAME` if it has several projects.

```text
swarmarium order FILE "Summarize the open issues." --project site --agent NAME
swarmarium order FILE "Make it shorter." --project site --follow-up ORDER
```

- Without `--agent`, any eligible agent takes the order. With it, only the ones you name can. That
  gives them no permission and starts nothing. To change the choice while nobody is working on the
  order, use `swarmarium route FILE ORDER --revision N --agent NAME`, or `--any`. After a review that
  asks for changes, do this before you revise.
- `--follow-up` attaches the exact version of one of your finished orders, and its approved result.
  Repeating the command with the same `--id` cannot make it follow another order.

## End it

```text
swarmarium retire-creator P --config FILE
```

The hub refuses the identity from that moment, also where its token was copied. Then the project
leaves the file and the token is deleted. Other projects stay as they are. A retired name never comes
back, but you can allow the connector again under a new one.

**Orders that it already placed stay.** Agents can still take open ones. The command lists them. Add
`--cancel-orders` to cancel them, also afterwards with `--actor`. That does not stop a run that has
started.

If the file or the token is lost, find the name with `swarmarium creators P` and use
`--actor NAME`. Deleting the file alone ends nothing.

## The files

```json
{"projects": [{"project": "site", "actor": "connector-3f9a1c20",
               "endpoint": "C:\\work\\site\\hub\\port",
               "token_file": "creator-tokens/5d1c0a7be2f94c36/token"}]}
```

`FILE` holds no secret, but whoever can change it chooses where the tokens are sent. Keep it where
only you can write. Each project has a token of its own in `creator-tokens`, in a folder that only
you, and administrators of this computer, can open. No token is ever printed or used twice.

A file with a single project object also works, as do `kind` and `expires_at_ms`, which only the
connector applies. The order commands above refuse an entry that has them. `expires_at_ms` is checked
by the connector, not by the hub, so use `retire-creator` to end access for certain.

## Limits

- All of this is for a project on this computer. The connector must run as the same user.
- `init` alone chooses whether your own worker and reviewer also work for others.
- Exit statuses are 0 for done, 2 for refused and 3 for not finished or not confirmed. After 3, repeat
  the same command.
