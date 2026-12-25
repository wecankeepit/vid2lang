import type { Chapter, StoredAnalysisResult } from './types/analysis.js';
import { formatTimestamp, parseTimestamp } from './types/timestamp.js';

/**
 * Comparing two engines' analyses of the same video.
 *
 * The point of running both arms is that each keeps the other honest, and that only works if
 * a disagreement is visible at a glance. Two columns of prose is not that: on a 53-second
 * animation one engine said "3D animated white peg pieces" and the other "2D animated video",
 * and nobody skimming two paragraphs would notice.
 *
 * So this does two things, both mechanical and neither pretending to understand the video:
 *
 *  - **Lists** are compared as sets. Topics, shot types, on-screen text: what did one see
 *    that the other did not. This is exact.
 *  - **Prose** is compared on distinctive words. Terms one description uses and the other
 *    never mentions are surfaced, which is what makes "3D" against "2D" and a "red circle"
 *    that only one engine saw jump out. It is word overlap, not comprehension, and the UI
 *    says so — a low overlap can mean disagreement or just different phrasing, and reading
 *    the two texts is still the only way to tell which.
 */

export type SectionKey =
  | 'summary'
  | 'topics'
  | 'setting'
  | 'depicted'
  | 'people_objects'
  | 'on_screen_text'
  | 'format'
  | 'shot_types'
  | 'pacing'
  | 'editing'
  | 'tone'
  | 'music_sound'
  | 'chapters';

export interface ProseComparison {
  kind: 'prose';
  key: SectionKey;
  label: string;
  left: string;
  right: string;
  /** Shared content words as a fraction of all content words used, 0–1. */
  overlap: number;
  /** Distinctive words used by the left engine and never by the right. */
  onlyLeft: string[];
  onlyRight: string[];
  /**
   * Total distinct content words across both sides — how much evidence the overlap rests on.
   * `agreementOf` needs it to know when a field is too short to judge.
   */
  words: number;
}

export interface ListComparison {
  kind: 'list';
  key: SectionKey;
  label: string;
  both: string[];
  onlyLeft: string[];
  onlyRight: string[];
}

export interface ChapterComparison {
  kind: 'chapters';
  key: 'chapters';
  label: string;
  left: Chapter[];
  right: Chapter[];
  /** Chapters paired by nearest start time, with the gap between them. */
  aligned: { left?: Chapter; right?: Chapter; driftSeconds: number | null }[];
}

export type SectionComparison = ProseComparison | ListComparison | ChapterComparison;

/** How much of a difference this section shows. Deliberately coarse. */
export type Agreement = 'close' | 'partial' | 'divergent' | 'empty';

/**
 * Below this many distinct content words across both sides, word overlap stops meaning
 * anything. Chosen from the six calibration pairs: see `agreementOf` for why, and
 * `compare.test.ts` for the measurements this is pinned against.
 */
const SHORT_FIELD_WORDS = 16;

const DENIAL = /\b(?:no|not|none|nothing|without|absent|lacks?|silent)\b/i;

/**
 * One side asserts an absence and the other does not.
 *
 * Word overlap cannot see negation: "No background music" and "gentle background music"
 * share every content word they have, so the short-field rule below would call them
 * agreement. That is not hypothetical — across the calibration set Pegasus claims silence on
 * four of six videos while Gemini describes specific audio, and on the one case the captions
 * can settle (they contain `♪`) Pegasus is wrong. It is the most systematic disagreement in
 * the corpus, and it lives almost entirely in one-line fields.
 *
 * So a short field where exactly one side denies keeps the ordinary thresholds, and stays
 * visible.
 */
function oneSidedDenial(section: ProseComparison): boolean {
  return DENIAL.test(section.left) !== DENIAL.test(section.right);
}

