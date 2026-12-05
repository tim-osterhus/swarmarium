import { parseCliArgs, getStringFlag, getIntFlag, getBoolFlag } from './args.js';
import { SecretRedactor, tokenFingerprint } from './redact.js';
import { NativeSubscriber } from './subscriber.js';

async function main(): Promise<void> {
  const args = parseCliArgs(process.argv.slice(2));
  const stdbUrl = getStringFlag(args, 'stdb-url', 'http://127.0.0.1:3141')!;
  const stdbDb = getStringFlag(args, 'stdb-db', 'swarmarium-client-eval')!;
  const afterSeq = getIntFlag(args, 'after-seq', 0);
  const durationMs = getIntFlag(args, 'duration-ms', 0);
  const confirmedReads = getBoolFlag(args, 'confirmed-reads', true);
  const token = process.env.SWARMARIUM_SUBSCRIBER_TOKEN || undefined;

  const redactor = new SecretRedactor();
  if (token) {
    redactor.register(token, 'subscriber_token');
  }

  const sub = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token,
    confirmedReads,
    label: 'cli-subscriber',
    redactor,
  });

  sub.onEventInsert((rec) => {
    const line = JSON.stringify({
      event: 'my_events.insert',
      source: rec.source,
      seq: rec.event.seq,
      event_type: rec.event.event_type,
      work_order_id: rec.event.work_order_id,
      actor_id: rec.event.actor_id,
      version: rec.event.version,
      fence_token: rec.event.fence_token,
      created_at_ms: rec.event.created_at_ms,
    });
    process.stdout.write(`${redactor.redactText(line)}\n`);
  });

  const applied = await sub.connectAndSubscribe({ afterSeq });
  process.stdout.write(
    `${JSON.stringify({
      event: 'subscription.applied',
      identity: applied.identityHex,
      token_fingerprint: token ? tokenFingerprint(token) : 'ephemeral-in-memory',
      sql: applied.sqlQuery,
      applied_rows: applied.appliedRowsCount,
      connect_to_applied_ms: Math.round(applied.connectToAppliedMs * 1000) / 1000,
    })}\n`,
  );

  if (durationMs > 0) {
    await new Promise((resolve) => setTimeout(resolve, durationMs));
    await sub.disconnect();
    return;
  }

  await new Promise<void>((resolve) => {
    const shutdown = () => {
      void sub.disconnect().finally(resolve);
    };
    process.once('SIGINT', shutdown);
    process.once('SIGTERM', shutdown);
  });
}

main().catch((err) => {
  process.stderr.write(`Error: ${err instanceof Error ? err.message : String(err)}\n`);
  process.exitCode = 1;
});
