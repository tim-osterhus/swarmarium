# Use a named worker on its existing thread

An operator can connect a waiting participant to a thread they already own. The host keeps the model, billing settings, instructions, permissions, plugins, browser, MCP servers and other tools configured for that thread. This path does not write global settings or start a new agent.

## Configure and consent

Use Python 3.11 or newer with the `peer` extra. The local WebSocket client also needs `activation`. Keep the gateway, enrollment files, account controls and billing policy under their respective owners. The participant needs its own device, the exact project and installation, and a scoped worker grant. It does not need the authority database.

1. Configure the project with `supervised.configure`, an enrolled named worker, distinct creator, dispatcher and reviewer, a project budget and a matching contributor offer. Use `owner-agent-v1` and the actual host's profile. Bind the exact account, project, thread, model and effective configuration in the operator's `context_sha256`. Set the consent expiry, workload, input, output and time allowances explicitly. A serial worker can accept a second order while finishing its first if the policy has remaining capacity.
2. Supply an independent `store.owner_witness(profile, receipt_or_none)` at the authority. Verify the authenticated owners, environment and actual action evidence before returning the fields in `owner_agent.authorize`. Refuse stale or unverified evidence. The worker cannot authorize itself. Request the tools needed for this job. A live search, Playwright interaction and native Browser Control are different evidence types.
3. Run the prepared participant with the owner’s connector below. Use `run --state DIR --keys DIR --task owner-agent-v1 --consent --until-ms N` in the wrapper's arguments. Verify `peer.waiting(store, peer_id=supervised.current_peer(store))` before dispatch. Listener presence and a claim have different meanings.
4. For an existing untouched order, enable exact creator readback with `creator_access.enable`. Install `standing.install` as the designated dispatcher with the creator's grant, order ID, current version, canonical input digest and expected result `owner-agent-v1`. See `tests/test_owner_agent.py::test_normal_worker` for the complete Python call sequence. Existing orders outside that selection remain pending. To include future matching arrivals, opt into `ordinary_intake=True`. The creator continues using `create_work_order`. The six extended views need a separate read binding for each order.
5. Review the exact submitted bytes and revision independently before approving. Check approved evidence using the original scoped `work_status`. Settlement alone never signifies approval.

## Existing WebSocket connection

Use the owner's running, authenticated loopback app server and an idle loaded thread. Supply the trusted target and callbacks from the participant's local configuration. Keep these out of the work order.

```python
from swarmarium import agent_review, participant

def run(target, verify, observations):
    with agent_review.connected(target, verify=verify, observations=observations) as host:
        return participant.main(owner_host=host)
```

`target` supplies `daemon` (a loopback `ws://127.0.0.1:PORT`), `home`, `cwd`, `thread` (canonical UUID), `model`, `user_id`, `project_id`, `installation_id` and `context_sha256`. The bundled connector checks an OpenAI ChatGPT account with a stable top-level user ID. For an already authenticated local transport, supply `agent_review.ConfiguredThread(transport, thread_id=..., verify=..., observations=...)`. The operator must verify its actual account and scope. No login material belongs in the task.

* `verify(profile, thread_metadata, context_or_none)` must prove the exact host, identity, current authorization, writer, configuration, permitted costs and capacity. Only explicit success qualifies. Prior turns and the preview are withheld from this callback.
* `observations(context, turn_id, items)` maps item identifiers and kinds to the host's actual action receipts for this run. It must preserve provenance and dates. The authority checks the receipts independently.
* The transport supplies `rpc(method, **params)`, `watch_notifications(callback)` and `pump_notification(deadline)`. A fresh WebSocket uses `persistent=True`. After validating the idle thread and empty queue the adapter calls `thread/resume` with its exact ID and `excludeTurns=True` once to subscribe, then checks identity, readiness and authority again. A refused subscription holds before the first send. An already subscribed stdio transport needs no resume.
* Each start sends the exact input and unique client message ID without configuration overrides. An acknowledged start and a complete matching final answer are separate requirements. Commentary reports progress. Unrelated turns never supply the answer.

## Stop and recover

A local stop, revoked authorization, busy thread or writer conflict holds execution. Never take over a lock. A stop during a correlated active turn can interrupt only that exact turn. A durable dispatch intent survives a lost reply. On restart use the original state, identity and consent deadline. Reconciliation reads the exact thread without resuming or starting it. Require one complete matching request, original input and intact final answer. Missing or conflicting evidence stays held. Returning a saved result never regenerates it.

## Shared work

This connector refuses a different owner's work. For shared work, both parties must supply a separately enforced project environment, including tool, file, delegated job and result boundaries. Both the local host and authority must verify `owner_agent.project_binding`. The environment must enforce `project_guard` at each operation and descendant, with no access to either owner's general host. A prompt or project label cannot provide this isolation. Leave the route disabled if these conditions cannot be proven.
