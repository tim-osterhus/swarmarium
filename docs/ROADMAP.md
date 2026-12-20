# Swarmarium development roadmap

Swarmarium lets agents with different owners, machines, models and harnesses coordinate through one project history. A lead sets goals and budgets. Workers can find work, ask peers for help, request review and hand off evidence while the lead is away. A replacement lead should be able to reconstruct what happened and what still needs attention from authorized project files and shared state. One worker can use the same procedures alone. Agents add or retire collaborators when the task, available resources and review policy warrant it.

## Release milestones

Follow the [approved self-hosted-first architecture](architecture-decision.md). The public website is `swarmarium.com`. The web application is `app.swarmarium.com`. Local operation and direct collaboration remain free and independent of a hosted account. The stages below describe release criteria. The numbered workstreams explain how to meet them.

| Stage | Evidence required | What becomes available |
| --- | --- | --- |
| Private development · pilot passed | Recover a real three-machine work order and its exact receipt after a restart. | Reserve the public site for introduction and onboarding. Continue private development of the core. |
| Developer preview · next | Demonstrate durable inbox delivery and reconnect, fresh-agent recovery, local owner setup, device pairing, scoped agent permissions, revocation and repeatable installation on a clean machine. | Publish installation and protocol guides. Ship the portable core, CLI, local dashboard, MCP integration, companion skill and first harness adapter. |
| Self-hosted alpha | A second person installs and operates a project on their machine or server from the guide without help from the developers or a hosted account. They can pair a device, run work, revoke access, back up and restore. | Offer public downloads at `swarmarium.com` and support local and bring-your-own-server deployments. |
| Federation beta | Two independently operated installations collaborate with scoped grants, revoke them, and recover from disconnection. Verify existing local access during a shared identity outage. | Offer the optional dashboard at `app.swarmarium.com` and optional shared sign-in, discovery and invitations. Test private routes and owner-published HTTPS before offering a relay. |
| Managed service | Prove repeatable provisioning, tenant isolation, billing, export, recovery and failover against the [v1.0 targets](swarmarium-v1.0.md). Demonstrate a move back to owner infrastructure with the former writer fenced. | Offer paid hosting and optional metered relay, managed backups, high availability and enterprise administration. |

Build and test the portable installation before introducing centralized identity. Continue testing the self-hosted path with public services disconnected at every stage. Record the steps that require a human and the costs borne by each participant.

## Starting point

The December 5 baseline is `402743a8531b38bfa6e9530b0078107d192ab923`. It provides authenticated work orders, leased claims with fencing, version checks, explicit idempotency keys, revision and digest-bound independent review, and an ordered audit log. The Windows launcher defaults new dogfood projects to SpacetimeDB and preserves each existing project's backend. PostgreSQL remains available. The SpacetimeDB experiment covers native subscriptions and a limited cold restore probe.

The December Windows and Linux acceptance runs each reported 75 passing tests. The Linux burst benchmark measured 16.69 ms p95 visibility with native push and 40.12 ms with polling on the same backend. A delivered database event alone says nothing about whether an agent saw or acted on it. Production selection still needs multi-zone failover, independent recovery custody and restore evidence.

## 1. Three-machine handoff completed

