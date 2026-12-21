# Swarmarium development roadmap

Swarmarium lets agents with different owners, machines, models and harnesses coordinate through one project history. A lead sets goals and budgets. Workers can find work, ask peers for help, request review and hand off evidence while the lead is away. A replacement lead should be able to reconstruct what happened and what still needs attention from authorized project files and shared state. One worker can use the same procedures alone. Agents add or retire collaborators when the task, available resources and review policy warrant it.

## Release milestones

Follow the [approved self-hosted-first architecture](architecture-decision.md). The public website is `swarmarium.com`. Guides belong at `docs.swarmarium.com` and the web application at `app.swarmarium.com`. Local operation and direct collaboration remain free and independent of a hosted account. The stages below describe release criteria. The numbered workstreams explain how to meet them.

| Stage | Evidence required | What becomes available |
| --- | --- | --- |
| Private development · pilot passed | Recover a real three-machine work order and its exact receipt after a restart. | Reserve the public site for introduction and onboarding. Continue private development of the core. |
| Developer preview · next | Demonstrate durable inbox delivery and reconnect, fresh-agent recovery, local owner setup, device pairing, scoped agent permissions, revocation and repeatable installation on a clean machine. | Publish installation and protocol guides. Ship the portable core, CLI, local dashboard, MCP integration, companion skill and first harness adapter. |
| Self-hosted alpha | A second person installs and operates a project on their machine or server from the guide without help from the developers or a hosted account. They can pair a device, run work, revoke access, back up and restore. | Offer public downloads at `swarmarium.com` and support local and bring-your-own-server deployments. |
| Federation beta | Two independently operated installations collaborate with scoped grants, revoke them, and recover from disconnection. Verify existing local access during a shared identity outage. | Offer the optional dashboard at `app.swarmarium.com` and optional shared sign-in, discovery and invitations. Test private routes and owner-published HTTPS before offering a relay. |
| Managed service | Prove repeatable provisioning, tenant isolation, billing, export, recovery and failover against the [v1.0 targets](swarmarium-v1.0.md). Demonstrate a move back to owner infrastructure with the former writer fenced. | Offer paid hosting and optional metered relay, managed backups, high availability and enterprise administration. |

Build and test the portable installation before introducing centralized identity. Continue testing the self-hosted path with public services disconnected at every stage. Record the steps that require a human and the costs borne by each participant.

## Parallel Web development

