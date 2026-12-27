import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  Report,
  TRANSCRIPT_FAILURE_RETRYABLE,
  renderReport,
  transcriptSourceText,
  type Transcript,
} from '../src/index.js';

/**
 * What a report says about where its words came from. `bloomwinnow_audio` has a name a
 * person can read and a record of who answered and what it cost; every other source keeps
 * printing the name it always did, so no existing report changes.
 */
const transcript = (over: Partial<Transcript> = {}): Transcript =>
  ({
    source: 'bloomwinnow_audio',
    language: 'en',
    detail: 'bloomwinnow audio, 2 part(s): antigravity, paid gemini-3.5-flash-lite; $0.0123',
    segments: [{ start_seconds: 0, end_seconds: 4, text: 'a line of speech' }],
    transcription: {
      via: 'bloomwinnow',
      parts: [
        { index: 0, start: 0, end: 840, answeredBy: 'cli', seat: 'antigravity', timed: true, costUsd: 0 },
        { index: 1, start: 830, end: 1700, answeredBy: 'cli', seat: 'antigravity', timed: true, costUsd: 0 },
        { index: 2, start: 1690, end: 2400, answeredBy: 'api', model: 'gemini-3.5-flash-lite', timed: false, costUsd: 0.0123 },
      ],
      seams: [],
      costUsd: 0.0123,
      paid: true,
      untimedParts: [2],
    },
    ...over,
  }) as Transcript;

const reportWith = (t: Transcript) =>
  ({
    front_matter: {
      video_id: 'vid1',
      title: 'A Talk',
      report_language: 'en',
      channel: 'Demo',
      channel_id: 'UC1',
      published_at: '2026-01-01T00:00:00Z',
      duration_seconds: 2400,
      url: 'https://www.youtube.com/watch?v=vid1',
      engine: 'free',
      model: '',
      arm_variant: 'url',
      transcript_source: t.source,
      generated_at: '2026-12-18T00:00:00Z',
      run_id: 'run1',
      vid2lang_version: '0.1.0',
    },
    transcript: t,
    source_description: 'What the uploader wrote.',
    processing_notes: [],
  }) as Report;

describe('the report names a subscription transcript', () => {
  test('the report schema accepts it, front matter and all', () => {
    const parsed = Report.safeParse(reportWith(transcript()));
    assert.ok(parsed.success, JSON.stringify(parsed.error?.issues));
  });

  test('reads "Subscription transcription" with the seats and the cost', () => {
    const md = renderReport(reportWith(transcript()));
    const line = md.split('\n').find((l) => l.startsWith('- Transcript source:'));
    assert.ok(line, 'the Processing notes row is there');
    assert.match(line, /^- Transcript source: Subscription transcription \(3 parts: /);
    assert.match(line, /antigravity x2/);
    assert.match(line, /paid call \(gemini-3\.5-flash-lite\)/);
    assert.match(line, /1 without usable times/);
    assert.match(line, /cost \$0\.0123\)$/);
    assert.ok(!/Whisper/i.test(line));
    // The stored name still leads the front matter: it is the machine-readable one.
    assert.match(md, /^transcript_source: bloomwinnow_audio$/m);
  });

  test('a free run reads as $0.0000, not as nothing', () => {
    const t = transcript();
    t.transcription!.parts = t.transcription!.parts.slice(0, 1);
    t.transcription!.costUsd = 0;
    t.transcription!.paid = false;
    t.transcription!.untimedParts = [];
    assert.equal(
      transcriptSourceText(reportWith(t)),
      'Subscription transcription (1 part: antigravity; cost $0.0000)',
    );
  });

  test('without the part record it falls back to the stored detail, then to the label', () => {
    const noParts = transcript({ transcription: null });
    assert.match(transcriptSourceText(reportWith(noParts)), /^Subscription transcription \(bloomwinnow audio, 2 part/);
    assert.equal(
      transcriptSourceText(reportWith(transcript({ transcription: null, detail: null }))),
      'Subscription transcription',
    );
  });

  test('a stored note of the same name is not printed a second time', () => {
    // Found on production: a free report carries { label: 'Transcript source', value: <raw> },
    // and the section showed "Subscription transcription (...)" and then, last, the raw enum.
    for (const source of ['bloomwinnow_audio', 'youtube_auto'] as const) {
      const report = reportWith(transcript({ source, transcription: source === 'bloomwinnow_audio' ? transcript().transcription : null }));
      report.processing_notes = [
        { label: 'Analysis', value: 'none — this report was assembled without a model' },
        { label: 'Transcript source', value: source },
      ];
      const md = renderReport(report);
      assert.equal(md.split('\n').filter((l) => l.startsWith('- Transcript source:')).length, 1, source);
      assert.match(md, /^- Analysis: none/m, 'other notes still print');
    }
    // A different label is not swallowed.
    const kept = reportWith(transcript());
    kept.processing_notes = [{ label: 'Transcript upgraded to', value: 'bloomwinnow_audio' }];
    assert.match(renderReport(kept), /^- Transcript upgraded to: bloomwinnow_audio$/m);
  });

  test('every other source prints exactly what it printed before', () => {
    for (const source of ['youtube_manual', 'youtube_auto', 'whisper_large_v3', 'gemini_nonverbatim', 'none_no_speech'] as const) {
      const t = transcript({ source, transcription: null });
      assert.equal(transcriptSourceText(reportWith(t)), source);
      assert.match(renderReport(reportWith(t)), new RegExp(`^- Transcript source: ${source}$`, 'm'));
    }
  });
});

describe('the failure reasons', () => {
  test('a refusal is final, and the older reasons keep their answers', () => {
    assert.equal(TRANSCRIPT_FAILURE_RETRYABLE.transcription_refused, false);
    assert.equal(TRANSCRIPT_FAILURE_RETRYABLE.transcription_failed, true);
    assert.equal(TRANSCRIPT_FAILURE_RETRYABLE.video_unavailable, false);
    assert.equal(TRANSCRIPT_FAILURE_RETRYABLE.too_long, false);
  });
});
