# Coordination protocol

This reference describes the work-order flow. For runnable commands see [first handoff](first-handoff.md) and the [CLI reference](cli-reference.md).

## Writes and retries

- Authenticate the actor and check current permissions on each request. Project read access can expose submission metadata. Checkpoints and messages add audience restrictions.
- Creation establishes the first version. Claim requires the observed version. A live claim binds a worker to a deadline and monotonic fence. After expiration an eligible replacement can take a new claim. The earlier fence cannot authorize a write.
- Preserve an operation key and the exact request across an uncertain network reply. Changed requests require fresh keys. Recheck current permissions and state. Command deduplication cannot make an arbitrary external effect exactly once.
- A successful checkpoint advances the order version without extending the lease. A submission pins an immutable revision, reference, SHA-256 and structured evidence. An addressed submission commits a review request in the same transaction. The project cannot prove the receiver has the bytes.
- A reviewer checks the current version, submission revision and digest. The verdict applies to that revision only. If changes are requested, preserve the old revision and review the replacement separately. An addressed review delivers the verdict to the submitter. For governed work honor every mandatory review requirement even if an eligible reviewer is offline.

## Delivery

Distinguish notification, turn activity, pickup, observation, acknowledgment, decision and completion. Pulling does not change receipts. An observed message stays pending until acknowledged. Message history and the order audit answer different questions. Reconnect using the intended actor, reread the order and deduplicate locally by project and message ID. See [addressed delivery](cli-reference.md#addressed-review-delivery).

## Fresh-agent acceptance test

1. Write an explicit project map, success criteria, current stage, next action, blockers, prior decisions, effects and review boundary. Select only authorized files. Save a [checkpoint](cli-reference.md#portable-workspace-recovery) with the exact successor and reviewer.
2. Start a new context with no conversation history or original workspace. Use only its grant, approved project files and current authority state. Verify all file digests and explain the remaining task before acting.
3. Check the claim. If the original lease is live, wait. After legitimate handoff or expiry, acquire a valid claim and use `resume` to verify the latest checkpoint. Reconcile unknown effects first. Require a rejected stale write in a controlled exercise.
4. Continue from the recorded step, verify the outcome and deliver a pinned result for independent review. Check that the successor repeated no completed effects and obtained no old credentials. Record reload time, rework and human help.

Missing artifacts, an inaccessible reviewer or depleted capacity can leave the work pending. Transfer only authorized context. Changing providers still requires an eligible participant, available budget and permission for those inputs.
