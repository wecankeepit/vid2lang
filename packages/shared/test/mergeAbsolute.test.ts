import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { mergeAbsoluteChunks, mergeChunks } from '../src/merge.js';
import type { AnalysisResult } from '../src/types/analysis.js';

/**
 * The two merge paths, and the one difference between them.
 *
 * Arm A's engines each see their chunk as a video starting at zero, so every timestamp has to
 * be moved onto the whole video's clock. A subscription seat is told where its clip sits and
 * answers in the original's timeline, so moving it again shifts everything twice.
 *
 * Both directions are pinned here on purpose. A test that only checked the seat path would let
 * someone "simplify" the two into one and break Arm A instead; a report whose chapters are an
 * hour out still reads like a report, so neither mistake announces itself.
 */

function result(fields: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    summary: 'a summary',
    topics: [],
    visual_description: { setting: '', depicted: '', people_objects: [], on_screen_text: [] },
    style_production: {
      format: '',
      shot_types: [],
      pacing: '',
      editing: '',
      tone: '',
      music_sound: '',
    },
    chapters: [],
    language_spoken: null,
    engine_transcript: null,
    ...fields,
  } as AnalysisResult;
}

const atOneHour = result({
  chapters: [{ start: '01:05:00', title: 'the second hour' }],
  engine_transcript: [{ start: '01:05:30', text: 'spoken in the second hour' }],
} as Partial<AnalysisResult>);

const atZero = result({
  chapters: [{ start: '00:05:00', title: 'five minutes in' }],
  engine_transcript: [{ start: '00:05:30', text: 'spoken five minutes in' }],
} as Partial<AnalysisResult>);

describe('a seat answer, already absolute', () => {
  test('a chapter keeps the time the seat gave it', () => {
    const merged = mergeAbsoluteChunks([
      { startSeconds: 0, endSeconds: 3600, result: result({ summary: 'first' }) },
      { startSeconds: 3600, endSeconds: 7200, result: atOneHour },
    ]);

    assert.equal(merged.chapters.at(-1)?.start, '01:05:00');
  });

  test('an engine transcript segment keeps its time too', () => {
    const merged = mergeAbsoluteChunks([
      { startSeconds: 0, endSeconds: 3600, result: result({ summary: 'first' }) },
      { startSeconds: 3600, endSeconds: 7200, result: atOneHour },
    ]);

    assert.equal(merged.engine_transcript?.at(-1)?.start, '01:05:30');
  });

  test('the prose range is the window, not the shift', () => {
    const merged = mergeAbsoluteChunks([
      { startSeconds: 0, endSeconds: 3600, result: result({ summary: 'the first hour' }) },
      { startSeconds: 3600, endSeconds: 7200, result: result({ summary: 'the second hour' }) },
    ]);

    assert.ok(merged.summary.includes('01:00:00–02:00:00'), merged.summary);
    assert.ok(merged.summary.includes('the second hour'));
  });
});

describe('an Arm A answer, on its own clock', () => {
  test('a chapter is moved onto the whole video', () => {
    const merged = mergeChunks([
      { offsetSeconds: 0, endSeconds: 3600, result: result({ summary: 'first' }) },
      { offsetSeconds: 3600, endSeconds: 7200, result: atZero },
    ]);

    assert.equal(merged.chapters.at(-1)?.start, '01:05:00', 'five minutes into the second chunk');
  });

  test('an engine transcript segment is moved too', () => {
    const merged = mergeChunks([
      { offsetSeconds: 0, endSeconds: 3600, result: result({ summary: 'first' }) },
      { offsetSeconds: 3600, endSeconds: 7200, result: atZero },
    ]);

    assert.equal(merged.engine_transcript?.at(-1)?.start, '01:05:30');
  });
});

describe('the two cannot be conflated', () => {
  test('the same stated time means different things on the two paths', () => {
    /**
     * The whole hazard in one assertion. Hand each path a chunk starting at one hour whose
     * answer says 00:05:00, and they must disagree: the seat meant five past midnight of the
     * video, Arm A meant five minutes into its own clip.
     */
    const seat = mergeAbsoluteChunks([
      { startSeconds: 0, endSeconds: 3600, result: result() },
      { startSeconds: 3600, endSeconds: 7200, result: atZero },
    ]);
    const armA = mergeChunks([
      { offsetSeconds: 0, endSeconds: 3600, result: result() },
      { offsetSeconds: 3600, endSeconds: 7200, result: atZero },
    ]);

    assert.equal(seat.chapters.at(-1)?.start, '00:05:00', 'the seat is taken at its word');
    assert.equal(armA.chapters.at(-1)?.start, '01:05:00', 'Arm A is re-based');
    assert.notEqual(seat.chapters.at(-1)?.start, armA.chapters.at(-1)?.start);
  });

  test('a seat answer is never shifted, however late its window', () => {
    const merged = mergeAbsoluteChunks([
      { startSeconds: 0, endSeconds: 3600, result: result() },
      { startSeconds: 18000, endSeconds: 21600, result: atOneHour },
    ]);

    assert.equal(merged.chapters.at(-1)?.start, '01:05:00', 'not 06:05:00');
  });
});

describe('what both do the same', () => {
  test('one chunk is returned unchanged by either', () => {
    const only = result({ summary: 'the whole thing' });

    assert.equal(mergeAbsoluteChunks([{ startSeconds: 0, endSeconds: 60, result: only }]), only);
    assert.equal(mergeChunks([{ offsetSeconds: 0, endSeconds: 60, result: only }]), only);
  });

  test('nothing to merge is an error on either', () => {
    assert.throws(() => mergeAbsoluteChunks([]), /nothing to merge/);
    assert.throws(() => mergeChunks([]), /nothing to merge/);
  });

  test('chunks out of order are sorted by their window', () => {
    const merged = mergeAbsoluteChunks([
      { startSeconds: 3600, endSeconds: 7200, result: result({ summary: 'second' }) },
      { startSeconds: 0, endSeconds: 3600, result: result({ summary: 'first' }) },
    ]);

    assert.ok(merged.summary.indexOf('first') < merged.summary.indexOf('second'), merged.summary);
  });
});
