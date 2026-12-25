import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_MONTHLY_CAP_USD,
  capFor,
  checkBudget,
  monthKey,
  monthStart,
} from '../src/budget.js';

describe('the cap', () => {
  test('a run that fits is allowed', () => {
    const verdict = checkBudget(3, 10, 2);
    assert.equal(verdict.allowed, true);
    assert.equal(verdict.remainingUsd, 7);
    assert.equal(verdict.reason, null);
  });

  test('the estimate counts, not just what is already spent', () => {
    // Allowing a run because the cap is not *yet* breached, then blowing past it on that
    // run, would make the cap a suggestion.
    const verdict = checkBudget(9, 10, 5);
    assert.equal(verdict.allowed, false);
    assert.match(verdict.reason ?? '', /\$9\.00 spent of a \$10\.00 monthly cap/);
    assert.match(verdict.reason ?? '', /estimated at \$5\.00/);
  });

  test('landing exactly on the cap is allowed', () => {
    assert.equal(checkBudget(8, 10, 2).allowed, true);
    assert.equal(checkBudget(8, 10, 2.01).allowed, false);
  });

  test('a cap of zero stops everything, which is a way to switch an engine off', () => {
    assert.equal(checkBudget(0, 0, 0.01).allowed, false);
    assert.equal(checkBudget(0, 0, 0).allowed, true);
  });

  test('remaining never goes negative', () => {
    assert.equal(checkBudget(15, 10, 1).remainingUsd, 0);
  });
});

describe('reading the cap from settings', () => {
  test('a configured cap wins', () => {
    assert.equal(capFor('gemini', { gemini: 42 }), 42);
  });

  test('zero is a real setting, not a missing one', () => {
    assert.equal(capFor('gemini', { gemini: 0 }), 0);
  });

  test('nonsense falls back to the default rather than to nothing', () => {
    // A cap that came back undefined must not read as "unlimited".
    assert.equal(capFor('gemini', undefined), DEFAULT_MONTHLY_CAP_USD.gemini);
    assert.equal(capFor('gemini', {}), DEFAULT_MONTHLY_CAP_USD.gemini);
    assert.equal(capFor('twelvelabs', { twelvelabs: -5 }), DEFAULT_MONTHLY_CAP_USD.twelvelabs);
    assert.equal(
      capFor('twelvelabs', { twelvelabs: Number.NaN }),
      DEFAULT_MONTHLY_CAP_USD.twelvelabs,
    );
  });
});

describe('the month', () => {
  test('is keyed and bounded in UTC', () => {
    const at = new Date('2026-09-03T21:31:00Z');
    assert.equal(monthKey(at), '2026-09');
    assert.equal(monthStart(at).toISOString(), '2026-09-01T00:00:00.000Z');
  });

  test('a January date does not roll into the previous year', () => {
    const at = new Date('2027-01-01T00:00:01Z');
    assert.equal(monthKey(at), '2027-01');
    assert.equal(monthStart(at).toISOString(), '2027-01-01T00:00:00.000Z');
  });

  test('the last instant of a month still belongs to it', () => {
    const at = new Date('2026-09-30T23:59:59Z');
    assert.equal(monthKey(at), '2026-09');
    assert.equal(monthStart(at).toISOString(), '2026-09-01T00:00:00.000Z');
  });
});
