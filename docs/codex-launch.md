# Owner-local Codex launch

Swarmarium can record and approve a request for one Codex worker on enrolled SQLite. The owner can run an explicit zero-turn qualification against an isolated Codex app server. It checks the exact empty native thread and proves its scoped `me` and `pickup`. A completed qualification revokes the grant and settles zero requests. It never releases the assignment.

The current native adapter keeps `--run` disabled. Normal Codex threads expose an MCP inventory, which covers only MCP. The native dynamic-only mode suppresses MCP along with built-in tools. The launcher needs a verified native mode that enforces the full approved tool surface while preserving thread-bound MCP. The subscription and inference gate also requires an affirmative included-usage response for the approved account without credits. Each of those gates is independent of an owner’s approval. Ordinary work remains available through the existing pull path.

## Prepare for zero-turn qualification

Use a dedicated, disposable project and builder, a separately enrolled reviewer, and a current builder session and budget offer. The authority must run on the exact HTTP loopback endpoint in the local registration. Install Swarmarium with the `peer` and `mcp` extras in an approved environment. Use a current-user-only SQLite file, local registration file, Codex home and scratch root. The transport currently checks POSIX process ownership and is restricted to macOS and Linux.

Provision the Codex home independently for the explicitly approved ChatGPT subscription and keep it separate from ordinary profiles and workspaces. Supply the exact user and billing account IDs returned by the native `account/read`. The adapter requires the top-level `userId` and the billing identity in `workspaceRouting`. A build that omits either identity stops. Keep ordinary credentials, browser sessions, provider keys, previous Codex sessions, hooks, instructions and plugins outside the isolated work environment. Credentials are accessed by the native client through its dedicated home. Swarmarium does not import or copy a Codex login.

Give the dedicated home a private `config.toml` with only the following fields. Replace the model and effort with the registration values. The launcher checks both the file and the native effective configuration, rejects additional active config layers except packaged defaults, and uses one new empty workspace per attempt.

```toml
model = "APPROVED_EXACT_MODEL_ID"
model_provider = "openai"
model_reasoning_effort = "low"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
forced_login_method = "chatgpt"
cli_auth_credentials_store = "file"

[features]
shell_tool = false
```

Create a private owner registration with these fields, replacing every placeholder and setting a future expiry. `cli_sha256`, `python_sha256` and `config_sha256` are the SHA-256 hashes of the executable files and config. `user_agent` is the exact reviewed native `initialize` response. Set `platform` to `macos` or `linux`. The profile is an owner-local label for this single home.

```json
{
  "enabled": true,
  "allow_inference": false,
  "billing": "owner-attested-included-subscription",
  "account": "APPROVED_CHATGPT_USER_ID",
  "billing_account": "APPROVED_CHATGPT_ACCOUNT_ID",
  "backend_origin": "https://chatgpt.com",
  "plan": "plus",
  "platform": "macos",
  "profile": "execution",
  "model": "APPROVED_EXACT_MODEL_ID",
  "effort": "low",
  "cli": "/absolute/path/to/native/codex",
  "cli_sha256": "EXACT_CODEX_EXECUTABLE_HASH",
  "user_agent": "EXACT_NATIVE_USER_AGENT",
  "home": "/absolute/path/to/dedicated/codex-home",
  "config_sha256": "EXACT_CONFIG_TOML_HASH",
  "python": "/absolute/path/to/venv/bin/python",
  "python_sha256": "EXACT_PYTHON_EXECUTABLE_HASH",
  "scratch": "/absolute/path/to/private/launch-scratch",
  "gateway": "http://127.0.0.1:9800",
  "expires_at_ms": 0
}
```

