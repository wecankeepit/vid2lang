import { z } from 'zod';

/**
 * The eyes transcript: a continuous, timestamped record of what the camera saw.
 *
 * The transcript in `./transcript.ts` is what a listener hears. This is its counterpart for
 * someone watching with the sound off — the same span of video, cut at the same kind of
 * boundary, written as language instead of transcribed as speech.
 *
 * Measured before this file existed (2026-11-29, Gemini 4 Neon, agentic processing, five
 * minutes of a conference keynote): 79 entries, 100% coverage, median 3 s, longest 14 s. The
 * three models that also produced a continuous list were 56, 64 and 68 entries over the same
 * window; the 56-entry one averaged 94 characters and described slides as "the screen updates
 * to display statistics", which is the failure this schema exists to make visible. Length is
 * not the metric — checkability is. The specific claims in the 79-entry run ("one man in a
 * white shirt holds up a red smartphone with both hands") were verified against extracted
 * frames, not accepted because they read well.
 */

/**
 * The longest a single entry may run.
 *
 * Measured, not chosen: with no cap the same model produced one 76-second entry that merged a
 * stat slide, an audience cutaway, an auditorium wide shot and two slide changes. A static
 * camera is not evidence that nothing happened — the screen is part of the picture. The cap is
 * enforced in the prompt and re-checked in `normalizeEyesShots`, because a model that ignores
 * it should fail loudly rather than quietly produce a worse document.
 */
export const EYES_MAX_SHOT_SECONDS = 20;

/**
 * One shot.
 *
 * `start` and `end` are seconds from the start of the video — numbers rather than MM:SS
 * because these are aligned against `TranscriptSegment.start_seconds` and arithmetic on a
 * formatted string is how a timeline drifts. `visible` is the only required prose: what is on
 * screen, who is doing what, and the framing, in one or two sentences.
 *
 * `on_screen_text` is evidence, in the same sense as the transcript's own text: transcribed
 * exactly, in its original script, never paraphrased into the report's language.
 */
export const EyesShot = z.object({
  start: z.number().min(0).describe('Seconds from the start of the video'),
  end: z.number().min(0).describe('Seconds from the start of the video'),
  visible: z
    .string()
    .min(1)
    .describe('What is on screen: who and what, the setting, the framing, and what is changing'),
  on_screen_text: z
    .array(z.string())
    .default([])
    .describe('Text legible in the frame, exactly as it appears, in its original script'),
});
export type EyesShot = z.infer<typeof EyesShot>;

export const EyesResult = z.object({
  shots: z.array(EyesShot),
});
export type EyesResult = z.infer<typeof EyesResult>;

/**
 * The same contract, tolerant on read.
 *
 * The analysis schema learned this the expensive way: tightening `shot_types` made every
 * stored analysis unreadable at once. An eyes report is stored just as durably, so the reader
 * accepts what a writer once produced rather than what today's writer promises — unknown keys
 * are stripped by `z.object`, and a missing `on_screen_text` becomes an empty list.
 */
export const StoredEyesResult = z.object({
  shots: z.array(
    EyesShot.extend({
      on_screen_text: z.array(z.string()).default([]),
    }),
  ),
});
export type StoredEyesResult = z.infer<typeof StoredEyesResult>;

/** The schema as JSON Schema, for handing to an engine as a response format. */
export function eyesJsonSchema(): Record<string, unknown> {
  return z.toJSONSchema(EyesResult, { target: 'draft-2020-12', io: 'output' }) as Record<
    string,
    unknown
  >;
}

export interface EyesGap {
  start: number;
  end: number;
}

export interface EyesCoverage {
  shots: EyesShot[];
  /** Every second of `[0, durationSeconds]` is inside exactly one entry. */
  complete: boolean;
  gaps: EyesGap[];
  /**
   * How far the model's last timestamp ran past (positive) or fell short of (negative) the
   * window, before correction. Measured at +3.4% on a 300-second window with static
   * processing; agentic runs on the same window landed on 300.0 exactly.
   */
  drift_seconds: number;
  /** Entries discarded because they were empty, inverted, or entirely outside the window. */
  dropped: number;
  /** Entries longer than `EYES_MAX_SHOT_SECONDS` after normalization. */
  overlong: number;
}

/**
 * Make a model's shot list safe to store, and say what was wrong with it.
 *
 * The corrections are deliberately small and reversible: fix a boundary that overlaps by a
 * fraction of a second, absorb drift under 15% by scaling, clamp to the window. Anything
 * larger is reported rather than repaired — a list that misses a third of the video is a
 * failed run, and silently stretching it would turn a visible failure into an invisible one.
 *
 * Scaling rather than clamping the tail because drift accumulates: an even 3% error spread
 * across forty entries is better corrected proportionally than by moving the last boundary
 * alone, which would leave every entry before it slightly wrong.
 */
