import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildCues,
  canWatchWithSubtitles,
  cueIndexAt,
  linesFor,
  type SubtitleCue,
} from '../src/index.js';

/**
 * Subtitles for the watch page: the join and the lookup.
 *
 * Shaped from `f8gJH7nmCKI` — a 64-minute Greek talk whose stored transcript has 1,545
 * segments and `language: "el-orig"`. The `-orig` suffix is why the show/hide condition
 * reuses `needsTranslation` rather than comparing tags itself.
 */

const transcript = (
  segments: { start_seconds: number; end_seconds?: number | null; text: string }[],
  translation?: { index: number; text: string }[] | null,
  language = 'el-orig',
) => ({
  language,
  segments,
  translation: translation
    ? { language: 'en', model: 'm', generated_at: 'now', segments: translation }
    : null,
});

const greek = [
  { start_seconds: 0.16, end_seconds: 5.879, text: 'Δεν υπάρχει η απόλυτη αλήθεια.' },
  { start_seconds: 6.0, end_seconds: 9.5, text: 'Υπάρχει όμως η προσπάθεια.' },
  { start_seconds: 20.0, end_seconds: 24.0, text: 'Και αυτό μετράει.' },
];

describe('joining a transcript to its translation', () => {
  test('cues carry their index, times and both texts', () => {
    const cues = buildCues(transcript(greek, [
      { index: 0, text: 'There is no absolute truth.' },
      { index: 1, text: 'But there is the attempt.' },
      { index: 2, text: 'And that is what counts.' },
    ]));
    assert.equal(cues.length, 3);
    assert.deepEqual(cues[0], {
      index: 0,
      startSeconds: 0.16,
      endSeconds: 5.879,
      original: 'Δεν υπάρχει η απόλυτη αλήθεια.',
      translated: 'There is no absolute truth.',
    });
  });

  test('a translation missing one index shows the original and does not shift', () => {
    /**
     * The requirement that matters most. Under positional alignment a dropped line moves
     * every later translation onto the wrong timestamp — plausible-looking and wrong — which
     * is why `TranscriptTranslation.segments` carries an explicit index.
     */
    const cues = buildCues(transcript(greek, [
      { index: 0, text: 'There is no absolute truth.' },
      // index 1 is missing
      { index: 2, text: 'And that is what counts.' },
    ]));
    assert.equal(cues[0]!.translated, 'There is no absolute truth.');
    assert.equal(cues[1]!.translated, null, 'the gap is null, not the next line');
    assert.equal(cues[2]!.translated, 'And that is what counts.', 'and nothing shifted');
    assert.equal(cues[1]!.original, 'Υπάρχει όμως η προσπάθεια.');
  });

  test('indexes out of order join correctly', () => {
    // The translator returns numbered lines; nothing promises they arrive sorted.
    const cues = buildCues(transcript(greek, [
      { index: 2, text: 'third' },
      { index: 0, text: 'first' },
    ]));
    assert.equal(cues[0]!.translated, 'first');
    assert.equal(cues[1]!.translated, null);
    assert.equal(cues[2]!.translated, 'third');
  });

  test('an empty translation string counts as absent', () => {
    // The translator returns "" for a line it genuinely could not make out. Rendering that
    // would blank the band mid-sentence.
    const cues = buildCues(transcript(greek, [{ index: 1, text: '   ' }]));
    assert.equal(cues[1]!.translated, null);
  });

  test('no translation at all still produces cues', () => {
    const cues = buildCues(transcript(greek, null));
    assert.equal(cues.length, 3);
    assert.ok(cues.every((c) => c.translated === null));
  });

  test('a missing end time falls back to the next cue, not to a guess', () => {
    const cues = buildCues(transcript([
      { start_seconds: 0, end_seconds: null, text: 'one' },
      { start_seconds: 7.5, end_seconds: 9, text: 'two' },
    ]));
    assert.equal(cues[0]!.endSeconds, 7.5);
  });

  test('a missing end time on the last cue gets a bounded default', () => {
    const cues = buildCues(transcript([{ start_seconds: 10, end_seconds: null, text: 'last' }]));
    assert.equal(cues[0]!.endSeconds, 14);
  });

  test('an end time before its start is not trusted', () => {
    // Whisper has emitted inverted spans. Taking it literally makes a cue that can never be
    // active, so the line would never appear.
    const cues = buildCues(transcript([
      { start_seconds: 5, end_seconds: 2, text: 'one' },
      { start_seconds: 8, end_seconds: 10, text: 'two' },
    ]));
    assert.equal(cues[0]!.endSeconds, 8);
  });
});

