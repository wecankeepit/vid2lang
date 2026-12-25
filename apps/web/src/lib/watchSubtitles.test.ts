import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { canWatchWithSubtitles, type Transcript } from '@vid2lang/shared';

/**
 * Whether the page is offered at all, from the page's own point of view.
 *
 * The condition itself is tested in `packages/shared`; what is tested here is the three cases
 * the report page has to get right, phrased as the page phrases them — because the button is
 * the only way in, and a button that appears on an English video sends somebody to a page
 * with nothing to show.
 */

const transcript = (
  language: string | null,
  translated: { index: number; text: string }[] | null,
  /** What the translation is *into*. Parameterised because the button now depends on it. */
  translationLanguage = 'en',
): Pick<Transcript, 'language' | 'segments' | 'translation'> => ({
  language,
  segments: [
    { start_seconds: 0, end_seconds: 4, text: 'Δεν υπάρχει η απόλυτη αλήθεια.' },
    { start_seconds: 4, end_seconds: 8, text: 'Υπάρχει όμως η προσπάθεια.' },
  ],
  translation: translated
    ? { language: translationLanguage, model: 'm', generated_at: 'now', segments: translated }
    : null,
});

/** What `ReportDetail` computes to decide on the button. */
const buttonShows = (
  t: Pick<Transcript, 'language' | 'segments' | 'translation'> | null,
  readerLanguage = 'en',
) => canWatchWithSubtitles(t, readerLanguage);

describe('the "watch with subtitles" button', () => {
  test('absent for an English transcript', () => {
    assert.equal(buttonShows(transcript('en', [{ index: 0, text: 'x' }])), false);
  });

  test('absent for a non-English transcript with no translation', () => {
    assert.equal(buttonShows(transcript('el-orig', null)), false);
  });

  test('present for a non-English transcript with a translation', () => {
    assert.equal(buttonShows(transcript('el-orig', [{ index: 0, text: 'There is no…' }])), true);
  });

  test('absent while the transcript is still loading', () => {
    // `readTranscript` resolves null for a video with nothing stored, and the page starts at
    // `watchable: false` — a button that flickers in and out during load is worse than one
    // that appears a beat late.
    assert.equal(buttonShows(null), false);
  });

  test('it follows the reader’s own language setting', () => {
    /**
     * `UserSettings.reportLanguage` feeds this — a user-level preference that already exists
     * and already defaults to `en`, which is what `NewJob` reads. A reader who set Greek is
     * offered nothing on a Greek video, and is offered the page on an English one once an
     * English→Greek translation exists.
     */
    const greekWithEnglish = transcript('el-orig', [{ index: 0, text: 'x' }]);
    assert.equal(buttonShows(greekWithEnglish, 'en'), true);
    assert.equal(buttonShows(greekWithEnglish, 'el'), false, 'already in their language');

    /**
     * And an English video is offered to a Greek reader only once a **Greek** translation
     * exists. This assertion read `true` for an English translation until 2026-11-11, which
     * was the bug: "not in your language" and "a translation exists" are both true there,
     * and the reader would have been handed English subtitles they did not ask for.
     */
    const englishWithEnglish = transcript('en', [{ index: 0, text: 'x' }], 'en');
    assert.equal(buttonShows(englishWithEnglish, 'el'), false, 'wrong target language');

    const englishWithGreek = transcript('en', [{ index: 0, text: 'x' }], 'el');
    assert.equal(buttonShows(englishWithGreek, 'el'), true, 'translated into Greek');
  });
});
