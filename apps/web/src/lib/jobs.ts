/**
 * Reading a job document, where the document may not have the fields its type claims.
 *
 * Its own module for the reason `zip-names.ts` is: this is pure and testable, while the route
 * it came from reaches Firebase at import time through `firebase.ts` and cannot be loaded by
 * a plain node test runner. The logic that decides what a missing field means is exactly the
 * logic that most needs a test, so it cannot live somewhere untestable.
 */

import type { Engine, JobDoc } from '@vid2lang/shared';

/**
 * A job's estimate across its engines, or `undefined` when the job has none.
 *
 * The `as` cast is gone deliberately. `JobDoc` declares `estimatedCostUsd` as required, so
 * the cast was the only thing standing between this code and the truth — a Firestore document
 * is whatever was written, and a job created on 2026-09-04 has no such field. `Object.values`
 * of that threw, and with no error boundary the throw unmounted the whole application: no
 * table, no heading, no nav bar, no way out but editing the URL.
 *
 * `undefined` rather than `0`, because `formatUsd` already renders that as "unknown" and a
 * job whose cost was never recorded did not cost nothing.
 *
 * This is the same incident `formatUsd` carries in its own comment, one frame further up. The
 * guard went on the consumer of the value instead of on the read, so the next reader of the
 * same missing field inherited the crash. Guard where the document is read.
 */
export function totalEstimate(job: JobDoc): number | undefined {
  const byEngine = job.estimatedCostUsd as Partial<Record<Engine, number>> | undefined;
  if (!byEngine || typeof byEngine !== 'object') return undefined;
  return Object.values(byEngine).reduce((sum: number, value) => sum + (value ?? 0), 0);
}
