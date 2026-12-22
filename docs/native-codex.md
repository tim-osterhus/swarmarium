# Codex CLI configuration

The opt-in adapter accepts Codex `SessionStart`, `UserPromptSubmit` and `SessionEnd` events. The pickup hint is developer context for an owner-started turn. A model-bound request containing the text establishes context delivery. A UI remark, recipient observation and acknowledgment each require their own evidence. [Codex hooks guide](https://learn.chatgpt.com/docs/hooks)

## Configure native pickup

For a protected worker, run `python -m pip install ".[peer,mcp]"` from the verified checkout in a dedicated virtual environment, or [install the verified wheel with both extras](owner-setup.md#install). Complete [local owner approval](peer-onboarding.md#verify-approve-or-decline) before connecting. Check the installation, project, member, device, agent and permissions against the intended grant.

Use a separate Codex home for this participant. Ordinary pickup requires only three Swarmarium variables in the environment that launches Codex.

- `SWARMARIUM_URL` must match the exact gateway URL used for pairing, including the scheme and port.
- `SWARMARIUM_TOKEN_FILE` is the absolute path to the approved worker's protected `worker.token`.
- `SWARMARIUM_WORKER_WRAP_FILE` is the absolute path to its separate private `worker.wrap` key.

Unset `SWARMARIUM_TOKEN`. Give the harness read access only to those two worker files. Keep `device.token`, `device.wrap`, `SWARMARIUM_DEVICE_WRAP_FILE`, the invitation and owner files outside its environment and filesystem access. Keep provider login material out of the MCP configuration. A legacy plaintext worker file needs no wrapping key and can use the `mcp` extra alone.

Add this entry to the participant's own [Codex configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli). Replace the command with the absolute interpreter path. On macOS or Linux use the environment's `bin/python`. For a private HTTPS gateway with an owner-supplied CA, forward `SWARMARIUM_CA_FILE` as well.

```toml
[mcp_servers.swarmarium]
command = "/absolute/path/to/.venv/bin/python"
args = ["-I", "-m", "swarmarium.mcp_server"]
env_vars = ["SWARMARIUM_URL", "SWARMARIUM_TOKEN_FILE", "SWARMARIUM_WORKER_WRAP_FILE"]
```

Start Codex in the dedicated workspace. Follow the [companion skill](../skills/swarmarium/SKILL.md). Call `me` first. Require `active: true`, the expected `actor_id` and exactly the approved permissions. Stop on a mismatch. Then call `pickup` and verify the expected inbox, which may be empty. Pulling creates no receipt. Inspect a message before recording `OBSERVED`, reconcile the work order, revision and artifact, and record `ACKNOWLEDGED` separately. Review requires its own explicit decision. If disconnected, start again with `pickup`. Remove the entry and restart the client to disconnect. Revoke the grant at the authority to end access.
