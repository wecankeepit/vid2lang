import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport, COVERAGE_WARNING_THRESHOLD, type Report } from '../src/index.js';

/**
 * What the report says — and does not say — about whether the transcript is all of what was
 * said.
 *
 * **The measured facts these rules come from.** Coverage compares the transcript against the
 * aligner model's own greedy decode, so the model's error rate is the noise floor, and that
 * floor moves with how noisy the audio is. On four English parts a *complete* transcript scored
 * 87.8% to 95.5%; a transcript with 10–14% of its words removed scored 79.5% to 83.5%. The two
 * ranges nearly touch. Every rule below exists because of that overlap.
 */

const base: Report = {
  front_matter: {
    video_id: 'v1',
    title: 'A talk',
    report_language: 'en',
    channel: 'Demo',
    channel_id: 'c1',
    published_at: '2026-01-01',
    duration_seconds: 1000,
    url: 'https://www.youtube.com/watch?v=v1',
    engine: 'free',
    model: '',
    arm_variant: 'url',
    transcript_source: 'youtube_manual',
    generated_at: '2026-01-01T00:00:00Z',
    run_id: 'r1',
    vid2lang_version: '0.1.0',
  },
  transcript: {
    source: 'youtube_manual',
    segments: [{ start_seconds: 10, end_seconds: 20, text: 'Something said out loud.' }],
  },
  processing_notes: [],
};

function render(alignment: Report['transcript']['alignment']): string {
  return renderReport({ ...base, transcript: { ...base.transcript, alignment } });
}

function transcriptSection(markdown: string): string {
  const from = markdown.indexOf('## Transcript');
  assert.notEqual(from, -1, 'the report has no Transcript section');
  const rest = markdown.slice(from + 1);
  const to = rest.indexOf('\n## ');
  return to === -1 ? rest : rest.slice(0, to);
}

const good = {
  partId: 'p1',
  timed: true,
  coverage: 0.93,
  longestMissingRun: 4,
  longestMissingAt: 20,
};
const short = {
  partId: 'p1',
  timed: true,
  coverage: 0.61,
  longestMissingRun: 9,
  longestMissingAt: 192,
};

describe('what the report says about completeness', () => {
  test('says nothing at all when coverage is above the threshold', () => {
    const body = transcriptSection(render({ parts: [good] }));
    assert.doesNotMatch(body, /complete/i, 'never claims the transcript is complete');
    assert.doesNotMatch(body, /coverage/i);
    assert.doesNotMatch(body, /missing/i);
    assert.doesNotMatch(body, /not checked/i);
  });

  test('never prints the percentage, above or below the threshold', () => {
    /**
     * The floor moves with the audio, so a complete transcript can read 88% and an incomplete
     * one 83%. A number beside the word "coverage" invites a reader to compare two videos by
     * it, which it cannot support.
     */
    for (const part of [good, short]) {
      const body = transcriptSection(render({ parts: [part] }));
      assert.doesNotMatch(body, /\d+(\.\d+)?\s*%/, `a percentage leaked for ${part.coverage}`);
      assert.doesNotMatch(body, /0\.\d+/);
    }
  });

  test('a warning gives a position and a rough count, not a fraction', () => {
    const body = transcriptSection(render({ parts: [short] }));
    assert.match(body, /about 9 words/);
    assert.match(body, /3:12/, '192s is 3:12, which a reader can go and check');
    assert.match(body, /missing/i);
  });

  test('the position is a video time, not a time within the part', () => {
    /**
     * The failure this catches sends a reader to the wrong minute: `longestMissingAt` counts
     * from the part's own start, so a part beginning at 10:00 needs its offset added. Nothing
     * about the sentence looks wrong when this is missed — it just points somewhere else.
     */
    const body = transcriptSection(
      render({ parts: [{ ...short, offsetSeconds: 600, longestMissingAt: 88 }] }),
    );
    //: Whole rendered stamps, not substrings. `11:28` CONTAINS `1:28`, so a bare
    //: `doesNotMatch(/1:28/)` fails against the correct output — the project's own
    //: match-the-statement rule, and this test broke on it first time out.
    assert.match(body, /00:11:28/, '600s + 88s = 11:28');
    assert.doesNotMatch(body, /00:01:28/, 'that would be the within-part time');
  });

  test('one word is not called "1 words"', () => {
    const body = transcriptSection(render({ parts: [{ ...short, longestMissingRun: 1 }] }));
    assert.match(body, /about 1 word /);
  });

  test('a short part with no position still says something', () => {
    /** Better a sentence without a place than silence that reads as a pass. */
    const body = transcriptSection(
      render({ parts: [{ ...short, longestMissingRun: 0, longestMissingAt: null }] }),
    );
    assert.match(body, /missing/i);
  });
});

