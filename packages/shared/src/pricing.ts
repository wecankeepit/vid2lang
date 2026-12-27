/**
 * Cost estimation for both arms.
 *
 * Shared rather than per-arm because the new-job page has to show the estimate *before*
 * anything runs, and the Function has to enforce a spend cap against the same number. Two
 * implementations would drift and the UI would start lying.
 *
 * Rates verified 2026-09-03 against:
 *   https://ai.google.dev/gemini-api/docs/pricing
 *   https://ai.google.dev/gemini-api/docs/video-understanding
 *   https://docs.twelvelabs.io/  (per PLAN.md §2; ~$1.75 per analyzed hour)
 * Prices move. Re-check before trusting an estimate for anything that matters.
 */

import type { Engine } from './types/report.js';
import { ReportKind, isPaidKind } from './types/report.js';

/**
 * Gemini charges by token, and video becomes tokens at a fixed rate per second.
 *
 * `videoTokensPerSecond` is **measured, not documented**. Google's docs say 100 tokens a
 * second at low media resolution; seven videos from 19 seconds to 49 minutes, across
 * animation, talking head, screencast, outdoor footage and a live music set, all tokenized at
 * 71.0–71.3. The documented figure overestimates by 28% at length, which is safe but wrong,
 * and an estimate that is reliably wrong stops being read.
 *
 * Measured on 2026-09-03 against `gemini-3.8-flash` at low media resolution with the prompt
 * in `functions/src/lib/gemini.ts`. All three of those are part of the measurement: a longer
 * prompt or a different resolution moves it, and `countTokens` before every run is what makes
 * the real number authoritative regardless.
 */
export const GEMINI = {
  model: 'gemini-3.8-flash',
  /** Low media resolution, which is what a 3 h video requires anyway. */
  videoTokensPerSecond: 71,
  /**
   * The frame rate `videoTokensPerSecond` was measured at, and Gemini's own default.
   * Confirmed rather than assumed: asking for `fps: 1.0` explicitly returns exactly the same
   * token count as sending no `fps` at all.
   */
  defaultFps: 1,
  audioTokensPerSecond: 32,
  /**
   * The text part of the request — prompt and schema — which does not scale with length. It
   * is a rounding error on an hour of video and a quarter of the bill on twenty seconds.
   */
  promptTokens: 130,
  /**
   * Standard paid tier. Google lists a step change at the turn of the year, so both are
   * here and the estimate picks by date rather than going stale silently.
   */
  usdPerMillionInput: { until: '2026-12-31', current: 0.75, after: 1.5 },
  usdPerMillionOutput: { until: '2026-12-31', current: 3.75, after: 7.5 },
  /** A full report across all sections. Measured runs should replace this guess. */
  assumedOutputTokens: 4000,
  /** Longest single request at low media resolution; longer videos are clipped and merged. */
  maxDurationSeconds: 3 * 60 * 60,
} as const;

export const TWELVELABS = {
  model: 'twelvelabs/pegasus-1.5',
  usdPerAnalyzedHour: 1.75,
  usdPerMillionOutput: 7.5,
  assumedOutputTokens: 4000,
  /** Per-file ceiling; longer videos are cut with ffmpeg and merged. */
  maxDurationSeconds: 2 * 60 * 60,
  maxFileBytes: 2 * 1024 ** 3,
} as const;

/**
 * Per-model rates for the eyes arm, which is the one place this project picks a model per
 * run rather than pinning one.
 *
 * Read off https://ai.google.dev/gemini-api/docs/pricing on 2026-11-29. **Neon is four times
 * the analysis model's input rate and four times its output rate**, which is the number that
 * matters: an estimate built from `GEMINI`'s rates was a quarter of the real bill and still
 * called itself an upper bound.
 *
 * `changeOn` is the date the published rate moves. Carbon doubles on 2026-12-01; 3.8 Flash
 * moves on 2027-01-01. Both are in the table rather than in a comment so the estimate does
 * not go stale in the one place nobody looks.
 */
export interface EyesModelRate {
  inputPerMillion: number;
  outputPerMillion: number;
  /** ISO date from which `inputAfter`/`outputAfter` apply. */
  changeOn?: string;
  inputAfter?: number;
  outputAfter?: number;
}

