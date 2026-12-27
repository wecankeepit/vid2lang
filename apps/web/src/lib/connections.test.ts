import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  bucketFor,
  bucketSentence,
  parseSpendCap,
  spendLimitView,
  callbackParams,
  currentRoute,
  openrouterCard,
  showRouteToggle,
} from './connections.js';

const NOW = new Date('2026-12-19T12:00:00Z');
const ts = (iso: string) => ({ toMillis: () => Date.parse(iso) });
const openrouter = (extra: Record<string, unknown> = {}) => ({
  label: 'vid2lang',
  limitUsd: 10,
  expiresAt: ts('2027-03-19T00:00:00Z'),
  connectedAt: ts('2026-12-19T00:00:00Z'),
  ...extra,
});
const bloomwinnow = { endpoint: 'https://bloomwinnow.web.app/v1', machineId: 'mini', connectedAt: ts('2026-12-01T00:00:00Z') };

const none = { owner: false, connections: {}, settings: {} } as never;
const bucketI = { owner: false, connections: { openrouter: openrouter() }, settings: {} } as never;
const bucketII = { owner: false, connections: { bloomwinnow }, settings: {} } as never;
const bucketIII = { owner: false, connections: { openrouter: openrouter(), bloomwinnow }, settings: {} } as never;
const owner = { owner: true, connections: {}, settings: {} } as never;

describe('which bucket the page puts someone in', () => {
  test('from what is connected, never from a stored choice', () => {
    assert.equal(bucketFor(none, NOW), 'none');
    assert.equal(bucketFor(bucketI, NOW), 'i');
    assert.equal(bucketFor(bucketII, NOW), 'ii');
    assert.equal(bucketFor(bucketIII, NOW), 'iii');
    assert.equal(bucketFor(null, NOW), 'none');
    assert.equal(bucketFor(undefined, NOW), 'none');
  });

  test('the owner is in bucket ii with nothing connected, and iii once OpenRouter is', () => {
    assert.equal(bucketFor(owner, NOW), 'ii');
    assert.equal(bucketFor({ ...(owner as object), connections: { openrouter: openrouter() } } as never, NOW), 'iii');
  });

  test('an expired OpenRouter key puts someone back where they were', () => {
    const expired = { owner: false, connections: { openrouter: openrouter({ expiresAt: ts('2026-12-01T00:00:00Z') }), bloomwinnow }, settings: {} } as never;
    assert.equal(bucketFor(expired, NOW), 'ii');
  });
});

describe('the route toggle shows in bucket iii only', () => {
  test('and in no other bucket, owner included', () => {
    assert.equal(showRouteToggle(bucketIII, NOW), true);
    for (const profile of [none, bucketI, bucketII, owner, null, undefined]) {
      assert.equal(showRouteToggle(profile as never, NOW), false);
    }
    assert.equal(showRouteToggle({ ...(owner as object), connections: { openrouter: openrouter() } } as never, NOW), true);
  });

  test('it reads the stored route and treats anything else as auto', () => {
    assert.equal(currentRoute({ settings: { inferenceRoute: 'openrouter' } } as never), 'openrouter');
    for (const value of ['auto', undefined, 'bloomwinnow', 7, null]) {
      assert.equal(currentRoute({ settings: { inferenceRoute: value } } as never), 'auto');
    }
    assert.equal(currentRoute(null), 'auto');
  });
});

describe('the connected card', () => {
  test('says what the user may read and nothing about a key', () => {
    const card = openrouterCard(bucketI, NOW)!;
    assert.equal(card.label, 'vid2lang');
    assert.equal(card.limit, '$10.00 on the key');
    assert.match(card.expires, /^expires /);
    assert.equal(card.cap, '$10.00 a month');
    assert.equal(card.how, 'connected through OpenRouter');
    assert.equal(card.expired, false);
    assert.doesNotMatch(JSON.stringify(card), /sk-or|keyRef|secret/i);
  });

  test('a stored cap and a pasted key are shown as they are', () => {
    const card = openrouterCard({ connections: { openrouter: openrouter({ monthlyCapUsd: 2.5, source: 'pasted', limitUsd: null, expiresAt: null }) } } as never, NOW)!;
    assert.equal(card.cap, '$2.50 a month');
    assert.equal(card.how, 'pasted key');
    assert.equal(card.limit, 'no limit set on the key');
    assert.equal(card.expires, 'does not expire');
  });

  test('an expired key says so', () => {
    const card = openrouterCard({ connections: { openrouter: openrouter({ expiresAt: ts('2026-12-01T00:00:00Z') }) } } as never, NOW)!;
    assert.equal(card.expired, true);
    assert.match(card.expires, /^expired /);
  });

  test('is absent when nothing is connected', () => {
    assert.equal(openrouterCard(none, NOW), null);
    assert.equal(openrouterCard(null, NOW), null);
    assert.equal(openrouterCard(bucketII, NOW), null);
  });
});

describe('what the page says about each bucket', () => {
  test('every bucket has a sentence, and each is different', () => {
    const lines = (['i', 'ii', 'iii', 'none'] as const).map(bucketSentence);
    assert.equal(new Set(lines).size, 4);
    assert.match(lines[2]!, /bloomwinnow first.*last paid backup/);
  });
});

describe('the OpenRouter callback', () => {
  test('a code and a state are read', () => {
    assert.deepEqual(callbackParams('?code=abc&state=xyz'), { code: 'abc', state: 'xyz' });
  });
  test('a callback without them is a refusal, not a connection', () => {
    assert.deepEqual(callbackParams('?code=abc'), { denied: true });
    assert.deepEqual(callbackParams('?state=xyz'), { denied: true });
    assert.deepEqual(callbackParams('?error=access_denied'), { denied: true });
  });
  test('opening the page with nothing is nothing to finish', () => {
    assert.equal(callbackParams(''), null);
    assert.equal(callbackParams('?'), null);
  });
});

describe('the monthly limit control', () => {
  const ii = { owner: false, connections: { bloomwinnow: { machineId: 'm' } } } as never;
  const i = { owner: false, connections: { openrouter: { label: 'k', source: 'pasted', monthlyCapUsd: 20 } } } as never;
  test('shown to someone who pays for their own AI, never to the owner or to nobody', () => {
    assert.equal(spendLimitView(i, NOW).show, true);
    assert.equal(spendLimitView({ owner: true } as never, NOW).show, false);
    assert.equal(spendLimitView({ owner: false } as never, NOW).show, false);
    assert.equal(spendLimitView(null, NOW).show, false);
  });
  test('it shows the cap they set, else the connection\'s, else ten', () => {
    assert.equal(spendLimitView({ ...(i as object), settings: { spendCapUsd: 4 } } as never, NOW).capUsd, 4);
    assert.equal(spendLimitView(i, NOW).capUsd, 20);
    assert.equal(spendLimitView(ii, NOW).capUsd, 10);
  });
  test('what is typed is a dollar amount or nothing', () => {
    assert.equal(parseSpendCap('10'), 10);
    assert.equal(parseSpendCap(' $12.50 '), 12.5);
    assert.equal(parseSpendCap('0'), 0);
    assert.equal(parseSpendCap('10000'), 10000);
    for (const bad of ['', 'ten', '-1', '10001', '1e3', '1.234', '1,000', '$', '10 dollars', 'NaN', 'Infinity']) {
      assert.equal(parseSpendCap(bad), null, bad);
    }
  });
  test('bucket none is told whose setup it is on', () => {
    assert.match(bucketSentence('none'), /owner's setup/);
  });
});
