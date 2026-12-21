# Contributor budgets

The Step 4 implementation lets an enrolled worker **reserve a declared quantity** before attempting a work-order operation. The project checks its cumulative cap, the contributor's offer and the live lease in one SQLite write transaction. The ledger makes no model calls. Using the ledger is opt-in. It cannot limit spending by unrelated processes or enforce provider billing.

## Who holds what

| Principal | Data and rights |
| --- | --- |
| Project administrator | Sets a cumulative project limit in requests or tokens. Controls the private database, including all shared offers and receipts. |
| Contributing device | Retains the private profile, provider login and paired device key. Publishes the offer, sees that window's totals, withdraws consent and reports actual use. |
| Enrolled worker | Uses only its current worker token. Needs read and claim permissions, a current lease and an allowed agent and model. It can request a reservation but cannot publish an offer, inspect another balance or issue refunds. |

Use one stable, opaque pool name for a shared allowance within a member. List every approved worker and model that draws on it. A second member can use the same names with an independent balance and reset. Membership comes from enrollment. The project cannot detect the same provider account behind different aliases or across installations. Only contribute amounts set aside for this project. Coordinate any other use with the owner.

## Walkthrough with synthetic units

Start with the [private setup](owner-setup.md) and its paired `build-1` worker. Run the following command on the authority host. A zero cap stops new reservations. Repeating this command changes the cap without resetting existing charges. The unit is fixed once configured.

```sh
python -m swarmarium budget-set --home authority --unit tokens --limit 1000
```

On the contributor's machine, keep the profile outside the project and worker sandbox. Use a file accessible only to the current user. This POSIX shell example creates a fresh, private test directory and a five-minute window. Use a real reset instant and an owner-approved freshness deadline for a real offer.

```sh
d=$(mktemp -d)
now=$(($(date +%s) * 1000))
reset=$((now + 300000))
(umask 077 && cat > "$d/allowance.json" <<EOF
{
  "pool": "shared", "unit": "tokens", "agents": ["build-1"],
  "models": ["primary", "alternate"], "parallel": 1,
  "limit": 2000, "used": 1200, "reserved": 300, "share": 400,
  "source": "owner", "time_zone": "UTC", "observed_at_ms": $now,
  "reset_at_ms": $reset, "expires_at_ms": $reset
}
EOF
)
python -m swarmarium budget-offer --url "$SWARMARIUM_URL" --identity laptop --profile "$d/allowance.json"
```

The contributor has 500 units available and offers 400. The CLI sends only the capped amount, pool, unit, eligible agents and models, concurrency, reset and expiry to the paired installation. It accepts an owner observation or a provider observation supplied by the owner. Unknown or estimated values cannot fund an offer. No provider connection verifies these figures. The private file records a snapshot. It is never updated automatically. The authority measures consumption since publication separately.

The issuer shares the pool name, model aliases, unit and reset with the permitted worker. These commands use the worker environment from the pairing guide. Set `ORDER`, `VERSION` and `FENCE` from the current claim. Supply `reset` from the offer. Generate and persist a unique operation ID **before** the first attempt. Retain that ID with the authorized checkpoint so another holder can reconcile an interrupted attempt.

```sh
op=$(python -c 'import uuid; print(uuid.uuid4().hex)')
python -m swarmarium budget-reserve --work-order-id "$ORDER" --expected-version "$VERSION" --fence-token "$FENCE" --operation-id "$op" --unit tokens --pool shared --reset-at-ms "$reset" --model primary --amount 100
```

An identical retry reports `replayed: true`. A project-wide operation ID with different inputs or a different claimant conflicts. **Never execute a replay.** A lost acknowledgment requires reconciliation with the performing harness. Never issue a new ID to get around an uncertain result. A new reservation alone is insufficient to authorize a real external effect. Check execution consent, review policy, current authority and grant again at the owner boundary.

The issuing device can now record the synthetic result and close the offer. Recording 70 of 100 units releases 30. Report zero only after confirmed non-execution. If actual use exceeded the reservation, report the full amount. A repeat with the same usage is safe. A different amount conflicts.

```sh
python -m swarmarium budget-settle --url "$SWARMARIUM_URL" --identity laptop --operation-id "$op" --actual 70
python -m swarmarium budget-status --url "$SWARMARIUM_URL" --identity laptop --pool shared --reset-at-ms "$reset"
python -m swarmarium budget-withdraw --url "$SWARMARIUM_URL" --identity laptop --pool shared --reset-at-ms "$reset"
```

Status shows 70 used, zero reserved and 330 remaining before withdrawal. This is the contribution balance. A project cap, concurrency limit or expired grant can still deny admission.

