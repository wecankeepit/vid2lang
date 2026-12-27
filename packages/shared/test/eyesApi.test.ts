import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  EYES_FAILURE_RETRYABLE,
  EYES_FAILURE_REASONS,
  EyesJudged,
  EyesFramedJudged,
  EyesStoredResult,
  EyesStoredWindow,
  EyesTime,
  eyesMonth,
  eyesSpendDocId,
  eyesTaskTypeFor,
  isEyesFailureReason,
} from '../src/index.js';

test('a judgement is cannot_tell if and only if its text is null', () => {
  assert.ok(EyesJudged.safeParse({ text: null, certainty: 'cannot_tell' }).success);
  assert.ok(EyesJudged.safeParse({ text: 'light and loose', certainty: 'clear' }).success);
  // Both directions of the pairing are a contract break.
  assert.ok(!EyesJudged.safeParse({ text: 'a plausible sentence', certainty: 'cannot_tell' }).success);
  assert.ok(!EyesJudged.safeParse({ text: null, certainty: 'clear' }).success);
  // An empty string is not "no text": the worker stores null.
  assert.ok(!EyesJudged.safeParse({ text: '', certainty: 'cannot_tell' }).success);
});

test('facing is camera-relative only in v1', () => {
  assert.ok(
    EyesFramedJudged.safeParse({ frame: 'camera_relative', text: 'away', certainty: 'unsure' }).success,
  );
  assert.ok(
    !EyesFramedJudged.safeParse({ frame: 'room_relative', text: 'away', certainty: 'unsure' }).success,
  );
});

test('a time never claims better than one second', () => {
  assert.ok(EyesTime.safeParse({ basis: 'seat_read_clock', precisionSeconds: 1 }).success);
  assert.ok(EyesTime.safeParse({ basis: 'order_only', precisionSeconds: null }).success);
  assert.ok(!EyesTime.safeParse({ basis: 'seat_read_clock', precisionSeconds: 0.1 }).success);
  assert.ok(!EyesTime.safeParse({ basis: 'made_up', precisionSeconds: 1 }).success);
});

test('an unknown failure reason is not a known one, so it reads as retryable invalid_output', () => {
  assert.ok(isEyesFailureReason('blocked_prohibited'));
  assert.ok(!isEyesFailureReason('transcription_failed'));
  assert.ok(!isEyesFailureReason('toString'));
  // Prohibited and recitation are two reasons and neither is retryable.
  assert.equal(EYES_FAILURE_RETRYABLE.blocked_prohibited, false);
  assert.equal(EYES_FAILURE_RETRYABLE.blocked_recitation, false);
  assert.equal(EYES_FAILURE_RETRYABLE.over_cap_stopped, false);
  assert.equal(EYES_FAILURE_RETRYABLE.invalid_output, true);
  assert.equal(EYES_FAILURE_REASONS.length, 11);
  assert.equal(EYES_FAILURE_RETRYABLE.range_beyond_video, false);
});

test('a stored result leaves a field absent rather than empty', () => {
  const parsed = EyesStoredResult.parse({ shots: [{ start: 70, end: 76.4, visible: 'a wide shot' }] });
  assert.equal(parsed.events, undefined);
  assert.equal(parsed.shots?.[0]?.camera, undefined);
  assert.equal(parsed.shots?.[0]?.movers, undefined);
});

test('a stored window with no provenance parses with nothing credited by default', () => {
  const window = EyesStoredWindow.parse({ start: 70, end: 100, status: 'done' });
  assert.equal(window.costUsd, 0);
  assert.equal(window.billUncertain, false);
  assert.equal(window.madeFrom.way, undefined);
});

test('ids and months', () => {
  assert.equal(eyesSpendDocId('eyes_ab', 2), 'eyes_ab__2');
  assert.equal(eyesMonth(new Date('2026-12-31T23:59:59Z')), '2026-12');
  assert.equal(eyesMonth(new Date('2027-01-01T00:00:00Z')), '2027-01');
  assert.equal(eyesTaskTypeFor('overview'), 'eyes_overview');
  assert.equal(eyesTaskTypeFor('range'), 'eyes_range');
});
