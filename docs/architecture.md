# Architecture

A project has one authoritative writer. Teammates can operate different projects on different machines without a central service. For each project, choose a trusted owner and a private route. Anyone with administrative access to its database can change its records. Choose separate projects for unrelated audiences.

## Where information lives

| Boundary | Owns | Keep outside |
| --- | --- | --- |
| Project files | Maps, procedures, decisions, reusable skills and artifacts in a repository, folder or selected vault | Tokens and implicit permission to act |
| Project authority | Identities, grants, work versions, leases, selected checkpoint bytes, messages, receipts, decisions, audit and optional declared budgets | Provider logins and broad filesystem access |
| Participant harness | Model choice, local resources, controlled tools, workspace, opt-in delivery and execution | Other devices' keys and the authority's private directory |

A worker may act alone. Delegate disjoint work when the expected benefit justifies the added context, reconciliation and review. The owner of each resource decides what to offer. A capability declaration is a claim to verify. A contributor can stop offering capacity. The [budget ledger](budgets.md) tracks declared units. Real billing and provider availability remain outside it.

## How work flows

The creator describes the desired result. A worker claims it under a lease, reads authorized inputs, and may write an explicit checkpoint. It submits a digest and evidence for a specific revision. An independently scoped reviewer verifies the bytes and returns a decision. Durable inbox records let either side leave and return. [Protocol details](protocol.md) explain retries, recovery and fencing.

[Worker MCP](mcp.md) and the CLI use the gateway. Human [feedback](personal-api.md) uses separate identity and assignment checks. A feedback link, hint or receipt cannot authorize a claim, an approval or spending. A private transport still requires project authorization.

## Storage choices

| Backend | Role in this preview | Boundary |
| --- | --- | --- |
| SQLite | Supported onboarding path for a single owner-operated project | Private home, local approval, protected pairing, capacity and activation features. Stop the writer for a cold backup. |
| PostgreSQL | Scale reference for the transactional work-order API | Separately administered schema and credentials. Install the `postgres` extra. No managed SQLite enrollment workflow or scale guarantee. |
| [SpacetimeDB](../spacetime/README.md) | Optional experimental module with native real-time subscription | Pinned engine and generated client required. Separate provisioning and deployment. No managed SQLite enrollment workflow. |

Delivery paths differ. A persistent native subscription and periodic gateway requests measured different [event visibility](case-studies/event-visibility.md). Treat those results as transport-specific. They establish neither overall storage capacity nor worker response time.

Self-hosting is the default. Any future managed offering must preserve explicit project ownership, portability, per-participant consent and a self-hosted path. This preview requires no hosted plan.
