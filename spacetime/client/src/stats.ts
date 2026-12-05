export interface LatencyStats {
  n: number;
  min_ms: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  max_ms: number;
  mean_ms: number;
}

export function hrNowNs(): bigint {
  return process.hrtime.bigint();
}

export function nsToMs(ns: bigint): number {
  return Number(ns) / 1_000_000;
}

export function roundMs(ms: number): number {
  return Math.round(ms * 1000) / 1000;
}

function nearestRankPercentile(sorted: number[], p: number): number {
  if (sorted.length === 0) {
    return 0;
  }
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
  return sorted[idx]!;
}

export function computeLatencyStats(samplesMs: readonly number[]): LatencyStats {
  if (samplesMs.length === 0) {
    return {
      n: 0,
      min_ms: 0,
      p50_ms: 0,
      p95_ms: 0,
      p99_ms: 0,
      max_ms: 0,
      mean_ms: 0,
    };
  }
  const sorted = [...samplesMs].sort((a, b) => a - b);
  const sum = sorted.reduce((acc, v) => acc + v, 0);
  return {
    n: sorted.length,
    min_ms: roundMs(sorted[0]!),
    p50_ms: roundMs(nearestRankPercentile(sorted, 50)),
    p95_ms: roundMs(nearestRankPercentile(sorted, 95)),
    p99_ms: roundMs(nearestRankPercentile(sorted, 99)),
    max_ms: roundMs(sorted[sorted.length - 1]!),
    mean_ms: roundMs(sum / sorted.length),
  };
}

export interface FreshnessSummary {
  target_ms: number;
  hit_count: number;
  total_count: number;
  hit_rate: number;
}

export function computeFreshnessSummary(samplesMs: readonly number[], targetMs: number): FreshnessSummary {
  const total = samplesMs.length;
  let hits = 0;
  for (const ms of samplesMs) {
    if (ms <= targetMs) {
      hits += 1;
    }
  }
  return {
    target_ms: targetMs,
    hit_count: hits,
    total_count: total,
    hit_rate: total === 0 ? 0 : Math.round((hits / total) * 10_000) / 10_000,
  };
}

export function countDuplicateArrivalsAboveCursor(
  rawEvents: readonly ObservedEventRecord[],
  cursorBefore: number,
): { duplicate_count: number; duplicate_seqs: number[]; events_above_cursor: ObservedEventRecord[] } {
  const above = rawEvents.filter((ev) => ev.seq > cursorBefore);
  const counts = new Map<number, number>();
  let dupCount = 0;
  for (const ev of above) {
    const prev = counts.get(ev.seq) ?? 0;
    if (prev >= 1) {
      dupCount += 1;
    }
    counts.set(ev.seq, prev + 1);
  }
  const dupSeqs = [...counts.entries()]
    .filter(([, c]) => c > 1)
    .map(([seq]) => seq)
    .sort((a, b) => a - b);
  return { duplicate_count: dupCount, duplicate_seqs: dupSeqs, events_above_cursor: above };
}

export interface ObservedEventRecord {
  seq: number;
  event_type: string;
  work_order_id: string;
  actor_id: string;
  version: number;
  fence_token: number;
  payload_json: string;
  created_at_ms: number;
}

export interface CursorContinuityResult {
  passed: boolean;
  cursor_before: number;
  expected_through_seq: number;
  expected_seqs: number[];
  observed_seqs: number[];
  missing_seqs: number[];
  duplicate_seqs: number[];
  out_of_range_seqs: number[];
  strictly_monotonic_arrival: boolean;
  reasons: string[];
}

