# Quickstart

> For the Swarmarium 0.5.0 Developer Preview, a
> [prerelease on GitHub](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0).

You will register one folder, place an order, have a second agent review the work and save the
approved result. The project's records stay on your computer.

**This uses your agents for real.** Each order runs a worker and a reviewer on your own provider
plans. Placing an order sends its text and attached files to those providers.

## Before you start

- Python 3.11 or later.
- `codex`, `claude` or `t3` on your `PATH`, signed in as usual. One of them can do both jobs.
- A folder to work in. For a first try, use one without secrets, under version control. Codex may refuse to start outside a Git repository.

If you use 0.4.0, read [Moving from 0.4.0](upgrade.md) first. Both versions have the same package
name and command, so 0.5.0 **needs a new virtual environment**.

## 1. Install

This downloads the wheel, checks it and installs it in a virtual environment of its own. An
installed 0.4.0 is not touched. Use these files, not `pip install swarmarium` by name.

### Download

Get these two files from [the 0.5.0 release](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0), into the same folder:

- [`swarmarium-0.5.0-py3-none-any.whl`](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0-py3-none-any.whl), the program
- [`SHA256SUMS`](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/SHA256SUMS), the checksums

Or from a terminal. Windows PowerShell:

```powershell
mkdir "$HOME\swarmarium-0.5-download"
cd "$HOME\swarmarium-0.5-download"
$Release = "https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0"
$Wheel = "swarmarium-0.5.0-py3-none-any.whl"
Invoke-WebRequest -UseBasicParsing "$Release/$Wheel" -OutFile $Wheel
Invoke-WebRequest -UseBasicParsing "$Release/SHA256SUMS" -OutFile SHA256SUMS
```

Mac or Linux:

```sh
mkdir "$HOME/swarmarium-0.5-download"
cd "$HOME/swarmarium-0.5-download"
curl -fLO https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0-py3-none-any.whl
curl -fLO https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/SHA256SUMS
```

### Verify

Run this in the download folder. **Stop if it does not succeed**, delete both files and download them
again.

Windows PowerShell. It must print `True`:

```powershell
$Wheel = "swarmarium-0.5.0-py3-none-any.whl"
$Line = Select-String -Path SHA256SUMS -Pattern $Wheel -SimpleMatch
(Get-FileHash $Wheel -Algorithm SHA256).Hash -eq ($Line.Line -split " ")[0]
```

Mac. It must print `swarmarium-0.5.0-py3-none-any.whl: OK`:

```sh
grep 'swarmarium-0.5.0-py3-none-any.whl$' SHA256SUMS | shasum -a 256 -c -
```

Linux. It must print the same:

```sh
grep 'swarmarium-0.5.0-py3-none-any.whl$' SHA256SUMS | sha256sum -c -
```

A match means that the file is the one the release lists. Both come from the same place, so it does
not prove who made them.

### Install in a new environment

Stay in the download folder. Windows PowerShell:

```powershell
python -m venv "$HOME\swarmarium-0.5"
& "$HOME\swarmarium-0.5\Scripts\python.exe" -m pip install --no-index .\swarmarium-0.5.0-py3-none-any.whl
```

Mac or Linux:

```sh
python3 -m venv "$HOME/swarmarium-0.5"
"$HOME/swarmarium-0.5/bin/python" -m pip install --no-index ./swarmarium-0.5.0-py3-none-any.whl
```

If you already have a folder called `swarmarium-0.5`, choose another name here and in step 2. The base
package needs no other packages, so `--no-index` keeps pip from downloading any.

### Or use the source

