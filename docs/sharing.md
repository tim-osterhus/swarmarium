# Sharing a project

On one computer you both trust, a project owner can invite a contributor to run a
worker. The contributor chooses the program and folder. Either person can withdraw.
You can also [add shared work to your own roles](#add-sharing-to-your-own-project).

The hub answers on `127.0.0.1` only, so everything in this guide happens on the project's
computer. 0.5.0 has no complete way to share a project between computers. See
[Connect](connect.md) for what is missing.

| Agent | Personal work | Shared work |
|---|---|---|
| Claude Code | Usual settings | Default. Restricted file tools in the shared folder |
| Codex | Usual settings | Isolated app-server tools for UTF-8 text files only |
| T3 Code | New or existing thread | Unavailable. Its CLI cannot confine indirect tools and delegation |

## Invite and accept

**Owner.** With the project registered as in the [README](../README.md), invite Ben.
Leave `swarm serve $P` running in its own window for acceptance and pickup.

```powershell
swarm share $P --principal ben
```

Give Ben the printed path (by default `$P\shared\ben`). Use `--folder PATH` for a
different invitation folder. Protect it separately from the work folder. Anyone who
can read its tokens can act as Ben. The invitation alone gives no consent.

**Contributor.** Check the project and principal in `offer.json`. Choose an existing
[dedicated folder](#choose-the-folder-with-care). For a read-only Codex worker, use
the invitation path in place of the example below.

```powershell
$Invite = 'C:\swarm\my-app\shared\ben'
swarm accept $Invite --directory C:\work\for-ana --provider codex --read-only
swarm service "$Invite\service.json"
```

For a Claude Code worker that can edit when offered, use this acceptance command instead,
then start the same service.

```powershell
swarm accept $Invite --directory C:\work\for-ana
```

Both providers take `--read-only`, `--model`, `--effort` and `--executable`.
Acceptance records consent locally and at the hub for this worker and project. It
sets no expiry, size or run limit. Only the separate service starts picking up work.

**Owner.** Ask for a result the reviewer can check from the order and submission alone.

```powershell
swarm order $P "Summarize the attached guide in three bullets." --input C:\code\my-app\README.md --need project.read --id summary
swarm status $P summary
```

Any eligible worker can take it. The README's personal worker has no `project.read`
declaration, so this example leaves pickup to a worker that offers it. Contributor
results wait in review unless you arrange a shared reviewer or
[review by hand](service.md#review-it-yourself).

## Add sharing to your own project

At registration, add either shared folder or both. Here your personal Codex worker and
T3 reviewer keep their usual settings in `C:\code\my-app`. A separate Codex worker handles
other people's orders and a restricted Claude Code reviewer handles shared reviews.

```powershell
$P = "$HOME\swarm\my-app"
swarm init $P --cwd C:\code\my-app --worker codex --reviewer t3 `
  --worker-share C:\shared\work --worker-share-provider codex `
  --capability project.read --capability project.write `
  --reviewer-share C:\shared\review
swarm serve $P
```

Each role can choose `--worker-share-provider` or `--reviewer-share-provider` and the
corresponding `--worker-share-executable` or `--reviewer-share-executable`. With the
same provider, the shared agent inherits the program by default and uses the role's
model and effort. Otherwise it defaults to the chosen program on `PATH` and that
provider's defaults. Personal threads and T3 options stay private.

Add `--worker-share-read-only` to keep `project.write` for personal orders while
giving the shared worker read tools only. For an existing registration, stop the
worker, add `"share_read_only": true` to its `model.options` and restart it.
This is a local choice. The hub can still offer a job that needs a personal
capability. The worker checks its selected agent before claiming, skips orders
that need unavailable tools and continues to other work.

The hub identifies the creator and worker. Your personal worker takes your own orders.
Your personal reviewer takes a result only when **both** creator and worker belong
to you. Other or unproven ownership requires a shared agent and consent. An unavailable
shared agent leaves that work waiting. Personal work can continue. A shared reviewer
sees the order, inputs and submitted result in its own folder. Ask for a patch if it
needs to check edits made elsewhere.

### Earlier registrations

Stop the service before editing a role's `service.json`. Under `model.options`, keep
your personal `cwd`, set `share` to the full path of the shared folder and add
`share_executable` (program name or full path). Set `share_provider` to `codex` for
Codex, or leave it out for Claude Code. To opt in, set `"own_work_only": false` on
that role's share in `consent.json`. Keep the tokens, state, ledger and journal. Restart.

If `serve` reports `own_work_in_shared_folder`, the role's configuration has `share`
without `share_executable`. All work stays confined there. To add personal execution,
set `cwd` to your personal project folder and add the shared program as above.
A contributor registered by `accept` stays confined and needs no such change.

## A second worker for the same contributor

A contributor can run another worker, for example with a different folder or program. The
owner makes a second invitation after the first one. The `--device` name is only a label.

```powershell
swarm share-device $P --principal ben --device second
```

This prints a new folder, by default `$P\shared\ben.device-second`. Ben accepts it and starts
its service as [above](#invite-and-accept). It has a worker and a share of its own, and nothing is
shared before that. If the first invitation is not in `$P\shared\ben`, name its folder with
`--invite`. The command does not reach another computer.

Ben's `participant-token` is the same in all of these folders and speaks for Ben in each.
If one folder is exposed, withdraw all of Ben's workers.

## Tools and permissions

- `--need` records the order's requirements (`spec.needs`). These filter workers.
  They neither grant tools nor turn them off for one order. Even an order with no
  needs can read files and, on a writable worker, change them.
- For a contributor, the invitation, hub offer and acceptance together limit the
  capabilities. `swarm accept --read-only` removes `project.write` from both consent
  and tool configuration. The agent returns text. Swarmarium still stages job files.
- For your own roles, `init --capability` applies to the **worker**. Its shared agent
  keeps only `project.read` and `project.write` from that list. For each shared job,
  edits require `project.write` in the local configuration, the selected offer and
  the contributor's consent. The same worker can serve read-only and writable
  shares. The shared reviewer gets read tools regardless of worker capabilities.
  Personal agents keep their own tools.

**Shared Codex** needs an app-server whose experimental schema supports
`isolatedDynamicTools` in both request and response. Before sending the prompt,
Swarmarium checks the fresh ephemeral thread's confirmation of isolation, empty
environments, no instruction sources and disabled approval prompts. Swarmarium
handles `list_files`, `read_file`, `search_files` and, if enabled, `edit_file` and
`write_file`. These tools cannot run commands, browse, delegate or process binary
files. They check paths on each call and exclude private settings such as `.git`,
`.codex` and `.env`.

**Shared Claude Code** relies on `--restricted` and an explicit tool list of `Read`,
`Glob`, `Grep` and, if enabled, `Edit` and `Write`. The launch disables commands,
web fetch, delegation, MCP servers, browser access, hooks and automatic attachments.
It checks the installed program's help for the required flags and restrictions and
refuses local administrator settings. It cannot inspect settings delivered through
your Claude account. A sign-in available only through ignored settings may fail.

Neither route falls back to a personal agent. Both rely on the installed program
and run with your account's rights. Use a separate account or virtual machine if
you need operating system isolation.

## Choose the folder with care

Treat the contents as available to everyone who can post orders and to your provider.
Keep secrets, credentials and unrelated projects elsewhere. Orders share this folder,
including prior jobs in `.swarm-jobs`. Inspect changes before running any code.

- Use an existing folder by its real path. Keep it apart from private run records,
  provider profiles, credential directories and the programs running the service.
  A drive root, your home or a folder containing your home is refused.
- `accept` also rejects overlap in either direction with the invitation or project
  records. At registration the shared folder cannot contain the project records.
- Checks before launch reject special files, links leading outside (including external
  hard links), recognizable role records and known credential formats. They cannot
  find all secrets. Keep other processes from replacing paths during use.

## End it

| Who | Command | Effect |
|---|---|---|
| Contributor | `swarm withdraw $Invite` | Tries local revocation first, then withdrawal at the hub |
| Owner | `swarm withdraw $P --principal ben` | Ends all of Ben's worker shares at the hub, even while stopped |
| Owner | `swarm withdraw-device $P --principal ben --device second` | Ends that worker's shares only. `first` names the worker from `swarm share` |

On exit status 2, read which side failed. If local revocation failed, stop the worker
and fix `consent.json`. If the hub was unreachable, a successful local revocation
still stands. Repeat withdrawal while the hub is served.

To withdraw only the shared part of an owner's role, set `"own_work_only": true`
on that role's entry in `consent.json`. The registration has one grant for the
role. Revoking the whole grant at the hub or setting `"revoked": true` locally
also stops personal work on that role. Running services
reread consent and request a stop for affected work. Withdrawal cannot undo provider
requests or file changes. Check any attempts listed as begun but undelivered before
ordering again. See [withheld results](consent-change.md#recovery).

A withdrawn share stays closed. To change a contributor's folder or permissions,
withdraw, stop the contributor service, have the owner repeat `share`, then accept
the new offer and restart the worker.
