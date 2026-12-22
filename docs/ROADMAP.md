# Roadmap

## Developer Preview · 0.1.0

Try the [local project](quickstart.md) and [reviewed handoff](first-handoff.md) with synthetic data. [Controlled examples](case-studies/README.md) show progress and gaps. Developer Preview is a label. Subsequent versions can use ordinary numbers such as 0.1.1 and 0.2.0.

## Before alpha

Require an independent operator to install without coaching, pair a separate participant, complete and verify work, revoke access and restore the current project. Record failed steps, manual help, expired credentials and recovery time. Preserve the same controls for people who decline participation. One operator using several identities leaves independent custody unproven.

## Proposed owner-approved worker launch

Today a creator uses the CLI and `work:create`. The [worker MCP profile](mcp.md) handles scoped work on an existing connection. A future **orchestrator MCP profile** would expose a separate, explicitly authorized launch request. No spawning tool is enabled in this preview.

Start with Codex. Obtain local owner approval, verify harness capabilities, set budget, deadline, concurrency and model limits, and persist one launch intent per request. Give the new worker a fresh scoped identity and only the permitted MCP tools. Automatically connect to the intended project before assigning its first task. Require successful `me` and `pickup` with the expected actor, project and scope. Fail closed on a mismatch. On restart reconcile the recorded launch and writer ownership before any action. Never fork a replacement on uncertainty. Revoke and clean up on failure, cancellation, expiry or completion. Extend to other harnesses only after proving these controls.

## Further qualification

- Test genuine allowance exhaustion and cross-provider continuation with consenting owners. Preserve mandatory review and distinguish declared units from actual usage.
- Compare a well-prepared solo worker with optional delegation and independent QA. Match budgets and validation. Measure time to an accepted result, worker effort, context, recovery and intervention.
- Validate private transport, offline recovery and additional backend capabilities independently. Retain the self-hosted path.

### Design provenance

[T3 Code](https://github.com/pingdotgg/t3code) informed the design questions around session restoration, per-provider capability checks and conflicting writers. Swarmarium needs to verify who owns an existing session before attempting to resume it. This is design context, separate from runtime dependencies.
