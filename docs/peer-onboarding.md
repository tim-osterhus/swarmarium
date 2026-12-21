# Private participant onboarding

This procedure is for one isolated SQLite project. An installation has one current authority directory and writer. The database owner administers it locally. Each member controls a separate device and worker. Read permission is project-wide. Create a separate project for this pilot, with no production files, tools or spending rights.

## Install and choose the boundary

Use the [owner setup](owner-setup.md) to create a fresh authority and serve on loopback. The owner and participant verify the same source or wheel digest independently. Use Python 3.11 or later and private virtual environments. The authority can run without extras. Each participant and harness using protected files installs the peer extra, with MCP only if needed.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install '.[peer,mcp]'
python -m swarmarium --help
```

For offline use prepare the matching wheels and dependencies beforehand and install `'swarmarium[peer,mcp]'` with `--no-index --find-links wheels`. Keep all keys and invitations outside Git, shared folders, workspaces and transcripts.

## Restricted route

Use a dedicated peer endpoint with a separately verified host key and a dedicated participant SSH key. Never give a participant the owner's OS login. An operator must provision and verify a separate isolated listener with the [peer profile](../examples/peer/sshd_config). Do not apply this example to an existing SSH daemon. It requires a dedicated unprivileged `swarm-peer` identity with no access to authority files, no other login route, an isolated authorized-keys file, explicit bind address, host key and port. Disable other authentication sources. Check the effective configuration with `sshd -T` for the actual route. A suitable per-key restriction before the participant public key is `restrict,port-forwarding,permitopen="127.0.0.1:8100"`. The server policy must also deny remote and Unix socket forwards, shell, commands, subsystems, tunnels, agent, X11 and PTY access. Test denial against a second reachable service before use. See [OpenSSH server configuration](https://man.openbsd.org/sshd_config) and [authorized key options](https://man.openbsd.org/sshd).

On the peer use a dedicated, operator-verified known-hosts file for the exact host and port. From a trusted private participant terminal, run the foreground tunnel and leave it open. These are example paths and a placeholder address.

```sh
python -m swarmarium.peer_tunnel --host gateway.example.invalid --user swarm-peer \
  --key "$PWD/peer-ssh" --hosts "$PWD/verified-hosts" --ssh-port 2222
```

Require the program's live JSON evidence with `mlkem768x25519-sha256`, `publickey` and local port 18100 before passing an invitation. Record it with the run. An unsupported client, unknown host, other negotiated algorithm or missing proof means stop. Never remove the algorithm restriction. OpenSSH introduced this hybrid in [9.9](https://www.openssh.org/pq.html). Use [client configuration](https://man.openbsd.org/ssh_config) compatible with this profile. A capability list, copied log or Windows OpenSSH 9.5 alone is insufficient. Start a new tunnel and recheck after disconnection. A listener alone cannot establish target availability. Check gateway health and identity.

Hybrid exchange protects this SSH connection. The pinned server key and public-key login authenticate its endpoints. They do not verify a Swarmarium member or supply application-level end-to-end encryption. The loopback hops are plaintext inside trusted hosts. Both machines and the local port must be controlled. An SSH peer could relay a permitted connection. The authority cannot observe the negotiated algorithm through HTTP. Enforce the profile on the dedicated listener and prevent alternate ingress. Generic HTTPS and direct loopback remain separate modes outside this profile.

## Invite and request

The local owner records the expected human, project, role and device over a trusted channel and issues a private one-use invitation. Request only the necessary role. Use a separate reviewer identity with read and review only.

```sh
python -m swarmarium invite --home authority --member bob --device laptop-1 --agent build-1 \
  --permission work:read --permission work:claim --permission work:submit --out invitation.json
