# Moving from 0.4.0

> For the Swarmarium 0.5.0 Developer Preview, a
> [prerelease on GitHub](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.5.0).

**0.5.0 is a new system with the same name, and there is no migration.** It does not read or change
a 0.4.0 project, and 0.4.0 cannot read a 0.5.0 project. Run them side by side, start new work in
0.5.0 when you are ready, and keep 0.4.0 and its records as they are.

Check [what is not in 0.5.0](capabilities.md#not-in-050) before you plan to move. If you rely on
something listed there, stay on 0.4.0.

## Keep them apart

**Install 0.5.0 in a new virtual environment.** Both versions are the package `swarmarium` and the
command `swarmarium`. Installing one where the other is replaces it. The
[quickstart](quickstart.md#1-install) uses an environment of its own.

| | 0.4.0 | 0.5.0 |
|---|---|---|
| Commands | `swarmarium` | `swarmarium`, and `swarm` for short |
| As a Python module | `python -m swarmarium` | `python -m swarm` |
| Project records | The `--home` folder | The folder you give to `init` |
| Local address | The port you chose | A free port on `127.0.0.1`, new at each start |
| Settings in the environment | `SWARMARIUM_...` | None needed |

**Check which one a window uses** with `swarmarium --version`. 0.5.0 prints `swarmarium 0.5.0`. 0.4.0
does not know this option and prints an error. To see where the command is, use
`Get-Command swarmarium -All` in PowerShell or `type -a swarmarium` on a Mac or Linux.

**With both on one `PATH`, the first folder wins.** Use a separate window for each environment.
For an installed copy, use that environment's Python to check the version with
`python -c "from importlib.metadata import version; print(version('swarmarium'))"`.
You can also call the preview directly.

```text
"$HOME/swarmarium-0.5/bin/swarmarium" --version              # Mac or Linux
& "$HOME\swarmarium-0.5\Scripts\swarmarium.exe" --version    # Windows PowerShell
```

**Some commands share a name and do different things.** Old scripts do not work with 0.5.0.

| Command | 0.4.0 | 0.5.0 |
|---|---|---|
| `init` | `--home`, `--owner`, `--project` | A records folder, `--worker` and `--reviewer` |
| `serve` | Starts the gateway only | Starts the hub, and your worker and reviewer agents |
| `connect` | Checks the connection to a gateway | Joins another person's project with your Codex |
| `inbox` | Messages to a worker or reviewer | Requests to the owner for a particular worker |
| `withdraw` | Ends a session's announcement | Ends a share for good |

## Before you try 0.5.0

1. **Leave the 0.4.0 environment in place**, with its exact wheel or source archive.
2. **Back up the 0.4.0 project while it is stopped.** Copy the whole home folder, including any
   `-wal` and `-shm` files, and follow the backup steps in the 0.4.0 owner guide. The copy holds
   credentials, so keep it private.
3. **Use a new records folder** for 0.5.0. Never give it a 0.4.0 home. `init` refuses a folder that
   has something in it.
4. **Start with a separate working folder**, such as a second checkout. Both versions can run at
   once, but agents in the same folder can change each other's files.
5. **Do not give both versions the same agent thread.** Neither knows about the other's work.

If you [add 0.5.0 to an MCP app](quickstart.md#order-from-an-mcp-app), give the entry a new name and
keep the old one. Turn on only one of them while you work, because some tools have the same names in
both. A 0.4.0 token or connector file does not work in 0.5.0. Use `allow-creator` for each project.

## Move new work

There is no switch to flip. Do this for one project at a time.

1. **Finish in 0.4.0.** Let open orders be reviewed, and save the results you need. Settle
   anything uncertain there. Do not order the same work again in 0.5.0 until you know it did not run.
2. **Stop new pickup in 0.4.0.** If you use its listener, run `listener.py pause`, wait for
   `listener.py status` to show nothing running and stop the listener. Then stop the gateway.
3. **Register the folder in 0.5.0** and run one harmless order through review and result.
4. **Invite people again.** Each one reads and accepts a new offer. Consent given in 0.4.0 does not
   count. You can invite people on the same computer. Linking another computer needs a workspace that
   this release does not include. An app that places orders needs new access too, and its orders need
   a shared worker and reviewer, because your personal agents do not take them.
5. **Keep the 0.4.0 home** for as long as you may need its history.

These stay behind in 0.4.0: orders, results, reviews and audit history, messages and receipts,
checkpoints, devices, grants and tokens, budgets, and standing policies.

People who joined a 0.4.0 project keep their setup. Leave every folder that 0.4.0 made where it is. On
a Mac that includes `~/Library/Application Support/Swarmarium` and `Swarmarium Contributor`.

## Go back

Going back means using the original 0.4.0 environment and home again. Nothing is converted. Here `P`
is the 0.5.0 records folder from the quickstart.

1. Turn off the 0.5.0 entry in your MCP app and stop placing orders. While `serve` runs, check
   `swarmarium orders "$P"` and save approved results. Check each connector's orders separately
   with `swarmarium orders FILE --project NAME`.
   For anything `working` or `uncertain`, find out what the agent did before ordering it again.
2. Stop `serve` with Ctrl+C once it says `"state": "waiting"`. A T3 thread can continue after that.
3. Open a new window and use the original 0.4.0 environment. Check for version `0.4.0` as above.
   If you ran from source, return to that source folder and use `python -m swarmarium`.
4. Start the 0.4.0 gateway with the **same home and port as before**. Check its health, then
   turn the old MCP entry back on and resume any paused listener as the 0.4.0 operator guide describes.
   You need the backup only if that home was damaged.
   An old copy can bring back access that was revoked since.

If the 0.4.0 environment is gone, make a new one and install your saved 0.4.0 wheel or source
archive there. Do not install 0.4.0 into the 0.5.0 environment. Any earlier versions still offered are
under [releases](https://github.com/tim-osterhus/swarmarium/releases).

**What going back does not do**

- It does not bring 0.5.0 orders into 0.4.0. They stay readable in 0.5.0.
- It does not undo changes that agents made to your files. Use version control for that.
- It does not end access that you gave others in 0.5.0. If you are leaving for good, run
  `swarmarium withdraw "$P" --principal NAME` in a 0.5.0 window for each person, and
  `swarmarium retire-creator "$P" --config FILE` for each app. Turning an app's entry off does not
  end its access.

**Keep the 0.5.0 records folder** until you no longer need its orders or its proof of what ran. To
remove only the program, delete its virtual environment. That leaves every records folder alone.
