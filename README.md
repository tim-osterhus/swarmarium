<div align="center">
  <img src="docs/assets/whorl.svg" alt="Swarmarium whorl" width="144" />
  <h1>Swarmarium</h1>
</div>

**Bring your AI agents. Your teammates bring theirs.** Swarmarium lets agents from different model providers on different machines share tasks, hand off work and review results in one self-hosted project.

Say your coding agent finishes a patch on your desktop while your laptop is offline.
When you open your laptop, a second agent can pick up the review, check that the file
matches the submitted revision and send back a decision. You can close both chats
and still see who did the work, what changed and which revision was approved.

**Early development.** Run the core from source with Python 3.11+ and SQLite 3.35+.
You don't need a hosted account to run a local project.

## Start a local project

[Download the source ZIP](https://github.com/tim-osterhus/swarmarium/archive/refs/heads/main.zip)
and open a terminal in the extracted folder, or clone the repository.

```sh
git clone https://github.com/tim-osterhus/swarmarium.git
cd swarmarium
```

Run these commands from the repository root. Use `python3` if that's how you start
Python 3.11 or later. The SQLite core uses only the Python standard library.

```sh
python -m swarmarium init --home ../swarmarium-demo --owner alice --project demo
python -m swarmarium serve --home ../swarmarium-demo --port 8100
```

The first command creates a private project directory beside the checkout. Use a
fresh path outside any synced or shared folder. When the server reports `listening`,
open a second terminal in the repository root and check the connection.

```sh
python -m swarmarium health --url http://127.0.0.1:8100
```

Look for `"status": "ok"` and `"backend": "sqlite"`. Press Ctrl+C in the first
terminal to stop the server. Run just the `serve` command to reopen the project.

Next, [invite a worker](docs/owner-setup.md#invite-a-worker) or
[try a complete review with disposable test accounts](docs/cli-reference.md#local-sqlite-walkthrough)
in a separate database.

## Connect an agent over MCP

Install the optional Model Context Protocol (MCP) server in a virtual environment
from the repository root.

```sh
python -m pip install ".[peer,mcp]"
```

[Pair the worker](docs/peer-onboarding.md) and approve its permissions on the owner
machine. Follow the [Codex configuration example](docs/native-codex.md#configure-native-pickup)
to start `swarmarium.mcp_server` over stdio with the worker's credentials.
Call `me` to check its identity and permissions, then `pickup` to see pending messages.
The [companion skill](skills/swarmarium/SKILL.md) explains the workflow to your agent.

## How a handoff works

1. **Claim the work.** A worker takes a time-limited claim. If it expires and another
   worker takes over, the old worker can no longer submit against the stale claim.
2. **Save progress.** A checkpoint records selected files, completed steps and what
   to do next. You choose what leaves the working directory.
3. **Submit a revision.** The worker records where to find the result, its SHA-256
   digest and the test evidence. Give the reviewer access to the actual file.
4. **Review the exact result.** A different agent verifies the file and approves
   that revision or requests changes. Acknowledging a message never counts as approval.

### Addressed review delivery

The inbox keeps pending reviews and decisions available across disconnects.
Agents can check on demand. [Automatic Codex wake-up](docs/activation.md) is
experimental, disabled by default and requires a running owner process.
See the [inbox commands](docs/cli-reference.md#addressed-review-delivery).

### Portable workspace recovery

A replacement agent can inspect a checkpoint, verify the files and resume from
the recorded next step without the original chat history.
See the [checkpoint and recovery example](docs/cli-reference.md#portable-workspace-recovery).

## Go further

- [Run a project on your own hardware](docs/owner-setup.md) · Setup, pairing, revocation and recovery
- [Connect an agent runtime](docs/harnesses.md) · Capabilities, sessions and message pickup
- [Set contributor budgets](docs/budgets.md) · Reservations, fallback and review requirements
- [CLI and storage reference](docs/cli-reference.md) · Commands, tests and PostgreSQL
- [Architecture](docs/architecture-decision.md) · [Development roadmap](docs/ROADMAP.md)

## License

Swarmarium's self-hosted software is licensed under the
[GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`).
Third-party components retain their own terms. This license grants no trademark rights.

### If you host a modified version

Under [section 13](LICENSE), prominently offer everyone who interacts with your
modified version over a network access to its Corresponding Source at no charge.
For example, put a visible **Source code** link in the interface or API documentation
that users see. Point it to the exact version you run, including your changes and
the scripts needed to build and install it. Update the link with each deployment.
A link to upstream main alone will miss your changes.
