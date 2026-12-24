# Standing delegation on a supervised project

Local SQLite feature, evaluated offline with synthetic owners. The safe default is manual dispatch. The [activation guide](supervised-activation.md) still applies to the one-order controller. This extension adds a bounded window for a contributor who opts into one numbered mandate. Direct native launch stays disabled.

For an [existing named agent](ordinary-worker.md), use the regular creator grant and opt into the exact selection or future intake. The dedicated supervised examples below use different task types.

## Reproduce without a provider

Use a disposable Python 3.11 environment with pytest and the peer extra. Run from the source root with assertions enabled.

```sh
python -I -B tests/policy_replay.py
python -B -m pytest -q -W error -p no:cacheprovider tests/test_standing.py
```

The first replay starts one controller before two allowed intakes. It leaves an earlier order, a missing-offer case, an overlong input and an exhausted policy unexecuted. It reviews each successful revision and checks the creator and dispatcher views, retries, settlements, restart and teardown.

The second replay creates a generic order and a sibling, starts a waiting research worker and installs a policy for the first order only. It checks two transport receipts, the original grant before and after review, an unrelated grant, the unchanged sibling, restart and teardown. The tests use local SQLite, loopback HTTP, actual process boundaries, ordinary enrollment in the replay, separate synthetic roles and a simulated outside server. Some refusal tests use seeded synthetic rows and a test clock. No real source, model or independent operator participates. Use `--installed` on the replay only with a matching isolated package. The controller then imports the installed code.

## Install a mandate

The trusted project owner operates only on the private authority host. This interface requires local database access and the designated dispatcher's device proof. It has no HTTP or MCP policy-writing route. Use the existing project with four distinct current members, a scoped creator, a dedicated builder, a separate reviewer and the configured dispatcher. The device owner controls the private empty workspace and the offer. The project cap, offer and policy limit all apply. A shared operator login does not establish independent custody.

