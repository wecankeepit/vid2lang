import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { countsFromStages, jobCounts, jobStatusFrom, type JobCounts, type RunStage } from '../src/index.js';

/**
 * A job's status, from its counts.
 *
 * One implementation because there were two — the same eight lines in `runArm.ts` and
 * `onAnalysisReady.ts`, character for character. They are the two arms and they settle runs
 * for the same jobs, so whichever wrote last decided the status; teaching only one of them
 * about held runs would have produced a job whose status depended on which engine finished
 * second.
 */

const empty: JobCounts = { queued: 0, running: 0, done: 0, failed: 0, paused: 0 };
const counts = (over: Partial<JobCounts>): JobCounts => ({ ...empty, ...over });

describe('a job that is going somewhere', () => {
  test('anything queued is running, whatever else is held', () => {
    // The ordering that matters most. One held run does not stop a job that still has work
    // it can do, and calling it paused would be telling somebody to raise a cap they do not
    // need to raise yet.
    assert.equal(jobStatusFrom(counts({ queued: 2, paused: 1 })), 'running');
  });

  test('anything running is running', () => {
    assert.equal(jobStatusFrom(counts({ running: 1, paused: 3 })), 'running');
  });
});

describe('a job that has stopped and will not restart itself', () => {
  test('everything held is paused, not running', () => {
    // The whole defect this bucket exists for: under `running` this is a progress bar that
    // never moves and a status saying it is fine, and the cause is money rather than breakage.
    assert.equal(jobStatusFrom(counts({ paused: 3 })), 'paused');
  });

  test('some done and the rest held is still paused', () => {
    assert.equal(jobStatusFrom(counts({ done: 2, paused: 1 })), 'paused');
  });

  test('a failure among held runs is still paused, because held is what is left to do', () => {
    assert.equal(jobStatusFrom(counts({ done: 1, failed: 1, paused: 1 })), 'paused');
  });
});

describe('a job that is over', () => {
  test('all done is done', () => {
    assert.equal(jobStatusFrom(counts({ done: 3 })), 'done');
  });

  test('some failed is still done', () => {
    // Nine videos analysed and one refused is a finished job with a failure in it, not a
    // failed job. Calling it failed hides nine reports behind a red pill.
    assert.equal(jobStatusFrom(counts({ done: 9, failed: 1 })), 'done');
  });

  test('every one failed is failed', () => {
    assert.equal(jobStatusFrom(counts({ failed: 4 })), 'failed');
  });
});

describe('counts that are not there', () => {
  test('a job with no counts at all is queued, not done', () => {
    // `jobStatusFrom(empty)` must not fall through to the `failed === total` test, where
    // `0 === 0` would report a brand new job as failed.
    assert.equal(jobStatusFrom(empty), 'queued');
  });

  test('jobCounts fills paused for documents written before it existed', () => {
    // Declaring a field required has never made one appear. Without the default, `paused`
    // is `undefined`, the total is `NaN`, and every status test silently reports false.
    assert.equal(jobCounts({ counts: undefined }).paused, 0);
    assert.equal(
      jobCounts({ counts: { queued: 1, running: 0, done: 0, failed: 0 } as JobCounts }).paused,
      0,
    );
  });

  test('a NaN total does not masquerade as a finished job', () => {
    const stale = jobCounts({ counts: { queued: 2, done: 1 } as JobCounts });
    assert.equal(jobStatusFrom(stale), 'running');
    assert.ok(Number.isFinite(stale.paused + stale.queued + stale.done + stale.failed));
  });
});


describe('counts derived from run stages', () => {
  test('the buckets always sum to the number of runs', () => {
    /**
     * The invariant the increments could not hold. Settling clamped its source bucket at
     * zero while incrementing the destination unconditionally, so a cache that already
     * disagreed with the runs grew by one on every transition — a three-video job reporting
     * four, found by looking at it. Counting cannot do that.
     */
    const stages: RunStage[] = [
      'queued', 'analyzing', 'done', 'done', 'failed', 'paused', 'deferred', 'needs_file',
    ];
    const counts = countsFromStages(stages);
    const total = counts.queued + counts.running + counts.done + counts.failed + counts.paused;
    assert.equal(total, stages.length);
  });

  test('counting twice gives the same answer', () => {
    // Which is what makes a re-delivered trigger a no-op instead of something needing a
    // guard. The increments needed one and still leaked past it.
    const stages: RunStage[] = ['done', 'paused', 'queued'];
    assert.deepEqual(countsFromStages(stages), countsFromStages(stages));
  });

  test('waiting on a clock or on the worker is queued, not stalled', () => {
    // `deferred` retries on a timer and `needs_file` waits for the Mac. Both move on their
    // own, so neither is held and neither should make a job read as paused.
    assert.deepEqual(countsFromStages(['deferred', 'needs_file']), {
      queued: 2, running: 0, done: 0, failed: 0, paused: 0,
    });
    assert.equal(jobStatusFrom(countsFromStages(['deferred'])), 'running');
  });

  test('every mid-flight stage is running', () => {
    const counts = countsFromStages([
      'downloading', 'transcribing', 'analyzing', 'rendering', 'uploading',
    ]);
    assert.equal(counts.running, 5);
  });

  test('a stage nobody has added yet counts as running rather than vanishing', () => {
    // A bucket that silently drops a run makes the totals lie, and a stage added later
    // should look unfinished rather than disappear — the failure that is easiest to miss is
    // the one where a number is quietly smaller than it should be.
    const counts = countsFromStages(['something_new' as RunStage, 'done']);
    assert.equal(counts.running + counts.done, 2);
  });

  test('no runs at all is an empty set of buckets, and a queued job', () => {
    assert.deepEqual(countsFromStages([]), {
      queued: 0, running: 0, done: 0, failed: 0, paused: 0,
    });
    assert.equal(jobStatusFrom(countsFromStages([])), 'queued');
  });

  test('the held case end to end', () => {
    // One analysed, three over the cap: paused, and said so.
    const counts = countsFromStages(['done', 'paused', 'paused', 'paused']);
    assert.deepEqual(counts, { queued: 0, running: 0, done: 1, failed: 0, paused: 3 });
    assert.equal(jobStatusFrom(counts), 'paused');
  });
});