```

Send only the invitation through an authenticated confidential exchange. The tunnel provides no general file transfer. Use 0600 files on Unix or current-user-only Windows ACLs. A leaked invitation can cause denial of enrollment. Revoke and replace it. Default invitation lifetime is 1,200 seconds. `--invite-ttl` accepts 1–86,400. Default worker lifetime is 86,400 seconds. `--agent-ttl` accepts 1–1,209,600. Values are whole seconds, endpoints inclusive.

On the intended device, in a private directory outside the checkout, generate separate wrapping keys **once**. Place the key directory on separately protected storage accessible only to the device owner. Use absolute paths to private files. Keep it separate from identity files and their backups.

```sh
python -m swarmarium peer-keys --out vault
export SWARMARIUM_DEVICE_WRAP_FILE="$PWD/vault/device.wrap"
export SWARMARIUM_WORKER_WRAP_FILE="$PWD/vault/worker.wrap"
export SWARMARIUM_URL=http://127.0.0.1:18100
python -m swarmarium pair --url "$SWARMARIUM_URL" --invitation invitation.json --identity laptop
```

In PowerShell set each variable with `$env:NAME = (Resolve-Path -LiteralPath 'vault/worker.wrap').Path` for the corresponding file or `$env:SWARMARIUM_URL = 'http://127.0.0.1:18100'` for the endpoint. The CLI seals role-specific credentials for that exact URL via [Fernet](https://cryptography.io/en/latest/fernet/) before redeeming the invitation. The database retains credential hashes. Credentials are enrollment-specific bearers. Storage encryption cannot prevent copying by a process with both files or prove hardware possession. Protect the wrapping keys and separate the harness account. Generic raw API clients must arrange equivalent protection. Original private token files remain readable for existing grants.

## Verify, approve or decline

The participant sends the complete locally computed fingerprint and intended labels to the owner over an independent authenticated channel. Compare with the intended person, installation, project, permissions, lifetime and device. Do not just copy the server's digest into an approval. The digest binds the invitation, installation, scope, expiration, configured grant and both new credential hashes. The client requires `approval: owner-v1` in its pair request. Older servers reject the additional field, and this gateway refuses old clients. An accepted request (HTTP 202) consumes the invitation. Both credentials are powerless pending approval.

```sh
python -m swarmarium pending-devices --home authority
python -m swarmarium approve-device --home authority --device laptop-1 --fingerprint "$CONFIRMED_DIGEST"
python -m swarmarium enrollment-history --home authority
```

For refusal use `decline-device` in place of `approve-device` with the selected pending digest. On mismatch, revoke the device request and contact the participant independently. Only a local database administrator may decide. A single transaction admits one still-pending match before invitation expiry and starts the worker lifetime. There is no remote approval route. Remove spent invitations from both sides. If the pair reply was lost, recover the local digest from `identity.json` and compare the owner's pending list and history before deciding. If there is no matching request, cancel and start over with fresh credentials. Never discard the only copy of an uncertain request. The saved pending response is historical. Confirm current authority with `me`.

## Operate, rotate and remove

A separately sandboxed harness receives read-only access to just `laptop/worker.token` and the separate worker wrapping key. Set the following variables inside that boundary. Never supply the invitation, device key or its wrapping key, shell access, owner files or an ambient raw bearer.

```sh
export SWARMARIUM_URL=http://127.0.0.1:18100
export SWARMARIUM_TOKEN_FILE="$PWD/laptop/worker.token"
export SWARMARIUM_WORKER_WRAP_FILE="$PWD/vault/worker.wrap"
python -m swarmarium me
python -m swarmarium pickup
```

Check the expected worker and permitted operations. Any unexpected identity means disconnect and revoke. The worker can perform its assigned work operations only. The device can rotate its own worker and manage its own budget contribution where enabled.

* For rotation the device owner runs `python -m swarmarium renew --url "$SWARMARIUM_URL" --identity laptop --agent-ttl 3600` with both wrapping keys available. The optional duration applies once and cannot exceed the owner-approved lifetime. Omission uses the stored value, including older grants. Reopen the harness after rotation and verify old access fails. A lost renewal reply may have invalidated the old worker. Rotate again with fresh bytes using the same device after checking history. The device remains renewable after worker expiry until revoked.
* Stop the harness and interrupt the foreground forward to disconnect. Verify the local listener closed. Disconnecting alone leaves the grant intact.
* On removal or lost keys the local owner runs `python -m swarmarium revoke --home authority --device laptop-1`. Confirm history, denied worker access and failed renewal before retiring the protected identity and keys. Remove the peer route separately under operator authority. Agent revocation also bars renewal. Access already exercised and previously shared data cannot be recalled. Replace a revoked enrollment with fresh labels, keys and an invitation.
* Stop all writers before [backup or restore](owner-setup.md#stop-upgrade-and-recover). Keep old copies offline. Open only the current authority. Check pending deadlines, approvals, revocations, current worker and denial of spent credentials. Do not downgrade to a server that can pair without approval. The local event history is an operator record. A database administrator can change it.
