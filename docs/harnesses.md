# Worker sessions and harnesses

Start with [owner setup](owner-setup.md) and a worker scoped to the project. The current directory is available on enrolled SQLite projects. Legacy projects retain their pull workflow. Keep execution and provider credentials on the participant's machine.

## Announce what the owner permits

Copy the [example profile](../examples/codex/profile.json) and replace every example with a verified value. Keep it outside the project checkout in an owner-controlled location. Use the exact harness version and operating system. Publish only the tools, data labels, simulators and checks the owner agrees to share. Empty lists are valid. Optional `cpu_count` and `ram_mib` express the capacity offered to this project. Omit unknown amounts. No automatic inventory runs.

Any authorized project reader can see these declarations. Never include secrets, usernames, account details, private paths, hostnames, transcripts or provider balances. Use short names starting with an ASCII letter or digit. Only letters, digits, period, plus, hyphen and underscore are accepted, at most 64 characters per label and 24 unique labels per list. The owner must still inspect the values. Validation cannot recognize all sensitive content.

For the generic pull adapter set `delivery` to `pull`. Use an explicit worker credential and gateway as in the [pairing guide](owner-setup.md#pair-and-connect-from-another-machine).

```sh
python -m swarmarium connect
python -m swarmarium announce --profile /private/profile.json
python -m swarmarium sessions
python -m swarmarium pickup
```

Keep the returned public session ID for this process. A session refresh uses the same ID. A replacement process requests a new ID. The last announcement for a worker supersedes the previous one. A delayed withdrawal for a different session cannot remove the current entry.

```sh
python -m swarmarium announce --profile /private/profile.json --session-id "$SESSION_ID"
python -m swarmarium withdraw --session-id "$SESSION_ID"
```

The authority supplies installation, project, member, device and agent from enrollment. An advertisement expires after five minutes or at worker expiry, whichever comes first. Renewal and revocation invalidate the advertisement immediately. Announce again after renewal. A crash can leave a stale entry until expiry. The inbox and work history survive withdrawal. Always check the current grant and lease before acting. A declaration proves neither availability nor independent ownership.

## Codex CLI adapter

The [command hook template](../examples/codex/hooks.json) and example profile also ship in the wheel under `share/swarmarium/examples/codex`. The hook uses the installed Python module. No API keys, provider calls, global configuration changes or background agents are part of installation.

1. Use a dedicated local Codex workspace. Set `harness` to `codex-cli`, `delivery` to `next-turn` and the version to the output of `codex --version`. Verify the capability declarations. Configure [native MCP pickup](native-codex.md#configure-native-pickup) or the CLI independently for reading messages.
2. For protected files install the `peer` extra (`[peer,mcp]` with MCP). After [owner approval](peer-onboarding.md#verify-approve-or-decline), launch Codex with the exact paired `SWARMARIUM_URL`, `SWARMARIUM_TOKEN_FILE`, `SWARMARIUM_WORKER_WRAP_FILE` and the hook's `SWARMARIUM_PROFILE`. Use absolute paths to the worker token, separate worker wrapping key and profile. Legacy plaintext worker files omit the wrapping key. Unset `SWARMARIUM_TOKEN`. Exclude the authority database, device credential, device wrapping key and provider secrets from hook access. Verify the actor and exact permissions with `me`, then check `pickup`.
3. Inspect the template. Replace the Python placeholders with the absolute interpreter in the installed environment. Use a path without spaces for the Windows example. Merge only the desired entries into the workspace's `.codex/hooks.json`. Review and trust the commands locally using the [Codex hooks guide](https://learn.chatgpt.com/docs/hooks). The template is inert until installed and trusted.
4. Start a session and check the directory from another paired client. Deliver one pending review. At the next owner-started turn, check whether the fixed pickup hint reaches the model input. Confirm that observation and acknowledgment remain empty until the recipient records them. Verify that acknowledgment suppresses new hints and session end withdraws the profile. Disable the adapter by removing its entries and environment settings.

The hook uses a pseudonym derived from the URL, actor and local session identifier. A stable project URL is preferable. The hook publishes on session start and prompt submission. It reads the inbox and emits a generic hint when something is pending. It forwards no prompt text, transcript or message body. Session end attempts withdrawal. A failed hook can leave a short-lived entry. Pull manually if a notice is missing. Only configure this where automatic project reads are acceptable.

| Delivery | Evidence required | Current qualification |
| --- | --- | --- |
| Pull | Read pending work after disconnect, verify the pin, acknowledge explicitly | Passed with installed clients and three native Codex App Server processes |
| Next turn | A trusted hook adds a fixed hint | The owner starts the turn and checks the inbox |
| Experimental activation | The owner opts into a specific target | See [activation](activation.md) for limits and failure handling |

## Gateway and dashboard contract

Run `python -m swarmarium connect` from a trusted local client. The probe uses authenticated `GET /v1/me`. Only a successful probe returns exit 0. Diagnostics are JSON on stdout and omit URL, TLS details, credential paths and raw gateway errors. Local outputs may be reproduced in a dashboard client. A remote dashboard cannot probe a private gateway on the participant's behalf without an authorized route.

| State | Display or next action |
| --- | --- |
| `connected` | Show the authorized actor ID. Do not infer availability |
| `configuration_error` | Check the selected URL, credential and CA bundle |
| `unsafe_route` | Use verified HTTPS or a loopback SSH forward |
| `unreachable` | Check the running gateway, tunnel and certificate trust. Keep queued work pending |
| `access_denied` | Check grant, expiry and revocation. Ask the device owner about renewal |
| `gateway_error` | Check the API version, gateway response and server health |

Authenticated `GET /v1/sessions` returns `{"sessions": [...]}`. Display the returned `updated_at_ms` and `expires_at_ms` as server timestamps. Treat all labels as untrusted plain text. Empty results mean no current advertisements. A legacy gateway may reject the directory operation even when connected. Clear cached project data on access denial. Never copy a worker token into a public site or diagnostic report.

The owner adapter posts `session_id` and `capabilities` to `/v1/sessions` and posts only `session_id` to `/v1/sessions/withdraw`. IDs use 1–64 ASCII letters, digits, underscores or hyphens. MCP exposes `list_sessions` for discovery. It cannot edit the profile through a session tool.
