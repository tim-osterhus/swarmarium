# Supervised handoff exercise

This page describes the original single-pass exercise. For bounded automatic pickup, the scoped client operations and the optional stock task, see [supervised activation](supervised-activation.md).

This is an offline protocol exercise. All examples use fresh disposable SQLite state. The base package version, native launch restrictions and optional T3 route remain unchanged. No provider, installation on a participant machine, account setup or listening service is needed.

## Replay one assignment

From the source directory with Python 3.11 or newer, run

```sh
printf '%s\n' '{"input_text":"lot 17","idempotency_key":"case-17"}' | python3.11 -I -B tests/supervised_replay.py
```

The runner accepts one bounded fictional input and key. Its temporary directory contains a new database and an empty worker directory. The test seeds four distinct synthetic member and device records directly into that database without creating invitations. It creates ephemeral test capabilities in memory, verifies the outcome and discards the directory. No operator names, paths, tokens or real input are required. Never connect this fixture to an existing project.

The JSON response includes the frozen intake receipt, scoped outcome, ordered event trace and cleanup counts. Check `outcome.evidence.text` against `LOT 17`, compute SHA-256 on those six bytes without a newline and require one approval at submission revision 1, order version 4, one settled unit, zero outstanding reservations and no active devices or grants. Each new process intentionally creates a new project. The replay verifies duplicate intake and decision within that project. Run `python3.11 -m pytest -q tests/test_supervised.py` for refusal and recovery cases.

## Authority and worker

1. The trusted local owner calls `supervised.configure` once on a disposable project. It pins distinct creator, dispatcher, builder and reviewer devices and members, a workspace identity and reset window. The contributor separately publishes a short-lived session with the controlled profile and explicitly offers capacity for the permitted model. A missing offer or expired session blocks execution.
2. `supervised.intake` requires the scoped creator with launch-request rights. It creates a native work order and launch request in one write transaction, with an input commitment, transformation, expected revision, limit, route, deadline and stable request key. Repeating a key with a different payload fails. The creator gets no authority to approve it.
3. `supervised.dispatch` requires the designated dispatcher device key and the exact receipt. A shared creator login cannot decide. The contributor-side `LocalWorker.poll` is one controlled pass over authorized launches. The host triggers that pass. It only claims an approved assignment using the designated contributor device and empty workspace. The single execution grant stays in memory. The transform sees only the input text. Publication of a session alone cannot activate work.
4. The worker identifies itself, proves empty pickup, observes and acknowledges the original assignment, and enters the deterministic transformation once. The ledger keeps a durable execution intent before entry. The local worker performs the explicit uppercase fixture on the supplied text and has no tool, file or network interface. The single request unit is a declared limit. It measures no provider billing.
5. The reviewer reads the pinned artifact via `supervised.inspect_evidence`. The standard review transaction independently checks the exact stored bytes, input, receipt, identity and revision, including a byte-based recomputation. `supervised.outcome` rechecks the original scoped creator grant, current membership, project and evidence on read. The controlled artifact stays in the private launch record. Ordinary project work listings do not carry its bytes. The local SQLite owner is trusted.
6. Disconnecting the controller while the worker retains its scoped capability allows reconnect and receipt replay on the original claim. A lost submission reply reconciles from the committed receipt. For a lost worker, the trusted controller can call `local_worker.reconcile` on the original launch. A proven pre-execution stop settles zero. A confirmed attempt settles one. Ambiguous work after execution intent without a receipt stays held with a revoked grant and reserved unit. Do not relaunch. A device pause, contribution withdrawal or revocation stops reuse of the previous approval. An in-flight pure transform may finish locally, but the authority refuses its output after withdrawal.

## Qualification limit

The fixture simulates separate owners under a single test operator. The workspace check binds an empty local directory to the opt-in. It does not prove separate operating-system custody or sandbox an arbitrary program. There is no network transport or autonomous scheduler here. This slice supports a single immutable transformation and a single route per disposable project. Changed work needs a new intake and decision. The negative tests intentionally retain a reservation in the ambiguous crash case. An independently operated device and separate authorization are required before claiming cross-owner operation.

## Read-only attention and briefing

Local Python contract on the same disposable SQLite state as the handoff above. No new port, registration, service, inbox, background process or client-specific storage. Core owns the data. Clients may present the same record differently.

Call `supervised.read(store, creator_token, operation, project_id=pid, work_order_id=oid, **options)`. Supply the original current scoped creator capability. A known ID alone provides no access. The separate local `supervised.read_dispatcher` call requires the configured dispatcher's device credential. Never send a device key to a client or shared workspace. All six reads are non-authorizing. The access check, source lookup and projection share one transaction on each call.

| Operation | Inputs and result |
| --- | --- |
| `get_briefing` | Optional `since=prior_cutoff`. Returns `attention` as a reference, `cutoff`, `waiting_on`, `reason`, `independent_work`, `coverage`, `last_recorded_ms`, `changes`, `superseded`, `summary` and current scoped status. |
| `project_snapshot` | Same single-order scope, cutoff and current state, without changes or the narrative. No inference about other workstreams. |
| `list_attention` | Optional `kind`, `state` and `workstream` exact filters. Returns zero or one item and a cutoff. This slice has one controlled workstream. |
| `get_attention` | Pass `reference=brief["attention"]`. Returns exact current item or `STALE_ITEM`. Options describe decisions for an authorized owner. The read surface exposes no actions. |
| `list_activity` | Optional `since=page["cursor"]`, `limit` from 1 through 100. Returns ordered `events`, a cursor, `more` and the current cutoff. Each page revalidates scope and history prefix. |
| `get_evidence` | Pass `reference=brief["evidence_ref"]`. Only the original authorized creator can obtain the approved evidence. Require the returned revision, digest and exact bytes. A stale or unavailable reference does not authorize a previous copy. |

The cutoff is a comparison aid. It supplies no identity or right. Keep it per actor, project and order. When an update supersedes a saved brief, refresh the references even when the event suffix is empty. For example, an expired contribution may change eligibility without a new durable event. Clear cached excerpts on denial.

The test fixture alone seeds fictional principals. The deterministic brief uses no outside synthesis or knowledge exchange. Unknown team reports and independent workstreams stay unknown. This is a one-order contract. Cross-project aggregation, voice, web presentation, reply operations, shared login decisions and later operator qualification gates are outside it.
