import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  EYES_MAX_SHOT_SECONDS,
  eyesJsonSchema,
  normalizeEyesShots,
  type EyesShot,
} from '../src/types/eyes.js';

function shot(start: number, end: number, text = 'something visible'): EyesShot {
  return { start, end, visible: text, on_screen_text: [] };
}

describe('normalizeEyesShots', () => {
  test('a continuous list passes unchanged', () => {
    const result = normalizeEyesShots([shot(0, 150), shot(150, 300)], 300);
    assert.equal(result.complete, true);
    assert.deepEqual(result.gaps, []);
    assert.equal(result.drift_seconds, 0);
    assert.equal(result.shots.length, 2);
    assert.equal(result.shots[1]?.end, 300);
  });

  test('a small overshoot is scaled to the window rather than clamped at the tail', () => {
    // The measured static run returned 310.2 s for a 300 s window.
    const result = normalizeEyesShots([shot(0, 100), shot(100, 310.2)], 300);
    assert.equal(result.complete, true);
    assert.equal(result.drift_seconds, 10.2);
    assert.equal(Math.round((result.shots[1]?.end ?? 0) * 10) / 10, 300);
    // Proportionally corrected, so the first boundary moved too.
    assert.ok((result.shots[0]?.end ?? 0) < 100);
  });

  test('an undershoot beyond the tolerance stays an honest gap', () => {
    // 20 s of a 300 s window: scaling this would silently stretch a failed run.
    const result = normalizeEyesShots([shot(0, 20)], 300);
    assert.equal(result.complete, false);
    assert.deepEqual(result.gaps, [{ start: 20, end: 300 }]);
    assert.equal(result.shots[0]?.end, 20);
  });

  test('a missing middle is reported, not filled', () => {
    const result = normalizeEyesShots([shot(0, 100), shot(120, 300)], 300);
    assert.equal(result.complete, false);
    assert.deepEqual(result.gaps, [{ start: 100, end: 120 }]);
    assert.equal(result.shots.length, 2);
  });

  test('a fractional overlap is repaired at the boundary', () => {
    const result = normalizeEyesShots([shot(0, 100), shot(99.5, 300)], 300);
    assert.equal(result.complete, true);
    assert.equal(result.shots[1]?.start, 100);
  });

  test('a large overlap is reported and the entries are left alone', () => {
    const result = normalizeEyesShots([shot(0, 100), shot(60, 300)], 300);
    assert.equal(result.complete, false);
    assert.deepEqual(result.gaps, [{ start: 60, end: 100 }]);
  });

  test('empty, inverted and out-of-window entries are dropped and counted', () => {
    const result = normalizeEyesShots(
      [shot(0, 100), shot(100, 100), shot(300, 310), shot(280, 260), shot(200, 300)],
      300,
    );
    assert.equal(result.dropped, 3);
    assert.equal(result.shots.length, 2);
  });

  test('an entry over the cap is flagged rather than rewritten', () => {
    const long = EYES_MAX_SHOT_SECONDS + 5;
    const result = normalizeEyesShots([shot(0, long), shot(long, 40)], 40);
    assert.equal(result.overlong, 1);
    assert.equal(result.complete, true);
  });

  test('an empty list is a whole-window gap, not a success', () => {
    const result = normalizeEyesShots([], 300);
    assert.equal(result.complete, false);
    assert.deepEqual(result.gaps, [{ start: 0, end: 300 }]);
  });

  test('the JSON schema is derived from the same contract', () => {
    const schema = eyesJsonSchema() as {
      properties?: Record<string, unknown>;
      required?: string[];
    };
    assert.ok(schema.properties && 'shots' in schema.properties);
    assert.deepEqual(schema.required, ['shots']);
  });
});