export function validateCursorContinuity(params: {
  cursorBefore: number;
  expectedThroughSeq: number;
  observedEvents: readonly ObservedEventRecord[];
  expectedSeqs?: readonly number[];
}): CursorContinuityResult {
  const expectedSeqs: number[] = params.expectedSeqs
    ? [...params.expectedSeqs]
    : [];
  if (!params.expectedSeqs) {
    for (let s = params.cursorBefore + 1; s <= params.expectedThroughSeq; s += 1) {
      expectedSeqs.push(s);
    }
  }
  const expectedSet = new Set(expectedSeqs);
  const counts = new Map<number, number>();
  const observedSeqs: number[] = [];
  let strictlyMonotonicArrival = true;
  let prevSeq = -Infinity;

  for (const ev of params.observedEvents) {
    observedSeqs.push(ev.seq);
    counts.set(ev.seq, (counts.get(ev.seq) ?? 0) + 1);
    if (ev.seq <= prevSeq) {
      strictlyMonotonicArrival = false;
    }
    prevSeq = ev.seq;
  }

  const missingSeqs = expectedSeqs.filter((s) => !counts.has(s));
  const duplicateSeqs = [...counts.entries()]
    .filter(([, count]) => count > 1)
    .map(([seq]) => seq)
    .sort((a, b) => a - b);
  const outOfRangeSeqs = [...counts.keys()]
    .filter((seq) => !expectedSet.has(seq))
    .sort((a, b) => a - b);

  const reasons: string[] = [];
  if (missingSeqs.length > 0) {
    reasons.push(`Missing intervening sequence numbers: [${missingSeqs.join(', ')}]`);
  }
  if (duplicateSeqs.length > 0) {
    reasons.push(`Duplicate sequence numbers observed: [${duplicateSeqs.join(', ')}]`);
  }
  if (outOfRangeSeqs.length > 0) {
    reasons.push(`Unexpected out-of-range sequence numbers: [${outOfRangeSeqs.join(', ')}]`);
  }
  if (expectedSeqs.length === 0) {
    reasons.push('Expected sequence range is empty (no intervening transition executed)');
  }

  return {
    passed: reasons.length === 0,
    cursor_before: params.cursorBefore,
    expected_through_seq: params.expectedThroughSeq,
    expected_seqs: expectedSeqs,
    observed_seqs: observedSeqs,
    missing_seqs: missingSeqs,
    duplicate_seqs: duplicateSeqs,
    out_of_range_seqs: outOfRangeSeqs,
    strictly_monotonic_arrival: strictlyMonotonicArrival,
    reasons,
  };
}

export interface SnapshotNegativeControlResult {
  passed_negative_control: boolean;
  description: string;
  naive_snapshot_saw_final_state: boolean;
  naive_snapshot_observed_event_count: number;
  actual_intervening_event_count: number;
  validator_result: CursorContinuityResult;
}

/**
 * Negative control proving that a naive snapshot-only recheck (ignoring last_seen_seq and
 * only inspecting the latest work-order snapshot after reconnect) FAILS cursor continuity
 * validation when intervening transitions occurred while disconnected.
 */
export function runSnapshotOnlyNegativeControl(params: {
  cursorBefore: number;
  actualInterveningEvents: readonly ObservedEventRecord[];
  latestSnapshotWorkOrder: {
    work_order_id: string;
    status: string;
    version: number;
  };
}): SnapshotNegativeControlResult {
  const sortedIntervening = [...params.actualInterveningEvents].sort((a, b) => a.seq - b.seq);
  if (sortedIntervening.length < 2) {
    throw new Error(
      `Snapshot-only negative control requires >= 2 actual intervening transitions (got ${sortedIntervening.length})`,
    );
  }
  const latestEvent = sortedIntervening[sortedIntervening.length - 1]!;
  // A naive snapshot-only client reads current work_order state on reconnect (matching the final
  // version/status) and at most synthesizes or observes only the terminal state, missing all
  // intermediate intervening transitions between cursorBefore+1 and latestEvent.seq - 1.
  const naiveSnapshotObserved: ObservedEventRecord[] = [latestEvent];
  const validatorResult = validateCursorContinuity({
    cursorBefore: params.cursorBefore,
    expectedThroughSeq: latestEvent.seq,
    observedEvents: naiveSnapshotObserved,
    expectedSeqs: sortedIntervening.map((ev) => ev.seq),
  });

  const naiveSawFinalState =
    params.latestSnapshotWorkOrder.work_order_id === latestEvent.work_order_id &&
    params.latestSnapshotWorkOrder.version === latestEvent.version;

  return {
    passed_negative_control: naiveSawFinalState && !validatorResult.passed && validatorResult.missing_seqs.length > 0,
    description:
      'Naive snapshot-only recheck observes final work_order version/status on reconnect but omits intermediate intervening transitions; cursor-continuity validator must reject it.',
    naive_snapshot_saw_final_state: naiveSawFinalState,
    naive_snapshot_observed_event_count: naiveSnapshotObserved.length,
    actual_intervening_event_count: sortedIntervening.length,
    validator_result: validatorResult,
  };
}
