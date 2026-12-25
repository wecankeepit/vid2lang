import { test } from 'node:test';
import assert from 'node:assert/strict';
import { jobBatchCap } from '../src/batch.js';

test('free-only jobs allow 1000; paid and mixed jobs retain the account cap', () => {
  assert.equal(jobBatchCap(['free'], 20), 1000);
  assert.equal(jobBatchCap(['free']), 1000);
  assert.equal(jobBatchCap(['gemini']), 20);
  assert.equal(jobBatchCap(['free', 'gemini'], 35), 35);
  assert.equal(jobBatchCap(['twelvelabs'], 1000), 100);
  for (const value of [NaN, Infinity, 0, -1]) assert.equal(jobBatchCap(['gemini'], value), 20);
});