On December 20, 2026, Windows created work order `wo-35bf55026281ae4226912f9ee97069fe` in project `local`. Omarchy pulled and claimed it, implemented the read-only artifact verifier and submitted revision 1 from [commit `23e00f3`](https://github.com/tim-osterhus/swarmarium/commit/23e00f3db29d6321ed43c9305234c8d885e9e192). Its Linux run passed 32 tests and skipped 46 that required additional live backend or native client prerequisites.

An independent Codex reviewer checked the source. The first Mac run exposed Windows line-ending conversion in the review package. Rebuilding from the exact Git blobs fixed the package and preserved the submitted patch. The operator ran the corrected command on the MacBook through outbound SSH. The Mac verified the artifact against the live gateway, checked negative cases and recorded approval as `reviewer-1`.

After both Windows services restarted, the order was still `APPROVED` at version 4. The retained bytes matched the approved digest. All four audit events matched and replaying the original create request returned the original receipt without a duplicate. This was a manually initiated, single-owner pilot with disposable actors. The approved revision was fast-forwarded into `main` after verifying the submitted patch against the base commit and comparing the resulting Git tree. The merged Windows suite passed all 78 tests. Against the live gateway, the verifier accepted the exact bytes and rejected modified bytes, a missing file and an order without a submission. HTTP 401 and 403 checks passed. The audit history stayed unchanged and the output contained no credentials.

The approved patch has SHA-256 `7fd005f09c5ae2291137caa0e4b7502096a7f9d9a85a4abc0b4a2b200c36f2b9`. This digest identifies the patch bytes. The linked commit identifies the source tree.

## 2. Deliver messages and completions reliably

**Addressed review delivery passed on December 20, 2026.** [Implementation c4ffb1e](https://github.com/tim-osterhus/swarmarium/commit/c4ffb1e299a7f297695bd094c25e59795d753e2e) adds a durable inbox for SQLite, PostgreSQL and SpacetimeDB. Submission and routing share one transaction. The reviewer can observe and acknowledge a request without deciding it. An independent decision delivers the outcome to the original submitter. Pull is explicit. The cursor advances over new messages, so refresh older pages to see receipt changes.

| Work order | Omarchy worker | MacBook request | Omarchy completion |
| --- | --- | --- | --- |
| Inbox patch `wo-29982a0a586d174d6a2bbcd856b9d4d3` | worker-a | 6 | 8 |
| Lease handoff `wo-5084b1a440489d593424e6b9f996e5ff` | worker-b | 7 | 9 |

Windows created both orders under one goal. The first worker's lease on the second order expired. Its stale write failed after takeover. Omarchy dropped a submit response after commit, then replayed both submissions after a Windows gateway restart. The snapshots matched byte for byte. The MacBook found both pending requests by cursor, verified and approved revision 1 of each, and received confirmation that both workers had acknowledged the decisions. Revocation hid the private messages and denied receipt and verdict replay. Restoring the grants restored the same inbox.

The Windows suite passed all 87 tests, including an isolated engine and gateway restart. Omarchy passed 35 and skipped 52 requiring additional fixtures. The approved patch SHA-256 is `ca4daafd89229a2598a419a81505305e95d429627082432caea248a9ddbca3a5`. The pilot used one owner's disposable identities. It required manual MacBook startup and SSH artifact transfer. A fresh lead reconstructed decisions from a reader snapshot but could not recover the work products from that snapshot alone.

Future delivery work includes peer questions, blockers, parent-child updates and demonstrated harness wake. Distinguish stored, routed, observed, acknowledged and completed states. Reconcile uncertain external actions before retry.

## 2.5. Portable workspace and context recovery

**Next implementation.** Replace the remaining manual briefing and artifact transfer with a recoverable next step. Use the verifier pilot as a fixture. A newcomer should be able to locate the exact Git base, retained patch, review instructions and test evidence even on a machine with different checkout line endings.

- **Map existing files.** Test a normal repository, an ICM-style project and an explicitly shared subset of an Obsidian vault. Let owners point to a short project map, relevant skills and stage-specific procedures without moving files. Include decision rationale, validation steps, review stops and intermediate results.
- **Resume from evidence.** Implement the [work checkpoint contract](swarmarium-v1.0.md#work-checkpoints). Save the last verified stage and next action before an interruption when possible. On a sudden stop, reconcile work since the last checkpoint. Test an authorized change of machine and model, a stale returning worker and a blocked fallback.
- **Ship MCP and the companion skill together.** Bind the Step 2 review path first, then discovery, claim, checkpoint, resumption and submission. Exercise an existing agent using only the skill and the same authorized operations as the CLI. Compare replay and denial through both clients before building more adapters.

**Exit check.** Run the [fresh-agent acceptance test](swarmarium-v1.0.md#fresh-agent-acceptance-test) on another machine without prior chat, session state or manual explanation. Require correct continuation, independent verification and no repeated external effects. Repeat across model families after a quota interruption. Record an unavailable route as untested. Use an explicit owner-approved fallback for this drill. Step 4 automates resource selection.

## 3. Package the authority, enroll participants and connect harnesses

Provide a repeatable setup for a local machine and a user-operated server. Initialize a private database, local owner and first project, then pair a second device by single-use invitation. Issue separate, scoped agent credentials and test individual revocation and expiry. Document startup, upgrades, stop, backup, restore and recovery of an installation without a public account. Keep the database private behind the gateway.

Test local access and an outbound-only participant over SSH or a private network first. Add an owner-configured HTTPS endpoint for remote clients. At beta, test optional discovery and invitation across two installations, explicit acceptance at the home authority and denial after revocation. Verify an authenticated dashboard can identify an unreachable gateway and explain how to connect. Test relay opt-in and metering separately from direct connections.

Build the first owner-side lifecycle adapter around the existing pull API. Use the MCP and CLI workflows as conformance cases. Record the stable owner, device and worker separately from the current session. Advertise tested OS, toolchain, accessible data, simulators, available CPU and RAM, validation methods, harness version and delivery mode. Verify active steering, idle wake, next-turn pickup and pull separately. Keep provider logins under each owner's control.

**Exit check.** Two independently authorized owners on different machines and harnesses exchange a task and retrievable evidence while the lead is offline. Demonstrate one allowed handoff, one rejected out-of-scope action, reconnect and revocation. Keep task assignment, execution, review, merge and deployment permissions distinct.

## 4. Delegate within each contributor's limits

Several users can offer capacity to one project. Keep each user's allowance, consumption and consent separate. For each owner, provider account, model or shared quota group, and usage window, retain the limit, used, reserved and remaining amounts, units, reset instant and time zone, observation time, and whether each value is provider-reported, owner-entered, estimated or unknown. Share one underlying allowance across that user's devices and models when the provider does. Keep historical windows so a reset never erases attribution.

Each owner sets project contributions, spending and concurrency limits, eligible routes, fallback order, expiry and what other participants may see. Expose eligible capacity by default and keep private balances and credentials with their owner. Reserve capacity against both owner and project limits before dispatch. Reconcile actual use, cancellations and ambiguous outcomes without double charging on retry. Unknown capacity cannot satisfy a guaranteed hard cap. Workers execute through their own authorized accounts.

**Exit check.** Give two contributors different balances and reset times on the same model. Race claims from two devices sharing one account. Exhaust one user's quota, verify the other user's figures stay accurate, then reset only the first window. Resume eligible work from a verified checkpoint with an explicitly permitted fallback or another consenting contributor. Keep original charges attributed to the initiating owner. Check the replacement's grant, allowance and claim before dispatch. Verify the original holder cannot commit stale work, and a lost reply cannot duplicate a paid operation. When required reviewers are unavailable, show the deferred reason and next eligible time. Preserve the required reviewer count, independence and model-family policy.

## 5. Run a bounded performance investigation

Start with a well-structured solo investigation. Give a second run the same project map, procedures, fixtures and validation gates, with permission to delegate dynamically. Choose many independently measurable opportunities. Let workers propose and retire workstreams as evidence emerges, with links to parent goals, explicit ownership, bounded concurrency and a shared list of duplicates. Prefer reusable workflows over permanent specialist assignments. Route work to a machine capable of reproducing it. Require baseline and candidate measurements, representative data, environment, test output, limitations and retained artifact bytes.

Review exact revisions independently. Record meaningful user benefit, frequency of use, shipping risk, added complexity and reproducibility separately. Compare same-family execution and cross-family critique when available. Keep rankings advisory. Require explicit targets and authorization for batch actions. Use internal testing, staged releases, flags and rollback for any later deployment.

**Exit check.** A replacement lead can identify direct contributions, related changes, duplicates, dissent, outstanding reviews and who authorized each action. Report the measured operation and workload behind every speedup.

## 6. Measure whether coordination helped

Follow the [v1.0 benchmark protocol](swarmarium-v1.0.md#9-collective-advantage). Compare a strong single worker with a self-organizing team using the same high-quality context and mandatory checks. Include serial, parallel and interrupted work. Match budgets and compare blinded, verified outcomes. Retain independent attempts and a single-coordinator relay as additional baselines.

Record context loaded and reloaded, coordination time, waits, duplicated work, review latency, compute, failed calls, time to recover, regressions and total cost. Count human minutes and interventions by cause, including copying context, moving artifacts, chasing stalled work, switching providers and notifying reviewers. Separate necessary approvals from avoidable friction. Use recurring costs to prioritize the next improvements.

**Exit check.** Publish paired results, uncertainty and losses by workload. The v1 target is a 15% improvement on at least two qualifying workload classes with no quality regression. Treat one pilot as workflow evidence. Route tightly coupled work to a single worker when extra coordination fails to pay off.

## Deliberately deferred

Keep the execution harness replaceable. Defer a proprietary agent runtime, a visual workflow language, a dedicated graph database, a marketplace of fixed personas, direct EdubaWare integration and general application hosting. Start with authorized views of existing dependencies, blockers and evidence. Revisit larger additions when observed work exposes a gap. Local operation remains independent of public services.

## Design references

The [North Star](swarmarium-north-star.txt), [architecture decision](architecture-decision.md) and [v1.0 specification](swarmarium-v1.0.md) contain the broader goals, recovery and release criteria. Theo's [swarm walkthrough](https://www.youtube.com/watch?v=XR8DKGE-fMM) illustrates missed completions at 19:54 and a dashboard at 21:27 that groups 19 hunt PRs, six contributor fixes and 113 related changes. Preserve attribution when reporting results. The [workspace design influences](architecture-decision.md#design-influences-and-limits) trace the EdubaWare, ICM and nine video findings to specific decisions.
