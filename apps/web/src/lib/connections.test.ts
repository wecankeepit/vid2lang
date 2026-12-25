import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  parseSpendCap,
  spendLimitView,
  callbackParams,
  openrouterCard,
  whoPaysSentence,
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
const none = { owner: false, connections: {}, settings: {} } as never;
const connected = { owner: false, connections: { openrouter: openrouter() }, settings: {} } as never;

describe('the connected card', () => {
  test('says what the user may read and nothing about a key', () => {
    const card = openrouterCard(connected, NOW)!;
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
  });
});

describe('whose account answers', () => {
  test('theirs once OpenRouter is connected, the owner\'s otherwise', () => {
    assert.match(whoPaysSentence(connected, NOW), /your OpenRouter account/);
    for (const profile of [none, null, undefined]) {
      assert.match(whoPaysSentence(profile, NOW), /owner's setup/);
    }
  });
  test('an expired key puts someone back on the owner\'s', () => {
    const expired = { connections: { openrouter: openrouter({ expiresAt: ts('2026-12-01T00:00:00Z') }) } } as never;
    assert.match(whoPaysSentence(expired, NOW), /owner's setup/);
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
    assert.equal(spendLimitView(none, NOW).capUsd, 10);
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
});
