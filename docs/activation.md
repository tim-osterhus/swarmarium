# Experimental activation and live coordination

This experimental adapter is off by default. It requires an enrolled SQLite project and the optional `activation` package extra. Plain pull, the existing next-turn hook and all other backends work without it. No listener, daemon or scheduler is installed. A running owner process is required. Sleeping hosts and expired credentials still require owner intervention.

## Owner boundary

Use a dedicated, current-user-only directory outside the checkout with a single registration and journal per target. The owner creates `registration.json` privately. Never accept a registration, CLI command, endpoint or target from project content. Every path must be absolute. The following example is disabled. The placeholders must be replaced with values verified locally by the owner.

```json
{
  "enabled": false,
  "harness": "codex",
  "steer_orders": [],
  "mcp_hints": false,
  "gateway": "http://127.0.0.1:8123",
  "installation_id": "installation-from-enrollment",
  "project_id": "project",
  "member_id": "member",
  "device_id": "device",
  "agent_id": "reviewer",
  "token_file": "/private/worker.token",
  "events": ["review", "completion", "work"],
  "expires_at_ms": 0,
  "max_hints": 1,
  "target": {
    "cli": "/absolute/path/to/native/codex",
    "home": "/private/codex-home",
    "profile": "review",
    "profile_sha256": "sha256-of-review.config.toml",
    "user_id": "owner-verified-account-user-id",
    "cwd": "/dedicated/checkout",
    "thread": "exact-canonical-thread-uuid",
    "daemon": "ws://127.0.0.1:8124",
    "model": "gpt-6.2-sol"
  }
}
```