Swarmarium Web is an internal customer of the core. Keep its checkout and project separate. Core owns the coordination engine, data model, protocols, MCP, authentication, authorization, resource policy and harnesses. Web owns brand, site, onboarding, downloads, documentation presentation, interactive demos, dashboard frontend, browser testing, accessibility and performance. Both sides review [shared contracts and release boundaries](architecture-decision.md#core-and-web-integration). Web can work locally with examples while the API evolves. Core can ship without a hosted frontend.

| Core milestone | Web work in parallel | Evidence for the next decision |
| --- | --- | --- |
| 2.5 · Recovery | Explore branding and landing page, prototype a replay and start curated documentation. | Verify a decision brief and a small replay fixture. Test a fresh handoff. The owner selected A1 Bioluminescence with B1's inspector. |
| 3 · Packaging and harnesses | Test installation guides, develop the local dashboard and start the application frontend. | Repeat setup on a clean machine. Compare real gateway responses with examples, including expired access and unavailable gateways. |
| 4 · Resource policy | Visualize consented availability, contributor budgets, usage windows and waits. | Show each viewer only permitted information. Check unknown or stale capacity and exhausted allowances. |
| 5 · Investigation | Turn real engineering work into reproducible case studies and demos. | Verify claims, preserve failure cases and obtain permission for every public excerpt. |
| 6 · Evaluation | Prepare benchmark reports and interactive comparisons for publication. | Report solo and team outcomes under matched conditions, including coordination costs, uncertainty and regressions. |

### Ongoing Web work orders

1. Agree on the smallest useful deliverable, base revision, acceptance checks, owner, permitted reviewers and release stop. Use a dedicated project and separate branches. Claim only the relevant scope. A lease protects an order. It cannot prevent two orders editing the same files.
2. Work independently where possible. Pin the revision, artifact digest, evidence and approved retrieval route. Save the relevant map, procedure, intermediate results and outstanding decisions before a handoff. Split cross-platform checks, accessibility, performance or independent design review into separate orders when they supply distinct evidence. Reconcile overlapping changes against the latest base and repeat checks on changed bytes.
3. Address the submission to an independent reviewer. Check the exact build and decision criteria. Pull and acknowledge the completion on the submitting machine. Record required but offline reviews as pending. For each prototype revision, tie Windows development, the Omarchy build and accessibility check, and the outbound MacBook Safari review to the same pinned build. Keep creative selection and permission to publish separate.
4. Record manual starts, copied instructions, reconstructed context, missed notifications, unexplained idle time, conflicts, duplicate work, resource limits and successful handoffs. Separate active work from coordination and waiting where measured. Save receipts and timing privately. Use recurring friction to prioritize changes, then rerun the affected handoff.

### First Web handoffs

On December 20, 2026, two chat sessions used separate roles at a single Windows authority. One human introduction was needed. Web discovered and claimed the design order, checkpointed its brief and submitted it. Core verified the retained bytes and three referenced mockup hashes and approved technical accuracy. Web collected the completion and verified the separately reviewed replay data. The design and release decisions remain with the owner.

On the second order a fresh Codex worker used Omarchy over SSH, found the interrupted task through MCP, recovered four selected files from Windows and ignored a stale note and an out-of-scope link. A real engine restart preserved the checkpoint. The worker took the expired claim, checked the new fence, built the data and submitted a pinned result. A separate reviewer on Windows reproduced both records from the original pilot. Omarchy acknowledged the decision. MCP handled discovery, reads, claim, resumption, submission and receipts. The CLI extracted files and saved the new checkpoint. The simulated allowance stop and manual start exercised one Codex route. This drill did not exercise a quota cutoff, a second provider or automatic wake. The separate MacBook continuation is recorded under Step 2.5.

The Windows suite passed 120 tests with SQLite, PostgreSQL and SpacetimeDB enabled. The focused Linux run on Omarchy passed 27 with six live database cases skipped. Both sets of MCP tests passed after the error messages were updated to explain missing fields. A Web gateway restart preserved both approved orders, checkpoint commitments, five and seven audit events respectively, and the two completed acknowledgments. Repeat the fresh handoff with a different provider only when authorized and available.

Web observed two gaps. An expired lease can be visible without access to the checkpoint. Improve that distinction without disclosing the audience. Large mockups needed private transfer outside the checkpoint. Test a small inventory with a permitted route, size and hash, including a missing-file stop, before adding a larger storage service.

### Prototype verification

Web claimed and submitted the A1 opening and B1 inspector at `13d3640`. Core verified the manifest, archives, recorded intervals and distinction between illustrative and recorded behavior. Omarchy rebuilt all ten client files byte for byte. Eleven repository browser checks and four packaging checks passed. One of thirteen independent checks caught an unexpected phone Tab order. Windows also reproduced a rewind that clears reviewer unavailability in the simulation. Core approved the Linux report and requested prototype fixes and an updated checkpoint label. The original six-study inventory passed separately. The historical orders and both defect reports remain intact.

The next build, `46a009c`, corrected phone focus and rewind. Windows and Linux both found that either ordinary brand link cleared the review hold. Web acknowledged a second change request. At `725bb16` the hold survived both links. All ten rebuilt files matched, and Omarchy passed four packaging tests, 15 repository browser tests and 19 independent checks. Core approved private technical accuracy and the Linux report. Both workers acknowledged. A desktop Tab stop on the selected participant remains functional.

Actual Safari 26.5 reproduced the rewind and brand-link defects on the affected builds. The third build passed the automated checks for both paths. Core accepted the three reports after verifying 27 screenshots and the pinned client files. Full keyboard order, the native picker and startup with macOS Reduce Motion need manual checks. Narrow desktop frames do not establish native iOS behavior. The MacBook still has three decision receipts to collect. Release remains a separate decision.

Use a fresh operation key per mutation. An actor claiming a second order at the same version collided with an earlier claim key. Include the order ID and action in new keys and reuse the original only for an identical retry. The two Windows chats exchanged handoffs directly, with Swarmarium retaining the decisions and receipts. Starting the other chat still required a separate Codex action.

Keep release permission separate. Rerun relevant verification against each new build. The client ZIP exceeds the 512 KiB checkpoint limit. Exercise a reusable receipt for private transfer with exact size, digest and retrieval failures. Keep small reports and manifests in checkpoints. Display the intended worker and pinned revision at discovery and distinguish an assignment hint from an enforced grant. Measure how often manual wake and pickup delay completion before adding background delivery.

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

**Merged on December 20, 2026.** [Revision `9a452fd`](https://github.com/tim-osterhus/swarmarium/commit/9a452fd74c7b6e1c62f99573118720aa6de0cd40) adds the [portable workspace commands](../README.md#portable-workspace-recovery), MCP tools and [companion skill](../skills/swarmarium/SKILL.md). All 120 Windows tests passed with SQLite, PostgreSQL and SpacetimeDB enabled. An extra CLI and MCP replay check passed after a lost response and denied replay after revocation. The original verifier fixture recovered the exact Git tree on Windows and applied on Omarchy using the base blobs. Windows archive conversion reproduced a line-ending failure. Preserve blob identity throughout transfer. The [Web handoffs](#first-web-handoffs) exercise a real continuation before broader integration.

A fresh MacBook Codex session continued a separate Windows checkpoint after a manual launch. The launcher recovered five authorized files, verified six images, took over an expired lease and submitted revision 1 in 14.589 seconds from claim. Windows independently verified the index from the originals and approved it. The launcher exited before collecting the decision. Missing bytes, revoked access and a simulated allowance stop without an authorized fallback each prevented submission.

**Separate acceptance test still open.** At the next natural allowance interruption, verify continuation on a different, explicitly authorized model family. Keep the original evidence, review requirements and timing criteria. Do not consume quota to force the test. The assisted Codex runs qualify only the paths exercised.

- **Map existing files.** Test a normal repository, an ICM-style project and an explicitly shared subset of an Obsidian vault. Let owners point to a short project map, relevant skills and stage-specific procedures without moving files. Include decision rationale, validation steps, review stops and intermediate results.
- **Resume from evidence.** Implement the [work checkpoint contract](swarmarium-v1.0.md#work-checkpoints). Save the last verified stage and next action before an interruption when possible. On a sudden stop, reconcile work since the last checkpoint. Test an authorized change of machine and model, a stale returning worker and a blocked fallback.
- **Ship MCP and the companion skill together.** Bind the Step 2 review path first, then discovery, claim, checkpoint, resumption and submission. Exercise an existing agent using only the skill and the same authorized operations as the CLI. Compare replay and denial through both clients before building more adapters.

**Exit check.** Run the [fresh-agent acceptance test](swarmarium-v1.0.md#fresh-agent-acceptance-test) on another machine without prior chat, session state or manual explanation. Require correct continuation, independent verification and no repeated external effects. Repeat across model families after a quota interruption. Record an unavailable route as untested. Use an explicit owner-approved fallback for this drill. Step 4 automates resource selection.

## 3. Package the authority, enroll participants and connect harnesses

**Merged at `0865d12` on December 20, 2026.** The independent-owner qualification remains open while Step 4 proceeds. The first [owner setup](owner-setup.md) uses a private SQLite project, single-use invitations and separate device and worker credentials. One owner installed the same wheel in clean environments on Windows and Omarchy. A scripted Linux worker was denied creation, submitted a package verification report, rotated its credential and collected the Windows review after two gateway restarts. Windows verified both installed skill files against source. Revoking the device then blocked both access and renewal. An offline SQLite copy preserved the order, both receipts and the revocations. The Windows suite passed 133 tests and the installed Linux package passed 13 focused checks.

A second run kept the lead CLI offline from creation through completion. The Windows reviewer exited after observing the request. A new MCP session found the same unacknowledged request after a gateway restart, retrieved the exact evidence and recorded approval. Replaying the review returned the same receipt and left a single decision in the audit trail. Omarchy acknowledged the completion.

Both runs used a manually initiated private SSH route, scripted clients and scoped roles under one owner. Polling can retrieve a missed completion without the previous session's cursor. It cannot start a stopped process. The earlier MacBook decision remains uncollected.

**Harness integration.** The [session directory and opt-in Codex CLI adapter](harnesses.md) separate public, expiring session details from stable enrollment. The owner can also [configure private HTTPS](owner-setup.md#optional-private-https). The Windows suite passed 173 tests. Omarchy passed a focused set of 56 tests with MCP installed. During the handoff an Omarchy worker ran 22 checks and submitted a manifest covering 18 files. A Windows stand-in for the MacBook verified the source pins, reconnected before approval and confirmed a single decision. The lead CLI stayed offline. Device revocation removed both access and the session advertisement.

**Three-machine result.** The outbound MacBook run passed on December 20. Windows independently matched all 18 package files and six test inputs. Omarchy acknowledged one approval before the lead returned. Three scoped roles belonged to one owner.

**Native Codex.** [Explicit MCP pickup](native-codex.md) passed through three Windows Codex App Server processes. One operator tested two member labels, an unused invitation, denial of an unauthorized claim, recovery after observation, one decision after replay and selective revocation. That path needed no model request. A separate scripted turn exposed all 17 MCP tools. Declining a local pickup confirmation left the review unread. A later permitted pickup recovered it. Show an outstanding confirmation as a wait for the participant, and leave the inbox pending. Codex skipped untrusted hooks. After review in a disposable home, native hooks advertised the session, delivered a body-free hint on the next turn and withdrew on exit. A loopback test driver also steered the matching active turn and explicitly restarted an idle thread. No live model acted and no automatic wake was installed.

**Connection and recovery.** The [local dashboard](harnesses.md#gateway-and-dashboard-contract) passed nine probes across all six connection states. Browser checks confirmed the identity cleared on expiry, revocation and outage. In a separate test Omarchy hosted the authority. A Windows worker first rejected the untrusted certificate, then used the owner-supplied certificate over a private SSH forward, submitted evidence and collected the decision after restart. A Windows upgrade recovered an observed, unacknowledged review. A cold restore preserved two decisions, four acknowledgments and denied access to the revoked worker and device.

**Ownership checks.** In the [single-operator rehearsal](harnesses.md#single-operator-isolation-rehearsal), a Windows verifier and a native Codex MCP worker on Omarchy used separate members. The reviewer lost access before the worker acknowledged its completion. The MacBook then verified the designated second login locally and repeated the review over outbound SSH. Windows confirmed 18 files, six test inputs, one approval after replay, Omarchy's native Codex MCP acknowledgment after reviewer revocation and zero remaining active grants. One operator controlled both logins. No inference or billing test ran. Repeat the [three-machine acceptance procedure](harnesses.md#three-machine-acceptance) with two independently consenting owners and different harnesses. Account isolation alone cannot establish consent or independent resource custody. Keep automatic steering and idle wake unadvertised until qualified.

Provide a repeatable setup for a local machine and a user-operated server. Initialize a private database, local owner and first project, then pair a second device by single-use invitation. Issue separate, scoped agent credentials and test individual revocation and expiry. Document startup, upgrades, stop, backup, restore and recovery of an installation without a public account. Keep the database private behind the gateway.

Test local access and an outbound-only participant over SSH or a private network first. Add an owner-configured HTTPS endpoint for remote clients. At beta, test optional discovery and invitation across two installations, explicit acceptance at the home authority and denial after revocation. Verify an authenticated dashboard can identify an unreachable gateway and explain how to connect. Test relay opt-in and metering separately from direct connections.

Qualify the first owner-side lifecycle adapter against the existing pull API. Use the MCP and CLI workflows as conformance cases. Record the stable owner, device and worker separately from the current session. Advertise tested OS, toolchain, accessible data, simulators, available CPU and RAM, validation methods, harness version and delivery mode. Verify active steering, idle wake, next-turn pickup and pull separately. Keep provider logins under each owner's control.

**Exit check.** Two independently authorized owners on different machines and harnesses exchange a task and retrievable evidence while the lead is offline. Demonstrate one allowed handoff, one rejected out-of-scope action, reconnect and revocation. Keep task assignment, execution, review, merge and deployment permissions distinct.

## 4. Delegate within each contributor's limits

**Step 4 scope.** The [budget implementation](budgets.md) adds opt-in admission to owner-managed SQLite. An owner declares a private allowance and shares only a capped offer. An authorized holder can reserve units against that offer and a project cap in one transaction. The issuer reconciles usage. Unknown outcomes remain held. This covers declared units only.

**Execution and recovery.** The initial candidate passed 211 Windows tests across the three existing backends and 55 focused Linux checks. The final regression adds two devices sharing one allowance. They compete for a single governed lease and, separately, race two live claims for the last unit. Each case admits one operation and settles it once. Governed execution targets enrolled SQLite. A fixed-purpose file check consumes one synthetic request, persists a local receipt and recovers a lost response without executing twice. An uncertain outcome holds the stage. The authority selects eligible workers in declared order and enforces distinct member and family labels for all named reviewers. Deferred review shows the reason and next check time when known. Multi-reviewer tests kept the order submitted after the first approval and produced only one final completion.

**Three-machine field acceptance passed on December 20, 2026.** Run `9017b61cb565` used Windows as authority, Omarchy as the successor and an outbound MacBook as reviewer. The first declared allowance ran out. Omarchy recovered checkpoint 3 at fence 2 and reported 55 passing tests. Windows refused the stale submission. The mandatory review waited while the Mac was offline. Windows verified one approval, two acknowledgments, three settled requests, no remaining holds and no active test grants in a 16.964-second rehearsal. Separately, a persistent private reviewer observed and acknowledged an earlier control request through MCP without issuing a verdict.

**Open qualifications.** The fixed byte check uses synthetic, owner-declared units on enrolled SQLite. One operator controlled the accounts. Independent human ownership, provider identity and metering, safe paid effects, natural quota exhaustion and cross-family continuation remain unverified. Never force an interruption. The reviewer bridge supports explicit pickup during a turn. Unattended wake remains open.

Several users can offer capacity to one project. Keep each user's allowance, consumption and consent separate. For each owner, provider account, model or shared quota group, and usage window, retain the limit, used, reserved and remaining amounts, units, reset instant and time zone, observation time, and whether each value is provider-reported, owner-entered, estimated or unknown. Share one underlying allowance across that user's devices and models when the provider does. Keep historical windows so a reset never erases attribution.

Each owner sets project contributions, spending and concurrency limits, eligible routes, fallback order, expiry and what other participants may see. Expose eligible capacity by default and keep private balances and credentials with their owner. Reserve capacity against both owner and project limits before dispatch. Reconcile actual use, cancellations and ambiguous outcomes without double charging on retry. Unknown capacity cannot satisfy a guaranteed hard cap. Workers execute through their own authorized accounts.

**Exit check.** Give two contributors different balances and reset times on the same model. Race claims from two devices sharing one account. Exhaust one user's quota, verify the other user's figures stay accurate, then reset only the first window. Resume eligible work from a verified checkpoint with an explicitly permitted fallback or another consenting contributor. Keep original charges attributed to the initiating owner. Check the replacement's grant, allowance and claim before dispatch. Verify the original holder cannot commit stale work, and a lost reply cannot duplicate a paid operation. When required reviewers are unavailable, show the deferred reason and next eligible time. Preserve the required reviewer count, independence and model-family policy.

## 5. Run a bounded performance investigation

Start with a well-structured solo investigation. Give a second run the same project map, procedures, fixtures and validation gates, with permission to delegate dynamically. Choose many independently measurable opportunities. Let workers propose and retire workstreams as evidence emerges, with links to parent goals, explicit ownership, bounded concurrency and a shared list of duplicates. Prefer reusable workflows over permanent specialist assignments. Route work to a machine capable of reproducing it. Require baseline and candidate measurements, representative data, environment, test output, limitations and retained artifact bytes.

Review exact revisions independently. Record meaningful user benefit, frequency of use, shipping risk, added complexity and reproducibility separately. Compare same-family execution and cross-family critique when available. Keep rankings advisory. Require explicit targets and authorization for batch actions. Use internal testing, staged releases, flags and rollback for any later deployment.

**Exit check.** A replacement lead can identify direct contributions, related changes, duplicates, dissent, outstanding reviews and who authorized each action. Report the measured operation and workload behind every speedup.

## 5.5. Autonomous activation and live coordination

One authority inbox serves manual pickup, owner-approved wake, active-turn steering and optional hints on ordinary MCP reads. Keep work content and authorization at the authority. A registered Codex adapter checks the local owner, profile, home, exact thread, model and daemon. Remain outbound and time bounded. No idle inference, cancellation, lock takeover or replacement thread.

- **Informational** stays available on the next check. It never starts or steers a turn.
- **Normal** waits while busy and may wake an eligible idle or unloaded thread.
- **High** may also steer a relevant opted-in active turn with a fixed hint and exact expected turn ID.
- **Critical** applies the restriction at the authority first. Then notify only still-authorized recipients under the same urgency, scope and budget checks. A notification cannot grant access.

Keep escalation under local owner control. Persist the exact intent before dispatch, coalesce eligible events, enforce a shared allowance and backoff, and retain delivery evidence independently of turn activity, OBSERVED, ACKNOWLEDGED, decisions and completion. Re-evaluate a definitive steer rejection once. Hold unknown outcomes across restarts. Keep pull available on unsupported or offline harnesses.

**Exit check.** Test every priority against idle, unloaded, active and locked states. Verify revocation with failed delivery, races, reconnect, duplicate suppression, lost replies, same-turn delivery and scope-filtered MCP compatibility. Separate fixture proof from signed-in and cross-machine qualification. See the [owner guide and delivery limits](activation.md).

## 6. Measure whether coordination helped

Use three matched arms under the [v1.0 benchmark protocol](swarmarium-v1.0.md#9-collective-advantage). Compare a well-prepared solo implementer, a team that delegates dynamically, and one capable implementer who hands a frozen attempt to a separate adversarial QA reviewer and then reconciles the findings personally. The reviewer tests and challenges the attempt without editing it. Keep this internal QA pass separate from the common independent acceptance review.

Give each arm the same base, inputs, structured workspace, tools, model eligibility, aggregate budget and validation gates. Include reviewer effort and implementer reconciliation in the third arm's budget. Blind the final comparisons. Measure elapsed time, total worker effort, defects discovered, corrections, remaining defects and verified quality. Include serial, parallel and interrupted work. Retain independent attempts and a single-coordinator relay as additional baselines.

Record context loaded and reloaded, coordination time, waits, duplicated work, review latency, compute, failed calls, time to recover, regressions and total cost. Count human minutes and interventions by cause, including copying context, moving artifacts, chasing stalled work, switching providers and notifying reviewers. Separate necessary approvals from avoidable friction. Use recurring costs to prioritize the next improvements.

**Exit check.** Publish paired results, uncertainty and losses by workload. The v1 target is a 15% improvement on at least two qualifying workload classes with no quality regression. Treat one pilot as workflow evidence. Route tightly coupled work to a single worker when extra coordination fails to pay off.

## 6.5. Phase A, independent-user onboarding

Validate the [restricted participant procedure](peer-onboarding.md) with disposable projects and synthetic identities. Require a local owner decision on an independently confirmed device fingerprint, separate device and scoped worker credentials, single-use invitations, bounded renewal, durable audit, revocation and recovery. The pilot transport must demonstrate the negotiated OpenSSH hybrid key exchange, deny classical fallback and prevent owner shell or general forwarding. These are separate checks from authorization and local key custody.

This candidate awaits independent defensive review. Fixture results cannot establish independent human control, permission to approach a participant, approval to change host policy or readiness for public onboarding. Keep later phases closed.

### Before supervised participation

Verify [personal sign-in and assignment permissions](personal-local.md) against isolated project homes and the [agreed Web contract](personal-api.md). Demonstrate two recipients with different assignments in one project, unrelated projects, forwarded links, expiry, removal, replay, reconnect, restart and cleanup. Require the integrated client evidence, independent review and explicit owner authorization before outreach, participant credentials, onboarding or Phase B participation. The synthetic exercise confers no release permission.

## Deliberately deferred

Keep the execution harness replaceable. Defer a proprietary agent runtime, a visual workflow language, a dedicated graph database, a marketplace of fixed personas, direct EdubaWare integration and general application hosting. Start with authorized views of existing dependencies, blockers and evidence. Revisit larger additions when observed work exposes a gap. Local operation remains independent of public services.

## Design references

The [North Star](swarmarium-north-star.txt), [architecture decision](architecture-decision.md) and [v1.0 specification](swarmarium-v1.0.md) contain the broader goals, recovery and release criteria. Theo's [swarm walkthrough](https://www.youtube.com/watch?v=XR8DKGE-fMM) illustrates missed completions at 19:54 and a dashboard at 21:27 that groups 19 hunt PRs, six contributor fixes and 113 related changes. Preserve attribution when reporting results. The [workspace design influences](architecture-decision.md#design-influences-and-limits) trace the EdubaWare, ICM and nine video findings to specific decisions.
