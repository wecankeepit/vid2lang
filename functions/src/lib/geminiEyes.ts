import { logger } from 'firebase-functions/v2';
import { GoogleGenAI } from '@google/genai';
import { requestIdFor } from './bloomwinnow.js';
import { askVideo, readVideoJob } from './inference/router.js';
import {
  BloomwinnowVideoError,
  gatewayFallbackReason,
  inputTokenRatio,
  MAX_CAP_USD,
  plumbingReason,
  POLL_DEADLINE_MS,
  videoAsksEnabled,
  type GatewayFallbackReason,
  type VideoJob,
} from './bloomwinnowVideo.js';
import { estimateEyesUsd } from '@vid2lang/shared';
import {
  EYES_SYSTEM_INSTRUCTION,
  EyesResult,
  eyesJsonSchema,
  eyesOutputLanguageInstruction,
  eyesUserPrompt,
  normalizeEyesShots,
  type EyesCoverage,
  type EyesShot,
} from '@vid2lang/shared';

/**
 * The eyes arm: one video window in, a continuous shot list out.
 *
 * Modelled on `GeminiArm` rather than sharing it. The two ask different questions of
 * different models with different schemas, and the only thing they have in common is the
 * transport — a shared base class here would be two booleans and a branch pretending to be
 * an abstraction.
 *
 * **The model is not the repo's model.** `GEMINI.model` is 3.8 Flash, which is right for the
 * analysis and wrong for this: measured over the same five minutes it returned 94 characters
 * per entry against Neon's 186 and described slide changes as "the screen updates". The
 * comparison is in `types/eyes.ts`, and it is cheap to re-run when the lineup moves.
 */
export const EYES_MODEL = 'gemini-4-neon';

/**
 * Agentic by default.
 *
 * The docs recommend static under five minutes, which is true for a question about a clip
 * and false for this one. On a 300-second window static returned 37 entries and merged four
 * events into one 76-second entry; agentic returned 79 with a 14-second maximum. It is
 * slower and it costs more because it actually watches the film, which is the point.
 *
 * Static is still reachable — a 30-second clip may not be worth the tool-call round trips,
 * and the preview page offers both so the answer is measured on the clip in hand rather than
 * inherited from a five-minute test.
 */
export const EYES_PROCESSING = 'agentic' as const;

export type EyesProcessing = 'static' | 'agentic';

export class EyesError extends Error {
  constructor(
    message: string,
    readonly kind: 'invalid_output' | 'refused' | 'internal',
  ) {
    super(message);
    this.name = 'EyesError';
  }
}

export interface EyesAnalyzeOptions {
  /** A YouTube watch URL, or a Files API URI for an uploaded video. */
  uri: string;
  /** Absolute seconds into the video. Agentic takes no offsets, so this travels in the prompt. */
  startSeconds: number;
  endSeconds: number;
  mode?: EyesProcessing;
  model?: string;
  /** The reader's language. Descriptions follow it; on_screen_text does not. */
  reportLanguage?: string;
}

export interface EyesUsage {
  total_tokens: number;
  input_tokens: number;
  output_tokens: number;
  tool_use_tokens: number;
  thought_tokens: number;
  cached_tokens: number;
}

export interface EyesAnalyzeResult {
  shots: EyesShot[];
  coverage: EyesCoverage;
  usage: EyesUsage;
  model: string;
  mode: EyesProcessing;
  elapsedMs: number;
  /**
   * Set when the gateway could not pay Google and this analysis took the direct path.
   *
   * On the run-owning paths the same fact goes into the run document; `analyzeEyes` has no run
   * to write to (its only caller is the owner's preview), so it is returned instead of being
   * left in a log nobody will open.
   */
  gatewayFallback?: GatewayFallbackReason;
}