export const EYES_MODEL_RATES: Record<string, EyesModelRate> = {
  'gemini-4-neon': { inputPerMillion: 3, outputPerMillion: 15 },
  'gemini-4-carbon': {
    inputPerMillion: 2,
    outputPerMillion: 10,
    changeOn: '2026-12-01',
    inputAfter: 4,
    outputAfter: 20,
  },
  'gemini-4-hydrogen': { inputPerMillion: 1.5, outputPerMillion: 7.5 },
  'gemini-3.8-flash': {
    inputPerMillion: 0.75,
    outputPerMillion: 3.75,
    changeOn: '2027-01-01',
    inputAfter: 1.5,
    outputAfter: 7.5,
  },
};

/** The published rates for an eyes model on a given date, or null when it is not priced here. */
export function eyesModelRates(
  model: string,
  on: Date = new Date(),
): { inputPerMillion: number; outputPerMillion: number } | null {
  const rate = EYES_MODEL_RATES[model];
  if (!rate) return null;
  const moved = rate.changeOn !== undefined && on > new Date(`${rate.changeOn}T00:00:00Z`);
  return {
    inputPerMillion: moved && rate.inputAfter !== undefined ? rate.inputAfter : rate.inputPerMillion,
    outputPerMillion:
      moved && rate.outputAfter !== undefined ? rate.outputAfter : rate.outputPerMillion,
  };
}

function ratesFor(
  schedule: { until: string; current: number; after: number },
  on: Date,
): number {
  return on <= new Date(`${schedule.until}T23:59:59Z`) ? schedule.current : schedule.after;
}

/**
 * Input tokens Gemini will charge for a video of this length: a fixed prompt cost plus video
 * and audio scaling with duration.
 *
 * Modelling the prompt separately rather than folding it into the rate is what keeps short
 * videos honest — at nineteen seconds the text is a fifteenth of the request, and a
 * pure per-second rate fitted to long videos underestimates them by 6%. An estimate that
 * comes in *under* the real cost is the one that matters, since this number is what a spend
 * cap is checked against before a run starts.
 */
/**
 * Input tokens for a video, from its duration and the frame rate we will ask for.
 *
 * **This is what any cost shown to a person is built from, not `countTokens`.** Measured
 * against two live analyses of the same 87-minute talk, this model predicted the request's
 * token count to within 0.015%, while `countTokens` over-reported what was actually billed
 * by 13% at 1 fps and 17% at 0.2. `countTokens` is kept for chunk planning, where erring
 * high is the safe direction — it decides whether a video fits in one request — and is not
 * used for money. See docs/CALIBRATION.md.
 *
 * `fps` scales the video component only. Audio does not scale with frame rate, which is why
 * a fifth of the frames is a 57% saving rather than an 80% one: at 32 tokens a second it is
 * the floor under every reduction of this kind.
 */
export const GCS = {
  /**
   * Standard Google Cloud internet egress, per gigabyte.
   *
   * The key is kept under `gcs` because that is what the rate is; whose project pays it is in
   * the note above. Both languages read it from the emitted contract, so the figure that
   * decides a route is the same figure on either side.
   */
  usdPerGigabyteEgress: 0.12,
} as const;

export function geminiInputTokens(durationSeconds: number, fps: number | null = null): number {
  const seconds = Math.max(0, durationSeconds);
  if (seconds === 0) return 0;
  const frameScale = fps === null ? 1 : Math.max(0, fps) / GEMINI.defaultFps;
  return Math.round(
    GEMINI.promptTokens +
      seconds * (GEMINI.videoTokensPerSecond * frameScale + GEMINI.audioTokensPerSecond),
  );
}

/**
 * What a Gemini analysis will cost.
 *
 * `fps` is null before the worker has classified the video, which is the state the new-job
 * page is in — so the figure shown before submit assumes the full frame rate and a `slides`
 * video comes in under its estimate. Over-estimating is the right direction for a number
 * someone decides to spend money on.
 */
export function estimateGeminiUsd(
  durationSeconds: number,
  on: Date = new Date(),
  fps: number | null = null,
): number {
  const inputRate = ratesFor(GEMINI.usdPerMillionInput, on);
  const outputRate = ratesFor(GEMINI.usdPerMillionOutput, on);
  const input = (geminiInputTokens(durationSeconds, fps) / 1_000_000) * inputRate;
  const output = (GEMINI.assumedOutputTokens / 1_000_000) * outputRate;
  return input + output;
}

export function estimateTwelveLabsUsd(durationSeconds: number): number {
  const analysis = (Math.max(0, durationSeconds) / 3600) * TWELVELABS.usdPerAnalyzedHour;
  const output = (TWELVELABS.assumedOutputTokens / 1_000_000) * TWELVELABS.usdPerMillionOutput;
  return analysis + output;
}

