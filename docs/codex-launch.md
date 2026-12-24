# Owner-local Codex launch

A creator with an `--allow-launch` grant can request one worker for one order. The project owner decides each request on enrolled SQLite, then runs it on this computer. The approval names one of two routes, and a launch approved for one never runs on the other.

| Policy `daemon` | What it does |
| --- | --- |
| `configured-thread` | Sends the order once to an existing Codex thread you own and returns its final answer for independent review. |
| `dedicated-stdio` | Creates a new isolated thread and proves its scoped `me` and `pickup` without inference. It cannot do the work yet. |

Both run on macOS and Linux. Windows is refused before any approval or connection.

## Run an approved order on your existing thread

This uses the same adapter as [ordinary workers](ordinary-worker.md). The thread keeps its own instructions, permissions, tools, effort and plugins. Nothing is written to the Codex configuration, and no worker credential is written to disk.

You need a paired builder with a current session (`harness: codex`) and budget offer, a separately enrolled reviewer, and an idle thread that no other Codex process has open. Create a private registration file:

```json
{
  "enabled": true,
  "allow_inference": true,
  "billing": "owner-configured",
  "account": "YOUR_CHATGPT_USER_ID",
  "billing_account": "YOUR_CHATGPT_ACCOUNT_ID",
  "backend_origin": "https://chatgpt.com",
  "plan": "plus",
  "profile": "execution",
  "model": "THE_THREADS_MODEL_ID",
  "cli": "/absolute/path/to/codex",
  "home": "/Users/you/.codex",
  "thread": "THE_EXACT_THREAD_UUID",
  "cwd": "/absolute/path/of/the/thread",
  "requester": "YOUR_CREATOR_AGENT_ID",
  "expires_at_ms": 0
}
```

`requester` is the enrolled creator that is also you. This thread has your general access, so it refuses anyone else's orders. Use a [project contributor](ordinary-worker.md#shared-work) for those. `billing` is `owner-configured`, or `owner-attested-included-subscription` to require evidence of included usage.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json --preflight
python -m swarmarium.codex_launch --registration /absolute/registration.json --generation
```

`--preflight` opens the thread and checks its account, home, directory, model and usage. It sends no turn. Copy the generation into a private policy file with `"daemon": "configured-thread"` and `"workspace"` set to the registered `cwd`. The other policy fields are the same as in the [dedicated example](#prepare-for-zero-turn-qualification). Then decide and run:

```sh
python -m swarmarium.orchestration --db /absolute/authority.db inspect LAUNCH_ID
python -m swarmarium.orchestration --db /absolute/authority.db approve LAUNCH_ID REQUEST_DIGEST \
  --policy /absolute/policy.json --registration /absolute/registration.json
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id LAUNCH_ID --run
```

Approval repeats the preflight. If the launch could not run as approved, the command says why and records nothing. A busy thread does not block approval. `--run` then refuses, keeps the approval, and can be tried again when the thread is idle.

The turn receives the order's title, description and payload. If the thread asks to run a command or change files, the request appears in the terminal. Type `yes ID` or `no ID`. It stays pending until you answer, cancel the launch or reach `max_seconds`. The reviewer finds the exact answer in the submission's `test_evidence.text`, with its hash as the artifact.

### Stop or recover

`cancel LAUNCH_ID`, Ctrl-C and `max_seconds` stop the exact turn and settle it. A refusal before the send settles at zero. A turn that started counts as one request.

If the runner or computer stopped, use the same registration:

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id LAUNCH_ID --cleanup
```

This finds the one request by its ID in the thread and never sends again. A complete answer is submitted once if the launch is still authorized. Otherwise the launch closes and the answer stays in the thread. `SESSION_UNAVAILABLE` means the builder's session lapsed. Publish it again and repeat. `UNCONFIRMED_DELIVERY` means that the send may have happened but the thread does not show it. That launch and its reservation stay unresolved, because absence from the history does not prove that nothing ran.

## Prepare for zero-turn qualification

The rest of this page covers `dedicated-stdio`. Its new thread would hold the owner's built-in tools next to the scoped ones, and nothing yet proves how the two are separated. Approving it for real work is refused with `native_builtin_tool_isolation_unproven`. Approve only the probe with `--zero-turn`. A completed probe revokes the grant, settles zero requests and never releases the assignment.

