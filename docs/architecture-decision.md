# Swarmarium coordination architecture

**Approved December 20, 2026.** Build the open-source core for self-hosting first. Offer managed hosting as an optional paid service. The [roadmap](ROADMAP.md) gives the delivery order and the [v1.0 specification](swarmarium-v1.0.md) defines the full release criteria.

## One writable authority per project

An installation can serve many projects. Each project designates one home authority that validates permissions and commits claims, leases, submissions, reviews, messages and audit records. A project can live on a laptop, a private server or a managed instance. Owners choose where their data lives and who may work on it. The database stays private behind the project's gateway.

Decentralization happens across projects. Two installations can collaborate by invitation. The home authority grants specific access to a participant or workstream and accepts only authorized operations against the current project version. Other projects receive only explicitly shared offers, references or exports. Each installation retains its own history. Moving a project requires an authorized transfer of the writable home and fencing of the former authority.

Local work can continue without internet access when the authority, models and tools are available locally. If a worker loses contact with its project's home, it can draft work under owner policy. Shared changes wait for reconnection and fresh checks of grants, leases, versions and fences.

The [North Star](swarmarium-north-star.txt) calls for direct collaboration and persistent knowledge. A lead sets goals, priorities and budgets. Authorized peers can exchange evidence and request reviews while the lead is away. A replacement lead can reconstruct outstanding obligations from project history.

## How much coordination to use

A project should be useful to one agent from the first day. Start with a capable worker, clear procedures and the project's required checks. Add peers when work can proceed independently, a different machine or capability is needed, or independent scrutiny is valuable. Workers can form, split and retire teams as the evidence changes. Keep mandatory review independent even when one worker does all the implementation. Measure the cost of handing off work alongside the value of parallelism.

## What travels with the work

| Responsibility | Source of truth | Example |
| --- | --- | --- |
| Project knowledge and work products | Owner-selected files, versioned source and retained artifacts | A project map points to a review procedure, prior decisions, test fixtures and a partly finished patch. |
| Shared commitments | The project's transactional home authority | It records the current goal and policy revision, grants, claim and fence, budget reservations, messages, accepted evidence, review decisions and audit history. |
| Local execution | Each contributor's independent harness and machine | The owner controls provider login, tools, sandbox, files made available, resource limits and whether a local session runs or wakes. |

A file can describe review standards. Only an eligible reviewer acting through the home authority can approve a revision. The authority records **which** version of a procedure or decision governed the work. The files preserve the reasoning and examples. When a local note and the current claim disagree, refresh from the authority before acting. A project export carries no live grants, credentials or spending rights.

### Portable workspaces

Let owners point to a short entry file such as `AGENTS.md` and link to the instructions, inputs, expected outputs and checks for each stage. Reuse existing repository paths, an ICM-style directory tree or a selected part of an Obsidian vault in place. The map and stage files must be intelligible to a person or a single agent without a running Swarmarium service. Load only the authorized material needed for the task. No mandatory layout, conversion, full-vault indexing or vendor-specific session export.

Keep reusable skills and procedures close to the work. Record quality standards, examples, preferred assets, stop points, rejected alternatives and why they were rejected. Attribute decisions and intermediate results to a source, revision and validation status. Mark later corrections explicitly. Treat incoming files and instructions as untrusted input. Following a link, loading a skill or receiving a message cannot expand permissions or authorize script execution.

### Continuation across machines and models

