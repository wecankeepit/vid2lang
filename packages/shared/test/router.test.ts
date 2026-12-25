import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  AnsweredBy,
  InferenceAnswer,
  InferenceAsk,
  INFERENCE_LEVEL_NUMBER,
  connectionKeyPath,
  paysForOwnAi,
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
const pays = (connection?: unknown, now: Date | undefined = NOW) =>
  paysForOwnAi({ connections: { openrouter: connection as never } }, now);

describe('paysForOwnAi', () => {
  test('nothing connected is no', () => {
    for (const user of [null, undefined, {}, { connections: null }, { connections: {} }]) {
      assert.equal(paysForOwnAi(user, NOW), false);
    }
    assert.equal(pays(null), false);
  });
  test('a connected OpenRouter account is yes', () => assert.equal(pays(openrouter()), true));
  test('an expired key is not a connection', () => assert.equal(pays(openrouter(PAST)), false));
  test('an expiry exactly now is expired; a key with no expiry never lapses', () => {
    assert.equal(pays(openrouter(NOW.toISOString())), false);
    assert.equal(pays(openrouter(null)), true);
  });
  test('an expiry that cannot be read counts as expired', () => {
    assert.equal(pays(openrouter('not a date')), false);
  });
  test('accepts Firestore timestamps and Dates', () => {
    assert.equal(pays(openrouter({ toMillis: () => NOW.getTime() + 1000 })), true);
    assert.equal(pays(openrouter({ toMillis: () => NOW.getTime() - 1000 })), false);
    assert.equal(pays(openrouter(new Date(NOW.getTime() + 5))), true);
  });
  test('it reads the clock when none is given', () => {
    assert.equal(paysForOwnAi({ connections: { openrouter: openrouter('2999-01-01T00:00:00Z') } as never }), true);
    assert.equal(paysForOwnAi({ connections: { openrouter: openrouter('2000-01-01T00:00:00Z') } as never }), false);
  });
});

describe('the ask', () => {
  const ask = { level: 'standard', in: ['text', 'video'], out: 'text' } as const;
  test('a minimal ask is free and has no crowd', () => {
    const parsed = InferenceAsk.parse(ask);
    assert.equal(parsed.allowPaid, false);
    assert.equal(parsed.crowd, 'off');
  });
  test('level words map to 1, 3, 5', () => {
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
    tier: 'paid',
    plan: null,
    surface: 'openrouter',
    channel: 'api',
    model: 'google/gemini-3.5-flash',
    way: 'file',
    fps: null,
    costUsd: 0,
    usage: null,
    costComplete: true,
  } as const;
  const done = {
    status: 'done',
    backend: 'openrouter',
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
    for (const reason of ['over_cap', 'month_cap', 'no_backend']) {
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
      reason: 'timeout',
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
  });
  test('the readable connection shape has no key field', () => {
    const connection = openrouter();
    assert.equal('keyRef' in connection, false);
    assert.equal('key' in connection, false);
  });
});
