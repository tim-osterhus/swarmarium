# Private owner installation and device pairing

The owner setup targets one owner-operated SQLite project on a workstation or server. The owner is the operating system account that controls the authority directory. The owner chooses member, device and agent IDs. These are local labels, with one agent per paired device in this version. A device credential can rotate its own worker credential. It cannot change project permissions. In projects with [contributor budgets](budgets.md) enabled, the device key also controls its own contribution and settlement.

Unmanaged SQLite projects, PostgreSQL and SpacetimeDB retain their previous provisioning. Keep the disposable seeded walkthrough separate. Never use a test actor for real work.

## Install

Use Python 3.11 or later. The base runtime uses the standard library. In a clean checkout, build once and transfer the same wheel to each machine over a trusted route. Compare its SHA-256 on receipt. Use a dedicated virtual environment on each machine. PowerShell examples use `python` from that environment. In a shell on Linux or macOS the environment's Python is under `bin/python`.

```sh
python -m pip wheel --no-deps --wheel-dir wheels .
python -m venv .venv
```

For the base authority on Windows, use the following commands after creating the virtual environment. On Linux or macOS use `.venv/bin/python` in place of `.venv\Scripts\python.exe`.

```powershell
.venv\Scripts\python.exe -m pip install --no-index --find-links wheels swarmarium
.venv\Scripts\python.exe -m swarmarium --help
```

For a protected worker running MCP, use a fresh environment and install the verified wheel with both extras. Substitute the actual wheel filename. The build above creates only the project wheel. Offline installation also requires compatible dependency wheels for the participant's platform in `wheels`.

```sh
python -m pip install --no-index --find-links wheels "wheels/swarmarium-1.0.0-py3-none-any.whl[peer,mcp]"
```

Run the command with the participant environment's Python. If installing from the verified checkout instead, use `python -m pip install ".[peer,mcp]"`. Pairing and protected CLI use require `peer` even without MCP. Legacy plaintext worker files can use MCP with just the `mcp` extra. After [owner approval](peer-onboarding.md#verify-approve-or-decline), follow the [worker-only environment and pickup checks](native-codex.md#configure-native-pickup).

Find the companion skill at `share/swarmarium/skills/swarmarium` under the virtual environment. Pin the actual wheel digest because development builds can share a package version.

## Initialize a project and start the authority

The paths below are relative to an owner-private directory outside any checkout, synced vault or public folder. Choose a fresh path. Run the server in a dedicated terminal and leave it running. Use another terminal under the same account for administration.

```sh
python -m swarmarium init --home authority --owner alice --project site
python -m swarmarium serve --home authority --port 8100
```

By default the server binds to IPv4 loopback. It rejects a missing project, a legacy DSN override, public binding and test seeding. Local administration uses the private database directly. No public account or hosted service is involved. To stop, press Ctrl+C and wait for exit. Restart using the same home. Never run a second writable copy.

## Optional private HTTPS

For an owner-managed network, use an explicit RFC 1918 IPv4 interface and an operator-provided certificate chain and unencrypted PEM key. Keep the key readable only by the current user. Restrict network access to the intended peers. The gateway also accepts TLS on loopback. No public bind, DNS change or managed account is needed.

```sh
python -m swarmarium serve --home authority --host 192.168.1.5 --port 8100 --tls-cert /private/server-chain.pem --tls-key /private/server-key.pem
```

Choose a client HTTPS URL whose hostname or IP matches the certificate. Use the normal trust store or set `SWARMARIUM_CA_FILE` to the trusted private CA bundle before pairing, renewal, CLI use or MCP startup. Verify the owner and endpoint independently before passing an invitation. Both certificate and key flags are required together. Restart the gateway after replacement. This pilot has no public ingress or automated certificate provisioning.

For an outbound-only client or an overlay address outside those private ranges, keep the loopback listener and use the SSH forward below. For a separate participant, supply a dedicated restricted route that cannot access the authority files or an owner's shell.

## Invite a worker

```sh
python -m swarmarium invite --home authority --member bob --device laptop-1 --agent build-1 --permission work:read --permission work:claim --permission work:submit --out invitation.json
```

