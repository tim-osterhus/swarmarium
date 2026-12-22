# Earlier T3 Code evaluation

For the opt-in 0.3.0 message bridge, see [T3 Code on a trusted host](t3.md). The limits below describe only the earlier evaluation and its separate conditional transport.

Private experiment on the 0.2.0 base. Standalone Swarmarium, its CLI, native launch holds and dependency set are unchanged. There is no live launch, worker enrollment, messaging or stop switch in this adapter. The supported live operation here is a local read-only diagnostic.

## Diagnostic

Use only a disposable T3 Code 0.1.17 environment on trusted loopback with exactly one isolated, empty test project, no linked targets in use, no tracked folders, scripts, user data or shared agents. [T3's outside-agent guide](https://github.com/pingdotgg/t3code/blob/7d83e0cad934e53da313b1e4e410695d9706669d/docs/user/outside-agents.md) describes authorization. An outside client's access covers its environment. A filter on a project is insufficient isolation.

The operator supplies a short-lived outside-agent registration using their own approved T3 client. The probe neither signs in nor refreshes. Keep the file and its enclosing directory accessible only to that operator. Use a fresh private directory, 0700 and 0600 on Unix or the equivalent owner-only Windows ACL. The JSON object must have exactly these fields.

| Field | Meaning |
| --- | --- |
| `port` | Integer loopback listener port from 1024 to 65535, independently verified to belong to this test instance |
| `environment` | Expected T3 environment ID |
| `project` | Expected T3 project ID |
| `bearer` | Temporary outside-client access token, supplied privately by that client |

Never use a provider login, browser cookie or Swarmarium credential here. Never place the registration in a repository, prompt, URL, log or worker context. The operator must control both ends of local HTTP. Use the installed candidate in its own environment.

```sh
python -I -B -m swarmarium.t3_mcp --registration /private/disposable/registration.json
```

The probe only posts to `127.0.0.1` at `/mcp`. It permits JSON replies for the observed MCP 2025-06-18 profile, refuses redirects, requires the expected server and single-project identity, and reports tool shapes and model availability. A zero exit means the diagnostic ran. Even a matching catalog cannot attest the effective model, effort, funding, exclusive writer or visible tools. Both `worker_binding_proven` and `live_turns_enabled` remain false. A held result requires investigation, never a retry against another endpoint. Revoke the test consent at its issuer, check denial, discard the private registration and retire only this disposable target.

## Lifecycle tested offline

Run `python -I -B -m pytest -q tests/test_t3_mcp.py tests/test_t3_evaluation.py` in this checkout with pytest, MCP and cryptography installed. Require no skips. No T3 instance or model account is needed. The stdio case uses real Swarmarium MCP, a loopback gateway and SQLite. A deterministic program computes the answer. T3, the host binding, model and conditional controls are fixtures.

1. Require an explicit session opt-in, owner approval bound to the project, account and outside session, exact device offer, live worker, distinct reviewer and one request. Reuse the transactional claim, grant, reservation and fencing authority.
2. Persist dispatch intent before the first external call. Model only `codex`, `gpt-6.2-sol`, `reasoningEffort=medium`, supervised permissions and a fixed title with generation disabled. [Idle launch](https://github.com/pingdotgg/t3code/blob/7d83e0cad934e53da313b1e4e410695d9706669d/apps/server/src/mcp/toolkits/project/tools.ts#L166-L222) omits message and attachments. Read the exact thread back and reject history, waiting questions, other work or configuration drift.
3. Require an independently proven worker-only tool set. Check the new execution grant's exact `me`, empty `pickup`, pre-release work denial and forbidden orchestrator action before releasing the assignment. Only a fixed pickup hint crosses the control channel. The worker retrieves its one assignment from Swarmarium. Submission, reviewer decision, writer closure and settlement are separate.
4. [T3's control contract](https://github.com/pingdotgg/t3code/blob/7d83e0cad934e53da313b1e4e410695d9706669d/packages/contracts/src/orchestratorMcp.ts#L631-L723) supports run-specific wait and interrupt. Direct send lacks an atomic idle or expected-run condition. The fixture models these extra guarantees. A read followed by a send has a race. Queue promotion first requires a queued message. CLI start requires a prompt and CLI send can answer a pending question. None is a safe fallback.
5. Resolve ambiguous launch by exact project and original `clientRequestId` in the same outside session. A missing result is inconclusive. Use independent delivery-to-run evidence for a lost send. Never redispatch, guess by title or clear another writer. After a hard controller exit, establish that the old writer is gone and explicitly cancel an abandoned attempt. Only interrupt an attributed run by its exact ID, once. Uncertain attempts retain reservations until closure and usage are proven. A submitted result survives reconciliation.

## Gate before any live turn

A trusted host must verify the actual provider, model and effort, included entitlement, tool restrictions, disabled extra inference, durable session identity and writer exclusion. It must securely attach and exercise a fresh scoped worker inside that exact target before any prompt, support conditional send and steering, and attest delivery, termination and consumption. Stock outside-agent access alone did not prove these guarantees. Keep the evaluation private until a disposable real trial demonstrates them. No shared configuration or service changes are required to discard this checkout.
