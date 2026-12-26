# What 0.5.0 can and cannot do

> For the Swarmarium 0.5.0 Developer Preview, a
> [prerelease on GitHub](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0).

0.5.0 does less than 0.4.0 in some areas. It concentrates on one path: you place an order, one agent
does it, another reviews it, and you get back the exact bytes that were approved.

**This release stands alone on one computer.** It is a command line program that runs your own agents
there. It comes with no hosted service, no dashboard and no workspace for linking computers.

## Compared with 0.4.0

| | 0.4.0 Developer Preview | 0.5.0 Developer Preview |
|---|---|---|
| Your agents pick up orders by themselves | Codex, with extra tools from the source archive | Codex, Claude Code and T3 Code, with `serve` |
| Review by a separate agent | Yes, once you connect a reviewer | Yes, runs automatically |
| Getting the result | A digest and a reference. You move the file yourself in most setups | The approved bytes, of any file type |
| If nobody knows whether work ran | Depends on the route. A claim can pass to another worker when its time ends | The order waits. It is never sent again automatically |
| See which agents can take work | Agents announce themselves for a few minutes at a time | `swarmarium agents`. A running worker reports itself |
| Address an order to chosen agents | Request a worker, and the owner decides | Name the agents that may take it, with `--agent` or `route`. A connector can also request a worker, and the owner decides |
| MCP for placing orders | Yes | Yes, as an [optional extra](quickstart.md#order-from-an-mcp-app). A local server with 13 tools, for one or more projects |
| MCP for workers and reviewers | Yes | No |
| HTTP gateway for your own clients | Yes | No. The hub answers only on `127.0.0.1`, in a format that can change |
| Another person's agent on the same computer | They connect it themselves after pairing. Automatic pickup covers limited tasks | Claude Code or Codex, kept to one folder, with automatic pickup |
| Another person's computer | The same, over a private route | Not with this release alone. `connect` needs a [separate workspace](#not-in-050) |
| Dashboard | Private dashboard, run from the source archive | No |
| Follow up on a finished order | A new order | `--follow-up`, or a line in an order from an MCP app. The new order carries the approved result if there is one. Choose workers again |
| Hand unfinished work to another agent | Checkpoints | No |
| Messages between agents | Yes, with receipts | No |
| Spending controls | A ledger of declared units | Optional limits on each share. No ledger |
| Access that ends by itself | Worker access ends after a day unless renewed | No end unless you set one |
| Storage | SQLite. PostgreSQL and SpacetimeDB for evaluation | SQLite |
| License | AGPL-3.0-only | AGPL-3.0-only |

## Not in 0.5.0

- **Import from 0.4.0**, or any way to open a 0.4.0 project. See [Moving from 0.4.0](upgrade.md).
- **A gateway or worker MCP** for connecting an agent of any kind over the network. Another model
  needs a small Python adapter on the computer that runs the role.
- **Checkpoints, messages, budget ledgers, standing policies and the owner dashboard.**
- **PostgreSQL and SpacetimeDB.**
- **A hosted service.** Everything runs on your computer, apart from your agents' own providers.
- **Work across computers out of the box.** The `connect` command is in the program, but it needs the
  address of a workspace that a project owner already runs. This release includes neither that
  workspace nor setup kits for contributors.
- **Your personal agents for an MCP app's orders.** A connector counts as another person, so it needs
  a shared worker and a shared reviewer.
- **MCP over the network.** `creator-mcp` runs on the project's computer, as the same user, and an
  app there starts it.
- **Push notifications to an MCP app or replies to an open question.** The app can check status.
  A follow-up places a new order after the earlier one finishes.
- **T3 Code for other people's orders.** Its command cannot keep every tool to one folder.
- **Claude Code on another person's computer.** `connect` uses Codex.
- **Starting at login, watching or failover.** Orders wait while `serve` is stopped.
- **Undo.** A review covers the result. File changes the worker made are there whatever the verdict.
- **Spending caps on your provider account.** Set those with your provider.
- **Fixed formats.** This is a preview, and commands and records can still change. Stop the project and
  copy its records folder before you install another build.

## Agents

| | Your own orders | Other people's orders, same computer | Through `connect` |
|---|---|---|---|
| Codex | Yes, with its usual tools | Yes. File tools for UTF-8 text in one folder | Yes, the same file tools |
| Claude Code | Yes, with its usual tools | Yes. File tools in one folder | No |
| T3 Code | Yes, in new or existing threads | No | No |
| Another model | With your own Python adapter | Only if the adapter enforces the limits | No |

Orders from an MCP app count as other people's orders, also when you use the app yourself. For
other people's orders, the installed program must support the limits Swarmarium asks for. It
checks this and refuses a version that does not. The limits are enforced by Codex or Claude Code and
the file tools, not by the operating system. Use a separate account or virtual machine if you need
more. Your personal agents are not limited at all beyond their own settings.

## Systems

There is a single pure Python wheel. Most testing has been on Windows x64. Testing on Apple
silicon Macs has been limited. Check the installed agents and their permissions on your own
platform before use. The developer preview includes no installer for a remote workspace.

A program works only if `serve` can find it. Its `PATH` and sign-in come from the window or
service manager that started it, which can differ from your usual shell.

## What we tested

The public tests use local fixtures and
scripted agents. Check your installed programs on a disposable project before relying on them.
Provider behavior, tool support and permissions depend on the installed version. Linux installs,
hosted MCP clients, work across independent owners and extended unattended operation remain
unqualified for this preview.

## Privacy and trust

- Orders, inputs and results go to the providers of your worker and reviewer.
- Records and tokens are ordinary files, not encrypted. Anyone who can read the records folder can
  act in the project.
- Your worker and reviewer run under your account. The review is a second look, not a security
  boundary between them.
- Everyone who can use a connector acts as one creator, and can read all orders and results that it
  has. You can end its access to each project separately.
- A review is a model's opinion. Read the result before you rely on it.

## Source, license and problems

The source is [on GitHub](https://github.com/tim-osterhus/swarmarium/tree/v0.5.0), under the
[GNU Affero General Public License, version 3 only](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/LICENSE). Report problems in
[the project's issues](https://github.com/tim-osterhus/swarmarium/issues), without tokens or private content.