function numberOrZero(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

export async function analyzeEyes(
  apiKey: string,
  options: EyesAnalyzeOptions,
): Promise<EyesAnalyzeResult> {
  const startSeconds = Math.max(0, Math.floor(options.startSeconds));
  const endSeconds = Math.floor(options.endSeconds);
  if (endSeconds - startSeconds < 2) {
    throw new EyesError('a window shorter than two seconds cannot be cut into shots', 'internal');
  }

  const mode: EyesProcessing = options.mode ?? EYES_PROCESSING;
  const model = options.model ?? EYES_MODEL;

  let fellBackFor: GatewayFallbackReason | undefined;
  if (await videoAsksEnabled()) {
    try {
      return await eyesViaBloomwinnow(options, startSeconds, endSeconds, mode, model);
    } catch (error) {
      /**
       * The gateway could not pay Google, so this window pays Google itself, below.
       *
       * Falling *through* rather than returning: the direct path is the rest of this
       * function, and duplicating it to call it from a catch would be two implementations of
       * one analysis. A content refusal, a ceiling and a 503 all still throw from here.
       */
      const reason = gatewayFallbackReason(error);
      if (!reason) throw error;
      logger.warn('bloomwinnow could not pay Google for eyes; using the direct path', {
        uri: options.uri,
        startSeconds,
        reason,
        message: (error instanceof Error ? error.message : String(error)).slice(0, 300),
      });
      fellBackFor = reason;
    }
  }

  const answer = await analyzeEyesDirect(apiKey, options);
  return fellBackFor ? { ...answer, gatewayFallback: fellBackFor } : answer;
}

/**
 * One window, straight to Google on the key given, and never through the gateway.
 *
 * Its own function because a visitor's library calls it: that lane must not be able to reach
 * the site's bloomwinnow account even with the gateway switched on.
 */
export async function analyzeEyesDirect(
  apiKey: string,
  options: EyesAnalyzeOptions,
): Promise<EyesAnalyzeResult> {
  const startSeconds = Math.max(0, Math.floor(options.startSeconds));
  const endSeconds = Math.floor(options.endSeconds);
  const mode: EyesProcessing = options.mode ?? EYES_PROCESSING;
  const model = options.model ?? EYES_MODEL;
  const client = new GoogleGenAI({ apiKey });

  /**
   * Two shapes, and they are not interchangeable:
   *   - static takes an object, and offsets live inside it;
   *   - agentic takes a bare string, and rejects the object form outright.
   * `start_offset` at the part level is a 400 on both.
   */
  const videoPart =
    mode === 'static'
      ? {
          type: 'video' as const,
          uri: options.uri,
          resolution: 'low' as const,
          processing: {
            type: 'static' as const,
            start_offset: `${startSeconds}s`,
            end_offset: `${endSeconds}s`,
          },
        }
      : {
          type: 'video' as const,
          uri: options.uri,
          resolution: 'low' as const,
          processing: 'agentic' as const,
        };

  const startedAt = Date.now();
  const interaction = await client.interactions.create({
    model,
    system_instruction: options.reportLanguage
      ? `${EYES_SYSTEM_INSTRUCTION}\n\n${eyesOutputLanguageInstruction(options.reportLanguage)}`
      : EYES_SYSTEM_INSTRUCTION,
    input: [videoPart, { type: 'text', text: eyesUserPrompt(startSeconds, endSeconds) }],
    response_format: {
      type: 'text',
      mime_type: 'application/json',
      schema: eyesJsonSchema(),
    },
  });
  const elapsedMs = Date.now() - startedAt;

  const text = interaction.output_text;
  if (!text) {
    throw new EyesError('the model returned no output', 'invalid_output');
  }

  // The schema is carried in the request and the model still wraps JSON in fences often
  // enough to matter. Strip, parse, then validate — never trust the shape because it was
  // asked for.
  const cleaned = text.trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '');
  let parsed: unknown;
  try {
    parsed = JSON.parse(cleaned);
  } catch (error) {
    throw new EyesError(
      `the model returned text that is not JSON: ${cleaned.slice(0, 200)}`,
      'invalid_output',
    );
  }

  const validated = EyesResult.safeParse(parsed);
  if (!validated.success) {
    throw new EyesError(
      `output did not match the eyes schema: ${validated.error.issues
        .slice(0, 5)
        .map((issue) => `${issue.path.join('.')}: ${issue.message}`)
        .join('; ')}`,
      'invalid_output',
    );
  }

  const usage = interaction.usage ?? {};
  return {
    shots: validated.data.shots,
    coverage: normalizeEyesShots(validated.data.shots, endSeconds - startSeconds),
    usage: {
      total_tokens: numberOrZero(usage.total_tokens),
      input_tokens: numberOrZero(usage.total_input_tokens),
      output_tokens: numberOrZero(usage.total_output_tokens),
      tool_use_tokens: numberOrZero(usage.total_tool_use_tokens),
      thought_tokens: numberOrZero(usage.total_thought_tokens),
      cached_tokens: numberOrZero(usage.total_cached_tokens),
    },
    model,
    mode,
    elapsedMs,
  };
}

