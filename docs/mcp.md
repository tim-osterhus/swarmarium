# Connect a worker with MCP

The optional stdio server connects one worker to one authority. It uses the same work-order client as the CLI. Create orders with the [creator CLI](first-handoff.md#creator-opens-the-order) and a separate `work:create` grant. This MCP profile has no creation, enrollment or worker-spawning tool.

1. From the verified source, install `python -m pip install ".[peer,mcp]"` in a dedicated environment. Complete [pairing and approval](peer-onboarding.md#verify-approve-or-decline). Use a separate grant per role.
2. Give the harness the exact `SWARMARIUM_URL`, absolute `SWARMARIUM_TOKEN_FILE` pointing to `worker.token`, and absolute `SWARMARIUM_WORKER_WRAP_FILE` pointing to the separate `worker.wrap`. Keep device credentials, device wrapping keys, invitation, authority files and provider secrets outside its reach. Do not set `SWARMARIUM_TOKEN`. Protect both worker files. A process able to read both can use the grant.
3. Set the MCP command to the installed environment's absolute Python executable, arguments `["-I", "-m", "swarmarium.mcp_server"]`. Use a client that speaks MCP over stdio. [Codex configuration](native-codex.md#configure-native-pickup) shows the actual environment allowlist.
4. Call `me` and verify an active actor in the expected project with exactly the approved permissions. Stop on a mismatch. Call `pickup`. An empty inbox is valid. Test the same sequence after restarting the client.
5. For a builder use `claim_work_order` and `submit_work_order` with current versions and a stable key per operation. For a reviewer inspect evidence, verify the exact file separately, and use `review_work_order` only for an authorized decision. `record_receipt` tracks observation or acknowledgment independently. Tool discovery alone grants no authority.

Use the [companion skill](../skills/swarmarium/SKILL.md) for checkpoint recovery. Read project files only within their approved scope. Disconnect by removing the client entry and stopping its process. The owner must [revoke](owner-setup.md#reconnect-rotate-or-revoke) the grant to end access. Check that a fresh client with the withdrawn identity is denied.
