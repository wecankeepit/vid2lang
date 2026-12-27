import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  AnsweredBy,
  InferenceAnswer,
  InferenceAsk,
  INFERENCE_LEVEL_NUMBER,
  bucketOf,
  connectionKeyPath,
  effectiveConnections,
  inferencePlan,
  routeApplies,
  type Connections,
} from '../src/index.js';

const NOW = new Date('2026-12-19T12:00:00Z');
const FUTURE = '2027-03-01T00:00:00Z';
const PAST = '2026-12-01T00:00:00Z';

const openrouter = (expiresAt: unknown = FUTURE) => ({
  label: 'vid2lang',
  limitUsd: 10,
  expiresAt: expiresAt as string | null,
  connectedAt: '2026-12-19T00:00:00Z',
});
const bloomwinnow = {
  endpoint: 'https://bloomwinnow.web.app/v1',
  machineId: 'mini',
  connectedAt: '2026-12-19T00:00:00Z',
};

describe('bucketOf', () => {
  test('nothing connected is none', () => {
    assert.equal(bucketOf({}, NOW), 'none');
    assert.equal(bucketOf(null, NOW), 'none');
    assert.equal(bucketOf(undefined, NOW), 'none');
  });
  test('OpenRouter only is i, bloomwinnow only is ii, both is iii', () => {
    assert.equal(bucketOf({ openrouter: openrouter() }, NOW), 'i');
    assert.equal(bucketOf({ bloomwinnow }, NOW), 'ii');
    assert.equal(bucketOf({ openrouter: openrouter(), bloomwinnow }, NOW), 'iii');
  });
  test('null connections are absent connections', () => {
    assert.equal(bucketOf({ openrouter: null, bloomwinnow: null }, NOW), 'none');
    assert.equal(bucketOf({ openrouter: null, bloomwinnow }, NOW), 'ii');
  });
  test('an expired OpenRouter key is not a connection', () => {
    assert.equal(bucketOf({ openrouter: openrouter(PAST) }, NOW), 'none');
    assert.equal(bucketOf({ openrouter: openrouter(PAST), bloomwinnow }, NOW), 'ii');
  });
  test('an expiry exactly now is expired; a key with no expiry never lapses', () => {
    assert.equal(bucketOf({ openrouter: openrouter(NOW.toISOString()) }, NOW), 'none');
    assert.equal(bucketOf({ openrouter: openrouter(null) }, NOW), 'i');
  });
  test('an expiry that cannot be read counts as expired', () => {
    assert.equal(bucketOf({ openrouter: openrouter('not a date') }, NOW), 'none');
  });
  test('accepts Firestore timestamps and Dates', () => {
    const after = { toMillis: () => NOW.getTime() + 1000 };
    const before = { toMillis: () => NOW.getTime() - 1000 };
    assert.equal(bucketOf({ openrouter: { ...openrouter(), expiresAt: after as never } }, NOW), 'i');
    assert.equal(
      bucketOf({ openrouter: { ...openrouter(), expiresAt: before as never } }, NOW),
      'none',
    );
    assert.equal(
      bucketOf({ openrouter: { ...openrouter(), expiresAt: new Date(NOW.getTime() + 5) as never } }, NOW),
      'i',
    );
  });
  test('it reads the clock when none is given', () => {
    const farFuture = '2999-01-01T00:00:00Z';
    assert.equal(bucketOf({ openrouter: openrouter(farFuture) }), 'i');
    assert.equal(bucketOf({ openrouter: openrouter('2000-01-01T00:00:00Z') }), 'none');
  });
});

