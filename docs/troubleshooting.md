# Troubleshooting

## The program will not start

Use `python -c "import sys,sqlite3; print(sys.executable,sys.version,sqlite3.sqlite_version)"` in the terminal that failed. Use Python 3.11+ with SQLite 3.35+. For a source run, start next to `pyproject.toml`. For an installed run, check `python -m pip show swarmarium` outside the source directory. Install the extras in that same environment.

## The gateway is unavailable

Check the private home path, listener address and port in the operator terminal. Test `health` locally first. Keep the listener on loopback. Do not start a second writer or substitute a new empty home. After a tunnel interruption, reverify the private route and original paired URL before reconnecting. Never bypass TLS checks.

## Pairing is pending or denied

Compare the complete device fingerprint and grant with the owner. Work is denied before approval. A used invitation cannot be reused. If the reply was lost, [inspect the pending record](peer-onboarding.md#verify-approve-or-decline) before replacing it. A credential error may also indicate the wrong URL, expired worker or revocation. Use `me`. A permission denial requires the right actor and scope. Never solve it by sharing an owner credential.

## MCP cannot read the token file

Use the installed environment with both `peer` and `mcp`. Check that the harness receives the absolute worker token and worker wrapping key paths, the exact paired URL and appropriate file access. Remove any ambient raw token. Restart the client after rotation. Follow [MCP setup](mcp.md).

## A worker sees nothing

Use `me` to check identity and scope. `pull --available` discovers available work. `pickup` returns outstanding messages addressed to the actor. Use `inbox` for history. Acknowledged messages leave pickup. A sleeping worker needs a local start unless an eligible, explicitly enabled adapter handles delivery.

## A claim, submission or review conflicts

Read the order and audit trail again. Check version, lease deadline, fence and current revision. A stale worker must stop. After an uncertain reply, reuse the original operation key only with the identical request. After a new claim, use the new fence. Never repeat an external side effect with an unknown outcome.

## Verification fails

Get the exact submitted bytes. Check line endings, extraction and the base used for a patch. A reference alone cannot retrieve a file. Withhold approval if anything is missing. Have the builder submit a new revision for changed content. See [the three-machine case](case-studies/handoff.md).

## After a restore

Keep older copies offline. Verify the latest review, pending receipts, affected grants and known revocations against trusted records before allowing peers back. If uncertain, follow [owner recovery](owner-setup.md#stop-upgrade-and-recover) and keep access closed.
