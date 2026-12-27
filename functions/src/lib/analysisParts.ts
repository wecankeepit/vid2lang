import { StoredAnalysisResult, mergeAbsoluteChunks } from '@vid2lang/shared';
import type { AnalysisResult, RunDoc } from '@vid2lang/shared';

/** One stored window of a seat-chunked analysis. */
export type AnalysisPart = NonNullable<RunDoc['analysisParts']>[number];

export type PartsOutcome =
  | { ok: true; analysis: AnalysisResult }
  | { ok: false; why: string };

/**
 * One analysis from the windows a seat-chunked run was asked in.
 *
 * **`mergeAbsoluteChunks`, never `mergeChunks`.** A subscription seat is told where its clip
 * sits and answers in the original video's timeline — §15.20: "an answer's times are the
 * original's and a caller adds nothing" — so re-basing those times would shift every one of
 * them twice. That is the quiet failure here: a three-hour report whose chapters are an hour
 * out still reads like a report, and nothing downstream would reject it.
 *
 * Extracted from `onAnalysisReady` so the merge can be tested without a storage emulator and
 * a trigger delivery. The trigger reads and writes; this decides.
 */
export async function mergeStoredParts(
  parts: readonly AnalysisPart[],
  read: (path: string) => Promise<string | null>,
): Promise<PartsOutcome> {
  if (!parts.length) return { ok: false, why: 'no analysis windows were stored' };

  const stored = await Promise.all(parts.map((part) => read(part.path)));

  const missing = parts.filter((_part, i) => !stored[i]).map((part) => part.path);
  if (missing.length) {
    return { ok: false, why: `no analysis stored at ${missing.join(', ')}` };
  }

  const chunks: { startSeconds: number; endSeconds: number; result: AnalysisResult }[] = [];
  for (const [i, part] of parts.entries()) {
    let json: unknown;
    try {
      json = JSON.parse(stored[i] as string);
    } catch {
      return { ok: false, why: `window ${part.startSeconds}-${part.endSeconds} is not JSON` };
    }
    /**
     * Tolerant on read, like every other read of stored data: the worker validates each
     * window against the emitted JSON Schema before writing it, and applying the strict
     * schema again here would reject an analysis written before the current vocabulary
     * existed — a re-render failing for a reason that has nothing to do with the analysis.
     */
    const one = StoredAnalysisResult.safeParse(json);
    if (!one.success) {
      return {
        ok: false,
        why: `window ${part.startSeconds}-${part.endSeconds} does not match the schema`,
      };
    }
    chunks.push({
      startSeconds: part.startSeconds,
      endSeconds: part.endSeconds,
      result: one.data as AnalysisResult,
    });
  }

  return { ok: true, analysis: mergeAbsoluteChunks(chunks) };
}


/** A processing note, as the report renders them. */
export interface PartsNote {
  label: string;
  value: string;
}

/**
 * How much of a windowed report came free, as a count rather than a flag.
 *
 * A seat-chunked run is often part free and part paid: a window no seat was available for is
 * paid for on its own. `answeredFree` is false for the whole run as soon as any window is
 * bought — correct for the cap, which must never book a spend as a saving, and misleading as
 * the only thing a reader sees. "False" reads as "none of this was free", which on a
 * three-hour report that cost one window's worth of Gemini is wrong in the direction that
 * argues against the route.
 *
 * Nothing at all for a run that was not walked in windows: a single-ask run has no parts to
 * count, and "1 of 1" on every ordinary report is noise.
 */
export function partsNote(partCount: number, partsFree: number | undefined): PartsNote[] {
  if (partCount <= 1) return [];
  //: Clamped, because the count reaches a reader as prose. A stored figure larger than the
  //: number of parts would read as "4 of 3 parts", which looks like a bug in the report
  //: rather than in whatever wrote the field.
  const free = Math.max(0, Math.min(partCount, partsFree ?? 0));
  return [{ label: 'On subscriptions', value: `${free} of ${partCount} parts` }];
}