Give the worker only the required operations. For a creator, grant `work:read` and `work:create`. For an independent reviewer, grant `work:read` and `work:review` on a separate pairing. The current grant applies to the project. Use a separate project for data that ordinary project readers must never see. Private checkpoints still require their own audience and active permissions.

Transfer the invitation privately. New invitations default to 1,200 seconds and accept 1 through 86,400 seconds with `--invite-ttl`. New worker grants default to 86,400 seconds and accept 1 through 1,209,600 seconds with `--agent-ttl`. Both ranges are inclusive. Approval must precede invitation expiry. Worker time starts at approval. Existing grants retain their stored terms.

## Pair and connect from another machine

Follow the [participant installation, protected key storage, restricted route and device verification procedure](peer-onboarding.md). For a same-machine fixture, use the local gateway URL and skip the tunnel. Pairing now creates a pending request. Run `pending-devices` on the owner host, confirm the complete fingerprint independently, then use `approve-device` or `decline-device`. Remove the spent invitation privately. Work access is unavailable before approval.

Worker processes get only the protected worker file and their separate private wrapping key. Keep the device wrapping key, device file and authority directory outside that account or sandbox. An environment variable alone does not enforce separation. An isolated participant uses a separate project for all data shared with its readers.

See the [session and harness guide](harnesses.md) for the authenticated connection check, capability directory, Codex hook configuration and independent-owner test.

## Reconnect, rotate or revoke

On startup and after reconnect, `pickup` returns the first batch of unacknowledged incoming messages. It checks older pages, including observed messages. The default is one scan. Optional polling lasts up to 300 seconds plus request time. It retries connection failures during the wait and stops on authorization failure. Polling cannot wake an inactive process. Check the pinned evidence, then use the [receipt and review workflow](../README.md#addressed-review-delivery). Use `inbox` for history. Pickup never acknowledges or approves a message.

```sh
python -m swarmarium renew --url http://127.0.0.1:18100 --identity laptop
```

Renewal uses the paired URL, the device wrapping key for reading and the worker wrapping key for writing. It is an explicit device-owner action, including after worker expiry. Omit the duration to use the stored grant. A positive integer `--agent-ttl` up to the owner grant overrides this rotation only. A successful rotation invalidates the old token. Refresh any isolated worker copy and restart long-lived MCP clients. An expired worker cannot act or receive new assignments requiring a current grant. The device remains authorized to renew until revoked.

On the authority, choose the relevant scope. Either operation can also cancel an unredeemed invitation or pending request.

```sh
python -m swarmarium revoke --home authority --agent build-1
python -m swarmarium revoke --home authority --device laptop-1
```

Revocation blocks further access and renewal, including retries of older commands. A device revocation also invalidates its worker. Existing evidence remains. Pair a replacement under fresh IDs and check access to old private checkpoints separately. Revocation cannot remove files that the worker already read.

## Stop, upgrade and recover

For a planned cold backup, stop the gateway and all local admin operations. Keep a complete, access-controlled copy of the authority directory including any SQLite sidecars, plus referenced external files and the exact wheel. Keep owner and device credentials separate. Check the copy's integrity offline and preserve owner-only permissions. Treat the backup as sensitive.

For an upgrade, retain the old environment, test the replacement on isolated data first and start the new version against the single current home. Verify health, the expected identity, the order history and pending reviews. If rollback requires replacing data, stop the writer first. Only restore a known-current copy under the same owner's controls. Reconcile all later grants, revocations, submissions and uncertain effects before enabling any access. An older copy can reactivate a revoked grant. Keep it offline when continuity cannot be established.

A Windows drill upgraded an enrolled SQLite project between two pinned development wheels. The replacement recovered an observed review that was still awaiting acknowledgment. A second cold start from a current backup preserved both decisions, receipts, replay results and revocations. Both wheels carried the same package version. Keep their digests with the backup.

These are manual operator steps. Automated disaster recovery, rehoming, paired access across distinct installations, independently verified ownership and unattended harness wake remain separate acceptance work.