describe('finding the cue at a time', () => {
  const cues = buildCues(transcript(greek, null));

  test('inside a cue', () => {
    assert.equal(cueIndexAt(cues, 1.0), 0);
    assert.equal(cueIndexAt(cues, 7.0), 1);
    assert.equal(cueIndexAt(cues, 22.0), 2);
  });

  test('the boundaries are half-open', () => {
    // At exactly the start the cue is on; at exactly the end it is over. Touching cues would
    // otherwise both be active for one instant and the band would flicker.
    assert.equal(cueIndexAt(cues, 0.16), 0, 'start is inclusive');
    assert.equal(cueIndexAt(cues, 5.879), -1, 'end is exclusive');
    assert.equal(cueIndexAt(cues, 5.878), 0);
    assert.equal(cueIndexAt(cues, 6.0), 1);
  });

  test('a gap shows nothing rather than the previous line', () => {
    /**
     * 9.5s to 20s is silence in this transcript. Holding the previous subtitle through it is
     * a subtitle that lies about when the words were said.
     */
    assert.equal(cueIndexAt(cues, 12.0), -1);
    assert.equal(cueIndexAt(cues, 19.999), -1);
  });

  test('before the first cue and after the last', () => {
    assert.equal(cueIndexAt(cues, 0), -1);
    assert.equal(cueIndexAt(cues, 0.159), -1);
    assert.equal(cueIndexAt(cues, 999), -1);
  });

  test('an empty transcript and a nonsense time', () => {
    assert.equal(cueIndexAt([], 5), -1);
    assert.equal(cueIndexAt(cues, Number.NaN), -1);
    assert.equal(cueIndexAt(cues, Number.POSITIVE_INFINITY), -1);
  });

  test('it agrees with a linear scan over a transcript the size of the real one', () => {
    /**
     * The binary search exists because this runs four times a second against 1,545 segments.
     * Correctness is checked against the obvious implementation rather than against my
     * reasoning about the obvious implementation.
     */
    const many: SubtitleCue[] = Array.from({ length: 1545 }, (_, i) => ({
      index: i,
      startSeconds: i * 2.5,
      endSeconds: i * 2.5 + 2,
      original: `line ${i}`,
      translated: null,
    }));
    const linear = (t: number) =>
      many.findIndex((c) => c.startSeconds <= t && t < c.endSeconds);
    for (const t of [0, 1, 2, 2.4, 2.5, 100, 1000.0001, 2.5 * 1544, 2.5 * 1544 + 1.9,
                     2.5 * 1544 + 2, 99999]) {
      assert.equal(cueIndexAt(many, t), linear(t), `at ${t}`);
    }
  });
});

