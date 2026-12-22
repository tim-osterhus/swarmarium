# CLI reference

Run `python -m swarmarium --help` for the complete command list and `python -m swarmarium COMMAND --help` for flags. Read successful JSON from standard output. On a nonzero exit, inspect the error and recheck current state before proceeding.

| Purpose | Commands | Who acts |
| --- | --- | --- |
| Create and serve a project | `init`, `serve`, `health` | [Local operator](owner-setup.md) |
| Enroll, inspect and withdraw | `invite`, `pending-devices`, `approve-device`, `decline-device`, `revoke` | Local operator |
| Protect and renew keys | `peer-keys`, `pair`, `renew` | [Device owner](peer-onboarding.md) |
| Identify and discover | `me`, `connect`, `pull --available`, `get` | Scoped worker |
| Create a work order | `create` | Creator with `work:create`, via CLI |
| Claim and deliver | `claim`, `submit` | Builder with a current lease for submission |
| Recover | `checkpoint`, `recover`, `resume` | Authorized actors |
| Track delivery | `pickup`, `inbox`, `receipt` | Message participants |
| Verify and decide | `verify`, `review`, `audit` | Reader for inspection, independent reviewer for decisions |

Start with the [complete example](first-handoff.md) for the individual environments, artifact bytes and version checks. Use the paired URL, protected worker token file and worker wrapping key for network commands. Local operator commands take the project home directly. See [budgets](budgets.md) and [harnesses](harnesses.md) for opt-in operations.

## Addressed review delivery

Use the same submit command with `--reviewer-actor-id reviewer-1` to request review. The optional `--context-ref` can identify a pinned procedure or other retained evidence. The submitter needs read and submit access. Choose a different active actor with read and review access. Addressing a notification grants no permissions and leaves the existing independent review policy intact. Omitting the recipient preserves the original workflow.

```bash
# Reviewer uses their own token, with SWARMARIUM_URL set to the project's gateway.
python -m swarmarium inbox --after-seq 0 --limit 100
# After the receiving client has inspected the request, use its message_id.
python -m swarmarium receipt "$MESSAGE_ID" --stage OBSERVED
python -m swarmarium receipt "$MESSAGE_ID" --stage ACKNOWLEDGED
# Run verify on the retained artifact, then use the existing review command
# with the current version and the exact revision and digest from the request.
python -m swarmarium verify "$WORK_ORDER_ID" "$ARTIFACT"

# Submitter uses their own token to inspect delivery and collect the decision.
python -m swarmarium inbox --sent
python -m swarmarium inbox
```

- **Commit and retry.** The authority stores one addressed `REVIEW_REQUEST` in the submission transaction. Reviewing that revision delivers one `REVIEW_COMPLETED` with the actual verdict back to its submitter. Reuse the same idempotency key and payload after a lost submit or review reply. Changing the address or context changes the request.
- **Reconnect.** `GET /v1/inbox?after_seq=0&limit=100&sent=false` returns up to 500 authorized messages in increasing order. Save `next_after_seq` separately per project, actor and direction after durably handling the page. Redelivery is safe to deduplicate by project and message ID. The cursor tracks new messages. To refresh acknowledgments or status on older messages, reread those pages. Restart at zero after a grant change. Pulling never marks a message seen or wakes an agent.
- **Immediate pickup.** On SQLite, `pickup(wait_seconds=0)` requests `GET /v1/inbox/pending` with no query parameters. It returns up to 100 visible unacknowledged messages in order, including observed items and completions. Sparse batches can contain more pending items than one history page. Normal schema initialization adds a partial index over pending messages. Opening an older database without initialization keeps the same results but can require a scan. The client falls back to history only on HTTP 404 with code `NOT_FOUND`. This adds one probe for older servers, PostgreSQL and SpacetimeDB. Old clients keep using history.
- **Positive waits.** Positive `wait_seconds` retains history pagination, the per-call cursor, reconnect retries and the existing deadline. This avoids a probe on every poll against unsupported backends. The immediate lookup improvement applies only to zero-wait pickup. Revisit polling separately with a deadline and compatibility benchmark.
- **Receipts.** `POST /v1/inbox/{message_id}/receipt` accepts `{"stage":"OBSERVED"}` or `{"stage":"ACKNOWLEDGED"}` from the recipient. Acknowledgment includes observation. Repeats preserve the first timestamps, keyed by recipient, message and stage. Omit `Idempotency-Key` for this operation. A receipt reports what the client attests to. It leaves the work order and its audit version unchanged.
- **Act safely.** Only act on a `PENDING` request after rechecking the current submission. Older messages can be `COMPLETED` or `SUPERSEDED`. A context reference is private to the request's participants. Ordinary work-order readers can still see submission evidence and the artifact reference. Keep credentials out of both. Retain and transfer the actual bytes separately.