describe('effectiveConnections', () => {
  test('the owner counts as connected to bloomwinnow with no stored record', () => {
    const connections = effectiveConnections({ owner: true });
    assert.equal(connections.bloomwinnow?.source, 'owner-config');
    assert.equal(bucketOf(connections, NOW), 'ii');
  });
  test('a stored bloomwinnow record is kept over the implied one', () => {
    const connections = effectiveConnections({ owner: true, connections: { bloomwinnow } });
    assert.equal(connections.bloomwinnow?.machineId, 'mini');
    assert.equal(connections.bloomwinnow?.source, undefined);
  });
  test('the owner who also connects OpenRouter becomes iii', () => {
    const connections = effectiveConnections({
      owner: true,
      connections: { openrouter: openrouter() },
    });
    assert.equal(bucketOf(connections, NOW), 'iii');
  });
  test('a non-owner is not implied anything', () => {
    assert.equal(bucketOf(effectiveConnections({ owner: false }), NOW), 'none');
    assert.equal(bucketOf(effectiveConnections({}), NOW), 'none');
    assert.equal(bucketOf(effectiveConnections(null), NOW), 'none');
    assert.equal(bucketOf(effectiveConnections(undefined), NOW), 'none');
  });
  test('only owner === true implies it, not a truthy value', () => {
    const connections = effectiveConnections({ owner: 'yes' as never });
    assert.equal(bucketOf(connections, NOW), 'none');
  });
  test('does not mutate what it was given', () => {
    const stored: Connections = {};
    effectiveConnections({ owner: true, connections: stored });
    assert.deepEqual(stored, {});
  });
});

describe('inferencePlan is the table in MULTI-USER.md §2', () => {
  test('bucket i: cloud, OpenRouter', () => {
    assert.deepEqual(inferencePlan('i'), { runner: 'cloud', inference: ['openrouter'] });
  });
  test('bucket ii: local, bloomwinnow', () => {
    assert.deepEqual(inferencePlan('ii'), { runner: 'local', inference: ['bloomwinnow'] });
  });
  test('bucket iii default, machine online: local, bloomwinnow then OpenRouter', () => {
    assert.deepEqual(inferencePlan('iii'), {
      runner: 'local',
      inference: ['bloomwinnow', 'openrouter'],
    });
  });
  test('bucket iii on the toggle, machine online: still local, OpenRouter only', () => {
    assert.deepEqual(inferencePlan('iii', 'openrouter', true), {
      runner: 'local',
      inference: ['openrouter'],
    });
  });
  test('bucket iii, machine offline: cloud, OpenRouter, whatever the toggle says', () => {
    for (const route of ['auto', 'openrouter'] as const) {
      assert.deepEqual(inferencePlan('iii', route, false), {
        runner: 'cloud',
        inference: ['openrouter'],
      });
    }
  });
  test('the toggle changes nothing outside bucket iii', () => {
    assert.deepEqual(inferencePlan('ii', 'openrouter'), inferencePlan('ii', 'auto'));
    assert.deepEqual(inferencePlan('i', 'auto'), inferencePlan('i', 'openrouter'));
    assert.equal(routeApplies('iii'), true);
    for (const bucket of ['i', 'ii', 'none'] as const) assert.equal(routeApplies(bucket), false);
  });
  test('bucket ii has no cloud to move to: offline changes nothing', () => {
    assert.deepEqual(inferencePlan('ii', 'auto', false), inferencePlan('ii', 'auto', true));
  });
  test('none can neither run nor ask', () => {
    assert.deepEqual(inferencePlan('none'), { runner: null, inference: [] });
  });
});

describe('the ask', () => {
  const ask = { level: 'standard', in: ['text', 'video'], out: 'text' } as const;
  test('a minimal ask is free and has no crowd', () => {
    const parsed = InferenceAsk.parse(ask);
    assert.equal(parsed.allowPaid, false);
    assert.equal(parsed.crowd, 'off');
  });
  test('level words map to bloomwinnow 1, 3, 5', () => {
    assert.deepEqual(INFERENCE_LEVEL_NUMBER, { fast: 1, standard: 3, best: 5 });
  });
  test('paid needs a ceiling', () => {
    assert.throws(() => InferenceAsk.parse({ ...ask, allowPaid: true }));
    assert.doesNotThrow(() => InferenceAsk.parse({ ...ask, allowPaid: true, ceilingUsd: 2 }));
  });
  test('crowd judge is not in the vocabulary', () => {
    assert.throws(() => InferenceAsk.parse({ ...ask, crowd: 'judge' }));
    assert.doesNotThrow(() => InferenceAsk.parse({ ...ask, crowd: 'synthesize' }));
  });
  test('every ask carries text', () => {
    assert.throws(() => InferenceAsk.parse({ ...ask, in: ['video'] }));
  });
  test('level, modality and output outside the vocabulary are refused', () => {
    assert.throws(() => InferenceAsk.parse({ ...ask, level: 'ultra' }));
    assert.throws(() => InferenceAsk.parse({ ...ask, in: ['text', 'smell'] }));
    assert.throws(() => InferenceAsk.parse({ ...ask, out: 'video' }));
  });
  test('unknown fields are refused rather than silently dropped', () => {
    assert.throws(() => InferenceAsk.parse({ ...ask, model: 'gemini-4-neon' }));
  });
  test('time takes a precision and a frame-exact preference', () => {
    assert.doesNotThrow(() =>
      InferenceAsk.parse({ ...ask, time: { precisionS: 1, frameExact: 'preferred' } }),
    );
    assert.throws(() => InferenceAsk.parse({ ...ask, time: { frameExact: 'maybe' } }));
    assert.throws(() => InferenceAsk.parse({ ...ask, time: { precisionS: 0 } }));
  });
});

