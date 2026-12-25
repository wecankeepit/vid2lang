import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { JobDoc } from '@vid2lang/shared';
import { jobCounts } from '@vid2lang/shared';
import { totalEstimate } from './jobs.js';

/**
 * What a reader does when a Firestore document is missing a field its type says is required.
 *
 * A job created on 2026-09-04 has no `estimatedCostUsd`. `Object.values(undefined)` threw
 * during render, and with no error boundary the throw unmounted the whole application — no
 * table, no heading, no nav bar. The page reads "often empty", which is what a crash looks
 * like when it takes the chrome with it.
 */

function job(fields: Partial<JobDoc>): JobDoc {
  return { sourceType: 'video', sourceUrl: 'https://x', videoIds: [], status: 'done', ...fields } as JobDoc;
}

/**
 * The production document, copied field for field.
 *
 * `CIjoic0yMeZbp3jMIe4l`, created 2026-09-04T20:44:01.968Z — its keys are exactly
 * counts, createdAt, engines, jobId, ownerUid, sourceType, sourceUrl, status, updatedAt,
 * videoIds. No `estimatedCostUsd`, because the field did not exist when it was written.
 *
 * Used rather than an invented fixture on purpose: a fixture we make up agrees with the code
 * we just wrote, and that agreement is the thing under test. This document cannot agree with
 * it — it predates the field — and the pre-fix reader throws "Cannot convert undefined or
 * null to object" on it, which is how we know this test could have failed.
 */
const THE_JOB_THAT_BROKE_THE_PAGE = {
  jobId: 'CIjoic0yMeZbp3jMIe4l',
  ownerUid: 'example-user',
  sourceType: 'video',
  sourceUrl: 'https://www.youtube.com/watch?v=x',
  engines: ['gemini'],
  status: 'done',
  videoIds: ['vid1'],
  counts: { queued: 0, running: 0, done: 1, failed: 0, paused: 0 },
} as unknown as JobDoc;

test('the production job that took the page down now reads as unknown', () => {
  assert.equal(totalEstimate(THE_JOB_THAT_BROKE_THE_PAGE), undefined);
  // And its counts, which happened to be intact, are still read correctly — the guard must
  // not have turned one missing field into a reason to distrust the rest of the document.
  assert.deepEqual(jobCounts(THE_JOB_THAT_BROKE_THE_PAGE), {
    queued: 0,
    running: 0,
    done: 1,
    failed: 0,
    paused: 0,
  });
});

test('a job with no estimate reads as unknown rather than throwing', () => {
  // `undefined`, not `0`: a job whose cost was never recorded did not cost nothing, and
  // `formatUsd` already renders undefined as "unknown".
  assert.equal(totalEstimate(job({})), undefined);
  assert.equal(totalEstimate(job({ estimatedCostUsd: undefined })), undefined);
});

test('a job with an estimate still adds its engines up', () => {
  assert.equal(totalEstimate(job({ estimatedCostUsd: { gemini: 0.5, twelvelabs: 0.25 } })), 0.75);
  assert.equal(totalEstimate(job({ estimatedCostUsd: {} })), 0);
});

test('missing counts do not become NaN', () => {
  // The quiet half of the same bug. `{...undefined}` is `{}`, so `counts.queued - 1` is NaN
  // and NaN is what gets written back — no throw, no log, just a job whose progress and
  // completion status are nonsense from then on.
  assert.deepEqual(jobCounts(job({})), { queued: 0, running: 0, done: 0, failed: 0, paused: 0 });
  assert.deepEqual(jobCounts(job({ counts: { queued: 2, running: 1, done: 3, failed: 0, paused: 0 } })), {
    queued: 2,
    running: 1,
    done: 3,
    failed: 0,
    paused: 0,
  });
});

test('a partially written counts object is completed rather than trusted', () => {
  // Firestore holds whatever was written, which includes a document half-migrated by a
  // deploy that changed the shape.
  // And `paused` is filled the same way, which is the case that arrives on its own: every
  // job document written before the bucket existed is a partially written counts object now.
  assert.deepEqual(jobCounts(job({ counts: { done: 4 } as JobDoc['counts'] })), {
    queued: 0,
    running: 0,
    done: 4,
    failed: 0,
    paused: 0,
  });
});