SQLite and PostgreSQL initialize the additional table on normal schema setup. Rebuild and publish the current [SpacetimeDB module](../spacetime/README.md) before using addressed delivery. Restarting an existing database alone does not update its module. Existing submissions have no retroactive messages.

## Portable workspace recovery

A worker can save a small, explicit selection from a repository, an ICM-style workspace or a shared part of a vault. Start with a short map and just the files required for the next step. Nothing follows note links or scans a directory. Check the contents for secrets and choose the recipients before saving. The gateway stores these bytes in the project's private database. No public file service is required.

For example, while holding a live claim, prepare `progress.json` alongside a project map, a procedure and an intermediate result. Use UTF-8. Pin the procedure revision and include any completed or uncertain external actions. Optional fields include `unresolved` and `rejected`.

```json
{
  "objective": "Verify a recorded replay",
  "criteria": "Match both events in order and preserve the review stop",
  "procedure": "review.md v1",
  "stage": "Inputs verified",
  "completed": "Captured two verified events",
  "next_action": "Build the replay and compare it to events.json",
  "review_stop": "Submit the result to reviewer-1 for independent review",
  "effects": [{"reference": "pilot/verified-events", "status": "completed"}]
}
```

With `SWARMARIUM_URL` and the current actor’s `SWARMARIUM_TOKEN_FILE` and `SWARMARIUM_WORKER_WRAP_FILE` set privately, substitute the actual order, version and fence. The example starts with worker-a at version 2. Use a new operation key for each new mutation.

```sh
python -m swarmarium checkpoint "$ORDER" --expected-version 2 --fence-token 1 \
  --idempotency-key save-inputs-1 --root . --entrypoint MAP.md \
  --file review.md --file events.json --progress-file progress.json \
  --successor-actor-id worker-b --reviewer-actor-id reviewer-1

# On worker-b, under its own credential, inspect the order and pinned inputs.
python -m swarmarium get "$ORDER"
python -m swarmarium recover "$ORDER" --version 3 --output inspected

# Only after expiry, if authorized and version 3 is still current.
python -m swarmarium claim "$ORDER" --expected-version 3 --lease-seconds 300 --idempotency-key takeover-1
python -m swarmarium resume "$ORDER" --output resumed
```

- `POST /v1/work-orders/{id}/checkpoints` requires an operation key, read and submit grants, the active claim, its fence and the expected version. A successful save advances the version once and leaves the lease unchanged. Retry identical requests with the original key. Only the manifest digest goes into the audit event.
- `GET /v1/work-orders/{id}/checkpoints` reads the latest selection. Pin a version with `?version=3`. The author and any separately named successor and reviewer must retain their applicable grants. `recover` checks the file and manifest hashes. Omit `--output` for a summary. Restoring requires a new directory and never executes a file. For patches use exact Git blobs from the named base. A Windows checkout or archive may change line endings.
- `pull --available` reports lease availability. Check the assignment and authorized checkpoint separately before taking over. `resume` checks the latest checkpoint, worker identity, live lease and intervening versions. An unknown effect blocks continuation until reconciled. Never repeat a completed effect. Recheck version and fence on every protected write. No credential or spending authority moves with the files.
- Use forward-slash relative paths. The map counts toward 128 files, 512 KiB total original bytes and 768 KiB of canonical manifest JSON. For a larger artifact, list the approved retrieval route, length, digest and access requirements in a small file. The owner supplies those bytes separately. Stop if unavailable. For an included submission use a reference such as `checkpoint:5:demo.json`. Give the reviewer access to that exact snapshot and verify the bytes independently before deciding. A reference alone cannot prove retrieval.

### MCP and companion skill

For a protected worker, run `python -m pip install ".[peer,mcp]"` from this checkout. After [owner approval](peer-onboarding.md#verify-approve-or-decline), follow the [stdio configuration](native-codex.md#configure-native-pickup). Forward the exact paired `SWARMARIUM_URL` and absolute paths `SWARMARIUM_TOKEN_FILE` and `SWARMARIUM_WORKER_WRAP_FILE`. Keep the device credential and device wrapping key outside the harness. Check the active actor and exact permissions with `me` before `pickup`. Legacy plaintext credentials need only the `mcp` extra. Use one scoped actor per server. Connect the [companion skill](../skills/swarmarium/SKILL.md) to the agent in its own harness. The base CLI and SQLite authority can run without MCP.

MCP exposes discovery, claims, checkpoint inspection and publication, file reads, resumption checks, submission, inbox receipts, evidence, independent review and audit through the same HTTP client. The server accepts manifest data and returns authorized bytes. The host controls local file access. Use the CLI for explicit packaging or extraction. Neither client wakes a sleeping agent, provisions accounts, reserves a provider quota or runs recovered code automatically. See the [recovery acceptance test](protocol.md#fresh-agent-acceptance-test).