## Failure and recovery rules

- The gateway uses server time. An offer cannot outlive its reset. Consent can end early. Replaying an offer cannot increase its limit, undo withdrawal or create an overlapping window. After reset, publish a fresh observation. Earlier charges remain on their original member and window.
- Unknown operations stay reserved against the project and keep a concurrency slot across expiry, lease transfer and reset. The original issuer can reconcile after withdrawal or lease expiry. Revoking the issuer prevents new reservations and settlement. Preserve any unresolved holds for manual investigation. There is no device replacement or administrative refund path yet.
- A closed or stale lease, wrong holder, stale version or fence, unlisted model, exhausted contribution and exhausted project cap stop admission. On ordinary orders, model names express eligibility only. Opt into ordered selection using the policy below.
- These routes use `POST /v1/budgets/{offer,status,withdraw,settle,reserve}` on enrolled SQLite only. Contributor commands use the device credential and installation ID. Only reserve takes a worker token. Keep device credentials out of MCP, session profiles, checkpoints and prompts. Existing work orders and other backends retain their previous behavior.

## Governed execution and mandatory reviews

To opt in, configure the project for `requests`, enroll the participants and include this object in the work-order payload. Replace the digest with the SHA-256 of the actual input. Only owner-managed SQLite supports this policy. Use the same names in the enrollment, policy and offers. The implementation treats each model label as a declared family identifier. It does not independently attest a provider or actual model.

```json
{
  "resource_policy": {
    "input_sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    "workers": [
      {"agent_id": "build-1", "model": "primary"},
      {"agent_id": "build-1", "model": "alternate"},
      {"agent_id": "build-2", "model": "primary"}
    ],
    "reviewers": [
      {"agent_id": "verify-1", "model": "independent"}
    ]
  }
}
```

This example pins the three bytes `abc`. Each participant needs a current grant, a live [session](harnesses.md), an unexpired device offer for its own agent and family, a free concurrency slot and enough contributed and project units. Give separate families different pools only when their underlying allowances really are separate. Each reviewer must belong to a different enrolled member and declare a different family from every worker and other reviewer.

1. Read `resource_status` through CLI `get`, HTTP or the MCP tool `get_work_order`. The first eligible route in policy order wins. Only the selected participant gets its reservation inputs. An active lease protects the current holder. A change in eligibility invalidates an earlier selection at admission. The authority cannot start remote processes.
2. Claim using the current work-order version. On continuation, verify and restore the selected checkpoint locally. Only its author or designated successor can resume the protected stage. The authority checks the manifest, pinned input and known effects. A new claim advances both version and fence.
3. Use the local command below, with a stable operation ID and a private receipt directory dedicated to this installation. It checks an ordinary file of at most 512 KiB, requests one unit, verifies a fresh actor-bound permit and counts bytes and line feeds. There is no shell, prompt or provider invocation in the executor.

```sh
python -m swarmarium budget-execute "$ORDER" --file "$INPUT" --operation-id "$op" --receipts "$HOME/.swarmarium-checks-demo"
```

4. The local receipt is committed before the command returns. If the response is lost, repeat the same command under the same identity while the stage is current. A completed receipt returns the prior result even if the file has disappeared. A pending attempt or gateway hold without a terminal result requires reconciliation. The issuer calls `budget-settle` with the verified usage. A zero settlement means confirmed non-execution. The issuer attests to usage. Provider consumption is unverified.
5. To continue elsewhere, include the operation ID as a completed effect in the checkpoint, include the pinned input and name the authorized successor. An exhausted holder cannot consume another member's share. Wait for lease expiry before takeover. For submission include `operation_id` in test evidence and address the last mandatory reviewer. The submitting worker must own a settled operation for this stage.
6. Each named reviewer uses the same command on the exact submitted artifact and settles its own unit before deciding. Every approval advances the version. Earlier approvals leave the order submitted. Only the last approval or a request for changes produces a completion. The terminal reviewer receives the addressed inbox request. Earlier reviewers currently discover their turn through `get_work_order`. They must poll. Omitted, reordered and substitute reviewers cannot bypass the policy.

When a required participant is offline, missing a grant or out of capacity, the result is `deferred`. A known allowance reset or lease expiry supplies `retry_at_ms` as the earliest time to recheck. Unknown availability returns null. A reset still needs a fresh contribution. Review counts, the roster and family requirements remain unchanged. The ledger relies on local device statements about identity and usage.

See the [acceptance plan](ROADMAP.md#4-delegate-within-each-contributors-limits) for the separate independent-owner and natural provider-interruption tests.
