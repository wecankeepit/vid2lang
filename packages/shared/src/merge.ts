import type { AnalysisResult, Chapter, EngineTranscriptSegment } from './types/analysis.js';
import { formatTimestamp, parseTimestamp } from './types/timestamp.js';

/**
 * Merge the per-chunk analyses of a video too long for one pass into a single result.
 *
 * Every engine sees each chunk as a video starting at zero, so the first job is re-basing
 * every timestamp onto absolute time. The second is that some sections merge cleanly and
 * others do not: chapters and transcript segments concatenate, topics deduplicate, and the
 * prose sections have to be joined with their range stated, because a summary of the first
 * hour is not a summary of the video and pretending otherwise would be the kind of quiet
 * inaccuracy the compare view exists to catch.
 */

export interface AnalyzedChunk {
  /** Absolute seconds at which this chunk starts within the whole video. */
  offsetSeconds: number;
  endSeconds: number;
  result: AnalysisResult;
}

/**
 * One chunk of a video whose answer already carries absolute times (Arm A-prime, seats).
 *
 * **It has no offset field, and that is the design.** A subscription seat is told where its
 * clip sits in the original and to answer in the original's timeline — §15.20: "an answer's
 * times are the original's and a caller adds nothing" — so re-basing one of these shifts every
 * timestamp twice. Giving this shape no offset to pass makes that unrepresentable rather than
 * merely discouraged, which a default argument would not: a report whose chapters are an hour
 * out still reads like a report, so this is a mistake that would ship.
 */
export interface AbsoluteChunk {
  /** Absolute seconds at which this chunk's window starts. For the heading, never a shift. */
  startSeconds: number;
  endSeconds: number;
  result: AnalysisResult;
}

/**
 * Merge chunks whose answers are already in the original video's timeline.
 *
 * Its own entry point rather than a flag on `mergeChunks`, so neither path can quietly become
 * the other. The only difference is that nothing is shifted; the joining, deduplication and
 * ranged prose are identical, because those questions do not depend on whose clock the answer
 * came on.
 */
export function mergeAbsoluteChunks(chunks: AbsoluteChunk[]): AnalysisResult {
  return mergeOnOneClock(
    chunks.map((chunk) => ({
      labelStart: chunk.startSeconds,
      endSeconds: chunk.endSeconds,
      //: Zero, always. The seat already answered in absolute time.
      rebaseBy: 0,
      result: chunk.result,
    })),
  );
}

export function mergeChunks(chunks: AnalyzedChunk[]): AnalysisResult {
  return mergeOnOneClock(
    chunks.map((chunk) => ({
      labelStart: chunk.offsetSeconds,
      endSeconds: chunk.endSeconds,
      //: Arm A's engines each see their chunk as a video starting at zero, so every timestamp
      //: in the answer has to be moved onto the whole video's clock.
      rebaseBy: chunk.offsetSeconds,
      result: chunk.result,
    })),
  );
}

/** What both entry points reduce to: a chunk whose label and whose shift are separate. */
interface OnOneClock {
  labelStart: number;
  endSeconds: number;
  rebaseBy: number;
  result: AnalysisResult;
}

function mergeOnOneClock(chunks: OnOneClock[]): AnalysisResult {
  if (!chunks.length) throw new Error('nothing to merge');
  const [first] = chunks;
  if (chunks.length === 1) return first!.result;

  const ordered = [...chunks].sort((a, b) => a.labelStart - b.labelStart);

  return {
    summary: joinRanged(ordered, (c) => c.result.summary),
    topics: dedupe(ordered.flatMap((c) => c.result.topics)),
    visual_description: {
      setting: joinRanged(ordered, (c) => c.result.visual_description.setting),
      depicted: joinRanged(ordered, (c) => c.result.visual_description.depicted),
      people_objects: dedupe(ordered.flatMap((c) => c.result.visual_description.people_objects)),
      on_screen_text: ordered.flatMap((c) => c.result.visual_description.on_screen_text),
    },
    style_production: {
      format: joinDistinct(ordered.map((c) => c.result.style_production.format)),
      shot_types: dedupe(ordered.flatMap((c) => c.result.style_production.shot_types)),
      pacing: joinRanged(ordered, (c) => c.result.style_production.pacing),
      editing: joinRanged(ordered, (c) => c.result.style_production.editing),
      tone: joinRanged(ordered, (c) => c.result.style_production.tone),
      music_sound: joinRanged(ordered, (c) => c.result.style_production.music_sound),
    },
    chapters: ordered.flatMap((c) => rebaseChapters(c.result.chapters, c.rebaseBy)),
    language_spoken:
      ordered.map((c) => c.result.language_spoken).find((l) => l != null) ?? null,
    engine_transcript: mergeEngineTranscript(ordered),
  };
}

function rebaseChapters(chapters: Chapter[], offsetSeconds: number): Chapter[] {
  return chapters.map((chapter) => ({
    ...chapter,
    start: shift(chapter.start, offsetSeconds),
  }));
}

function mergeEngineTranscript(chunks: OnOneClock[]): EngineTranscriptSegment[] | null {
  const segments = chunks.flatMap((chunk) =>
    (chunk.result.engine_transcript ?? []).map((segment) => ({
      ...segment,
      start: shift(segment.start, chunk.rebaseBy),
    })),
  );
  return segments.length ? segments : null;
}

/** Shift one timestamp string by an offset, leaving it alone if it cannot be parsed. */
function shift(timestamp: string, offsetSeconds: number): string {
  try {
    return formatTimestamp(parseTimestamp(timestamp) + offsetSeconds);
  } catch {
    return timestamp;
  }
}

/**
 * Join prose from several chunks, each labelled with the range it describes. The labels are
 * the honest part: without them a reader cannot tell a whole-video statement from one that
 * only ever applied to the last forty minutes.
 */
function joinRanged(chunks: OnOneClock[], pick: (chunk: OnOneClock) => string): string {
  return chunks
    .map((chunk) => {
      const text = pick(chunk).trim();
      if (!text) return '';
      const range = `${formatTimestamp(chunk.labelStart)}–${formatTimestamp(chunk.endSeconds)}`;
      return `**${range}.** ${text}`;
    })
    .filter(Boolean)
    .join('\n\n');
}

/** For short values where repetition is noise rather than information. */
function joinDistinct(values: string[]): string {
  return dedupe(values.map((v) => v.trim()).filter(Boolean)).join('; ');
}

function dedupe<T extends string>(values: T[]): T[] {
  const seen = new Set<string>();
  const out: T[] = [];
  for (const value of values) {
    const key = value.trim().toLowerCase();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    // Trimmed for the key only: the value keeps its own type, which for a closed vocabulary
    // like shot_types is the enum rather than string.
    out.push(value);
  }
  return out;
}
