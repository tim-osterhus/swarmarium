# Working for a project on another computer

**You cannot use this with 0.5.0 alone.** `swarm connect` is only the contributor's side. It needs
a compatible project gateway behind Cloudflare Access, run by the project's owner. This release
includes neither that gateway nor instructions to build one, there is no hosted service, and the
format between the two can change. The command is in the package, so this page says what it does.

- To share a project on one computer, use [`swarm share` and `swarm accept`](sharing.md).
- Do not expose the hub's port to a network or put a proxy in front of it. It has no TLS and is
  made for `127.0.0.1` only. See [Loopback transport](loopback.md).

## If an owner gave you an address

You need Python 3.11 or later with this package, `cloudflared` for the sign-in, and Codex, already
signed in. No other agent works here. Use Windows on x64 or a Mac with Apple silicon.
Choose a [folder for this project alone](sharing.md#choose-the-folder-with-care), without secrets.

```powershell
swarm connect https://project.example --directory C:\work\for-ana --read-only
swarm connect https://project.example --agree
swarm connect https://project.example --start
```

1. The first command signs you in and shows who invites you to what, and what you chose. In a
   terminal it also asks you to agree. Without `--read-only`, Codex can edit files in the folder if
   the invitation allows it.
2. `--agree` takes exactly what you last reviewed and registers this computer. Skip it if you
   agreed in the first step. It starts nothing.
3. `--start` takes the project's orders, on your Codex account and without a limit on their number.
   Ctrl+C stops it. `--background` does the same without a window, until you stop it or the
   computer restarts. On Windows it can also end with the app that you started it from.

| Command, after `swarm connect ORIGIN` | What it does |
|---|---|
| `--status` | Show what you agreed to, whether the worker runs and its last report |
| `--stop` | Stop it. What you agreed to stays |
| `--withdraw` | End your consent on this computer first, then at the project. Repeat it if the project could not be reached |

Stopping cuts short a run in progress, and its order is not sent to Codex again. Stop while the
service waits to avoid that.

**The choices are fixed once you agree:** the folder, access, Codex program and profile, model and
effort. To change one, withdraw and ask for a new invitation. `swarm connect --help` lists the
options, such as `--codex-home` for another Codex profile and `--state` for another records folder.

## Records

They are in `%LOCALAPPDATA%\swarm\connect` on Windows and
`~/Library/Application Support/swarm/connect` on a Mac. They hold this computer's tokens, so do not
copy or share them.

[Tools and permissions](sharing.md#tools-and-permissions) says what the agent can do in the folder,
and what that does not protect against.