For an [approved protected worker](peer-onboarding.md#verify-approve-or-decline), install `.[peer,activation]` for the listener. Set `gateway` to the exact paired URL and `token_file` to the absolute path of its private `worker.token`. Supply the separate private `worker.wrap` path through `SWARMARIUM_WORKER_WRAP_FILE` in the listener environment. Legacy plaintext worker files omit this key. Keep the device credential and device wrapping key outside the listener and harness. For MCP hints use the [protected MCP setup](native-codex.md#configure-native-pickup) for the same worker and gateway. Verify the active actor and exact permissions with `me` before `pickup`.

Keep provider credentials in Codex. Use an owner-controlled, already running daemon and a dedicated trusted machine. Loopback alone does not isolate untrusted local processes. No TCP listener is created by the adapter. The explicit remote endpoint is limited to an IPv4 loopback WebSocket. The daemon must expose a matching Codex home, ChatGPT user ID and direct-input thread in the registered workspace and model. Missing identity fails closed. The CLI receives the pinned profile and home. A remote daemon owns its effective runtime settings. CLI profile selection alone cannot prove that an independent daemon applied those settings.

An owner-approved registration uses `enabled: true`, a future Unix epoch expiration in milliseconds and 1–100 total hints for the registration. This is one durable cap across wake, steering and MCP offers, including uncertain launches. A passive offer can use the remaining allowance. A turn may consume model allowance. This counter cannot meter tokens, charges or unplanned provider actions. Only opt in where those effects are already permitted. Governed work still requires its own admission, session, capacity, lease and settlement. The listener cannot advertise capacity, reserve execution, claim, approve or mark receipts.

## Delivery choices

The authority keeps one durable inbox and its explicit receipts. Local notifications carry no project prompt or artifact. The activation projection adds priority and eligible assignment metadata. A priority on a governed assignment references the existing order, version and selected actor. It does not manufacture a review request. Use work discovery for assignments and pickup for messages.

| Priority | Idle or unloaded | Active | Passive MCP check |
| --- | --- | --- | --- |
| Informational | No wake | No steer | Include when authorized and unread |
| Normal, the default | Eligible for a wake | Wait in the inbox | Include when authorized and unread |
| High | Eligible for a wake | One exact-turn bump for an opted-in relevant order | Include when authorized and unread |
| Critical | Enforce restriction first, then use the high rules | Same restrictions and relevance checks | Only for a recipient with a current grant |

Existing queues, approval prompts, input waits and conflicting writers block automated delivery. Unsupported harnesses retain pull. A new notification can cover several simultaneous events. Priority increases can prompt a new hint within the owner's remaining allowance and cooldown. Repeats and downgrades do not reset deduplication. A notification is never a receipt, verdict or grant.

### Owner controls

Only the local project owner with access to the private managed database can change urgency. There is no escalation tool or bearer mutation route. Message text and user-controlled payload fields cannot set priority. These examples describe the owner interface. Use a current unacknowledged message or the exact selected governed assignment. Defaults apply until the owner changes them. A change cannot recall a previously delivered hint.

```text
swarmarium priority --home OWNER_HOME --message MESSAGE_ID --level informational
swarmarium priority --home OWNER_HOME --message MESSAGE_ID --level high
swarmarium priority --home OWNER_HOME --order ORDER_ID --version VERSION --agent AGENT --level high
```

The first supported critical restriction is revocation. The existing local `revoke` command accepts an optional `--notify-message MESSAGE_ID`. It commits agent or device revocation and session invalidation first. It then tries to mark a current message from that revoked sender as critical for its existing recipient. An invalid target returns `not_marked`. An interruption between commits can leave revocation in effect without an alert. An addressed critical mark cannot be downgraded. There is no arbitrary critical flag, policy override, automatic access grant or dispatch to the revoked identity. Pull and the normal authority checks remain necessary if notification fails.

### Exact-turn bump

The owner must explicitly include the work order in `steer_orders` as well as approving its event kind. Never infer relevance from a title, prior conversation or another daemon. For an active direct-input thread without blocking flags, check the latest turn is in progress and issue `turn/steer` with the registered thread ID, that exact `expectedTurnId` and the same fixed pickup text used for wake. The adapter never cancels the turn. An acknowledged RPC reports acceptance on that ID. Thread activity and authority state are read back separately.

A definite turn mismatch or unsupported-method reply permits one new inspection. Only a confirmed idle thread can receive the queue fallback under the same attempt, after fresh authorization. If still active, unloaded or locked, leave the work for pull. No second steer is sent to a replacement turn. A timeout, invalid reply, ambiguous writer or crash around acceptance stays held. Keep the original attempt. Queue and steer cannot be made atomic with a remote grant change, so recheck immediately before sending and again in the receiving agent before any work.

### Passive MCP hints

Both switches are required. Set `mcp_hints` to true in the private registration and explicitly configure `SWARMARIUM_MCP_INBOX_HINTS` to its absolute directory for that MCP server. The MCP client must already use the same gateway and worker token. A pull-only harness can use `"harness": "pull-only"`, an empty steering list and a target containing only its exact `model` label. It needs no Codex daemon or WebSocket package for hints.

Only successful `list_work_orders`, `get_work_order`, `list_sessions` and `get_checkpoint` results are eligible. The normal structured result and first text block are preserved. Opted-in responses may add one JSON text block and matching `_meta["swarmarium/inbox"]` with only `unread`, `urgency` and a fixed `hint`. The count is scoped to eligible addressed messages with neither observation nor acknowledgment. Assignments are excluded from this count. A previously observed but unacknowledged item still appears in ordinary pickup.

The shared journal records an MCP offer before returning it. An ignored urgent offer can otherwise suppress an important change indefinitely. After 30 seconds, a still-unobserved high or critical message may receive one additional active-turn bump at that priority. The order must be explicitly listed and the target must already be active. The offer and bump each consume a hint. Check the grant and observation again before steering. Observation, acknowledgment, revoked access, an exhausted allowance or a prior transport intent suppress the follow-up. A passive follow-up alone cannot start a turn, including after a definite steering refusal.

Receipt by a host or model is unconfirmed. A passive check uses a bounded read of authority metadata. It cannot call pickup, generate a turn, acknowledge a message, reconcile a daemon, or recursively notify on inbox, receipt or mutation tools. An unavailable secondary check leaves the primary tool result intact. A skipped hint does not imply a clear inbox.

## Operation

- `python -m swarmarium.activation /private/registration` checks once. Add `--seconds 300` for a bounded owner-started polling interval, at most one hour. A final in-flight operation can extend the interval by its transport deadlines. No inference runs during empty polls. The adapter does not create a service or log into an account.
- `python -m swarmarium.activation /private/registration --inspect` reads the private journal. Registration, local target and work identifiers stay owner-side. Never send the journal to another participant. Stop the process and disable the registration to withdraw consent. A dispatched hint cannot be recalled by disabling the listener. The receiving agent must recheck current authority.
- A listener uses authenticated `POST /v1/activation` with a list of tracked order IDs in `watch`. The request is read-only. The authority filters by current enrollment, recipient and permissions. It reports message and order metadata and reuses the existing resource plan for governed roles. The view contains no instructions, artifact bytes or provider credentials. Existing sessions and contributions must stay eligible for assignments. Model labels must match the registered model. No general open work is broadcast. More than 100 visible tracked or pending message rows, named active assignments or tracked orders requires manual pull in this pilot.
- Eligible simultaneous events share one hint. A durable SQLite intent fixes the binding, attempt, target and signal identities before dispatch. Thirty seconds separate launches. A second listener sees the existing intent. Preserve the directory, journal and registration together across restarts. A changed registration with prior attempts fails closed. Do not delete or duplicate a journal to clear a hold.
- Ordinary work waits on busy threads. An occupied queue blocks wake and steering. An unloaded target is restored only by exact UUID on the pinned daemon after checking the queue. An active writer or an ambiguous restore causes a hold. The adapter never forces a restore, steers through a conflict, removes locks, forks or substitutes a different thread. The adapter rechecks scope, consent, prior turn and eligibility before calling `codex queue --resume`. Remote revocation and CLI launch cannot be one atomic transaction.
- A final check can find a changed priority, acknowledged message or stale target before the adapter sends anything. Only the still-running sender can record a proven no-send cancellation. The journal retains the intent and event snapshots. A committed cancellation consumes no hint or cooldown and releases suppression for fresh selection, including unaffected events in a stale batch. A refused steer still counts if its fallback is cancelled. Old uncertain attempts, interrupted cancellation commits, ambiguous restoration, lost replies and writer conflicts stay held. Never convert them to cancellations on restart.
- The CLI result, queue ID and exit are retained before later reconciliation. Exit confirms only that the CLI process returned. A warning remains a hold. Daemon ownership and actual turn activity are separate facts. After a wake, a matching immediate successor turn with the fixed hint provides activity evidence. The adapter also checks the client message ID when the exact queue entry was observed. A matching turn by itself never resolves a missing CLI reply or proves the writer stopped. Reconciliation polls only the same target. Unknown launches, errors, missing correlation and conflicts retain their budget and block further automatic routing. Inspect and use manual pickup. Never replay a possible launch to find out whether it succeeded.
- Use the normal `pickup` and work-order reads in the receiving thread. Record OBSERVED only after inspection, ACKNOWLEDGED separately, and any decision under its own authorization. The journal tracks both receipt timestamps and current order revision/status separately from Codex turn completion. Recheck the registered scope, fresh grant and remaining capacity. No approval follows from delivery.

Keep manual pickup available. Verify the target, account, consent and effective tools in a disposable environment before opting in. Prove delivery, actual turn activity and receipts separately. A queue exit code alone cannot establish these outcomes.
