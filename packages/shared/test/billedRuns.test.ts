import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  UNBILLED_FAILURE_KINDS,
  runBilled,
  type RunFailureKind,
  type RunStage,
} from '../src/index.js';

/**
 * Which runs count against the monthly cap.
 *
 * Google's billing documentation, verbatim: "If your request fails with a 400 or 500 error,
 * you won't be charged for the tokens used." Three content-blocked runs held $0.52 of a $25
 * cap on 2026-10-09 against requests that returned 400 and were never charged, which is the
 * measurement behind this file.
 */

const run = (stage: RunStage, failureKind?: RunFailureKind) =>
  ({ stage, failureKind }) as Parameters<typeof runBilled>[0];

describe('a failure Google did not charge for is not spend', () => {
  test('every 4xx/5xx-by-construction kind contributes nothing', () => {
    for (const kind of ['refused_url', 'quota', 'transport', 'unsupported_media',
                        'content_blocked'] as RunFailureKind[]) {
      assert.equal(runBilled(run('failed', kind)), false, kind);
    }
  });

  test('content_blocked specifically, because it is the one that prompted this', () => {
    assert.equal(runBilled(run('failed', 'content_blocked')), false);
    assert.ok(UNBILLED_FAILURE_KINDS.has('content_blocked'));
  });
});

describe('what still counts, and the direction the doubt runs in', () => {
  test('invalid_output is billed: the model generated, it just did not parse', () => {
    // The one failure that happens *after* a response. Excluding it would under-count real
    // spend, and a cap that under-counts is a cap that gets exceeded.
    assert.equal(runBilled(run('failed', 'invalid_output')), true);
    assert.equal(UNBILLED_FAILURE_KINDS.has('invalid_output'), false);
  });

  test('internal is billed, because nobody knows when in the call it happened', () => {
    assert.equal(runBilled(run('failed', 'internal')), true);
  });

  test('a failed run with no failureKind at all is billed', () => {
    /**
     * Every run document written before `failureKind` existed looks like this, and so does
     * one whose write was interrupted. A budget guard must round towards having spent more:
     * treating an unknown failure as free is how a cap silently stops being a cap.
     */
    assert.equal(runBilled(run('failed')), true);
    assert.equal(runBilled(run('failed', undefined)), true);
  });

  test('a run that finished is billed whatever else is on it', () => {
    assert.equal(runBilled(run('done')), true);
    // A `failureKind` left behind from an earlier attempt must not make a done run free.
    assert.equal(runBilled(run('done', 'content_blocked')), true);
  });

  test('work in flight counts, because the money is already going out', () => {
    for (const stage of ['downloading', 'analyzing', 'rendering', 'uploading'] as RunStage[]) {
      assert.equal(runBilled(run(stage)), true, stage);
    }
  });

  test('nothing that never ran counts', () => {
    for (const stage of ['queued', 'deferred', 'paused', 'needs_file'] as RunStage[]) {
      assert.equal(runBilled(run(stage)), false, stage);
    }
  });

  test('a deferred content block is not spend while it waits for its retry', () => {
    // The state a blocked run sits in for six hours. It has a failureKind and a cost
    // estimate on it, and it has spent nothing.
    assert.equal(runBilled(run('deferred', 'content_blocked')), false);
  });
});