describe('when completeness was not checked', () => {
  test('null coverage says so, with its reason, and is not silence', () => {
    /**
     * Silence here would be indistinguishable from a transcript that passed — the one reading
     * that is actively wrong.
     */
    const body = transcriptSection(
      render({ parts: [{ partId: 'p1', timed: true, coverage: null, coverageWhy: 'no aligner for cy' }] }),
    );
    assert.match(body, /not checked/i);
    assert.match(body, /no aligner for cy/);
  });

  test('null coverage is never rendered as zero or as missing speech', () => {
    const body = transcriptSection(
      render({ parts: [{ partId: 'p1', timed: true, coverage: null }] }),
    );
    assert.doesNotMatch(body, /0%/);
    assert.doesNotMatch(body, /about \d+ words/);
  });

  test('an untimed part is treated as unchecked, not as complete', () => {
    /** If the times were never established, nothing was measured against them. */
    const body = transcriptSection(
      render({ parts: [{ partId: 'p1', timed: false, coverage: 0.95 }] }),
    );
    assert.match(body, /not checked/i);
    //: Not `/complete/i`: the sentence that is CORRECT here begins "Completeness was not
    //: checked", which contains the word. What must never appear is the *claim*.
    assert.doesNotMatch(body, /\bis complete\b|complete record|full record|verified/i);
  });

  test('an untimed part with low coverage is unchecked, not a missing-speech warning', () => {
    /**
     * The one a mutation caught. An untimed part's alignment was *rejected* — the words were
     * not established at those times — so `longestMissingAt` is a position derived from an
     * alignment nobody accepted. Warning here would send a reader to a timestamp computed
     * from discarded work, and the sentence would look exactly like a trustworthy one.
     */
    const body = transcriptSection(
      render({ parts: [{ ...short, timed: false }] }),
    );
    assert.match(body, /not checked/i);
    assert.doesNotMatch(body, /about 9 words/, 'no position from a rejected alignment');
    assert.doesNotMatch(body, /3:12/);
  });

  test('an aligner that never ran says so once, not per part', () => {
    const body = transcriptSection(render({ parts: [], why: 'aligner unavailable' }));
    assert.match(body, /not checked/i);
    assert.match(body, /aligner unavailable/);
  });

  test('no alignment at all stays silent rather than guessing', () => {
    /** A free report never runs the aligner; it must not therefore claim anything. */
    const body = transcriptSection(render(null));
    assert.doesNotMatch(body, /complete/i);
    assert.doesNotMatch(body, /not checked/i);
    assert.doesNotMatch(body, /missing/i);
  });

  test('one unchecked part among several is scoped to part of the transcript', () => {
    const body = transcriptSection(
      render({ parts: [good, { partId: 'p2', timed: true, coverage: null }] }),
    );
    assert.match(body, /part of this transcript/);
  });
});

describe('the threshold itself', () => {
  test('sits below every floor measured on a complete transcript', () => {
    /**
     * 87.8% was the lowest floor seen, on a clip with a music bed. A threshold above a real
     * floor warns about a transcript that is fine, which is the only outcome here that
     * misinforms anybody.
     */
    assert.ok(COVERAGE_WARNING_THRESHOLD < 0.878 - 0.05, 'needs real margin, not 2.8 points');
  });

  test('still catches most of the drops measured', () => {
    /** 79.5% and 80.6% were transcripts missing 13–14% of their words. */
    assert.ok(COVERAGE_WARNING_THRESHOLD > 0.806);
  });

  test('a transcript exactly at the threshold is not warned about', () => {
    const body = transcriptSection(
      render({ parts: [{ ...short, coverage: COVERAGE_WARNING_THRESHOLD }] }),
    );
    assert.doesNotMatch(body, /missing/i);
  });
});
