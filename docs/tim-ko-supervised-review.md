# One supervised assignment on the private origin

This extension is held for independent review. Keep the live policy, owner installation and identity untouched. No participant, outreach or real assignment is authorized. All current checks use disposable identities and fictional content. The steps involving a second person describe a later, separately authorized operation.

## Owner-only start

Use the matching signed-off build and [owner procedure](tim-ko-origin.md) with its hash-checked offline dependencies. The same non-root macOS CLI and LaunchAgent serve the three bundled assets. A new `owner init` creates empty state, disabled, with no review mapping. Only `owner enable` is needed for an owner installation after independent review. `owner review-status` should report `{"mapping":null,"active":false}`. Leave it there. The other identity is denied even on static files. The local password dashboard remains separate.

For an existing Stage 1 state, work only in a disconnected disposable copy for this review. During a later approved upgrade, first close the route, use the **old** CLI to disable, boot out the old service, and take a protected offline backup with the old release. Check owner-only modes and no other writers. Use the new CLI with the same absolute physical state directory and run `owner upgrade` once. It requires a disabled database, installs the review table and clears sessions. Verify the existing locators with `owner status`, no enabled operator and no review mapping. A new init needs no upgrade. The release, interpreter and LaunchAgent paths must agree. Run only one origin. Reconnect owner-only after the normal checks. The old build must never access an upgraded database.

## Offline verification now

Use the independent review ZIP and the original Stage 1 zipapp included only under reference. Follow REVIEW.md to check the pins and run the supplied verify.py with Python 3.11. It creates temporary state with the previous code, checks migration, and runs the actual packaged origin against signed test identities with a local key fixture and a random loopback port. No Cloudflare traffic or real grants. The verifier renders a plist and does not install or start a LaunchAgent.

For source tests use an isolated checkout of the two exact candidate revisions. With the owner, personal and dev extras, run `python -B -m pytest -q tests/test_supervised_review.py tests/test_owner_origin.py tests/test_personal.py`. Verify there are no skips. Use both commands in dashboard/personal-owner/README.md for owner and reviewer browser coverage. Only tests/owner_lab.py simulates a TLS edge with a private parent pipe and different ephemeral browser origins for the fixture identities. Production uses one hostname. Never attach a tunnel to a lab. No HTTP endpoint stages or administers a mapping.

## Later operator checklist, only after new approval

1. Obtain explicit consent for one fictional project label, brief and criterion, the deadline, one reply visible to the owner, and retention and withdrawal arrangements. Use an isolated assignment only. There is no worker token, access to a machine, gateway, approval, execution or spending. Keep the extra email blocked at the edge until all local checks and independent authorization are complete.
2. Independently verify the second human's exact issuer, application AUD, stable subject and verified email from trusted Access administration. On the same alias the team and application normally match the owner. Provide all four fields explicitly. The operator chooses the pins. The subject and email must both be different from the owner. Never accept a self-asserted identity, a link, or email alone. Stop if the subject cannot be verified safely. No first-visitor enrollment. Only a separately authorized Manager can ever allow this exact second email under the same OTP controls. No wildcard or additional identity provider.
3. Using the local shell function from the owner guide, add the fictional item. Retain its owner locator privately. Review its exact contents in the owner UI. Do not use another person's data. The dashboard never needs operator credentials.

```sh
printf '%s\n' '{"project":"Glass Orchard","brief":"Return Home after reopening the basket.","criterion":"Is the original selection preserved?"}' | owner add
owner status
```

4. From the local operator's private terminal, stage the mapping **disabled** with the owner locator. The example grants 72 hours (259200 seconds) starting when staged. Stage just before the agreed start. Use an integer from 1 through 259200 seconds. Individual sessions last at most 15 minutes. The reviewer may reopen the workspace until the original deadline. Returning or signing in again never extends it. Use a physical terminal without recording and keep the input out of arguments, history and files.

```sh
"$PY" -I -c 'import getpass,json; ask=getpass.getpass; print(json.dumps(dict(identity={k:ask(k+" ") for k in ("issuer","audience","email","subject")},locator=ask("Owner locator "),seconds=259200)))' | owner review-stage
owner review-status
```

5. Verify the exact item and expiry. Store the **review locator** from the stage result locally. Use this helper for scoped controls so a stale command cannot change another grant.

```sh
review_control() {
  "$PY" -I -c 'import getpass,json; print(json.dumps(dict(locator=getpass.getpass("Review locator "))))' | owner "$1"
}
```

6. Only at the separately approved time, run `review_control review-enable` and verify `owner review-status`. The normal URL is sufficient. There is no invitation credential. After Manager's protected-policy check the verified reviewer must explicitly open a session. Verify only the intended detail appears. A different identity, unavailable link, same-project sibling or copied owner session cannot authorize access. The session expires at the earliest of the assertion deadline, 15 minutes or the assignment deadline. The same signed-in human may explicitly reconnect within that deadline.
7. One nonblank reply of up to 500 Unicode code points is permitted. A fresh read resolves a lost acknowledgement. Do not automatically repeat a write. Read back the exact feedback in the owner's detail. A reply does not change the assignment version or any formal decision. The browser does not retain drafts across lost access. Previously seen information cannot be withdrawn from the reader.

## Withdrawal, retention and rollback

- `review_control review-suspend` immediately blocks new reads and writes and removes this reviewer's sessions. Enabling the same mapping keeps the deadline and recorded response. Expiry denies every subsequent request. Expired session rows are unusable and are pruned on session activity or explicit teardown. Global disable ends all sessions and suspends the reviewer. Enabling the owner never enables the reviewer.
- `review_control review-revoke` retires the mapping, locator and identity fields even after expiry. Verify no mapping via `owner review-status`, subsequent requests denied, and owner-only operation. Manager must separately withdraw the edge permission if it was ever added. Neither the local controls nor this build change Cloudflare. Revoke before staging any replacement.
- Suspension, expiration, restart and revocation retain the current reply for the owner. Explicitly staging the same item again **clears its prior reply immediately**, increments the version and creates a new review locator. No previous reply reaches another reviewer. Staging a different item preserves feedback on the prior owner record. Remove the original owner assignment to delete it and its reply from active state. Use the owner locator with `owner remove` as described in the owner guide. Verify absence in owner status. The local audit keeps event type and time only. Protect and retire backups according to the agreed retention period. This is logical deletion. SQLite pages or backups may retain bytes.
- For a rollback close the route, suspend and revoke, disable, stop the origin and verify the port is closed. Keep the new database private. Restore only the pre-upgrade disabled backup with the matching Stage 1 build, confirm no live sessions, and separately verify owner-only routing before reopening. Do not import newer feedback into the old schema. No deployment or rollback is authorized by this guide.
