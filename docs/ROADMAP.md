# Roadmap

## Developer Preview · 0.1.0

Try the [local project](quickstart.md) and [reviewed handoff](first-handoff.md) with synthetic data. [Controlled examples](case-studies/README.md) show progress and gaps. Version 0.1.0 was the initial Developer Preview.

## Before alpha

Require an independent operator to install without coaching, pair a separate participant, complete and verify work, revoke access and restore the current project. Record failed steps, manual help, expired credentials and recovery time. Preserve the same controls for people who decline participation. One operator using several identities leaves independent custody unproven.

## Scoped orchestration · 0.2.0 Developer Preview

A creator can keep using the CLI and `work:create`. The [worker MCP profile](mcp.md) handles work on an existing connection. The [orchestrator MCP profile](orchestration-mcp.md) opens orders and reads scoped status. A separate grant exposes owner-gated worker requests during [offline Codex launch evaluation](codex-launch.md). Native-client interoperability and live launch remain qualification gates.

Start with Codex. Obtain local owner approval, verify harness capabilities, set budget, deadline, concurrency and model limits, and persist one launch intent per request. Give the new worker a fresh scoped identity and only the permitted MCP tools. Automatically connect to the intended project before assigning its first task. Require successful `me` and `pickup` with the expected actor, project and scope. Fail closed on a mismatch. On restart reconcile the recorded launch and writer ownership before any action. Never fork a replacement on uncertainty. Revoke and clean up on failure, cancellation, expiry or completion. Extend to other harnesses only after proving these controls.

## T3 Code · 0.3.0 Developer Preview

The optional [T3 bridge](t3.md) lets a local owner launch one scoped worker. A controlled test with T3 Code 0.1.5 and GPT-6.2 Sol Medium verified automatic enrollment, a follow-up delivered to the active run, review of the updated answer and a single settlement after reconnecting. The test used a synthetic order and separate roles under one operator. Other T3 versions, models and independent operators still need qualification.

## Owner agents and delegation · 0.4.0 Developer Preview

An owner can connect an [existing agent thread](ordinary-worker.md) with its usual tools and permissions, or approve one [Codex launch](codex-launch.md) on it. [Standing policies](standing-policy.md) let a designated dispatcher admit matching orders. [Capability selection](capability-selection.md) and the [supervised handoff](supervised.md) hold work when consent, access, budget or proof is missing. Evidence so far comes from offline tests with synthetic owners. Independent owners on separate machines, live provider work and an enforced shared-project environment still need qualification.

## Further qualification

- Test genuine allowance exhaustion and cross-provider continuation with consenting owners. Preserve mandatory review and distinguish declared units from actual usage.
- Compare a well-prepared solo worker with optional delegation and independent QA. Match budgets and validation. Measure time to an accepted result, worker effort, context, recovery and intervention.
- Validate private transport, offline recovery and additional backend capabilities independently. Retain the self-hosted path.

### Design provenance

[T3 Code](https://github.com/pingdotgg/t3code) informed the design questions around session restoration, per-provider capability checks and conflicting writers. Swarmarium needs to verify who owns an existing session before attempting to resume it. This is design context, separate from runtime dependencies.