Compute the generation before approving the launch. This command reads the local pin without starting Codex.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json --generation
```

Copy the registration account, profile, scratch directory and reported generation into a private policy file. Set the reset instant to the builder's exact current offer, in Unix epoch milliseconds. Replace illustrative values with the approved reviewer, pool and limits.

```json
{
  "account": "APPROVED_CHATGPT_USER_ID",
  "daemon": "dedicated-stdio",
  "profile": "execution",
  "workspace": "/absolute/path/to/private/launch-scratch",
  "generation": "REPORTED_REGISTRATION_GENERATION",
  "reviewer_actor_id": "ENROLLED_REVIEWER_ID",
  "pool": "LOCAL_OFFER_POOL",
  "unit": "requests",
  "reset_at_ms": 0,
  "min_ram_mb": 512,
  "max_seconds": 60,
  "max_turns": 1,
  "tools": ["me", "pickup", "get_work_order", "record_receipt", "submit_work_order"]
}
```

Inspect the request and confirm its digest, model, builder and order. Choose either approval or decline for the pending request. The owner can cancel a launch later. A cancellation after dispatch can remain pending while the runtime or usage is unverified.

```sh
python -m swarmarium.orchestration --db /absolute/authority.db inspect LAUNCH_ID
python -m swarmarium.orchestration --db /absolute/authority.db approve LAUNCH_ID REQUEST_DIGEST --policy /absolute/policy.json
python -m swarmarium.orchestration --db /absolute/authority.db decline LAUNCH_ID REQUEST_DIGEST
python -m swarmarium.orchestration --db /absolute/authority.db cancel LAUNCH_ID
```

Once the dedicated native process is explicitly authorized for a zero-turn exercise, run one approved qualification.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id APPROVED_LAUNCH_ID --zero-turn
```

The command reports `zero_turn_proven` only after the one exact thread reports the required scope and empty pickup and the owned native process and its original process group are gone. No provider inference occurs. Inspect the launch through the owner authority to see the persisted transitions. The zero-turn attempt consumes that launch approval. Any later field run requires a new request and approval as well as native qualification.

## Held attempts

A lost creation response, unknown writer or unverified usage stays held with its original reservation. The execution grant is revoked. A persisted attempt never starts another thread or sends the pickup hint again. If the writer is still present or settlement is uncertain, keep the attempt’s private lock and reconcile only the exact owned target. The CLI intentionally does not resume ephemeral threads from a later process. It performs no title-based lookup and has no automatic fallback. After a proven closure, or a refusal before dispatch, an owner may explicitly choose a currently enrolled thread through the existing authorization and activation path.

A refusal before `thread/start` settles at zero and releases the lease once the runner confirms closure of its own process group. If the writer may still be present, the launch stays held and keeps its reservation and lock. A missing creation reply is also held, even after the local process exits.

## Reconcile an expired admission and recover local files

Use the exact original private registration. Its generation and paths must still match the approval, and the registration may be expired. If the runner stopped before dispatch, `--cleanup` reconciles the admission once its authority deadline has passed. The authority revokes the execution grant, records zero usage and releases the matching lease. Before the deadline, the owner can cancel the admitted request explicitly. Status and inspect calls only read the record. An expired dispatch still requires proof of what happened to its writer and usage.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id LAUNCH_ID --cleanup
```

Recovery checks settlement and the exact attempt ID in the private home lock. Pre-dispatch file recovery requires the complete staging tag tied to the original registration and authority database. Current runners hold that database's SQLite writer lock during local staging. Legacy or incomplete locks cannot establish that staging stopped.

Cleanup removes the attempt's credential files and empty scratch directories. It refuses changed locks, links, unexpected files, and attempts without proven closure. It starts no Codex process. `predispatch_reconciled` confirms ledger settlement when the command finds no scratch or lock to remove. A repeat after dispatched cleanup reports `local_scratch_already_clean` if both paths are absent. After pre-dispatch cleanup, the removed tag no longer establishes that the writer used the staging guard. A repeat conservatively reports `local_cleanup_closure_unproven` and makes no changes.

For offline verification from a source checkout with development dependencies, run `python -B -m pytest -p no:cacheprovider tests/test_codex_launch.py`. The tests use deterministic native replies and actual enrolled SQLite transitions, including scoped calls, cancellation and independent review. They never start Codex. A passing offline test does not qualify a native build or funded account.