/**
 * How far past its estimate a paid agentic window may run before bloomwinnow stops it:
 * `VIDEO_AGENTIC_OVERRUN` on their side, and the mirror of `AGENTIC_OVERRUN` in the worker's
 * `eyes.py`.
 *
 * A paid `processing: 'agentic'` ask is *budgeted* at this multiple of its estimate, and that
 * budget — not the estimate — is what `capUsd`, the month's cap and the key's day are checked
 * against. A cap below it is refused `over_cap` at $0, so a preview sent at the old
 * `max(1, 2x)` would have been refused at every length.
 */
export const AGENTIC_OVERRUN = 3;

/**
 * The `capUsd` a window is sent with: the agentic budget, held under the contract's own $15.
 *
 * A ceiling we accept for this window, not a prediction and not a bound on the bill. $2.85
 * for 300 s, $5.40 for the 600 s maximum a preview allows. Same rule as `window_cap_usd` in
 * the worker; the two are kept by hand because one is Python.
 */
export function eyesWindowCapUsd(startSeconds: number, endSeconds: number): number {
  return Math.min(MAX_CAP_USD, AGENTIC_OVERRUN * estimateEyesUsd(endSeconds - startSeconds));
}

/**
 * The same window through bloomwinnow (§15.20).
 *
 * Two things the contract forces and one it does not:
 *
 *  - **The window is declared and also named in the prompt.** `start`/`end` are used for the
 *    estimate and both caps and are never sent to Google, so the prompt still has to say
 *    which seconds it is about — which `eyesUserPrompt` already does. Sending no window would
 *    not be refused; it would take the minutes from the counted tokens, err long, and get a
 *    long video refused by the $15 cap for what looks like a spend problem.
 *  - **There is no `system_instruction` on a video ask**, so it joins the prompt.
 *  - Not forced, but ours: the create is never retried, and only the read repeats.
 */