Use a dedicated, disposable project and builder, a separately enrolled reviewer, and a current builder session and budget offer. The authority must run on the exact HTTP loopback endpoint in the local registration. Install Swarmarium with the `peer` and `mcp` extras in an approved environment. Use a current-user-only SQLite file, local registration file, Codex home and scratch root. The transport currently checks POSIX process ownership and is restricted to macOS and Linux.

Use the authorized Codex home and verify its account and billing identifiers independently. Pin the actual configuration file. The requested model and effort must agree with the configuration. Avoid a conflicting `swarmarium` MCP registration. Existing instructions and tools remain the operator’s responsibility. Use `owner-configured` for the owner's billing policy or `owner-attested-included-subscription` to require evidence of included usage. Swarmarium never copies a login.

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
python -m swarmarium.orchestration --db /absolute/authority.db approve LAUNCH_ID REQUEST_DIGEST --policy /absolute/policy.json --zero-turn
python -m swarmarium.orchestration --db /absolute/authority.db decline LAUNCH_ID REQUEST_DIGEST
python -m swarmarium.orchestration --db /absolute/authority.db cancel LAUNCH_ID
```

Once the dedicated native process is explicitly authorized for a zero-turn exercise, run one approved qualification.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id APPROVED_LAUNCH_ID --zero-turn
```

The command reports `zero_turn_proven` only after the one exact thread reports the required scope and empty pickup and the owned native process and its original process group are gone. No provider inference occurs. Inspect the launch through the owner authority to see the persisted transitions. The zero-turn attempt consumes that launch approval.

## Held attempts

A lost creation response, unknown writer or unverified usage stays held with its original reservation. The execution grant is revoked. A persisted attempt never starts another thread or sends the pickup hint again. If the writer is still present or settlement is uncertain, keep the attempt’s private lock and reconcile only the exact owned target. The CLI intentionally does not resume launch targets from a later process. It performs no title-based lookup and has no automatic fallback. After a proven closure, or a refusal before dispatch, an owner may explicitly choose a currently enrolled thread through the existing authorization and activation path.

A refusal before `thread/start` settles at zero and releases the lease once the runner confirms closure of its own process group. If the writer may still be present, the launch stays held and keeps its reservation and lock. A missing creation reply is also held, even after the local process exits.

## Reconcile an expired admission and recover local files

Use the exact original private registration. Its generation and paths must still match the approval, and the registration may be expired. If the runner stopped before dispatch, `--cleanup` reconciles the admission once its authority deadline has passed. The authority revokes the execution grant, records zero usage and releases the matching lease. Before the deadline, the owner can cancel the admitted request explicitly. Status and inspect calls only read the record. An expired dispatch still requires proof of what happened to its writer and usage.

```sh
python -m swarmarium.codex_launch --registration /absolute/registration.json \
  --db /absolute/authority.db --launch-id LAUNCH_ID --cleanup
```

Recovery checks settlement and the exact attempt ID in the private home lock. Pre-dispatch file recovery requires the complete staging tag tied to the original registration and authority database. Current runners hold that database's SQLite writer lock during local staging. Legacy or incomplete locks cannot establish that staging stopped.

Cleanup removes the attempt's credential files and empty scratch directories. It refuses changed locks, links, unexpected files, and attempts without proven closure. It starts no Codex process. `predispatch_reconciled` confirms ledger settlement when the command finds no scratch or lock to remove. A repeat after dispatched cleanup reports `local_scratch_already_clean` if both paths are absent. After pre-dispatch cleanup, the removed tag no longer establishes that the writer used the staging guard. A repeat conservatively reports `local_cleanup_closure_unproven` and makes no changes.

For offline verification from a source checkout with development dependencies, run `python -B -m pytest -p no:cacheprovider tests/test_codex_launch.py`. The dedicated tests use deterministic native replies. The configured-thread tests run the owner commands against a stand-in app-server process over a real pipe. Both use actual enrolled SQLite transitions, including cancellation, recovery and independent review. They never start Codex. A passing offline test does not qualify a native build or funded account.