export function agreementOf(section: SectionComparison): Agreement {
  if (section.kind === 'prose') {
    if (!section.left.trim() && !section.right.trim()) return 'empty';
    if (!section.left.trim() || !section.right.trim()) return 'divergent';
    if (section.overlap >= 0.5) return 'close';
    if (section.words <= SHORT_FIELD_WORDS && !oneSidedDenial(section)) {
      // Too little text to tell paraphrase from disagreement. "Steady and measured
      // instructional pacing" against "Steady, with smooth transitions between different
      // sections" scores 0.11 — both say *steady*, and a 25% bar cannot be cleared by two
      // one-line fields unless the engines happen to pick the same adjectives. Across the
      // six calibration pairs this rule was what made pacing and editing 6/6 `divergent`.
      //
      // So on a short field, sharing nothing at all is still a real divergence ("brisk and
      // concise" against "slow and deliberate" agree on nothing, and should say so), but
      // any shared content word is as much agreement as the evidence can support.
      //
      // Only the divergent boundary moves. Strong overlap on a short field is still `close`,
      // handled above — the problem is that *low* overlap does not prove disagreement, not
      // that high overlap fails to prove agreement.
      return section.overlap > 0 ? 'partial' : 'divergent';
    }
    return section.overlap >= 0.25 ? 'partial' : 'divergent';
  }
  if (section.kind === 'list') {
    const total = section.both.length + section.onlyLeft.length + section.onlyRight.length;
    if (!total) return 'empty';
    const shared = section.both.length / total;
    if (shared >= 0.5) return 'close';
    return shared >= 0.2 ? 'partial' : 'divergent';
  }
  if (!section.left.length && !section.right.length) return 'empty';
  const drifts = section.aligned.map((pair) => pair.driftSeconds);
  const unpaired = drifts.filter((d) => d === null).length;
  if (unpaired > Math.max(section.left.length, section.right.length) / 2) return 'divergent';
  const worst = Math.max(0, ...drifts.filter((d): d is number => d !== null));
  if (worst <= 15 && !unpaired) return 'close';
  return worst <= 60 ? 'partial' : 'divergent';
}

export function compareAnalyses(
  left: StoredAnalysisResult,
  right: StoredAnalysisResult,
): SectionComparison[] {
  return [
    prose('summary', 'Summary', left.summary, right.summary),
    list('topics', 'Topics & keywords', left.topics, right.topics),
    prose(
      'setting',
      'Setting',
      left.visual_description.setting,
      right.visual_description.setting,
    ),
    prose(
      'depicted',
      'What is depicted',
      left.visual_description.depicted,
      right.visual_description.depicted,
    ),
    list(
      'people_objects',
      'People & objects',
      left.visual_description.people_objects,
      right.visual_description.people_objects,
    ),
    list(
      'on_screen_text',
      'On-screen text',
      left.visual_description.on_screen_text,
      right.visual_description.on_screen_text,
    ),
    prose('format', 'Format', left.style_production.format, right.style_production.format),
    list(
      'shot_types',
      'Shot types',
      left.style_production.shot_types,
      right.style_production.shot_types,
    ),
    prose('pacing', 'Pacing', left.style_production.pacing, right.style_production.pacing),
    prose('editing', 'Editing', left.style_production.editing, right.style_production.editing),
    prose('tone', 'Tone', left.style_production.tone, right.style_production.tone),
    prose(
      'music_sound',
      'Music & sound',
      left.style_production.music_sound,
      right.style_production.music_sound,
    ),
    compareChapters(left.chapters, right.chapters),
  ];
}

function prose(key: SectionKey, label: string, left: string, right: string): ProseComparison {
  const leftWords = contentWords(left);
  const rightWords = contentWords(right);
  const shared = [...leftWords].filter((word) => rightWords.has(word));
  const union = new Set([...leftWords, ...rightWords]);

  return {
    kind: 'prose',
    key,
    label,
    left,
    right,
    overlap: union.size ? shared.length / union.size : 0,
    onlyLeft: distinctive(leftWords, rightWords, left),
    onlyRight: distinctive(rightWords, leftWords, right),
    words: union.size,
  };
}

/**
 * Quote characters and the whitespace around them, for list-item matching only.
 *
 * Reading the six calibration pairs turned this up: on a 49-minute concert both engines
 * listed the same eleven song titles from the same on-screen cards, but Gemini quoted them
 * (`"Dust in the Wind"`) and Pegasus did not (`Dust in the Wind`). Case folding alone left
 * the section reading `divergent, both=0` — the worst score in the whole corpus, invented
 * entirely out of punctuation. Stripping quotes recovers 11 of 14.
 *
 * Deliberately only quotes and whitespace: a question mark distinguishes one song title
 * here from another, so general punctuation stripping would start merging real differences.
 */
