import { test } from 'node:test';
import assert from 'node:assert/strict';
import { formatUsd } from './format.js';

test('formatUsd survives an estimate that does not exist', () => {
  // A Facebook preview has no estimate until the worker has the file. This used to reach
  // `.toFixed` on undefined and take the New job page down with it.
  assert.equal(formatUsd(undefined), 'unknown');
  assert.equal(formatUsd(null), 'unknown');
  assert.equal(formatUsd(Number.NaN), 'unknown');
  // And the cases that already worked keep working, including the one below a cent that
  // must not read as free.
  assert.equal(formatUsd(0), '$0.00');
  assert.equal(formatUsd(0.004), '<$0.01');
  assert.equal(formatUsd(2.19), '$2.19');
});
