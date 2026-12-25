import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { ReportKind, satisfies } from '../src/index.js';

/**
 * The asymmetry is the point, so it is tested in both directions for every pair.
 *
 * A paid report is a strict superset of a free one — verified against the artefacts, not
 * assumed — so a free request is already answered by a paid report, and a paid request is
 * never answered by a free one.
 */

describe('what satisfies a request', () => {
  test('a free request is satisfied by anything', () => {
    for (const existing of ReportKind.options) {
      assert.ok(satisfies(existing, 'free'), `${existing} should satisfy free`);
    }
  });

  test('a paid request is satisfied only by its own engine', () => {
    assert.ok(satisfies('gemini', 'gemini'));
    assert.ok(!satisfies('free', 'gemini'), 'a free report must not stand in for a paid one');
    assert.ok(!satisfies('twelvelabs', 'gemini'), 'one engine does not answer for another');
    assert.ok(satisfies('twelvelabs', 'twelvelabs'));
    assert.ok(!satisfies('gemini', 'twelvelabs'));
  });

  test('it is not symmetric, which is the whole reason it is a function', () => {
    // Equality would have made these the same answer, and that is what the dedupe used to do.
    assert.notEqual(satisfies('gemini', 'free'), satisfies('free', 'gemini'));
  });

  test('every kind satisfies itself', () => {
    for (const kind of ReportKind.options) assert.ok(satisfies(kind, kind));
  });
});
