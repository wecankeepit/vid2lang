import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_OPENROUTER_MONTHLY_CAP_USD,
  REFUSAL_WORDS,
  mayForwardToOpenRouter,
  openrouterMonthlyCapUsd,
  potShareUsd,
  spendPath,
  userMonthlyCapUsd,
} from '../src/index.js';

const here = dirname(fileURLToPath(import.meta.url));
const fixture = JSON.parse(readFileSync(join(here, 'fixtures', 'fallback-rule.json'), 'utf8')) as {
  refusalWords: string;
  refusalWordsFlags: string;
  forwardReasons: string[];
  cases: {
    name: string;
    status: string;
    reason: string | null;
    passedOver: Record<string, unknown>[];
    expected: boolean;
  }[];
};

describe('when a bloomwinnow result may go on to OpenRouter', () => {
  test('the fixture is read, so a missing or empty one cannot pass', () => {
    assert.ok(fixture.cases.length >= 20, `${fixture.cases.length} cases`);
    assert.ok(fixture.cases.some((c) => c.expected) && fixture.cases.some((c) => !c.expected));
  });

  test('the refusal words and the forwardable reasons are the ones the worker uses', () => {
    assert.equal(REFUSAL_WORDS.source, fixture.refusalWords);
    assert.equal(REFUSAL_WORDS.flags, fixture.refusalWordsFlags);
    for (const reason of fixture.forwardReasons) {
      assert.equal(mayForwardToOpenRouter({ status: 'failed', reason, passedOver: [] }), true, reason);
    }
  });

  for (const c of fixture.cases) {
    test(c.name, () => {
      assert.equal(
        mayForwardToOpenRouter({ status: c.status, reason: c.reason, passedOver: c.passedOver }),
        c.expected,
      );
    });
  }

  test('a missing reason or passedOver is handled, and stops', () => {
    assert.equal(mayForwardToOpenRouter({ status: 'failed' }), false);
    assert.equal(mayForwardToOpenRouter({ status: 'failed', reason: 'order_exhausted' }), true);
    assert.equal(mayForwardToOpenRouter({ status: 'failed', reason: 'order_exhausted', passedOver: null }), true);
    assert.equal(
      mayForwardToOpenRouter({ status: 'failed', reason: 'order_exhausted', passedOver: [null as never] }),
      true,
    );
  });

  test('a refusal named only in the surface is still a refusal', () => {
    assert.equal(
      mayForwardToOpenRouter({
        status: 'failed',
        reason: 'order_exhausted',
        passedOver: [{ surface: 'content-filter', why: 'busy' }],
      }),
      false,
    );
  });

  test('refused never goes on, whatever else it says', () => {
    for (const reason of ['content', 'over_cap', 'month_cap', 'timeout', 'order_exhausted', null]) {
      assert.equal(mayForwardToOpenRouter({ status: 'refused', reason, passedOver: [] }), false, String(reason));
    }
  });
});

describe('a user\'s OpenRouter cap and ledger', () => {
  test('the default is ten dollars and a stored cap wins', () => {
    assert.equal(DEFAULT_OPENROUTER_MONTHLY_CAP_USD, 10);
    assert.equal(openrouterMonthlyCapUsd(undefined), 10);
    assert.equal(openrouterMonthlyCapUsd(null), 10);
    assert.equal(openrouterMonthlyCapUsd({}), 10);
    assert.equal(openrouterMonthlyCapUsd({ monthlyCapUsd: 2.5 }), 2.5);
  });

  test('zero is a cap that stops everything, not an absent one', () => {
    assert.equal(openrouterMonthlyCapUsd({ monthlyCapUsd: 0 }), 0);
  });

  test('a cap that is not a usable number falls back to the default', () => {
    for (const bad of [null, -1, Number.NaN, Number.POSITIVE_INFINITY, '5' as never]) {
      assert.equal(openrouterMonthlyCapUsd({ monthlyCapUsd: bad }), 10, String(bad));
    }
  });

  test('a paid ask is recorded under its owner and its request id', () => {
    assert.equal(spendPath('u1', 'req-9'), 'users/u1/spend/req-9');
  });
});

describe('what of a cost belongs in the owner\'s pot', () => {
  test('nothing ledgered means the whole figure, as every document written before multi-user', () => {
    for (const none of [undefined, null, 0, -1, Number.NaN, Number.POSITIVE_INFINITY, 'x', {}]) {
      assert.equal(potShareUsd(3.5, none), 3.5, String(none));
    }
  });
  test('the ledgered part comes off and the rest stays', () => {
    assert.equal(potShareUsd(4, 4), 0);
    assert.equal(potShareUsd(3, 1), 2);
    assert.equal(potShareUsd(1, 0.25), 0.75);
  });
  test('never below zero, and a larger ledgered figure is not credit', () => {
    assert.equal(potShareUsd(5, 99), 0);
    assert.equal(potShareUsd(0, 3), 0);
  });
  test('a missing or broken total is nothing', () => {
    for (const bad of [undefined, null, Number.NaN, 'x']) assert.equal(potShareUsd(bad, 1), 0, String(bad));
  });
});

describe('the cap a user has, whichever way it was set', () => {
  test('their own setting wins, then the connection\'s, then ten', () => {
    assert.equal(userMonthlyCapUsd({ settings: { spendCapUsd: 3 }, connections: { openrouter: { monthlyCapUsd: 20 } } }), 3);
    assert.equal(userMonthlyCapUsd({ connections: { openrouter: { monthlyCapUsd: 20 } } }), 20);
    assert.equal(userMonthlyCapUsd({}), 10);
    assert.equal(userMonthlyCapUsd(null), 10);
    assert.equal(userMonthlyCapUsd(undefined), 10);
  });
  test('zero is a cap', () => {
    assert.equal(userMonthlyCapUsd({ settings: { spendCapUsd: 0 } }), 0);
  });
  test('garbage falls through to the next, and the owner\'s per-engine map is never a number', () => {
    for (const bad of [-1, Number.NaN, Number.POSITIVE_INFINITY, '5', null, { gemini: 25 }]) {
      assert.equal(userMonthlyCapUsd({ settings: { spendCapUsd: bad } }), 10, String(bad));
    }
    assert.equal(userMonthlyCapUsd({ settings: { monthlySpendCapUsd: { gemini: 25 } } as never }), 10);
  });
});