const QUOTES = /["'‘’“”«»‚„]/g;

function list(key: SectionKey, label: string, left: string[], right: string[]): ListComparison {
  const normalize = (value: string) =>
    value.replace(QUOTES, '').replace(/\s+/g, ' ').trim().toLowerCase();
  const rightKeys = new Set(right.map(normalize));
  const leftKeys = new Set(left.map(normalize));

  return {
    kind: 'list',
    key,
    label,
    both: left.filter((item) => rightKeys.has(normalize(item))),
    onlyLeft: left.filter((item) => !rightKeys.has(normalize(item))),
    onlyRight: right.filter((item) => !leftKeys.has(normalize(item))),
  };
}

/**
 * Pair chapters by nearest start time.
 *
 * Engines rarely agree on how many chapters a video has, so this is a greedy nearest-match
 * rather than an alignment: each left chapter takes the closest unclaimed right chapter
 * within a window, and whatever is left over is shown unpaired. An unpaired chapter is a
 * real signal — one engine saw a structural break the other did not.
 */
function compareChapters(left: Chapter[], right: Chapter[]): ChapterComparison {
  const WINDOW_SECONDS = 90;
  const rightRemaining = right.map((chapter, index) => ({ chapter, index, taken: false }));
  const aligned: ChapterComparison['aligned'] = [];

  for (const chapter of left) {
    const start = safeSeconds(chapter.start);
    let best: (typeof rightRemaining)[number] | null = null;
    let bestDrift = Number.POSITIVE_INFINITY;

    if (start !== null) {
      for (const candidate of rightRemaining) {
        if (candidate.taken) continue;
        const candidateStart = safeSeconds(candidate.chapter.start);
        if (candidateStart === null) continue;
        const drift = Math.abs(candidateStart - start);
        if (drift < bestDrift) {
          bestDrift = drift;
          best = candidate;
        }
      }
    }

    if (best && bestDrift <= WINDOW_SECONDS) {
      best.taken = true;
      aligned.push({ left: chapter, right: best.chapter, driftSeconds: bestDrift });
    } else {
      aligned.push({ left: chapter, driftSeconds: null });
    }
  }

  for (const candidate of rightRemaining) {
    if (!candidate.taken) aligned.push({ right: candidate.chapter, driftSeconds: null });
  }

  aligned.sort((a, b) => startOf(a) - startOf(b));
  return { kind: 'chapters', key: 'chapters', label: 'Chapters', left, right, aligned };
}

function startOf(pair: { left?: Chapter; right?: Chapter }): number {
  const chapter = pair.left ?? pair.right;
  return chapter ? (safeSeconds(chapter.start) ?? 0) : 0;
}

function safeSeconds(value: string): number | null {
  try {
    return parseTimestamp(value);
  } catch {
    return null;
  }
}

/** Formatted for display; the UI shows drift as a duration rather than a number. */
export function formatDrift(seconds: number): string {
  return seconds >= 60 ? formatTimestamp(seconds) : `${Math.round(seconds)}s`;
}

/**
 * Words too common to distinguish anything. Not a linguistic stop-word list — just the
 * connective tissue plus the vocabulary every video description reaches for, which would
 * otherwise dominate the "only one engine said this" list and hide the interesting terms.
 */
const COMMON = new Set(
  `a an and are as at be been being but by for from had has have he her his in into is it its
   of on or she that the their them there they this to was were which who will with you your
   video shows show showing scene footage clip visual visuals camera shot shots viewer
   presents features depicts appears including such other more most also its it's`
    .split(/\s+/)
    .filter(Boolean),
);

/**
 * A word short enough to be noise unless it carries a digit.
 *
 * The length filter exists to drop connective scraps, but "2d", "3d", "4k" and "60p" are two
 * characters and are exactly the terms most worth catching — the first disagreement the
 * compare view found in practice was 2D against 3D on the same animation.
 */
function isContentWord(word: string): boolean {
  if (COMMON.has(word)) return false;
  if (word.length > 2) return true;
  return word.length === 2 && /\d/.test(word);
}

function normalizeWords(text: string): string[] {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9\s'-]/g, ' ')
    .split(/\s+/)
    .map((word) => word.replace(/^['-]+|['-]+$/g, ''));
}

function contentWords(text: string): Set<string> {
  return new Set(normalizeWords(text).filter(isContentWord));
}

/**
 * Words one side used that the other never did, in the order they appear, capped.
 *
 * Order matters: the first distinctive words in a description are usually the ones carrying
 * the claim, and an alphabetical list buries them.
 */
function distinctive(mine: Set<string>, theirs: Set<string>, source: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const word of normalizeWords(source)) {
    if (!mine.has(word) || theirs.has(word) || seen.has(word)) continue;
    seen.add(word);
    out.push(word);
    if (out.length >= 12) break;
  }
  return out;
}