For new local orders, first configure the [route and identities](supervised-activation.md#authority-and-clients), a project cap of two requests and a `supervised_only` creator grant. Install from trusted local code with values already in memory. Pass no secrets on a command line.

```python
from swarmarium import standing, supervised

receipt = standing.install(
    store, dispatcher_key, project_id=project_id, expected_revision=0,
    creator_grant_id=creator_grant_id, workspace=workspace,
    task=supervised.RESULT, max_input_bytes=12, max_requests=2,
    parallel=1, expires_at_ms=until_ms,
)
```

The receipt pins the rule and revision. Preserve it privately. Revision zero means that no rule has ever been installed. An update requires the actual preceding revision, including after revocation. The authority records the project, installation, four role bindings, device and member IDs, original grant, task, input class, model, workspace, window and limits locally. The approved task determines the exact permitted capability list. The rule cannot change a route or issue a grant.

The contributor independently runs the [foreground controller](supervised-activation.md#controller-lifecycle) with `--policy-revision 1 --max-orders 2` appended to its ordinary arguments. Use the actual revision. Wait for readiness before sending orders. The default without a policy remains one manual assignment. Each opted-in session advertises its revision and task. Manual work cannot borrow the policy session. A T3 stock mandate instead uses `supervised.STOCK`, a configured T3 target, two requests and a one-order controller. No arbitrary task, alternate model or extra message is eligible.

The creator uses `supervised_intake` unchanged, with fresh stable keys for distinct orders. The immutable receipt records the original request. Read the current authorization from the briefing. The dispatcher evaluates the exact version and digest in the intake transaction. An approval uses one slot and counts against the mandate even if never picked up. Wait for the preceding settlement before sending the next order. Overlapping work stays manual. The atomic claim reserves units only on admission. A local transformation consumes one unit. T3 uses two sends, one for pickup and one for the assignment. Unknown outcomes keep their reservations.

An eligible request must still satisfy the exact creator, route, device, task, workspace, model, tools, session, offer, budget and time checks at pickup and before execution. Changing a receipt or replaying a key cannot enlist an old order. Missing consent and mismatches appear in Needs You. A manual decision uses the existing exact dispatcher receipt and a separately eligible manual controller. Expired or cancelled work cannot be revived by a new rule. Malformed and unauthorized intake still fails before order creation.

## Select a single pre-existing public research order

This special case uses the existing generic creator interface. Prepare only on a trusted isolated authority. Do not enumerate a queue, import an answer or create a replacement. Treat source material as untrusted. This path synthesizes supplied public evidence. It never fetches URLs. The T3 prompt forbids tools. A prompt cannot establish host or provider isolation. Require a separately verified read-only environment before any real use.

1. Reconcile the exact original scoped creation receipt, current `work_status`, actor, original grant, original title and description and public-only classification. Require the same project and current version. Only an open, unclaimed, empty-payload order with no fence, submission or prior launch qualifies. New generic creations record their original grant locally. For an older actor-only record the trusted operator must independently establish the same grant, supply `legacy_creation_key` and explicitly set `legacy_grant_verified=True`. This checks the original idempotency record as well. The database alone cannot identify an unrecorded historical credential. Stop if uncertain.
2. Supply the selected primary sources in order. Each needs a distinct complete HTTP(S) URL without credentials, publication date as `YYYY-MM-DD`, retrieval time as UTC epoch milliseconds and a nonempty excerpt. Use the owner’s freshness requirements. Reference excerpts alone cannot prove a live search.
3. Start the separately consenting contributor on the dedicated T3 route with the usual T3 arguments and `--policy-revision 1 --await-research` for the next revision. One slot, two requests, one permitted task and no order prompt. Wait for its ready event. Begin with enough time for the entire handoff. Check actual provider eligibility separately.
4. The local owner installs the exact selection once. The dispatcher checks it in the same transaction. A missing waiting offer, changed selection or other admission mismatch rolls back the selection, leaving the generic order untouched. A successful install records a single launch ID and the controller picks it up automatically.

```python
from swarmarium import research
from swarmarium.models import hash_request

selection = {
    "work_order_id": oid, "version": current_version, "public_only": True,
    "input_sha256": hash_request({"title": title, "description": description, "payload": {}}),
    "sources": sources,  # each has url, published, captured_ms, excerpt
}
receipt = standing.install(
    store, dispatcher_key, project_id=project_id, expected_revision=0,
    creator_grant_id=original_grant_id, workspace=workspace,
    task=research.TASK, max_input_bytes=4096, max_requests=2,
    parallel=1, expires_at_ms=until_ms, selection=selection,
)
```

The digest covers canonical UTF-8 order JSON. The launch also commits to the instructions and the ordered source set. The response is a JSON string with `summary`, `limitations` and ordered `citations`. Each citation must match the URL and publication date and include a nonempty verbatim quote. The assigned reviewer must compare the exact bytes and facts against the independently verified originals. A settlement or structurally valid answer alone gives no approval. After review the original scoped `work_status(work_order_id)` returns `evidence` with text, SHA-256, reference and submission revision. Before approval evidence is null. Sibling orders and secondary grants retain ordinary status only. No new tool or project read is granted.

## Pause, withdraw and recover

Use `standing.revoke(store, dispatcher_key, project_id=project_id, revision=revision)` to stop the current rule. Superseding it also stops pending approvals under that revision. Follow [controller stop and withdrawal](supervised-activation.md#controller-lifecycle) independently. Revocation cannot recall already released bytes. Reconcile the exact original attempt and reviewer receipt. Never clear locks, repeat an uncertain send or convert a held reservation to unused capacity. A completed review remains pinned. A role or grant revocation still denies its reads.

The owner chooses the controller deadline. Earlier project, policy, credential, session, lease and offer limits win. An expired or withdrawn contribution needs new explicit consent. A policy revision cannot reset a budget or renew an existing device offer. A current route can be replaced after settlement and revocation. Preserve historical bindings. There is no automatic rotation, grant migration, cross-owner controller or remote SQLite access. A trusted local operator must resolve any missing historical binding, spent window, held run or expired credential before another exercise.
