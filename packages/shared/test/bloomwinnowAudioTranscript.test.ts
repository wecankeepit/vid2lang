import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { Transcript, TranscriptSource, transcriptSourceLabel } from '../src/index.js';

/**
 * A transcript made by asking bloomwinnow's audio route (2026-12-18). The source must have its
 * own name -- it was never Whisper and must stop being labelled as if it were -- and the part
 * by part record has to survive being parsed, because `parseTranscript` returning null is how
 * a new field once took eighteen reports down without an error anywhere.
 */
const transcription = {
  via: 'bloomwinnow',
  parts: [
    {
      index: 0,
      start: 0,
      end: 840,
      answeredBy: 'cli',
      seat: 'antigravity',
      model: null,
      mode: null,
      timed: true,
      schemaOk: true,
      repaired: false,
      segments: 210,
      words: 2300,
      costUsd: 0,
      jobId: 'aud_1',
      requestId: 'audio:a1:0-840:vid:abc',
      wallSeconds: 312.4,
      passedOver: [{ site: 'hermes', channel: 'cli', why: 'not on your bridge' }],
      paidLeg: 'paid not allowed',
      measuredBudgetUsd: null,
    },
    {
      index: 1,
      start: 830,
      end: 1700,
      answeredBy: 'api',
      model: 'gemini-3.5-flash-lite',
      timed: false,
      costUsd: 0.0123,
    },
  ],
  seams: [{ method: 'text', between: [0, 1], matchedWords: 14, droppedWordsLeft: 3, droppedWordsRight: 20 }],
  costUsd: 0.0123,
  paid: true,
  untimedParts: [1],
  droppedByFilter: 0,
};

const base = {
  source: 'bloomwinnow_audio',
  language: 'en',
  detail: 'bloomwinnow audio, 2 part(s): antigravity, paid gemini-3.5-flash-lite; $0.0123',
  segments: [{ start_seconds: 0, end_seconds: 4, text: 'a line of speech' }],
};

describe('bloomwinnow_audio transcript source', () => {
  test('is a source the schema accepts, and not a whisper one', () => {
    assert.ok(TranscriptSource.safeParse('bloomwinnow_audio').success);
    assert.ok(!'bloomwinnow_audio'.startsWith('whisper'));
  });

  test('reads to a person as what it is, never as Whisper', () => {
    const label = transcriptSourceLabel('bloomwinnow_audio');
    assert.equal(label, 'Subscription transcription');
    assert.ok(!/whisper/i.test(label));
    assert.equal(transcriptSourceLabel('whisper_large_v3'), 'Whisper');
  });

  test('parses with its part-by-part record, keeping every part and seam', () => {
    const parsed = Transcript.safeParse({ ...base, transcription });
    assert.ok(parsed.success, JSON.stringify(parsed.error?.issues));
    assert.equal(parsed.data.transcription?.parts.length, 2);
    assert.equal(parsed.data.transcription?.parts[1]?.answeredBy, 'api');
    assert.equal(parsed.data.transcription?.seams[0]?.method, 'text');
    assert.equal(parsed.data.transcription?.paid, true);
  });

  test('parses without one, as every other source does', () => {
    assert.ok(Transcript.safeParse(base).success);
    assert.ok(
      Transcript.safeParse({ ...base, source: 'whisper_large_v3', transcription: null }).success,
    );
  });

  test('a seam method it does not know fails loudly rather than being read as joined', () => {
    const bad = { ...transcription, seams: [{ method: 'guess' }] };
    assert.ok(!Transcript.safeParse({ ...base, transcription: bad }).success);
  });
});
