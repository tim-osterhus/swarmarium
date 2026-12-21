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

**Native tool calls passed with explicit confirmation.** The turn exposed 17 Swarmarium tools. With the test client's default permissions, each requested MCP operation triggered a confirmation. Declining `pickup` kept the message body out of that turn and left both receipts empty. In a later turn the fixture permitted only the expected identity, pickup, evidence and receipt calls. Observation left the same item pending. After evidence verification, acknowledgment cleared it without issuing a verdict. A permitted client call still received HTTP 401 after the device was revoked. A pickup hint cannot substitute for the local operator's tool permissions.

**Trusted next-turn delivery passed.** With all three commands untrusted, Codex skipped them across five fixture turns. After local review in a new disposable home, all three commands ran. Session start advertised the scoped profile. The request for the next owner-started turn contained the fixed hint and excluded the pending review body. Neither receipt changed. Explicit observation left the review pending. Acknowledgment suppressed the hint in a fresh thread. Session end withdrew the advertisement. Revoking a device with new work pending removed its profile, denied pickup with HTTP 401 and suppressed further hints. The home was removed on exit.

**Active and idle delivery experiments.** A test driver used the [Codex App Server protocol](https://learn.chatgpt.com/docs/app-server) to hold the first request of a turn, queue a review and call `turn/steer`. Only the matching active turn accepted the hint. The second request in the same turn contained it once. Wrong and finished turn IDs failed. The driver then explicitly started an idle turn and later resumed the same thread in a fresh process. Both retrieved the notice for new work. No receipt was automatic.

Both experiments used fixed loopback responses and no live model. They establish where the notice reached the client. They do not establish model comprehension. Swarmarium advertises only pull and next-turn delivery. There is no automatic steering, process launch or idle wake service.

## Repeat the trusted hook test

1. Install the wheel in an isolated Python environment. Create a disposable Codex home and private enrolled gateway. Give the test recipient a scoped worker token. Use a loopback Responses fixture so the test needs no model account.
2. Copy the installed hook template into the disposable Codex home. Set the interpreter and worker environment as described in [the adapter setup](harnesses.md#codex-cli-adapter). On Windows, launch the isolated TUI with `codex --no-daemon`. Open `/hooks` and inspect each command. If the owner approves their execution, trust the three definitions in the TUI and exit before submitting a prompt. Confirm that the exact definitions now report `trusted` in `hooks/list`. [Codex hook review and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)
3. Start a thread from the same isolated home, send a warmup turn and query the session directory. Record successful native lifecycle events and verify the enrolled agent, pseudonym and declared capabilities. Queue a review and send another turn. Check the loopback request for the fixed hint and for the absence of the review body. Confirm that both receipt timestamps are still empty.
4. Explicitly observe the review and confirm it remains pending until a separate acknowledgment. Archive the thread and confirm the profile is withdrawn. Start a fresh thread and confirm that its first request contains no hint for the acknowledged review.
5. Queue a fresh review before revoking the device. Confirm immediate directory removal and denied pickup. Send another turn in the same thread and verify no hint or new advertisement.