describe('the answer', () => {
  const answeredBy = {
    tier: 'sub',
    plan: 'google',
    surface: 'antigravity',
    channel: 'cli',
    model: 'gemini-4-neon-high',
    way: 'file',
    fps: null,
    costUsd: 0,
    usage: null,
    costComplete: true,
  } as const;
  const done = {
    status: 'done',
    backend: 'bloomwinnow',
    answer: 'text',
    answeredBy,
    costUsd: 0,
    costComplete: true,
    overCap: false,
    passedOver: [],
  } as const;

  test('a done answer parses', () => {
    assert.doesNotThrow(() => InferenceAnswer.parse(done));
    assert.doesNotThrow(() => AnsweredBy.parse(answeredBy));
  });
  test('refused means content, and nothing else', () => {
    const refused = { ...done, status: 'refused', answer: null, reason: 'content' };
    assert.doesNotThrow(() => InferenceAnswer.parse(refused));
    assert.throws(() => InferenceAnswer.parse({ ...refused, reason: 'over_cap' }));
    assert.throws(() => InferenceAnswer.parse({ ...refused, reason: undefined }));
  });
  test('a budget stop and nothing-could-serve are failed, never refused', () => {
    for (const reason of ['over_cap', 'month_cap', 'key_daily_cap', 'order_exhausted', 'no_backend']) {
      assert.doesNotThrow(() =>
        InferenceAnswer.parse({ ...done, status: 'failed', answer: null, reason }),
      );
      assert.throws(() =>
        InferenceAnswer.parse({ ...done, status: 'refused', answer: null, reason }),
      );
    }
  });
  test('failed carries a code and never "content"', () => {
    assert.throws(() => InferenceAnswer.parse({ ...done, status: 'failed', answer: null }));
    assert.throws(() =>
      InferenceAnswer.parse({ ...done, status: 'failed', answer: null, reason: 'content' }),
    );
  });
  test('a done answer carries no reason', () => {
    assert.throws(() => InferenceAnswer.parse({ ...done, reason: 'other' }));
  });
  test('cost is on every outcome, a failure included', () => {
    const failed = {
      ...done,
      status: 'failed',
      answer: null,
      answeredBy: null,
      reason: 'over_cap_stopped',
      costUsd: 0.31,
      costComplete: false,
      overCap: true,
    };
    const parsed = InferenceAnswer.parse(failed);
    assert.equal(parsed.costUsd, 0.31);
    assert.equal(parsed.overCap, true);
    assert.throws(() => InferenceAnswer.parse({ ...failed, costUsd: undefined }));
  });
});

describe('connection keys live outside the readable document', () => {
  test('the key reference path is a closed subcollection, not a field of the user', () => {
    assert.equal(connectionKeyPath('u1', 'openrouter'), 'users/u1/connectionKeys/openrouter');
    assert.equal(connectionKeyPath('u1', 'bloomwinnow'), 'users/u1/connectionKeys/bloomwinnow');
  });
  test('the readable connection shape has no key field', () => {
    const connection = openrouter();
    assert.equal('keyRef' in connection, false);
    assert.equal('key' in connection, false);
  });
});
