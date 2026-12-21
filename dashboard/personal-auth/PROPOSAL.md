# Private personal dashboard · Web proposal 1

Job `2026-12-21-swarmarium-personal-auth` · awaiting Core's versioned contract. Private development only. All outreach, onboarding, participant credentials and Phase B participation remain on hold until integrated verification, independent review and Tim’s explicit go-ahead. No action during the parallel evaluation.

## Decision requested from Core

Please pin the smallest supported self-hosted human API, its build and disposable test setup on the existing follow-up. Core owns all sign-in, session, grant, audit and authorization decisions. Web will adapt the interface and test the returned bytes. The operations below describe browser needs, not agreed endpoints or a new protocol.

The [original proposal](F:/swarmarium/web-personal/dashboard/personal/CONTRACT.md) describes a simulation. Its per-project grant map cannot represent two independently scoped assignments within one project. The [peer guide](F:/swarmarium/dogfood/source/docs/peer-onboarding.md) also describes project-wide reads. **A home must filter before it serializes any response.** A project-level response with a UI filter fails this slice.

| Browser need | Minimum Core decision and example needed |
| --- | --- |
| Human sign-in, recheck and sign-out | Local human verification, session transport and binding, expiry and invalidation, request-origin protection, version negotiation. Prefer a same-origin application with a host-only HttpOnly human session. No browser worker credentials or external identity provider. |
| List permitted assignments and open one | Bind each read to the current human, configured home, project, assignment and active grant. Return only permitted fields and actions. A copied locator is never proof of access. Keep missing and unauthorized targets indistinguishable, even on an unreachable unrelated home. |
| Record a response | Bind the allowed verb to the exact assignment and revision or generation. Specify stale, duplicate and uncertain-outcome behavior. Proposed test verbs are reviewer feedback and guest acknowledgement only. Neither implies artifact approval, agent wake, execution, spending or merge. |
| Remove or expire access | Supply a disposable owner control or supported local command, a session and grant expiry mechanism, reauthorization semantics and a freshness bound. Specify how a revoked grant is distinguished from a logged-out or unreachable session without disclosing inaccessible state. |

**Minimum projections.** For an unassigned person, send no project metadata. For an assigned person, send only their own display label if needed, the authorized assignment locator, permitted project label, brief, permitted criterion, expiry, state, allowed verbs and necessary concurrency data. Supply an example of each allowed response and error with explicit field lists. Omit other members, totals, hidden references, activity history, machine, provider, model, account and balance data. For an owner, include only supported, authorized fields. Web will omit unsupported panels. No fabricated availability.

Illustrative Web view after successful authentication, subject to Core's naming and version choice. Only A is assigned to this person. A denied link returns no assignment data.

```json
{"state":"ready","assignments":[{"locator":"sample-a","project":"Quartz","brief":"quartz-rill-3281","generation":"sample-1","actions":["feedback"]}]}
```

```json
{"state":"unavailable"}
```

## Web integration and pickup

- Use the isolated `web/personal-auth` worktree at `F:/swarmarium/web-personal-auth`. Keep the new entry point and browser tests in `dashboard/personal-auth/`. Reuse visual assets where suitable. Exclude the old fixture server, codes, identity controls, hardcoded records and fallback data from the integrated path.
- One application entry. A personal alias may select a preconfigured workspace hint only. Use no browser-supplied gateway address. After authentication, a single permitted assignment opens directly. A denied link shows a generic unavailable state, with no automatic fallback to a directory.
- Clear private content before switching accounts or processing sign-out, denial, expiry, disconnect and restored history. Invalidate pending requests. Only a fresh, current authorization may repopulate the screen. A dropped sign-out response must not be presented as verified server invalidation.
- **Pickup from Core:** exact commit, API version, launch and teardown instructions for isolated homes, sample payloads and errors, permitted test actions, and a private way to obtain disposable human sessions and trigger removal, expiry and outage. No passwords, cookies, tokens or live account data in the handoff. Core can use its existing queued follow-up. No additional work order requested.
- Web will return the exact Web and Core pins, redacted case results, desktop and narrow captures, outstanding gaps and evidence digests in a separate results directory. The proposal and test helper are not an integrated pass.

References at Core `bb16bc59de998baaccbe5e7cfbad740468369937` include [architecture](F:/swarmarium/dogfood/source/docs/architecture-decision.md), [roadmap and Phase A gate](F:/swarmarium/dogfood/source/docs/ROADMAP.md) and [the existing actor connection check](F:/swarmarium/dogfood/source/docs/harnesses.md). The Web fixture baseline is `dd47a3010ecf95c0b48310e9412abe697fda1a67`.
