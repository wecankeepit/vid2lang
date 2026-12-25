import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  Report,
  Transcript,
  TranscriptSource,
  renderReport,
  transcriptSourceLabel,
  transcriptSourceText,
} from '../src/index.js';
import { sampleReport } from './fixtures.js';

const MODEL = 'openai/whisper-1';
const LABEL = 'transcribed from the audio';

const transcription = {
  via: 'openrouter',
  parts: [
    { index: 0, start: 0, end: 840, answeredBy: 'api', model: MODEL, timed: true, costUsd: 0.084 },
    { index: 1, start: 830, end: 1700, answeredBy: 'api', model: MODEL, timed: false, costUsd: 0.087 },
  ],
  seams: [{ method: 'text', between: [0, 1], matchedWords: 14, droppedWordsLeft: 3, droppedWordsRight: 20 }],
  costUsd: 0.171,
  paid: true,
  untimedParts: [1],
  droppedByFilter: 0,
};

const transcript = (over: Record<string, unknown> = {}) =>
  Transcript.parse({
    source: 'audio_transcript',
    language: 'en',
    detail: '2 parts',
    segments: [{ start_seconds: 0, end_seconds: 4, text: 'a line of speech' }],
    transcription,
    ...over,
  });

const reportWith = (t: Transcript): Report => {
  const base = sampleReport();
  return { ...base, front_matter: { ...base.front_matter, transcript_source: t.source }, transcript: t };
};

describe('a transcript made from the audio', () => {
  test('has its own source name and label', () => {
    assert.ok(TranscriptSource.safeParse('audio_transcript').success);
    assert.equal(transcriptSourceLabel('audio_transcript'), LABEL);
    assert.equal(transcriptSourceLabel('whisper_large_v3'), 'Whisper');
  });

  test('keeps every part and seam through the schema', () => {
    const parsed = transcript();
    assert.equal(parsed.transcription?.parts.length, 2);
    assert.equal(parsed.transcription?.seams[0]?.method, 'text');
  });

  test('a seam method it does not know fails loudly rather than being read as joined', () => {
    assert.throws(() => transcript({ transcription: { ...transcription, seams: [{ method: 'guess' }] } }));
  });

  test('the report names the model, the untimed parts and the cost', () => {
    const report = reportWith(transcript());
    assert.ok(Report.safeParse(report).success);
    const md = renderReport(report);
    const line = md.split('\n').find((l) => l.startsWith('- Transcript source:'));
    assert.equal(
      line,
      `- Transcript source: ${LABEL} (2 parts: ${MODEL} x2; 1 without usable times; cost $0.1710)`,
    );
    assert.match(md, /^transcript_source: audio_transcript$/m);
  });

  test('without the part record it falls back to the stored detail, then to the label', () => {
    assert.equal(transcriptSourceText(reportWith(transcript({ transcription: null }))), `${LABEL} (2 parts)`);
    assert.equal(transcriptSourceText(reportWith(transcript({ transcription: null, detail: null }))), LABEL);
  });

  test('a stored note of the same name is not printed a second time', () => {
    const report = reportWith(transcript());
    report.processing_notes = [{ label: 'Transcript source', value: 'audio_transcript' }];
    assert.equal(renderReport(report).split('\n').filter((l) => l.startsWith('- Transcript source:')).length, 1);
  });

  test('every other source prints its stored name', () => {
    for (const source of ['youtube_manual', 'youtube_auto', 'whisper_large_v3', 'none_no_speech'] as const) {
      assert.equal(transcriptSourceText(reportWith(transcript({ source, transcription: null }))), source);
    }
  });
});
