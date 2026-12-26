# Swarmarium

Swarmarium gives orders to coding agents you already use. One agent does the work, a separate one reviews it, and you get back the exact bytes that were approved. A hub on your machine records every order.

It works with your own projects and your installed Codex, Claude Code or T3 Code. It is a small Python 3.11+ package, and the base package has no third-party dependencies.

> **Version 0.5.0 is a Developer Preview distributed as a [GitHub prerelease](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0).** It is a new system that does not open or migrate 0.4.0 projects. Install it in a new virtual environment and keep its records separate.

[Full documentation](https://docs.swarmarium.com/) · [Quickstart](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/docs/quickstart.md) · [Upgrading from 0.4.0](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/docs/upgrade.md) · [Capabilities and limits](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/docs/capabilities.md)

## Preview scope

- Most testing has been on Windows. macOS and Linux have had less testing, and no platform is claimed as qualified.
- The hub listens on `127.0.0.1` and stores its records in SQLite. This release has no hosted service, public gateway or remote setup.
- There is no dashboard, push notifications, worker or reviewer MCP, checkpoints, agent messaging, standing policies or budget ledger.

## Install

You need Python 3.11 or later. The first order below uses both `codex` and `claude`, so both must be on your `PATH` and signed in as usual.

Swarmarium 0.5.0 is not distributed through a package registry. Download these two files from the GitHub release into the same folder:

- [swarmarium-0.5.0-py3-none-any.whl](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0-py3-none-any.whl)
- [SHA256SUMS](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/SHA256SUMS)

Open a terminal in that folder and verify the wheel before you install it.

### Windows (PowerShell)

Check the hash. The last line must print `True`. If it does not, stop and do not install.

```powershell
$wheel = "swarmarium-0.5.0-py3-none-any.whl"
$expected = ((Select-String -Path .\SHA256SUMS -SimpleMatch $wheel).Line -split '\s+')[0]
(Get-FileHash ".\$wheel" -Algorithm SHA256).Hash -eq $expected
```

Install the verified wheel.

```powershell
python -m venv "$HOME\swarmarium-0.5"
& "$HOME\swarmarium-0.5\Scripts\python.exe" -m pip install --no-index .\swarmarium-0.5.0-py3-none-any.whl
$env:Path = "$HOME\swarmarium-0.5\Scripts;$env:Path"
swarmarium --version
```

### macOS or Linux

Check the hash. The command must report `OK`. If it does not, stop and do not install.

```sh
# macOS
grep 'swarmarium-0.5.0-py3-none-any.whl' SHA256SUMS | shasum -a 256 -c -

# Linux
grep 'swarmarium-0.5.0-py3-none-any.whl' SHA256SUMS | sha256sum -c -
```

Install the verified wheel.

```sh
python3 -m venv "$HOME/swarmarium-0.5"
"$HOME/swarmarium-0.5/bin/python" -m pip install --no-index ./swarmarium-0.5.0-py3-none-any.whl
export PATH="$HOME/swarmarium-0.5/bin:$PATH"
swarmarium --version
```

Expect `swarmarium 0.5.0`. The `PATH` change applies only to the current terminal window, so repeat it in each new one. `swarm` is a shorter name for the same command, and the guides use it.

## Place your first order

### 1. Register your project

`$P` is a new folder for the project's records and tokens. Keep it private. `--cwd` is the existing folder where your agents work, so replace the example path with your own. Use a Git repository for Codex.

**Windows**

```powershell
$P = "$HOME\swarm-0.5\my-app"
swarmarium init $P --cwd "$HOME\code\my-app" --worker codex --reviewer claude
```

**macOS or Linux**

```sh
P="$HOME/swarm-0.5/my-app"
swarmarium init "$P" --cwd "$HOME/code/my-app" --worker codex --reviewer claude
```

This gives these two agents permission to do and review your own orders. They run with their own settings and your rights, and both use your providers' plans. Registration starts no work.

### 2. Start the project

Leave this running in its own window. Ctrl+C stops it.

```sh
swarmarium serve "$P"
```

### 3. Order, wait and save

Open a second window and make the command and `$P` available there.

**Windows**

```powershell
$env:Path = "$HOME\swarmarium-0.5\Scripts;$env:Path"
$P = "$HOME\swarm-0.5\my-app"
```

**macOS or Linux**

```sh
export PATH="$HOME/swarmarium-0.5/bin:$PATH"
P="$HOME/swarm-0.5/my-app"
```

Run the following commands in either shell.

```sh
swarmarium order "$P" "Read this project without changing any files. Return a short Markdown summary of what it does and how it is organized." --id overview
swarmarium status "$P" overview --wait 600
swarmarium result "$P" overview --output overview.md
```

`--wait` takes seconds. Run `result` once the order is approved. Until then, `status` says why the order stands where it does and what to do next.

## Commands

`ROOT` is the project's records folder, `$P` above.

| Command | What it does |
|---|---|
| `swarmarium order ROOT "..."` | Place an order. `--input FILE` attaches a file, `--acceptance "..."` says what a good result must meet and `--agent NAME` chooses a worker |
| `swarmarium orders ROOT` | List your orders |
| `swarmarium status ROOT ID` | Show the state, the reviewer's note and your next step |
| `swarmarium result ROOT ID --output FILE` | Save the approved bytes |
| `swarmarium revise ROOT ID "..." --revision N` | Ask for new work, for example after the reviewer asked for changes |
| `swarmarium cancel ROOT ID` | Cancel an order that is not approved yet |
| `swarmarium agents ROOT` | Show which workers can take your orders |

You can attach images, archives or any other file, and ask for a file back if your agents have the tools to handle it.

## What to rely on

- **An uncertain attempt is never resent automatically.** After a crash, Swarmarium retries only work it can prove was never sent. Otherwise the order waits until its answer is found or you decide.
- **An approval covers the result's exact bytes.** Changes the worker made in your project folder are already there, whatever the verdict.
- **Your own agents are not confined.** They can do what you let them do in any other session. To limit them, use their own settings.
- **Other people's work needs confinement.** An agent takes it only if its harness holds it to the job. No setting waives that.
- **A review is a model's opinion.** Read a result before you rely on it.
- **Your providers see the orders**, their inputs and the results. Files on disk are not encrypted.

## Order from a local MCP app

The optional `creator` extra lets a local MCP app place orders and read approved results. It needs the third-party `mcp` package, which the base install does not include. With the extra installed, allow the connector for your project.

```sh
swarmarium allow-creator ROOT --config FILE
```

Set this command as the app’s local server.

```sh
swarmarium creator-mcp --config FILE
```

Everyone using the connector shares its identity. Its orders need a worker and reviewer set up for other people's work, which T3 Code cannot do. Codex's file tools handle only UTF-8 text for this work. Hosted MCP clients are not qualified.

See the MCP section of the [quickstart](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/docs/quickstart.md) for setup and removal.

## Use 0.5.0 alongside 0.4.0

Both versions use the package name and command `swarmarium`, so they need separate virtual environments. Before trying 0.5.0, stop 0.4.0 and back up its home. Use a separate working folder, records folder and agent sessions for 0.5.0.

## Roll back to 0.4.0

1. Check outstanding work with `swarmarium orders ROOT`.
2. Save approved results and resolve uncertain attempts.
3. Stop `serve`.
4. Open a new terminal and use your original 0.4.0 environment and home.

Orders stay with the version that created them. Going back does not undo file changes or revoke access. Keep the 0.5.0 environment and records together so you can still read them. See the [upgrade guide](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/docs/upgrade.md) for details.

## Source

The [full source ZIP](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0-source.zip) includes the public guides and tests. The wheel and sdist omit them.

To install from source, run your new environment's Python with `-m pip install .` at the root of the unpacked source. The build needs setuptools 77.0.3 or newer, which pip may download. For test prerequisites, see [CONTRIBUTING.md](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/CONTRIBUTING.md).

## License

Swarmarium's self-hosted software is licensed under the GNU Affero General Public License, version 3 only (`AGPL-3.0-only`). The full text is in [LICENSE](https://github.com/tim-osterhus/swarmarium/blob/v0.5.0/LICENSE), which comes with every wheel and source archive. See its section 13 for the Corresponding Source offer that applies to a modified version used over a network.

The license grants no trademark rights. The optional `mcp` package and the agents you use are separate programs with their own terms.
