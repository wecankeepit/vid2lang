import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { describeAnalysisWindow, renderAnalysisProvenance } from '../src/render/report.js';
import type { StoredAnalysisPart } from '../src/types/eyes.js';

/**
 * What a long video's report says about how each window was analysed.
 *
 * **The claim that matters: the frames caution appears on the windows answered from still
 * images and on no others.** A long video routinely gets both ways in one run — a window
 * Google refuses on content grounds goes to a non-Google contact-sheet seat, while the rest
 * are read from the file — and a caution printed over the whole report would discredit the
 * windows that were read from the video itself.
 */

function part(fields: Partial<StoredAnalysisPart> = {}): StoredAnalysisPart {
  return {
    startSeconds: 0,
    endSeconds: 3600,
    way: 'file',
    fps: null,
    model: 'gemini-4-neon-high',
    modelSurface: 'antigravity',
    answeredBy: 'cli',
    answeredFree: true,
    whyPaid: null,
    ...fields,
  };
}

const CAUTION = 'may be described wrongly';

describe('one window at a time', () => {
  test('a window read from the file says so, with no caution', () => {
    const line = describeAnalysisWindow(part());

    assert.match(line, /Analysed from the video itself/);
    assert.doesNotMatch(line, new RegExp(CAUTION));
  });

  test('a window read from stills says so, with the caution', () => {
    const line = describeAnalysisWindow(part({ way: 'frames', fps: 1 }));

    assert.match(line, /Analysed from still images, one every second/);
    assert.match(line, new RegExp(CAUTION));
  });

  test('a stills window with no rate recorded still cautions', () => {
    /** The caution is about the method, not about the rate. */
    const line = describeAnalysisWindow(part({ way: 'frames', fps: null }));

    assert.match(line, /Analysed from still images/);
    assert.match(line, new RegExp(CAUTION));
  });

  test('a paid window names the paid route', () => {
    const line = describeAnalysisWindow(
      part({ whyPaid: 'no seat was free', answeredBy: 'api', model: 'gemini-3.8-flash' }),
    );

    assert.match(line, /by Gemini \(gemini-3\.8-flash\) on the paid route/);
    assert.match(line, /No subscription seat took this window: no seat was free\./);
  });

  test('a window that says nothing about payment is not claimed as free', () => {
    /** Absent is not free, here as everywhere. */
    const line = describeAnalysisWindow(part({ answeredBy: 'api', modelSurface: null }));

    assert.match(line, /on the paid route/);
  });

  test('an unrecorded model never renders empty brackets', () => {
    const line = describeAnalysisWindow(part({ model: null }));

    assert.match(line, /model not recorded/);
    assert.doesNotMatch(line, /\(\)/);
  });

  test('an unrecorded surface says so rather than guessing', () => {
    const line = describeAnalysisWindow(part({ modelSurface: null }));

    assert.match(line, /an unrecorded surface/);
  });
});

describe('the block over a whole run', () => {
  test('the caution lands on the stills window only', () => {
    const block = renderAnalysisProvenance([
      part({ startSeconds: 0, endSeconds: 3600, way: 'frames', fps: 1 }),
      part({ startSeconds: 3600, endSeconds: 7200, way: 'file' }),
      part({ startSeconds: 7200, endSeconds: 10800, way: 'file' }),
    ]);
    const rows = block.split('\n').filter((l) => l.startsWith('- '));

    assert.equal(rows.length, 3);
    assert.match(rows[0]!, new RegExp(CAUTION), 'the frames window carries it');
    assert.doesNotMatch(rows[1]!, new RegExp(CAUTION), 'and the file windows do not');
    assert.doesNotMatch(rows[2]!, new RegExp(CAUTION));
  });

  test('every window gets a row, labelled with its own span', () => {
    const block = renderAnalysisProvenance([
      part({ startSeconds: 0, endSeconds: 3600 }),
      part({ startSeconds: 3600, endSeconds: 7200 }),
    ]);

    assert.match(block, /00:00:00–01:00:00/);
    assert.match(block, /01:00:00–02:00:00/);
  });

  test('a single-ask run gets no block at all', () => {
    /** One window is a single-ask run wearing a list, and the processing notes already say
     * everything a one-row provenance block would. */
    assert.equal(renderAnalysisProvenance([part()]), '');
    assert.equal(renderAnalysisProvenance([]), '');
    assert.equal(renderAnalysisProvenance(undefined), '');
  });

  test('a run with no stills window carries no caution anywhere', () => {
    const block = renderAnalysisProvenance([
      part({ startSeconds: 0, endSeconds: 3600 }),
      part({ startSeconds: 3600, endSeconds: 7200 }),
    ]);

    assert.doesNotMatch(block, new RegExp(CAUTION));
  });

  test('it never claims to have heard anything', () => {
    /** As on the pictures route: a seat that reads stills does not hear, and the report must
     * not imply sound it had no access to. */
    const block = renderAnalysisProvenance([
      part({ way: 'frames', fps: 1 }),
      part({ startSeconds: 3600, endSeconds: 7200 }),
    ]);

    for (const word of ['heard', 'audio', 'sound', 'listened']) {
      assert.doesNotMatch(block, new RegExp(word, 'i'), `it mentions ${word}`);
    }
  });
});
