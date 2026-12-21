# Native Codex CLI qualification

The opt-in adapter accepts Codex `SessionStart`, `UserPromptSubmit` and `SessionEnd` events. The pickup hint is developer context for an owner-started turn. A model-bound request containing the text establishes context delivery. A UI remark, recipient observation and acknowledgment each require their own evidence. [Codex hooks guide](https://learn.chatgpt.com/docs/hooks)

## Configure native pickup

Install the [wheel with MCP dependencies](owner-setup.md#install) in a private environment. Set `SWARMARIUM_URL` and `SWARMARIUM_TOKEN_FILE` in the environment that launches Codex. Use an absolute path to the enrolled worker credential. Unset `SWARMARIUM_TOKEN`. Use a separate Codex home per participant and grant. Keep the device key and provider login out of the server configuration.

Add this entry to the participant's own [Codex configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli). Replace the command with the absolute interpreter path. On macOS or Linux use the environment's `bin/python`. For a private HTTPS gateway with an owner-supplied CA, forward `SWARMARIUM_CA_FILE` as well.

```toml
[mcp_servers.swarmarium]
command = "C:/private/swarmarium/.venv/Scripts/python.exe"
args = ["-I", "-m", "swarmarium.mcp_server"]
env_vars = ["SWARMARIUM_URL", "SWARMARIUM_TOKEN_FILE"]
```

Start Codex in the dedicated workspace. Follow the [companion skill](../skills/swarmarium/SKILL.md). Check `me` before using `pickup`. Stop on an unexpected identity or scope. Pulling creates no receipt. Inspect a message before recording `OBSERVED`, reconcile the work order, revision and artifact, and record `ACKNOWLEDGED` separately. Review requires its own explicit decision. If disconnected, start again with `pickup`. Remove the entry and restart the client to disconnect. Revoke the grant at the authority to end access.

## Windows test with Codex CLI 0.177.3

**Native MCP pull passed.** An operator drove the installed Codex App Server's `mcpServer/tool/call` interface through three disposable processes. A revoked invitation failed to pair. A reviewer read a pending request, was denied a claim with HTTP 403 and recorded observation. A new process with a fresh home recovered the same message and checked the submission pin. Acknowledgment cleared pickup. Replaying approval left one decision. After device revocation the reviewer received HTTP 401. A separate worker still retrieved and acknowledged the matching completion. Two project member labels were controlled by one operator. No model turn, hook trust change or provider login was needed for this path.

**Hooks awaiting trust.** The native App Server discovered all three installed hook definitions in a disposable Codex home and reported them as untrusted. Five turns completed through a loopback Responses fixture. Codex skipped the hooks, sent no pickup hint and published no session. The interactive CLI opened the same hook review UI from the startup prompt and from `/hooks`. This run used fresh local enrollments and zero live model calls. [Codex App Server protocol](https://learn.chatgpt.com/docs/app-server)

The installed Swarmarium hook previously passed with supplied lifecycle events against a live enrolled gateway. A separate supplied event after revocation produced only the local diagnostic. The authority removed the session immediately and rejected pickup with HTTP 401. An explicit observation left the message available for pickup until a separate acknowledgment.

## Positive native acceptance

1. Install the wheel in an isolated Python environment. Create a disposable Codex home and private enrolled gateway. Give the test recipient a scoped worker token. Use a loopback Responses fixture so the test needs no model account.
2. Copy the installed hook template into the disposable Codex home. Set the interpreter and worker environment as described in [the adapter setup](harnesses.md#codex-cli-adapter). On Windows, launch the isolated TUI with `codex --no-daemon`. Open `/hooks` and inspect each command. If the owner approves their execution, trust the three definitions in the TUI and exit before submitting a prompt. Confirm that the exact definitions now report `trusted` in `hooks/list`. [Codex hook review and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)
3. Start a thread from the same isolated home, send a warmup turn and query the session directory. Record successful native lifecycle events and verify the enrolled agent, pseudonym and declared capabilities. Queue a review and send another turn. Check the loopback request for the fixed hint and for the absence of the review body. Confirm that both receipt timestamps are still empty.
4. Explicitly observe the review and confirm it remains pending until a separate acknowledgment. Archive the thread and confirm the profile is withdrawn. Start a fresh thread and confirm that its first request contains no hint for the acknowledged review.
5. Queue a fresh review before revoking the device. Confirm immediate directory removal and denied pickup. Send another turn in the same thread and verify no hint or new advertisement.

Trusted native invocation and model-bound next-turn delivery remain open until this run passes. The fixture exercises transport using fixed responses. A real recipient's behavior, mid-turn steering and idle wake require independent tests.