export function estimateUsd(kind: ReportKind, durationSeconds: number, on?: Date): number {
  switch (kind) {
    case 'free':
      return 0;
    case 'gemini':
      return estimateGeminiUsd(durationSeconds, on);
    case 'twelvelabs':
      return estimateTwelveLabsUsd(durationSeconds);
    case 'agentic':
      return estimateGeminiUsd(durationSeconds, on) + estimateEyesUsd(durationSeconds);
  }
}

/**
 * The eyes half of an agentic report.
 *
 * Fitted to measured runs rather than derived: 32 seconds cost about $0.19 and $0.28 on two
 * runs of the same clip, five minutes about $0.59, and eleven minutes of fast-cut footage
 * $1.91 (213 shots, 351 tokens a second of video). Density moves the cost, and density is
 * not knowable before the run — a fast-cut montage spends more per minute than a talking
 * head. The slope is fitted to the densest measurement, so a quiet video is over-estimated
 * and a busy one is not under-estimated.
 *
 * Deliberately high. This is the number a spend cap is checked against before anything runs,
 * and an estimate that comes in under the bill is the one that hurts.
 */
export function estimateEyesUsd(durationSeconds: number): number {
  const minutes = Math.max(0, durationSeconds) / 60;
  return Math.max(0.35, 0.17 * minutes + 0.1);
}

/**
 * What a paid `eyes.v1` range costs, by the piece.
 *
 * **Measured 2026-12-18 on wO0FTD2aBno 0-60 s, a busy clip** (static, 1 fps, low resolution,
 * `max_output_tokens` 32768): 10,726 tokens in, 10,423 out plus 8,559 thinking, billed
 * $0.3169 and finishing (`schemaOk`). The same ask at 16,384 was cut off mid-answer at
 * 8,275 + 8,109 and billed $0.2779 for nothing usable, so a piece is never asked for less
 * than 32,768. Output at $15/M dominates; the video is $0.0003 a second.
 *
 * A paid answer cannot be a whole 300 s: a busy minute alone fills about 19k tokens, and the
 * seat's own 300 s took 90k. So a paid range is asked in pieces of at most
 * `EYES_V1_PAID_PIECE_SECONDS`, and the estimate is the sum over the pieces. Density moves
 * the cost and cannot be known first; the slope is the busy measurement, so a quiet video is
 * over-estimated. One data point: re-fit when there is a second.
 *
 * `estimateEyesUsd` is the REPORT's agentic eyes line and is untouched; this is for the
 * range endpoint only.
 */
export const EYES_V1 = {
  /**
   * 30 s, not 60: a busy 60 s piece at 10 fps spent 32,343 of its 32,768 output tokens (98.7%),
   * and a truncated piece is billed in full for nothing. Half the content leaves headroom; the
   * allowance itself stays 32,768 because the thinking (10k tokens) may not halve with it.
   */
  paidPieceSeconds: 30,
  /**
   * Frames a second sent on the paid (static, low resolution) leg. Measured 2026-12-18 on the
   * phase needle clip: ten 0.1 s codes at phases .0-.9, 10/10 read, every time to 0.1 s, against
   * 1 of 10 at 1 fps. A frame costs about 75 input tokens at low resolution (45,000 video tokens
   * for 60 s at 10 fps), so the input is bounded and the answer still dominates.
   */
  fps: 10,
  /** Per piece: the prompt and the fixed part of the input. */
  fixedUsd: 0.03,
  /**
   * Per second of the piece. MEASURED, not derived: one busy 60 s piece at 10 fps billed
   * $0.6435 (input 52,786 tokens, output 22,327 + 10,016 thinking = 32,343 of the 32,768
   * allowed, so the answer spent nearly the whole allowance; the same minute at 1 fps billed
   * $0.3169 on 19k). (0.6435 x 1.05 - 0.03) / 60 = 0.0108, which a 30 s piece also pays (half the minute's output). The first re-fit, 0.0071, was
   * arithmetic from the 1 fps run and was 41% under.
   */
  usdPerSecond: 0.0108,
  /**
   * What one piece is admitted at. bloomwinnow checks `capUsd` against its own estimate, which
   * prices the whole 32,768-token output allowance ($0.49) plus the input. A refused probe of a
   * 30 s piece at 10 fps (wO0FTD2aBno 0-30 s, 2026-12-18) priced it at $0.5696 (26,016 input
   * tokens). Under that the ask is refused `over_cap` before it starts, so the cap is that plus
   * 15%: 0.5696 x 1.15 = 0.655, rounded up to 0.66. It is a ceiling, not the estimate: the
   * estimate follows measured usage ($0.354 for a busy 30 s piece).
   */
  pieceCapUsd: 0.66,
} as const;

