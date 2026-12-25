import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { transcriptFingerprint } from '../src/fingerprint.js';
import type { Transcript } from '../src/types/transcript.js';

/**
 * The re-render guard used to compare transcript sources, which answers "is this the same
 * kind of transcript" when the question is "is this the same transcript". Everything here is
 * about the second question.
 */

function transcript(overrides: Partial<Transcript> = {}): Transcript {
  return {
    source: 'whisper_large_v3',
    language: 'en',
    detail: 'large-v3',
    segments: [
      { start_seconds: 0, text: 'Bees are remarkable animals.' },
      { start_seconds: 4, text: 'They pollinate a third of what we eat.' },
    ],
    ...overrides,
  };
}

describe('the transcript fingerprint', () => {
  test('the same transcript fingerprints the same way twice', () => {
    assert.equal(transcriptFingerprint(transcript()), transcriptFingerprint(transcript()));
  });

  test('changed words change it, with the source unchanged', () => {
    // The case the source comparison misses entirely: Whisper re-run on the same video
    // produces `whisper_large_v3` both times and different words.
    const before = transcript();
    const after = transcript({
      segments: [
        { start_seconds: 0, text: 'Bees are remarkable animals.' },
        { start_seconds: 4, text: 'They pollinate a third of everything we eat.' },
      ],
    });
    assert.notEqual(transcriptFingerprint(before), transcriptFingerprint(after));
  });

  test('a translation arriving changes it', () => {
    // A translation attached to an existing transcript keeps the source it had. Without
    // this, the section would exist in storage and never appear in a report.
    const before = transcript();
    const after = transcript({
      translation: {
        language: 'en',
        model: 'gemini-3.8-flash',
        generated_at: '2026-09-04T12:00:00.000Z',
        segments: [{ index: 0, text: 'Bees are remarkable animals.' }],
      },
    });
    assert.notEqual(transcriptFingerprint(before), transcriptFingerprint(after));
  });

  test('a changed translation changes it too', () => {
    const base = {
      language: 'en',
      model: 'gemini-3.8-flash',
      generated_at: '2026-09-04T12:00:00.000Z',
    };
    const one = transcript({
      translation: { ...base, segments: [{ index: 0, text: 'first' }] },
    });
    const two = transcript({
      translation: { ...base, segments: [{ index: 0, text: 'second' }] },
    });
    assert.notEqual(transcriptFingerprint(one), transcriptFingerprint(two));
  });

  test('moved timestamps change it even when every word is the same', () => {
    const shifted = transcript({
      segments: [
        { start_seconds: 0, text: 'Bees are remarkable animals.' },
        { start_seconds: 9, text: 'They pollinate a third of what we eat.' },
      ],
    });
    assert.notEqual(transcriptFingerprint(transcript()), transcriptFingerprint(shifted));
  });

  test('reordered segments change it', () => {
    // Two segments with the same text swapped would hash alike under a set-shaped
    // canonicalisation, and a transcript in the wrong order is wrong.
    const swapped = transcript({
      segments: [
        { start_seconds: 4, text: 'They pollinate a third of what we eat.' },
        { start_seconds: 0, text: 'Bees are remarkable animals.' },
      ],
    });
    assert.notEqual(transcriptFingerprint(transcript()), transcriptFingerprint(swapped));
  });

  test('the source, language, and detail are all in it', () => {
    const base = transcriptFingerprint(transcript());
    assert.notEqual(base, transcriptFingerprint(transcript({ source: 'youtube_manual' })));
    assert.notEqual(base, transcriptFingerprint(transcript({ language: 'zh' })));
    assert.notEqual(base, transcriptFingerprint(transcript({ detail: 'medium' })));
  });

  test('a field nobody renders does not change it', () => {
    // Validation detail belongs in the processing notes, and hashing the whole object would
    // re-render every stored report the next time an unrelated field was added to the type.
    const validated = transcript({
      validation: { manualAccepted: false, checks: [], note: 'whisper ran' },
    });
    assert.equal(transcriptFingerprint(transcript()), transcriptFingerprint(validated));
  });

  test('an empty transcript has a fingerprint rather than throwing', () => {
    const empty = transcriptFingerprint({ source: 'none_no_speech', segments: [] });
    assert.match(empty, /^[0-9a-f]{16}-[0-9a-z]+$/);
  });

  test('it does not collide across a corpus of near-identical transcripts', () => {
    // Near-identical is the hard case: a collision here would mean a report silently left on
    // the wrong words. One-character differences over a thousand variants.
    const seen = new Set<string>();
    for (let i = 0; i < 1000; i += 1) {
      seen.add(
        transcriptFingerprint(
          transcript({ segments: [{ start_seconds: 0, text: `Bees are remarkable ${i}.` }] }),
        ),
      );
    }
    assert.equal(seen.size, 1000);
  });
});