export async function eyesViaBloomwinnow(
  options: EyesAnalyzeOptions,
  startSeconds: number,
  endSeconds: number,
  mode: EyesProcessing,
  model: string,
): Promise<EyesAnalyzeResult> {
  const systemInstruction = options.reportLanguage
    ? `${EYES_SYSTEM_INSTRUCTION}\n\n${eyesOutputLanguageInstruction(options.reportLanguage)}`
    : EYES_SYSTEM_INSTRUCTION;

  const capUsd = eyesWindowCapUsd(startSeconds, endSeconds);

  const startedAt = Date.now();
  let job: VideoJob = await askVideo({
    url: options.uri,
    prompt: `${systemInstruction}\n\n${eyesUserPrompt(startSeconds, endSeconds)}`,
    requestId: requestIdFor('eyes', options.uri, startSeconds, endSeconds, model),
    startSeconds,
    endSeconds,
    resolution: 'low',
    processing: mode,
    model,
    outputSchema: eyesJsonSchema() as unknown as Record<string, unknown>,
    capUsd,
  });

  /**
   * Reads repeat; the create above never does — and they stop.
   *
   * The deadline is not decoration. This loop had none, so a job that never reported itself
   * finished was bounded only by the platform killing the function, which arrives as a
   * timeout with nothing said about what was being waited for. §15.20's own limit is 45
   * minutes, so anything past `POLL_DEADLINE_MS` is the gateway not keeping its contract and
   * is worth saying in those words.
   */
  const pollUntil = Date.now() + POLL_DEADLINE_MS;
  while (!job.finished && job.videoId && Date.now() < pollUntil) {
    job = await readVideoJob(job.videoId, 45);
  }

  /**
   * A refusal is read before the unfinished case on purpose.
   *
   * Written while §15.20 was silent on what `finished` is for a refused job, so that the
   * behaviour would be the same whichever way bloomwinnow answered. `0bc3304` has since
   * answered: `finished` is true for every end state, so the loop above does end on a refusal
   * and this order no longer guards that unknown. It stays because `status` is what carries
   * the outcome — reading `finished` as "answered" reports a refusal as a job that returned
   * nothing, which is the bug `finish_gateway_job` had.
   */
  const plumbing = job.status === 'refused' ? plumbingReason(job.reason) : null;
  if (plumbing) {
    throw new BloomwinnowVideoError(`bloomwinnow refused the window: ${plumbing}`, undefined, {
      reason: plumbing,
    });
  }

  if (job.refusal) {
    throw new EyesError(
      `bloomwinnow refused the window: ${job.refusal.kind}${
        job.refusal.detail ? ` — ${job.refusal.detail}` : ''
      }`,
      // 'refused' is this module's kind for a model that would not answer; the
      // prohibited/recitation split is carried to the content-block record by the caller,
      // which is where the Phase 13 fallback lives.
      job.refusal.kind === 'prohibited' || job.refusal.kind === 'recitation'
        ? 'refused'
        : 'internal',
    );
  }
  if (job.ceiling) {
    throw new EyesError(`over a run ceiling: ${job.ceiling.message}`, 'internal');
  }
  if (job.status === 'refused') {
    throw new EyesError(`bloomwinnow refused the ask: ${job.reason ?? 'no reason given'}`, 'internal');
  }
  if (!job.answer) {
    throw new EyesError(`the gateway returned no output (${job.error ?? job.status})`, 'invalid_output');
  }

  // Both ratios, ours first: see `inputTokenRatio` for why theirs cannot replace it.
  logger.info('eyes window through bloomwinnow', {
    costUsd: job.costUsd,
    overCap: job.overCap,
    basis: job.measured?.basis,
    inputTokenRatio: inputTokenRatio(job),
    gatewayRatio: job.ratio,
  });

  const cleaned = job.answer
    .trim()
    .replace(/^```(?:json)?\s*/i, '')
    .replace(/\s*```$/, '');
  let parsed: unknown;
  try {
    parsed = JSON.parse(cleaned);
  } catch {
    throw new EyesError(
      `the model returned text that is not JSON: ${cleaned.slice(0, 200)}`,
      'invalid_output',
    );
  }
  const validated = EyesResult.safeParse(parsed);
  if (!validated.success) {
    throw new EyesError(
      `output did not match the eyes schema: ${validated.error.issues
        .slice(0, 5)
        .map((issue) => `${issue.path.join('.')}: ${issue.message}`)
        .join('; ')}`,
      'invalid_output',
    );
  }

  const usage = job.usage ?? {};
  return {
    shots: validated.data.shots,
    coverage: normalizeEyesShots(validated.data.shots, endSeconds - startSeconds),
    usage: {
      total_tokens: usage.totalTokens ?? 0,
      input_tokens: usage.inputTokens ?? 0,
      output_tokens: usage.outputTokens ?? 0,
      tool_use_tokens: usage.toolUseTokens ?? 0,
      thought_tokens: usage.thoughtTokens ?? 0,
      cached_tokens: usage.cachedTokens ?? 0,
    },
    model,
    mode,
    elapsedMs: Date.now() - startedAt,
  };
}
