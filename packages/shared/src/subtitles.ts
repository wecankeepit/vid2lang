import { needsTranslation, sameLanguage } from './language.js';
import type { Transcript } from './types/transcript.js';

/**
 * Turning a stored transcript into subtitles for a player.
 *
 * Display only. Nothing here fetches, translates or stores anything — the words already
 * exist, in `Transcript.segments` with their times and in `Transcript.translation.segments`
 * keyed by index into them. The whole feature is a join and a lookup, which is why both live
 * here with tests rather than inside a React component.
 */

export interface SubtitleCue {
  /**
   * Index into `Transcript.segments`.
   *
   * Carried rather than implied by array position, because the translation is keyed by this
   * and a cue that forgot it could not be re-joined. `TranscriptTranslation.segments` uses an
   * explicit index for the same reason: a model that drops one line would, under positional
   * alignment, shift every later translation onto the wrong timestamp.
   */
  index: number;
  startSeconds: number;
  endSeconds: number;
  original: string;
  /**
   * The translation, or **null** when this segment has none.
   *
   * Null is a real state, not an error: a translation can be partial, and a missing line must
   * show the original rather than nothing and must never borrow its neighbour's words.
   */
  translated: string | null;
}

/**
 * How long a cue lasts when the transcript does not say.
 *
 * `end_seconds` is optional in the schema and some stored transcripts omit it. The next
 * segment's start is the better answer and is used when there is one; this is only for the
 * last cue in a transcript, where there is nothing after it to bound against.
 */
const FALLBACK_CUE_SECONDS = 4;

/** Cues for a player, in time order, joined to their translations by index. */
export function buildCues(transcript: Pick<Transcript, 'segments' | 'translation'>): SubtitleCue[] {
  const translated = new Map<number, string>();
  for (const segment of transcript.translation?.segments ?? []) {
    const text = segment.text.trim();
    // An empty string is how the translator reports a line it could not make out. Treated as
    // absent so the cue falls back to the original, rather than rendering as a blank band.
    if (text) translated.set(segment.index, text);
  }

  const segments = transcript.segments;
  return segments.map((segment, index) => {
    const start = Number(segment.start_seconds) || 0;
    const next = segments[index + 1];
    const declaredEnd =
      segment.end_seconds === null || segment.end_seconds === undefined
        ? null
        : Number(segment.end_seconds);
    const end =
      declaredEnd !== null && declaredEnd > start
        ? declaredEnd
        : next
          ? Math.max(start, Number(next.start_seconds) || 0)
          : start + FALLBACK_CUE_SECONDS;
    return {
      index,
      startSeconds: start,
      endSeconds: end,
      original: segment.text,
      translated: translated.get(index) ?? null,
    };
  });
}

/**
 * The cue playing at `seconds`, or -1 when none is.
 *
 * Binary search, because this runs about four times a second against transcripts of a
 * thousand segments and more — `f8gJH7nmCKI` has 1,545 — and a linear scan would do that
 * work on every tick for no reason.
 *
 * Half-open intervals, `[start, end)`: at exactly a cue's end the cue is over. Cues are
 * emitted in time order and may touch, so the alternative would make two cues active at one
 * instant and the band would flicker between them.
 *
 * **A gap returns -1 rather than the nearest cue.** Between two segments there is often
 * silence, and showing the previous line through it is a subtitle that lies about when it
 * was said.
 */
export function cueIndexAt(cues: readonly SubtitleCue[], seconds: number): number {
  // No guard against a non-finite `seconds`, because the search already answers correctly
  // without one and a branch no test can reach is indistinguishable from a comment: every
  // comparison against `NaN` is false so `candidate` stays -1, and `Infinity` falls past the
  // last cue's end. Measured for `NaN`, `Infinity` and `-Infinity`; the tests pin all three.
  if (!cues.length) return -1;
  let low = 0;
  let high = cues.length - 1;
  let candidate = -1;
  while (low <= high) {
    const mid = (low + high) >> 1;
    if (cues[mid]!.startSeconds <= seconds) {
      candidate = mid;
      low = mid + 1;
    } else {
      high = mid - 1;
    }
  }
  if (candidate < 0) return -1;
  return seconds < cues[candidate]!.endSeconds ? candidate : -1;
}

/**
 * Whether this transcript can usefully be watched with subtitles in `viewerLanguage`.
 *
 * Two conditions, and `needsTranslation` is the first of them rather than a new comparison:
 * it already treats `el-orig` and `el` as the same language, refuses to guess from an unknown
 * tag, and is tested. A second implementation of "is this the reader's language" would be a
 * second answer to the same question.
 *
 * The second condition is that there is something to show. A translation with **no** segments
 * — the shape a failed translation leaves behind, with its reason in `note` — would give a
 * page whose every line falls back to the original, which is the transcript the report
 * already shows. `viewerLanguage` is a parameter so a per-user setting slots in; today it
 * comes from `UserSettings.reportLanguage`, which already exists and already defaults to
 * `en`.
 */
export function canWatchWithSubtitles(
  transcript: Pick<Transcript, 'language' | 'segments' | 'translation'> | null | undefined,
  viewerLanguage: string,
): boolean {
  if (!transcript?.segments?.length) return false;
  if (!needsTranslation(transcript.language, viewerLanguage)) return false;
  const translation = transcript.translation;
  if (!translation?.segments?.length) return false;
  /**
   * And the translation has to be **into the viewer's language**.
   *
   * Without this the two conditions only establish that the transcript is in some other
   * language and that a translation of it exists — which are both true for a Greek video and
   * an English translation viewed by somebody who asked for Spanish, and that reader would
   * be offered English subtitles. Translation is English-only today and every reader is on
   * `en`, so this changes nothing now; it is here because the day it matters is the day
   * somebody sets `reportLanguage` and the page quietly shows them the wrong language.
   *
   * Compared with `sameLanguage` rather than `===`, so `en` and `en-US` are the same answer.
   */
  return sameLanguage(translation.language, viewerLanguage);
}

/** What the band shows for one cue, given the chosen language mode. */
export type SubtitleMode = 'translated' | 'original' | 'both';

export interface SubtitleLines {
  /** The main line. Always present when a cue is active. */
  primary: string;
  /** The second line in `both` mode, or null. */
  secondary: string | null;
  /**
   * True when `primary` is the original because no translation exists for this cue.
   *
   * The page styles this differently and says so. A reader who cannot tell a translated line
   * from an untranslated one has been told something false about what they are reading.
   */
  untranslated: boolean;
}

export function linesFor(cue: SubtitleCue, mode: SubtitleMode): SubtitleLines {
  if (mode === 'original') {
    return { primary: cue.original, secondary: null, untranslated: false };
  }
  if (cue.translated === null) {
    // The gap case, in both remaining modes: show the original and mark it. Never blank, and
    // never a neighbour's words.
    return { primary: cue.original, secondary: null, untranslated: true };
  }
  if (mode === 'both') {
    return { primary: cue.translated, secondary: cue.original, untranslated: false };
  }
  return { primary: cue.translated, secondary: null, untranslated: false };
}