export function normalizeEyesShots(
  shots: readonly EyesShot[],
  durationSeconds: number,
  toleranceSeconds = 0.75,
): EyesCoverage {
  const usable = shots
    .filter(
      (shot) =>
        Number.isFinite(shot.start) &&
        Number.isFinite(shot.end) &&
        shot.end > shot.start &&
        shot.start < durationSeconds,
    )
    .slice()
    .sort((a, b) => a.start - b.start);

  const dropped = shots.length - usable.length;
  if (!usable.length || durationSeconds <= 0) {
    return {
      shots: [],
      complete: false,
      gaps: durationSeconds > 0 ? [{ start: 0, end: durationSeconds }] : [],
      drift_seconds: 0,
      dropped,
      overlong: 0,
    };
  }

  const rawLastEnd = Math.max(...usable.map((shot) => shot.end));
  const drift = rawLastEnd - durationSeconds;
  const scale =
    Math.abs(drift) <= durationSeconds * 0.15 && rawLastEnd > 0 ? durationSeconds / rawLastEnd : 1;

  const scaled = usable.map((shot) => ({
    ...shot,
    start: shot.start * scale,
    end: shot.end * scale,
    on_screen_text: shot.on_screen_text ?? [],
  }));

  // Clamp, then repair small overlaps by moving the later boundary. A large overlap is left
  // alone for the gap report to catch rather than hidden by rewriting an entry's span.
  const bounds = scaled.map((shot) => ({
    ...shot,
    start: Math.max(0, Math.min(shot.start, durationSeconds)),
    end: Math.max(0, Math.min(shot.end, durationSeconds)),
  }));

  for (let i = 1; i < bounds.length; i++) {
    const prev = bounds[i - 1];
    const current = bounds[i];
    if (!prev || !current) continue;
    const overlap = prev.end - current.start;
    if (overlap > 0 && overlap <= toleranceSeconds) {
      current.start = prev.end;
    }
  }

  const gaps: EyesGap[] = [];
  const first = bounds[0];
  const last = bounds[bounds.length - 1];
  if (first && first.start > toleranceSeconds) {
    gaps.push({ start: 0, end: first.start });
  }
  for (let i = 1; i < bounds.length; i++) {
    const prev = bounds[i - 1];
    const current = bounds[i];
    if (!prev || !current) continue;
    const gap = current.start - prev.end;
    if (gap > toleranceSeconds) {
      gaps.push({ start: prev.end, end: current.start });
    } else if (gap < 0) {
      gaps.push({ start: current.start, end: prev.end });
    }
  }
  if (last && durationSeconds - last.end > toleranceSeconds) {
    gaps.push({ start: last.end, end: durationSeconds });
  }

  return {
    shots: bounds,
    complete: gaps.length === 0,
    gaps,
    drift_seconds: Math.round((drift + Number.EPSILON) * 10) / 10,
    dropped,
    overlong: bounds.filter((shot) => shot.end - shot.start > EYES_MAX_SHOT_SECONDS + 0.5).length,
  };
}

/**
 * Why the eyes transcript stops before the end of the video, as the worker records it.
 *
 * Written on the run (`eyesPartial`) when the monthly spending cap, or the inability to read the
 * month's spending, ended the walk through the windows early. **Absent is "the whole video was
 * described"**, not "unknown": the worker writes it only on a stop, and a run written before it
 * existed never stopped this way.
 *
 * `reason` is a plain string, not an enum, for the reason every stored schema here is tolerant:
 * a worker newer than this reader may write a reason this one has not heard of, and a report
 * that refuses to render over it is a worse outcome than one that says only where the
 * description stops. The renderer words the two it knows and falls back for the rest.
 *
 * The dollar figures are kept for whoever reads the run document. The report does not print
 * them: it goes to people who asked what is in a video, not what the month has cost.
 */
export const StoredEyesPartial = z.object({
  /** `budget_cap` or `budget_unreadable` today. */
  reason: z.string(),
  detail: z.string().nullish(),
  windowsDone: z.number().nullish(),
  windowsPlanned: z.number().nullish(),
  spentUsd: z.number().nullish(),
  capUsd: z.number().nullish(),
  wouldAddUsd: z.number().nullish(),
});
export type StoredEyesPartial = z.infer<typeof StoredEyesPartial>;
