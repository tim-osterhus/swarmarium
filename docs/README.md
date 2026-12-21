# Swarmarium architecture and planning

The [North Star](swarmarium-north-star.txt) is universal coordination for independently operated agents. A single worker can follow a portable procedure. Peers can join, exchange evidence and take over unfinished work under the same project rules. Each self-hosted or managed project has one writable home authority. The public site belongs at `swarmarium.com` with curated guides at `docs.swarmarium.com` and the optional application at `app.swarmarium.com`.

| Start here | What to look for |
| --- | --- |
| [Architecture decision](architecture-decision.md) | Hosting, identity, consent and the boundary between files, coordination and execution |
| [Development roadmap](ROADMAP.md) | Three-machine pilots, merged portable recovery, merged Step 3, open owner and allowance tests and Step 4 progress |
| [Private owner setup](owner-setup.md) | Install the private authority, pair a device, pick up decisions and revoke access |
| [Sessions and harnesses](harnesses.md) | Capability discovery, connection diagnostics, Codex hooks and the three-machine owner test |
| [Contributor budgets](budgets.md) | Test consent, per-member usage windows and shared reservations on the Step 4 branch |
| [Parallel Web development](ROADMAP.md#parallel-web-development) | Ownership, work orders, design and release decisions, and evidence from the first handoffs |
| [v1.0 specification](swarmarium-v1.0.md) | Protocol invariants, fresh-agent test, operational targets and comparative benchmarks |
| [Design influences](architecture-decision.md#design-influences-and-limits) | Theo's investigation, EdubaWare, ICM and Jake Van Clief's nine demonstrations |

## Upstream research

The [evidence matrix](evidence-matrix.md) records source findings, reuse decisions and open questions for the seven pinned revisions below. The architecture decision governs implementation. Hosted behavior, reuse rights and provider entitlements require separate verification for each deployment.

- **Use Concord Cloud as a comparison.** Compare grant scoping, cross-owner handoff and recovery with Swarmarium's independent installations. The open package also provides local coordination and adapter patterns.
- **Adapt ownership rules from COORD-Harness.** Use one active claim, versioned handoff, and durable receipts as the baseline. The remote version needs authenticated owner identity, a current lease generation for protected writes, and reviews tied to an immutable artifact.
- **Keep delivery harness-specific and make receipts explicit.** Multiagents shows why a broker acknowledgment, a harness input echo, and a completed forwarding turn provide different evidence. Agent Mail's Rust cursor and receipt stages are useful design references.
- **Offer review and discussion as project policies.** Superharness supplies a discussion transaction worth adapting. Metaswarm supplies an evidence packet, independent validation, and review rules for teams that choose that workflow.

## Upstream sources

| Repository | Review revision |
| --- | --- |
| Concord MCP | [`e1ad838`](https://github.com/Get-Concord-AI/concord-mcp/tree/e1ad838f7449e1f1bed0001a130cae2c29db93ac) |
| multiagents | [`b0ed696`](https://github.com/zetbrush/multiagents/tree/b0ed6961e445e7bfc570456737954344ec52e20e) |
| COORD-Harness | [`1d8512b`](https://github.com/0marm0/COORD-Harness/tree/1d8512b022fa9d7a87225a90541a69b570e36f02) |
| superharness | [`c015226`](https://github.com/artificemachine/superharness/tree/c0152265d16de42b6759dd120a02ca1f5899cb4f) |
| Metaswarm | [`1ca18ad`](https://github.com/dsifry/metaswarm/tree/1ca18ad49e9c056e44694ff7570a2f6baded26bc) |
| MCP Agent Mail, Python | [`564ec94`](https://github.com/Dicklesworthstone/mcp_agent_mail/tree/564ec94affffeca4c3988a8a99004ea26f6dbd5f) |
| MCP Agent Mail, Rust | [`8b32425`](https://github.com/Dicklesworthstone/mcp_agent_mail_rust/tree/8b32425df94e2a39ba4bf5f2760912117f5c9408) |

## Questions for the review

1. Can two agent owners authorize workers in a common project while retaining control over their own credentials, budgets, and execution?
2. Can a worker claim or hand off work with a durable record of authority, dependency state, artifacts, and review?
3. When a peer sends a message, which layer persists it, delivers it to an active or idle harness, and records what was actually received?
4. Does a restarted worker or a replacement orchestrator recover useful state from the shared record?
5. Which capabilities are portable enough to integrate or adapt, and which assume a specific broker, host, or workflow?
