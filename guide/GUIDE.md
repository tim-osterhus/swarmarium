# Set up this computer for Swarmarium

The easy way: paste the request from the setup page into Codex on this computer. Or follow this guide yourself.

## What you need

- An Apple silicon Mac or a 64-bit x64 Windows PC.
- Codex, signed in with your own ChatGPT account.
- Python 3.11, 3.12, 3.13, 3.14 or 3.15, the standard 64-bit build. Start finds it. Free-threaded builds do not fit.
  Mac: `brew install python@3.14`. Windows: `winget install --id Python.Python.3.14`. Or https://www.python.org/downloads/
- cloudflared, which opens the browser sign-in.
  Mac: `brew install cloudflared`. Windows: `winget install --id Cloudflare.cloudflared`. Or Cloudflare's own download page.
- curl. Your system already includes it.

Start checks for these and tells you what is missing. It installs none of them.

## Set up

Extract the ZIP to any folder and open **Start.command** on a Mac or **Start.cmd** on Windows. Or open a terminal in that folder:

| Mac | Windows |
| --- | --- |
| `sh Start.command setup` | `.\Start.cmd setup` |

If your Mac does not open the file, use the terminal command.

1. **Installer verified.** Start checks its own files.
2. **Installed.** Offline, in a private folder on this computer. You can delete the download afterwards, or keep it to run Start again.
3. **Signed in.** Your browser opens. Use your usual sign-in.
4. **You agreed.** Start shows this computer, the project, what is allowed, the usage, what is shared and the end date. It asks once.
5. **Codex checked.** Start confirms that your Codex fits. No task runs and your Codex settings stay as they are.

When it says **Ready**, this computer is registered and available, and the setup page shows it.

**Usage is your choice.** Use only what your plan includes, or also allow credits you already have. Nothing is ever bought or topped up.
When Codex runs Start, it prints the facts first. After you decide, it runs one of these:

- `setup --agree included-only`
- `setup --agree existing-credits`

## What registration means

The project knows this computer and that its Codex fits. It receives the Codex version and one-way hashes of your sign-in and settings,
never the sign-in itself. No work runs and no task is accepted. Registration ends on the date shown.

## Check, pause or stop

Run Start with one of these words, for example `sh Start.command pause` or `.\Start.cmd pause`:

- `status` shows the registration.
- `pause` makes this computer unavailable. `resume` makes it available again.
- `withdraw` ends this registration for good.

`pause` and `withdraw` stop this computer first and also end any work you approved. If the workspace cannot be reached, run `status` later
and Start tells it then.

## Task offers

Work is always a separate offer that you approve on its own. Run Start with `work` to read it. Check the project, task, model, limits and end time.

- **Setup test**: one made-up text task, without files or tools. Type **ALLOW ONE** to agree.
- **Project work**: real tasks for one project until the end time. It runs only in a separate project environment that is already prepared on
  this computer. Start asks for that environment's settings file. Type **ALLOW PROJECT** to agree.

Enter declines. Keep the window open while you want to accept work. Every result is reviewed.

## If something goes wrong

- **Interrupted?** Run `setup` again. It continues where it stopped and never registers this computer twice.
- **Newer installer?** Extract it and run `setup`. Your registration and records are kept.
- **Damaged installation?** Get the latest kit from the workspace page and run `setup` from it. Do not open an older extracted kit. It can put its
  older version back in use. Keep the private folder with your registration and records.
- **Interrupted during work?** Run `work`. A task that may have started is never sent again. If its result is uncertain, ask the owner and do not repeat it.
- **Work approval ended?** `reset` clears the way for a new offer. Old records move to a folder named `previous`. Nothing is deleted.
- **Private folder is synced or inside a Git repository?** Add `--parent FOLDER` with a folder that stays on this computer, for example
  `sh Start.command setup --parent FOLDER`. Use the same one each time.