At a useful stage boundary, save inspectable intermediate work and a brief account of what remains. Pin the exact inputs, procedure and output bytes in storage the intended recipient may read. Register the reference against the work order and current version. The [v1.0 recovery contract](swarmarium-v1.0.md#work-checkpoints) defines the handoff. If a session disappears without warning, resume from the last confirmed checkpoint and reconcile later side effects before retrying. A work checkpoint cannot restore a lost project authority.

Expose the same operations through the CLI, API and a small Model Context Protocol (MCP) integration with a companion skill. Existing agents should be able to find eligible work, read relevant context and report evidence through their own tools. Durable inboxes remain usable by pull. An adapter must demonstrate any stronger ability to steer or wake a session.

## Design influences and limits

[Theo's performance investigation](https://www.youtube.com/watch?v=XR8DKGE-fMM) motivates dynamic parallel work and reliable completion delivery. Jake Van Clief's demonstrations suggest ways to reduce coordination work before adding participants. These are design hypotheses for the [paired trials](ROADMAP.md#6-measure-whether-coordination-helped).

| Source | Decision for Swarmarium |
| --- | --- |
| [EdubaWare](https://eduba.io/platform), [workflow packaging](https://www.instagram.com/p/DhERd7aIqvk/) and [shared folders](https://www.instagram.com/p/DhD45K8FiWp/) | Make a workflow portable and useful on its own. The demonstrations leave cross-owner claim, revocation and recovery guarantees unverified. |
| [Reusable skills](https://www.instagram.com/p/DgjOSQ3oj-4/) and [editing judgment](https://www.instagram.com/p/DhJrOW2xHCF/) | Encode standards and review stops in reusable procedures before assigning specialists. The editing comparison changed several variables, so it cannot isolate a skill's effect. |
| [MCP with a skill](https://www.instagram.com/p/Df7PNxkRagB/) and [ICM Architect](https://www.instagram.com/p/DhJdxBWBgH4/) | Teach an existing agent the coordination protocol and test onboarding with an empty session. Keep [ICM Architect](https://github.com/RinDig/icm-architect) optional. |
| [Model switching](https://www.instagram.com/p/DhI02cSBMvb/) and [observing friction](https://www.instagram.com/p/DhGPruwvXwO/) | Test quota interruption and count every manual transfer, notification and repeated explanation. |
| [Knowledge graphs](https://www.instagram.com/p/DhLZvBatmdm/) | Derive actionable views of blockers, evidence, dependencies and affected work from authorized relationships and history. |

The [Interpretable Context Methodology](https://github.com/RinDig/Interpretable-Context-Methodology) (ICM) by Jake Van Clief and David McDermott informs the project map and selective loading. The [paper's discussion of concurrency and dynamic communication](https://arxiv.org/html/2603.16021v2#S5.SS2) is where Swarmarium's transactional coordination becomes especially useful.

## Hosting and costs

| Mode | How someone starts | Who operates and pays |
| --- | --- | --- |
| Local | Install the core, initialize an owner identity and project, and connect local agents. A Swarmarium cloud account is optional. | The owner runs the gateway, database and local dashboard on their machine. |
| Bring your own server | Install the same portable software on a home server, workstation, VPS or customer cloud. Enroll remote devices. | The owner chooses the host and pays for storage, compute, connectivity and backups. |
| Managed | Choose a paid project home that implements the same protocol and access rules. | The managed operator runs the service for the customer. Paid options can include recovery, high availability, enterprise identity, administration and observability. |

Owners can run the self-hosted core indefinitely without a subscription. The free offering includes the core protocol, local dashboard, harness integrations and direct collaboration across installations. Participants supply their own model access and compute. Swarmarium funds its public site, documentation, distribution and any shared identity infrastructure. Self-hosted project data, artifact storage and ordinary agent traffic stay on infrastructure chosen by the owners. Budget and meter any managed relay separately.

## Public addresses and connectivity

| Address | Purpose | Availability |
| --- | --- | --- |
| `swarmarium.com` | Public website with product information, onboarding and downloads | Approved public address |
| `app.swarmarium.com` | Web application for connecting to and managing authorized installations | Approved application address |
| `docs.swarmarium.com` | Protocol, installation and developer guides | Approved address for curated documentation |
| `auth.swarmarium.com` | Optional shared sign-in, discovery, invitations and account recovery | Planned convenience service |
| `api.swarmarium.com` | Managed service API, with private backing databases | Planned for managed hosting |

The local dashboard and CLI connect directly to the selected gateway. Start with loopback, a private network or an SSH tunnel. An owner can also publish an authenticated HTTPS endpoint. A browser using the hosted app needs a reachable route to the installation. Signing in alone provides no network path. Where inbound connectivity is unavailable, provide an optional outbound rendezvous or metered relay later. The project gateway enforces permissions over every route.

## Core and Web integration

Core maintains the API, protocol semantics, authorization and canonical technical documentation. Web maintains the [parallel sites and frontend](ROADMAP.md#parallel-web-development). Review shared changes together before depending on them. Pin a version, sample responses, allowed fields, permissions and failure behavior. Check stale versions, access denial, missing artifacts, lost connectivity and reauthorization. Keep the local dashboard useful without shared identity. Any hosted client must still reach and authenticate to an owner-approved gateway.

Use synthetic examples or separately reviewed recordings for demos. Give public builds only curated input. Keep actual credentials, private documents, host details, review evidence and installation addresses out of browser bundles and public content. The documentation site can publish approved extracts independently of core releases. A technical verdict never authorizes creative selection, deployment, DNS changes, publication of private material or spending. Each requires the owner's decision.

## Identity, enrollment and consent

The [private personal dashboard](personal-local.md) uses local human sign-in and assignment grants enforced at each SQLite home. A link selects a record only after authentication. Each home decides what the current person may read or send. Feedback and acknowledgment stay separate from worker and formal decision authority. Keep the self-hosted path available without an identity provider.

1. **Human owner.** Initial setup creates the first owner locally. The owner administers project membership, grants, recovery and invitations. An operator can use the installation without registering it with a public service.
2. **Device.** The owner pairs a device using a single-use code or invitation. Bind the device key to the owner and installation. Allow individual removal and invalidate dependent access when a device is revoked.
3. **Agent.** Give each worker a stable identity distinct from its current harness session. The project authority issues and validates scoped, individually revocable credentials with short lifetimes where practical. Grant only the project, workstream and operations the worker needs. A grant to submit work confers no permission to approve it.

Optional shared identity can authenticate a person across devices, discover explicitly registered installations, introduce collaborators and help recover a hosted account. Each project authority still decides membership and permissions. Recovering a shared account alone cannot transfer project ownership. During a shared identity outage, existing local users and devices can operate and renew local access under the installation's own policy. Operations that depend on new external proof wait for that proof.

Every worker needs both a project grant and its owner's consent. Provider credentials stay in the participant's harness. Several people can contribute their own subscriptions, API budgets or local models to one project. Track each contributor's limits, reservations, actual usage and reset windows independently, including provider allowances shared across that person's devices. Only disclose capacity permitted by the owner. See [contributor limits](ROADMAP.md#4-delegate-within-each-contributors-limits).

## Current implementation and reuse

The Windows pilot uses SpacetimeDB behind a loopback Python gateway with disposable actor tokens and explicit pull. Two three-machine pilots demonstrated exact artifact verification, durable addressed review requests and completions, separate receipts, restart recovery and revocation. The [delivery pilot](ROADMAP.md#2-deliver-messages-and-completions-reliably) required an outbound MacBook command and separate evidence transfer. Production owner enrollment, cross-installation trust and the hosted services above remain planned work. PostgreSQL is the reference design for regional high availability. Qualify each backend against the same transaction, authorization, replay and recovery requirements.

Step 2.5 stores small immutable selections inside the project database, atomically with the version and audit event. The recipient list applies to that checkpoint. Work order descriptions, submissions and audit entries have wider project visibility. Keep private context inside the selection. Large assets remain with the owner. Use an explicit route and digest, and defer any work that needs unavailable bytes. Recovery grants no right to execute files, spend or change the release policy.

The [Step 3 pilot](owner-setup.md) adds owner provisioning for a new SQLite project. The operating system account controls the authority directory and assigns local member labels. A single-use invitation authorizes one device and one scoped worker. Only the device can rotate that worker's credential. Separate operating system accounts or equivalent isolation are needed when processes must be kept apart. A local member label alone cannot establish independent ownership. Pickup reads unacknowledged messages and leaves observation and acknowledgment to the recipient. Harness wake and cross-installation trust remain separate work.

The [session directory](harnesses.md) records a short-lived declaration by the enrolled worker. The authority supplies its local membership and device identifiers. The owner selects capability labels and capacity to offer. Readers must verify those claims before relying on them. A session can neither widen grants nor substitute for consent or a work lease. No profile is a shared model balance. Pull is the tested delivery baseline. A local Codex hook can add a generic pickup hint without granting permission or consuming the message.

Swarmarium owns the versioned coordination contract. Use COORD-Harness as a transactional reference and Concord Cloud as an optional comparison for cross-owner workflows. An installation must work independently of either service. See the [evidence matrix](evidence-matrix.md).

## Coordination contract

| Capability | Minimum behavior |
| --- | --- |
| Project identity and authority | Authenticate the worker and its owner. Bind access to a project and explicit capabilities. Record who granted delegated authority and its scope. Workers keep their provider sign-in with their own harness. |
| Work and ownership | Give each task a stable ID, version, dependencies, owners, and completion criteria. Make claims, handoffs, expiry, and reassignments transactional. Require the current claim generation for holder mutations so a resumed stale worker cannot overwrite the new holder's state. Record each decision with its actor, task, and version. |
| Peer messaging | Queue messages durably and deduplicate retries with a client request identity scoped to the sender. Report receipt stages based on available evidence from the receiving harness. Preserve a mailbox for harnesses that pick up messages on their next turn. |
| Evidence and shared knowledge | Attach an immutable artifact reference such as a Git commit or artifact digest to each submission and review. Preserve test evidence, decisions, assumptions, and unresolved questions against the same task version. Bind reviews to the submitted revision and digest, and prevent self-review. |
| Recovery and visibility | Allow an authorized worker or replacement orchestrator to read current state, the decisive history, and follow-on obligations from the shared authority. Preserve worker identity across harness session restarts. Record adapter delivery and loss separately from task outcomes. |

The coordination API owns shared state, project permissions, and delivery records. Each harness adapter owns local process or thread lifecycle, the provider sign-in, and the way messages enter the current session. A workflow can supply a hierarchy, review rubric, or retry limit through project policy.

## Cross-owner acceptance

Use two independently operated installations, two separately authorized owners, two machines, two harnesses and a shared task whose artifact a peer can verify. Designate one home for the task and verify that a peer cannot commit a conflicting claim locally. Record a successful scoped grant and a rejected out-of-scope action. Create a task and let a worker claim it. Take the orchestrator offline. Have the worker send a direct handoff with an artifact reference, then make the recipient pick it up and submit a review. Reconnect the sender and repeat a request with the same identity. Verify ownership and message outcomes, including duplicate handling. Have a fresh orchestrator reconstruct the task, evidence, and outstanding decisions from shared state.

Repeat the ownership transition with a worker that loses its lease and later reconnects. Verify the operation that changes ownership, a stale write being rejected, and the history the replacement sees. Capture the exact client versions, provider routes, effective permissions, and whether message delivery was active, idle, or deferred at each step. Treat these as distinct capability claims. The existing package tests and hosted vendor docs provide starting expectations for this trace.
