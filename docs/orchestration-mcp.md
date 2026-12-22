# Connect a scoped orchestrator

Swarmarium provides a scoped MCP profile for creating work orders and following their status on an enrolled SQLite project. Use a dedicated creator identity for each connector. On ordinary worker connections, continue to use the [worker MCP setup](mcp.md).

## Issue a protected grant

Pair and approve the creator through [owner setup](owner-setup.md#pair-and-connect-from-another-machine). Grant that enrolled identity `work:read` and `work:create`. On the owner machine, install the verified package with the `peer` and `mcp` extras. Create connector-specific wrapping keys in a fresh private directory.

```sh
python -m swarmarium peer-keys --out /private/dot-keys
```

On the owner machine, set `SWARMARIUM_WORKER_WRAP_FILE` and `SWARMARIUM_DEVICE_WRAP_FILE` to the absolute paths of `worker.wrap` and `device.wrap` from that directory. Then issue the connector's credential. Replace the paths, approved creator ID and exact private authority URL for your project.

```sh
python -m swarmarium.orchestration --db /private/authority/authority.db issue dot-creator --url http://127.0.0.1:8100 --out /private/dot-connector/worker.token
```

The command prints the installation, project, actor and grant IDs, expiry and allowed tools. Keep the sealed token and its worker wrapping key in separate current-user-only locations. Keep the device wrapping key, ordinary creator credential and authority database outside the connector process.

## Connect over stdio

Configure the approved native client's MCP server with the installed environment's absolute Python command and arguments `["-I", "-m", "swarmarium.mcp_server"]`. Pass these settings in the child process environment.

| Setting | Value |
| --- | --- |
| `SWARMARIUM_MCP_PROFILE` | `orchestrator` |
| `SWARMARIUM_MCP_CLIENT` | `dot` or `muse` for that connector |
| `SWARMARIUM_URL` | Exact private URL used at issuance |
| `SWARMARIUM_TOKEN_FILE` | Absolute path to the private, sealed connector token |
| `SWARMARIUM_WORKER_WRAP_FILE` | Absolute path to its private worker wrapping key |
| `SWARMARIUM_INSTALLATION_ID` | Expected installation ID from the grant |
| `SWARMARIUM_PROJECT_ID` | Expected project ID from the grant |
| `SWARMARIUM_ACTOR_ID` | Expected enrolled creator ID from the grant |

Leave `SWARMARIUM_TOKEN` unset. Call `me` and compare the returned scope and tools with the grant. A creation-only grant exposes `me`, `create_work_order` and `work_status`. Use the same `idempotency_key` when retrying the same creation. Read status by the returned `work_order_id`. For fallback, use the [creator CLI](first-handoff.md#creator-opens-the-order) with its separately enrolled creator credential.

The owner can issue a separate grant with `--allow-launch` to exercise `request_worker`, `launch_status` and `cancel_launch` in an isolated evaluation. Each request still requires a local owner decision. To run a short live assignment through an approved T3 environment, follow the [T3 Code guide](t3.md). See the [experimental Codex lifecycle](codex-launch.md) for the qualification boundary and the `execution` subprofile used by the fixture.

## Optional native loopback bridge

Use the bridge when the approved native client requires Streamable HTTP. Give each client and project a dedicated process, port, credential and random bridge bearer. The `SWARMARIUM_MCP_CLIENT` label identifies the intended client in local configuration. The separate bearer authenticates its requests.

Alongside the stdio settings, set `SWARMARIUM_MCP_TRANSPORT=streamable-http`, `SWARMARIUM_MCP_BRIDGE_PORT` to the chosen port and `SWARMARIUM_MCP_BRIDGE_TOKEN_FILE` to an absolute path to a current-user-only file. Store a URL-safe bearer generated from at least 32 random bytes in that file. Configure the same bearer in the approved client's secret storage and send it as `Authorization: Bearer ...` on each request. Connect to `http://127.0.0.1:<port>/mcp` on the same host. The listener checks the exact loopback host, rejects Origin and forwarded headers, and serves stateless MCP requests with CORS disabled. Keep credentials out of prompts and browser configuration.

The protocol tests use disposable local clients. Validate Dot and Muse separately on their intended native builds before relying on either connector.

## Disconnect and revoke

Remove the native client entry and stop its process. On the owner machine, revoke its grant.

```sh
python -m swarmarium.orchestration --db /private/authority/authority.db revoke GRANT_ID
```

A revoked, expired or replaced identity loses access. Verify that a fresh connection using the retired grant fails, then remove its private connector files.