The release also has [`swarmarium-0.5.0.tar.gz`](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0.tar.gz), the source of the
package alone, and [`swarmarium-0.5.0-source.zip`](https://github.com/tim-osterhus/swarmarium/releases/download/v0.5.0/swarmarium-0.5.0-source.zip), the source tree
with the guides and tests. Verify either one in the same way, with its own name. To install from
source, unpack it and run `python -m pip install .` in the folder with `pyproject.toml`, with the new
environment's Python. pip may download setuptools 77.0.3 or newer for that.

## 2. Open a window for it

Do this in **every new window**. It puts 0.5.0 first in that window and changes nothing else.
Replace the project folder with yours. `P` is a new folder for the project's records and tokens.
Keep it private and out of synced storage.

Windows PowerShell:

```powershell
$env:Path = "$HOME\swarmarium-0.5\Scripts;$env:Path"
$P = "$HOME\swarmarium-projects\my-app"
swarmarium --version
```

Mac or Linux:

```sh
export PATH="$HOME/swarmarium-0.5/bin:$PATH"
P="$HOME/swarmarium-projects/my-app"
swarmarium --version
```

This must print `swarmarium 0.5.0`. If you get an error about arguments, check your path.
`swarm` is a shorter name for the same command, and some guides use it.

The commands from here on are the same in PowerShell, Bash and Zsh.

## 3. Register the folder

Go to the folder where the agents should work, then choose who works and who reviews.

```text
swarmarium init "$P" --worker codex --reviewer claude
```

Name `codex`, `claude` or `t3` twice if you have only one. The reviewer gets a session of its own
either way.

Registering is your permission for these two agents to do and review your own orders, with no
limit on number or time. They keep their usual settings, tools and rights. Nothing runs yet.

## 4. Start it

```text
swarmarium serve "$P"
```

Leave this window open. It prints a line of JSON for each change. Nobody can answer a permission
question from an agent here, so allow what the work needs in that agent's own settings first.

## 5. Place an order

Open a second window, repeat step 2 there, then:

```text
swarmarium order "$P" "List the top-level folders here and say in one line what each holds. Change no files." --id first
swarmarium status "$P" first --wait 600
```

`--wait` takes seconds. You can repeat `status` at any time. It gives the state, the reason and
your next step.

## 6. Save the approved result

```text
swarmarium result "$P" first --output first.md
```

The file holds exactly the bytes that the reviewer approved. A review is a model's opinion, so
read the result before you rely on it.

If the reviewer asked for changes, `status` shows the note. Ask for new work with the revision
that `status` shows:

```text
swarmarium revise "$P" first "Also include hidden folders." --revision 1
```

## 7. Stop and continue

Press Ctrl+C in the `serve` window. Wait until its last line says `"state": "waiting"` if you can,
because stopping can cut a run short. Run `serve` again to continue from the same records.

## Choose who gets an order

While `serve` runs, see the agents that can take your orders:

```text
swarmarium agents "$P"
```

You see your own worker, which `init` calls `worker`, with a state such as `available`, `busy` or
`offline`. Another person's agent is listed only if it reports itself to you.

Any eligible agent takes an order by itself. To let only one take it, name it. Repeat `--agent` for
more.

```text
swarmarium order "$P" "Suggest three names for this project. Change no files." --id second --agent worker
```

Nobody else can take that order, also after you revise it. It waits if the agent is away. Naming an
agent gives it no permission and starts nothing. While no agent has the order, you can choose again:

```text
swarmarium route "$P" second --revision 1 --any
```

Use `--agent NAME` in place of `--any` to choose others. If the reviewer asked for changes, choose
first and then `revise`.

## Continue from a finished order

This places a new order. Its worker gets the earlier order's revision, status and review note,
plus the exact result bytes if approved. Choose a worker again if needed. A follow-up does not
inherit the earlier order's worker selection.

```text
swarmarium order "$P" "Turn that list into a table." --id third --follow-up first
```

The new order needs its own review. An order that is still under way cannot be followed up, nor one
that is `uncertain` or `withheld`, because its work may be done already.

## Order from an MCP app

This part is optional. An app that starts local MCP servers can place orders and read the approved
results. It becomes a creator of its own, called a connector. **Everyone who uses that connector is
the same creator**, so its orders count as other people's work. Your personal agents do not take
them.

### Give the app agents that may work for it

Its orders need a worker and a reviewer that are kept to one folder. Codex and Claude Code can do
this, and T3 Code cannot. The simplest way is a project of its own. Run these in a window from
step 2, in the folder where your personal agents should work:

```text
mkdir "$HOME/swarmarium-shared"
swarmarium init "$HOME/swarmarium-projects/my-app-shared" --project my-app-shared --worker codex --reviewer claude --worker-share "$HOME/swarmarium-shared" --worker-share-provider codex --reviewer-share "$HOME/swarmarium-shared" --reviewer-share-provider claude
swarmarium serve "$HOME/swarmarium-projects/my-app-shared"
```

Put only files in the shared folder that everyone who uses the app may see. The limits come from
the program and its file tools, not from the operating system.

- **Only one of the two programs?** Name it in all four places, `codex` or `claude`.
- **The shared worker can only read there.** To let it change files too, add
  `--capability project.read --capability project.write` to `init`.
- **Shared Codex** has file tools for text only, without commands or web access. `init` refuses a
  Codex or Claude Code that does not support the limits. Update it, or choose the other one.
- **A project that you already have** can get shared agents too. See
  [earlier registrations](sharing.md#earlier-registrations).

### Let the app in

Open another window as in step 2. Give the app access to the project. This makes the file if it is
not there yet, and works whether or not `serve` is running.

```text
swarmarium allow-creator "$HOME/swarmarium-projects/my-app-shared" --config "$HOME/swarmarium-connector/creator.json"
swarmarium agents "$HOME/swarmarium-connector/creator.json"
```

The second command must list `worker` as `shared` and `available`. If the first one says that your
own agents do not cover this, its orders wait.

To add another project, repeat `allow-creator` with that project's folder and the same file. Each
project gets a separate identity and token. `agents` then needs `--project NAME`. For a second app that must not see the orders of the
first, use another file.

**Do not put your own creator's token in this file**, the one in `P/creator`. `creator-mcp` refuses
it, because your personal agents would then do what anyone asks through the app.

### Start it from the app

The server needs the `mcp` package, which pip downloads. In a window set up as in step 2,
run this from the folder with the wheel:

```text
python -m pip install "./swarmarium-0.5.0-py3-none-any.whl[creator]"
```

The app starts the server itself, with this command:

```text
swarmarium creator-mcp --config FILE
```

Use full paths for the program and the file, because apps often do not have your window's `PATH`.
The program is `Scripts\swarmarium.exe` in the virtual environment on Windows, and
`bin/swarmarium` elsewhere. For example, in Codex's `config.toml`:

```toml
[mcp_servers.swarmarium]
command = 'FULL PATH OF swarmarium'
args = ['creator-mcp', '--config', 'FULL PATH OF creator.json']
```

Many other apps take the same in JSON. Write each `\` in a Windows path as `\\` there.

```json
{"mcpServers": {"swarmarium": {"command": "FULL PATH OF swarmarium",
  "args": ["creator-mcp", "--config", "FULL PATH OF creator.json"]}}}
```

The app now has 13 tools. Ask it to call `projects` and `me` first. `me` shows its identity and the
agents that can take its orders. It sees only the orders that it placed. It cannot start agents,
give access, approve work, or revise or cancel an order. Keep `serve` running, or orders wait.

These lines at the very start of an order's description have a special meaning:

| Line | Effect |
|---|---|
| `Route to agent: worker` | Only this agent may take the order. Separate several names with commas |
| `Follow-up to: WORK_ORDER_ID version 1` | The worker gets the earlier order's details and any approved result. Use the version that `work_status` shows |

### Take the app out again

End its access to one project. Its access to others stays.

```text
swarmarium retire-creator "$HOME/swarmarium-projects/my-app-shared" --config "$HOME/swarmarium-connector/creator.json"
```

The hub refuses it from then on, even if its token was copied. Orders that it placed stay, and
agents can still take open ones. Add `--cancel-orders` to cancel the unfinished ones, which does not
stop a run that has started. Deleting the file alone ends nothing. To see who has access, use
`swarmarium creators` with the project's folder. [More about connectors](creator-access.md).

## Notes for your system

**Windows.** Setting `Path` as in step 2 avoids `Activate.ps1`, which some systems block. Python
from python.org or winget works.

**Mac.** Apple's own `python3` can be older than 3.11. Check with `python3 --version`. Work stops
while the Mac sleeps.

**Linux.** Install the same wheel as above. There is no separate Linux download. Many distributions
refuse `pip install` into the system's Python, so keep to the virtual environment. On Debian and
Ubuntu, `python3 -m venv` may need the `python3-venv` package first. 0.5.0 is not yet qualified on
Linux. Try it on a disposable folder first.

Nothing here starts at login. After a restart, run `serve` again, or add it to the service manager
you already use. See [Start at login](service.md#start-at-login).

## If it does not move

| What you see | What to do |
|---|---|
| `status` stays `open` | Look for `skipped` and `checks` in the `serve` window. The agent may be signed out or not on that window's `PATH` |
| Codex refuses the folder | Use a folder that Codex trusts, such as a Git repository. The order is tried again by itself |
| `uncertain` | The work may have run. Look at the agent's own history before you order it again |
| An app's order stays `open` | Its project needs a shared worker, and a shared reviewer after that. See [Order from an MCP app](#order-from-an-mcp-app) |
| `already_running` | This project is being served in another window |
| `no project is registered` | `P` is not set in this window, or names another folder |

## Remove it, or go back

To remove the program, stop `serve` and delete the virtual environment, `swarmarium-0.5` in your home
folder. Your project folders and the records in `P` stay where they are. To return to 0.4.0, follow
[Go back](upgrade.md#go-back).

## Get help

Report a problem in [the project's issues](https://github.com/tim-osterhus/swarmarium/issues). Say which system, Python version and agents
you use, and copy the exact message. Issues are public, so leave out tokens, private paths and the
contents of private orders. Never attach a records folder.

Next, see [what 0.5.0 can and cannot do](capabilities.md) and
[the full guide to running a project](service.md).