describe('whether the page is offered at all', () => {
  test('a non-English transcript with a translation: yes', () => {
    assert.equal(
      canWatchWithSubtitles(transcript(greek, [{ index: 0, text: 'x' }]), 'en'),
      true,
    );
  });

  test('an English transcript: no, whatever else is true', () => {
    assert.equal(
      canWatchWithSubtitles(transcript(greek, [{ index: 0, text: 'x' }], 'en'), 'en'),
      false,
    );
    // Including the suffixed forms a caption track actually uses.
    for (const tag of ['en', 'en-US', 'en-GB', 'en-orig', 'EN_gb']) {
      assert.equal(
        canWatchWithSubtitles(transcript(greek, [{ index: 0, text: 'x' }], tag), 'en'),
        false,
        tag,
      );
    }
  });

  test('a non-English transcript with no translation: no', () => {
    assert.equal(canWatchWithSubtitles(transcript(greek, null), 'en'), false);
  });

  test('a translation that exists but has no lines: no', () => {
    // The shape a failed translation leaves behind. Every cue would fall back to the
    // original, which is the transcript the report page already shows.
    assert.equal(canWatchWithSubtitles(transcript(greek, []), 'en'), false);
  });

  test('`el-orig` is Greek, which is the whole reason the condition is shared', () => {
    assert.equal(
      canWatchWithSubtitles(transcript(greek, [{ index: 0, text: 'x' }], 'el-orig'), 'en'),
      true,
    );
  });

  test('an unknown or missing language: no, because there is no evidence', () => {
    /**
     * Built inline rather than through the helper above: the helper defaults `language` to
     * `el-orig`, and a default parameter swallows an explicit `undefined`, so passing one
     * silently tested Greek. The test failed and was right to.
     */
    const translation = {
      language: 'en', model: 'm', generated_at: 'now', segments: [{ index: 0, text: 'x' }],
    };
    for (const tag of ['', '   ', null, undefined]) {
      assert.equal(
        canWatchWithSubtitles(
          { language: tag as string, segments: greek, translation },
          'en',
        ),
        false,
        `language ${JSON.stringify(tag)}`,
      );
    }
  });

  test('a translation into some other language is not offered', () => {
    /**
     * The gap the two original conditions left: "not in the reader's language" and "a
     * translation exists" are both true for a Greek video with an English translation read
     * by somebody who asked for Spanish — and that reader would have been offered English
     * subtitles. Translation is English-only today and every reader is on `en`, so this is
     * the case that is coming rather than the case that is here.
     */
    const greekWithEnglish = {
      language: 'el-orig',
      segments: greek,
      translation: {
        language: 'en', model: 'm', generated_at: 'now', segments: [{ index: 0, text: 'x' }],
      },
    };
    assert.equal(canWatchWithSubtitles(greekWithEnglish, 'en'), true, 'the English reader');
    assert.equal(canWatchWithSubtitles(greekWithEnglish, 'es'), false, 'the Spanish reader');
    assert.equal(canWatchWithSubtitles(greekWithEnglish, 'fr'), false, 'the French reader');
  });

  test('the match is by language, not by exact tag', () => {
    // `en` against `en-US` is the same language and must not be refused on spelling.
    const pairs: Array<[string, string]> = [
      ['en', 'en-US'], ['en-US', 'en'], ['en-GB', 'en-US'], ['eng', 'en'],
    ];
    for (const [translationTag, viewerTag] of pairs) {
      assert.equal(
        canWatchWithSubtitles(
          {
            language: 'el-orig',
            segments: greek,
            translation: {
              language: translationTag, model: 'm', generated_at: 'now',
              segments: [{ index: 0, text: 'x' }],
            },
          },
          viewerTag,
        ),
        true,
        `${translationTag} for a ${viewerTag} reader`,
      );
    }
  });

  test('no transcript, or one with no segments', () => {
    assert.equal(canWatchWithSubtitles(null, 'en'), false);
    assert.equal(canWatchWithSubtitles(transcript([], [{ index: 0, text: 'x' }]), 'en'), false);
  });

  test('the viewer language is a parameter, so a Greek reader is offered nothing', () => {
    // `UserSettings.reportLanguage` feeds this. A reader who asked for Greek does not need
    // Greek subtitles on a Greek video.
    assert.equal(
      canWatchWithSubtitles(transcript(greek, [{ index: 0, text: 'x' }]), 'el'),
      false,
    );
  });
});

describe('what the band shows', () => {
  const [withTranslation] = buildCues(transcript(greek, [{ index: 0, text: 'English line' }]));
  const [, withoutTranslation] = buildCues(transcript(greek, [{ index: 0, text: 'English line' }]));

  test('translated mode', () => {
    assert.deepEqual(linesFor(withTranslation!, 'translated'), {
      primary: 'English line', secondary: null, untranslated: false,
    });
  });

  test('original mode', () => {
    assert.deepEqual(linesFor(withTranslation!, 'original'), {
      primary: 'Δεν υπάρχει η απόλυτη αλήθεια.', secondary: null, untranslated: false,
    });
  });

  test('both mode stacks translation over original', () => {
    assert.deepEqual(linesFor(withTranslation!, 'both'), {
      primary: 'English line',
      secondary: 'Δεν υπάρχει η απόλυτη αλήθεια.',
      untranslated: false,
    });
  });

  test('an untranslated cue shows the original and says so, in every mode', () => {
    for (const mode of ['translated', 'both'] as const) {
      const lines = linesFor(withoutTranslation!, mode);
      assert.equal(lines.primary, 'Υπάρχει όμως η προσπάθεια.');
      assert.equal(lines.secondary, null, 'not the original twice');
      assert.equal(lines.untranslated, true, 'and the reader is told');
    }
    // In `original` mode there is nothing missing, so nothing is marked.
    assert.equal(linesFor(withoutTranslation!, 'original').untranslated, false);
  });
});
