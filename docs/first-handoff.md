# First handoff

Check a packing list from creation through a verified review. One person can play all three roles with synthetic data. This demonstrates grant separation. Independent custody requires different people and separate OS permissions.

Complete the [first run](quickstart.md), including the optional `[peer,mcp]` install. Leave the gateway running. Use a POSIX shell for these examples. On Windows use a local shell with Python or adapt the variables using the [PowerShell examples](peer-onboarding.md#invite-and-request). No remote machine or AI session is required.

Open a fresh private working directory alongside `swarmarium-demo`, outside the source. Use this same working directory and the installed Python for each terminal below. Start with no Swarmarium environment variables. Keep secrets out of shell history, chat and Git. These examples store credentials in private files.

## Owner issues three invitations

Use the authority owner's terminal. Each invitation is single use and defaults to 20 minutes. Only issue one when the recipient is ready.

```sh
python -m swarmarium invite --home ../swarmarium-demo --member author-member --device author-device --agent author --permission work:read --permission work:create --out author.json
python -m swarmarium invite --home ../swarmarium-demo --member builder-member --device builder-device --agent builder --permission work:read --permission work:claim --permission work:submit --out builder.json
python -m swarmarium invite --home ../swarmarium-demo --member checker-member --device checker-device --agent checker --permission work:read --permission work:review --out checker.json
```

## Pair and verify each role

Open three separate role terminals. In each, set `role=author`, `role=builder` or `role=checker` first. Run the following block once per role. For a separate participant follow [restricted onboarding](peer-onboarding.md) instead of sharing a directory.

```sh
python -m swarmarium peer-keys --out "$role-keys"
export SWARMARIUM_URL=http://127.0.0.1:8100
export SWARMARIUM_WORKER_WRAP_FILE="$PWD/$role-keys/worker.wrap"
SWARMARIUM_DEVICE_WRAP_FILE="$PWD/$role-keys/device.wrap" python -m swarmarium pair --url "$SWARMARIUM_URL" --invitation "$role.json" --identity "$role"
export SWARMARIUM_TOKEN_FILE="$PWD/$role/worker.token"
```

Expect `pending`. The worker cannot read work yet. In the owner terminal run `python -m swarmarium pending-devices --home ../swarmarium-demo`. Compare each full fingerprint with its pairing output over a trusted channel, including actor, scope and device. On a mismatch stop and [decline](peer-onboarding.md#verify-approve-or-decline). For each match replace the two placeholders.

```sh
python -m swarmarium approve-device --home ../swarmarium-demo --device DEVICE_ID --fingerprint FULL_FINGERPRINT
```

Remove the spent invitations privately. In each role terminal run `python -m swarmarium me` and `python -m swarmarium pickup`. Check active identity and exact permissions against the invitation. Initial inboxes should be empty. A real harness must have access only to the worker token and worker wrapping key.

## Creator opens the order

In the `author` terminal run the CLI. The current worker MCP server has no creation tool.

```sh
python -m swarmarium create --title "Check that crate quantities total 10" --idempotency-key create-list
```

Copy the returned `work_order_id` into the builder and checker terminals as `ORDER='actual ID'`. The numbers below assume a fresh order, no intervening changes and a live lease. Read each returned version and fence. Stop if they differ and inspect `python -m swarmarium get "$ORDER"`.

## Builder claims and submits

In the `builder` terminal locate the order and claim version 1. Create the exact bytes, check the sum and send a review request with the submission.

```sh
python -m swarmarium pull --available
python -m swarmarium claim "$ORDER" --expected-version 1 --lease-seconds 300 --idempotency-key claim-list
python -c "from pathlib import Path; p=Path('list.txt'); p.write_bytes(b'crate A: 3\ncrate B: 7\n'); assert sum(int(line.split()[-1]) for line in p.read_text().splitlines()) == 10"
SHA=$(python -c "import hashlib; print(hashlib.sha256(open('list.txt','rb').read()).hexdigest())")
python -m swarmarium submit "$ORDER" --expected-version 2 --fence-token 1 --artifact-ref fixture:list.txt --artifact-sha256 "$SHA" --test-evidence '{"sum":10}' --reviewer-actor-id checker --idempotency-key submit-list
```

Expect revision 1. The reference is a label. Make `list.txt` available unchanged to the checker over a private route. This example uses the same local directory.

## Reviewer verifies and decides

In the `checker` terminal inspect the addressed request and current order. Set `MESSAGE_ID` from the request and `SHA` to its exact lowercase `artifact_sha256`. Require a pending request for this order, revision 1 and current version 3. Observation records receipt only.

```sh
python -m swarmarium pickup
python -m swarmarium get "$ORDER"
python -m swarmarium receipt "$MESSAGE_ID" --stage OBSERVED
python -m swarmarium verify "$ORDER" list.txt
python -c "from pathlib import Path; print(Path('list.txt').read_text())"
```

Independently check both quantities and the sum. If bytes are missing, the digest differs or the task fails, withhold approval. Investigate or use `REQUEST_CHANGES` for a reviewed defect. Only after a successful review run the following.

```sh
python -m swarmarium receipt "$MESSAGE_ID" --stage ACKNOWLEDGED
python -m swarmarium review "$ORDER" --expected-version 3 --submission-revision 1 --artifact-sha256 "$SHA" --verdict APPROVE --idempotency-key approve-list
python -m swarmarium audit --work-order-id "$ORDER"
```

In the builder terminal run `python -m swarmarium pickup`. Match the completion, verdict, revision and digest. Use its own message ID in `python -m swarmarium receipt COMPLETION_ID --stage ACKNOWLEDGED`. Check that pickup is empty. For a lost reply, reuse exactly the same request and operation key.

## Withdraw and recover

In the owner terminal run `python -m swarmarium revoke --home ../swarmarium-demo --device checker-device`. The checker's `me` must now fail. Revoke `builder-device` and `author-device` the same way when finished. Stop the gateway. Keep a private cold copy of the complete home, referenced artifact and exact software. Follow the [restore procedure](owner-setup.md#stop-upgrade-and-recover) with the original writer stopped. Verify health and continued denial for all withdrawn roles. Dispose of synthetic credentials and copies privately after the exercise.
