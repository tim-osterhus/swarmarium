# Supervised activation

This exercise extends the [one-order protocol](supervised.md) with one opt-in foreground process. Verify the exact wheel digest. Do not upgrade another installation. Native Codex launch remains disabled.

## Offline acceptance

Use Python 3.11 with the peer extra and pytest. From the candidate source directory run

```sh
python -I -B tests/activation_replay.py
python -B -m pytest -q tests/test_supervised_activation.py tests/test_supervised.py tests/test_attention.py tests/test_t3.py
```

Use `--installed` on the replay to run the worker through the installed module. The test driver uses the checkout. Each run creates disposable temporary directories, SQLite authorities, four fictional members with independent device and worker secrets per project, a loopback gateway and, for stock, an in-process HTTP double of the outside server. The test goes through invitation, pair, independent fingerprint computation and device approval with no direct seed rows. It starts a separate worker and waits for readiness before the first work order exists. Creator intake and readback use real scoped HTTP. The launcher, timing, SQLite writes, credential handling, outside MCP client, message checks, submission, verification and settlement are real code. The model, T3 server, operator decisions and separate owners are simulated. No provider connection, account or existing project is required.

Require one approved revision, one settlement, zero active grants, sessions, devices and open reservations, and no additional send after restarting. The default local transformation returns `LOT 17` for `lot 17`, one unit. The stock route requires the model to ask for pickup and calculate the shortfalls in `C:0:1,B:4:2,A:3:5`. Expect exactly `A=2,C=1`, two units. SHA-256 over those seven bytes is `b97c886693b893b210ede092c115c2a42d47e943e015a293bd0e4227175a9f13`.

## Authority and clients

The owner configures an isolated project once, with four distinct approved devices and memberships. Use `supervised.configure` as in the earlier exercise. Omit `t3_target` for local uppercase. For T3, supply the nonsecret `environment`, `project` and `account` labels and any explicit `model`, `effort` or `server_version` from the outside registration as a dictionary. The owner chooses the exact workspace separately. Store credentials outside the workspace. Set the project budget to one or two requests respectively.

The owner can issue `orchestration.issue_orchestrator(store, "creator", supervised_only=True, ttl_seconds=600)`. Protect the one-time token. The new profile exposes `me` and these three scoped operations only. Use `SwarmariumClient.scoped_call` with the existing private project authority. This adds no tools to generic orchestrators or execution profiles.

| Operation | Body |
| --- | --- |
| `supervised_intake` | `project_id`, `input_text` and a unique stable `idempotency_key`. Reuse only for the same request. |
| `supervised_outcome` | `project_id` and `work_order_id`. Evidence is withheld until the assigned reviewer approves the pinned revision. |
| `supervised_read` | Same IDs plus `operation` and `options`. Use the six [order reads](supervised.md#read-only-attention-and-briefing). No permission comes from a returned link or cursor. |

Only the configured dispatcher device can decide, locally, on the complete original intake receipt. The owner can inspect the frozen launch with `orchestration.inspect_launch`. The controller observes existing launch records. There is no second inbox. The optional remote creator can use the existing [restricted peer route](peer-onboarding.md#restricted-route) after separate authorization. Test scope and revocation on that route before relying on it. Loopback exercise alone establishes no network isolation. The controller still needs trusted local access to the same SQLite authority and T3. Do not copy the database or give a remote worker an owner shell. Moving that controller to an independent contributor device needs a separate remote admission and recovery protocol with authenticated device proof, scoped execution and writer reconciliation.

## Controller lifecycle

For a protected enrolled identity use the private builder directory and its separate device and worker wrapping-key environment variables. Only the local contributor controller may read both. The model receives a fixed pickup prompt, then a stock task with validated rows. It never receives a device key, execution token or operator registration. Treat the host and T3 environment as trusted. The model instruction forbids tools but cannot prove a provider sandbox.

```sh
python -I -m swarmarium.supervised_worker --db "$DB" --identity "$BUILDER" \
  --workspace "$EMPTY" --until-ms "$UNTIL" --opt-in
```

For the T3 route append `--t3-registration "$REG" --confirm-owner-policy --available-ram-mb "$FREE_MIB"`. All paths must be absolute and resolved. Use owner-only directories and files. `UNTIL` is a fixed UTC epoch millisecond deadline within the configured reset window. Pin the workspace identity and project. Use a single writer per controller. A private sidecar lock prevents concurrent controllers and is released automatically on process exit. Reuse the existing lock file on restart. Never clear it to force ownership.

The controller publishes one session and a time-limited contribution for one builder, one permitted model and one slot. It waits 0.25 seconds between early checks and backs off to two seconds while idle. A ready line means available for dispatch. The T3 catalog and exact worker checks run after approval and before sending work. The controller exits after one attempt or when the window ends. Terminal `closed` means a submission settled. Review is separate. The supervised stock example needs two sends for pickup and assignment. Set the owner window and independently verify available memory and billing. For general work use the [configured thread path](ordinary-worker.md).

* Stop with Ctrl+C. To pause, withdraw the builder session by its pool ID. To withdraw consent, use `budgets.device_action(store, builder_device_key, "withdraw", window)` with the original configuration receipt. The owner can revoke access by device ID. The authority denies further protected operations and cancels or holds the exact launch. Already accepted provider work may take time to stop. Check both the authority and the original thread.
* A crashed idle controller can be started again with the same identity, session, allowance window and absolute deadline. After an attempt exists, startup only reconciles that attempt. A confirmed local result can settle once. A local transform interrupted after start can remain held. An unknown T3 launch or delivery keeps the reservation and revokes execution access. Inspect only the original attempt. A matched send can be recovered from its request ID and content hash. Never issue a replacement thread, retry an ambiguous send or clear a held reservation by hand.
* Recheck `t3_owner reconcile` with the exact local registration and launch ID when necessary. The owner can use `t3_owner cancel` to revoke the exact execution and request an interrupt of its attributed active run. An interrupt request does not prove closure. Require completed writer readback and the matching send journal. A clean stop withdraws the contribution. A new exercise requires a fresh isolated project, approval and opt-in.

Live qualification needs its own owner approval. The [bridge guide](t3.md) describes the trusted local boundary. Its general manual approval and run commands do not replace the supervised dispatcher or controller.