/**
 * A paid whole-video `overview`: one static ask over the file. The answer is small (an arc,
 * a dozen parts, a cast) so output is capped at 16,384 including thinking, and the input is
 * the video at about 101 tokens a second (6,060 over 60 s measured). Not measured end to end:
 * the output allowance is priced at its ceiling, which is the safe direction.
 */
export const EYES_V1_OVERVIEW = {
  fixedUsd: 0.03,
  /** Output allowance 16,384 tokens at $15/M, priced in full. */
  outputUsd: 0.25,
  /** Video input at 101 tokens/s and $3/M. */
  usdPerSecond: 0.0003,
  /** bloomwinnow prices the ask itself; the cap clears it by this factor. */
  capFactor: 1.25,
} as const;

export function estimateEyesV1OverviewUsd(durationSeconds: number): number {
  const d = Math.max(0, durationSeconds);
  return EYES_V1_OVERVIEW.fixedUsd + EYES_V1_OVERVIEW.outputUsd + EYES_V1_OVERVIEW.usdPerSecond * d;
}

export function eyesV1OverviewCapUsd(durationSeconds: number): number {
  return Math.round(estimateEyesV1OverviewUsd(durationSeconds) * EYES_V1_OVERVIEW.capFactor * 100) / 100;
}

/** Paid pieces of a span: as many `paidPieceSeconds` as fit, the last one the remainder. */
export function eyesV1Pieces(spanSeconds: number): number[] {
  const out: number[] = [];
  let left = Math.max(0, spanSeconds);
  while (left > 1e-9) {
    const piece = Math.min(EYES_V1.paidPieceSeconds, left);
    out.push(piece);
    left -= piece;
  }
  return out;
}

export function estimateEyesV1Usd(spanSeconds: number): number {
  return eyesV1Pieces(spanSeconds).reduce(
    (sum, piece) => sum + EYES_V1.fixedUsd + EYES_V1.usdPerSecond * piece,
    0,
  );
}

/** The most a paid range of this span may be admitted at: one `pieceCapUsd` per piece. */
export function eyesV1CapUsd(spanSeconds: number): number {
  return Math.round(eyesV1Pieces(spanSeconds).length * EYES_V1.pieceCapUsd * 100) / 100;
}

/**
 * The budget a report kind spends from.
 *
 * An agentic report calls Gemini's models on Gemini's key, so it draws on the Gemini cap.
 * The split exists in the estimate, which a person reads, not in the budget, which is a
 * single pot of money however many models it buys.
 */
export function billingEngine(kind: ReportKind): Engine {
  return kind === 'twelvelabs' ? 'twelvelabs' : 'gemini';
}

/**
 * The report kinds whose runs draw on one engine's cap — the inverse of `billingEngine`.
 *
 * **`engine` on a run document is the report kind, not the budget it spends from**, and the
 * two were the same string until `agentic` arrived. `spentThisMonthUsd` filtered on
 * `engine == 'gemini'` and so counted none of the agentic spend: $7.2070 against $3.5611 of
 * gemini in November, invisible to a cap that is meant to describe one AI Studio prepay
 * balance. The comment on `billingEngine` already said the budget is "a single pot of money
 * however many models it buys"; the query was the thing that did not know it.
 *
 * Derived rather than written out at each call site, so a fourth kind is added in one place.
 * `free` is excluded because a free report buys nothing and writes no run with a cost on it.
 */
export function kindsBillingTo(engine: Engine): ReportKind[] {
  return ReportKind.options.filter((kind) => isPaidKind(kind) && billingEngine(kind) === engine);
}

/** Per-kind totals for a set of videos, which is what the new-job page shows before submit. */
export function estimateJobUsd(
  kinds: readonly ReportKind[],
  durationsSeconds: readonly number[],
  on?: Date,
): Record<ReportKind, number> {
  const total: Record<ReportKind, number> = {
    gemini: 0,
    agentic: 0,
    twelvelabs: 0,
    free: 0,
  };
  for (const kind of kinds) {
    total[kind] = durationsSeconds.reduce((sum, d) => sum + estimateUsd(kind, d, on), 0);
  }
  return total;
}

/** How many chunks an engine needs for a video of this length. */
export function chunkCount(kind: ReportKind, durationSeconds: number): number {
  const max = kind === 'twelvelabs' ? TWELVELABS.maxDurationSeconds : GEMINI.maxDurationSeconds;
  return Math.max(1, Math.ceil(Math.max(0, durationSeconds) / max));
}
