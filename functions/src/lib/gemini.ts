import { GoogleGenAI, PartMediaResolutionLevel } from '@google/genai';
import { requestIdFor } from './bloomwinnow.js';
import { askVideo, measureVideo, readVideoJob } from './inference/router.js';
import {
  BloomwinnowVideoError,
  inputTokenRatio,
  isHeldReason,
  plumbingReason,
  type RefusalKind,
  type VideoMeasurement,
  type VideoSpec,
} from './bloomwinnowVideo.js';
import { logger } from 'firebase-functions';
import {
  AnalysisResult,
  analysisJsonSchema,
  GEMINI,
  DEFAULT_REPORT_LANGUAGE,
  GEMINI_SYSTEM_INSTRUCTION as SYSTEM_INSTRUCTION,
  GEMINI_USER_PROMPT as USER_PROMPT,
  GEMINI_AUDIO_ONLY_INSTRUCTION as AUDIO_ONLY_INSTRUCTION,
  GEMINI_DISTINCTIVENESS_INSTRUCTION as DISTINCTIVENESS_INSTRUCTION,
  languageName,
  outputLanguageInstruction,
  scrubKeys,
  estimateGeminiUsd,
  geminiInputTokens,
  watchUrl,
  type RunFailureKind,
  type ContentBlockReason,
} from '@vid2lang/shared';

/**
 * Arm A: Gemini over a public YouTube URL, no download.
 *
 * The two things this file is careful about are token budgeting and failure classification.
 * Budgeting, because duration-based arithmetic is an estimate and the model charges for what
 * it actually tokenizes — so the split into chunks is decided by a measured count, not by a
 * clock. Classification, because "Gemini would not ingest this URL" is the one failure the
 * other arm can fix, and it has to be distinguishable from a network blip.
 */

export const MODEL = GEMINI.model;

/**
 * The model's context window. Headroom is left for the system instruction, the response
 * schema, and the output itself, which all share the budget with the video.
 * https://ai.google.dev/gemini-api/docs/models — verified 2026-09-03.
 */
const CONTEXT_WINDOW_TOKENS = 1_000_000;
const OUTPUT_AND_SCHEMA_HEADROOM_TOKENS = 60_000;
export const INPUT_TOKEN_BUDGET = CONTEXT_WINDOW_TOKENS - OUTPUT_AND_SCHEMA_HEADROOM_TOKENS;

/** Low media resolution: the setting that makes a three-hour video possible at all. */
const RESOLUTION = 'low' as const;

/**
 * A run makes at least two calls in quick succession — countTokens, then the analysis — and
 * the free tier's per-minute limit is low enough that the pair can trip it on its own. A
 * short 429 like that recovers in under a minute, so it is worth waiting out here rather
 * than deferring the run for fifteen minutes and coming back.
 *
 * A per-day exhaustion looks identical from here and will simply use up these attempts
 * before deferring, which costs about a minute and no money.
 */
const RETRY_BACKOFF_MS = [20_000, 45_000];

export async function withRetry<T>(what: string, operation: () => Promise<T>): Promise<T> {
  let last: GeminiError | undefined;
  for (let attempt = 0; attempt <= RETRY_BACKOFF_MS.length; attempt += 1) {
    try {
      return await operation();
    } catch (error) {
      last = classify(error);
      const retryable = last.kind === 'quota' || last.kind === 'transport';
      if (!retryable || attempt === RETRY_BACKOFF_MS.length) throw last;
      const waitMs = RETRY_BACKOFF_MS[attempt]!;
      logger.warn('gemini call failed, retrying', {
        what,
        kind: last.kind,
        attempt: attempt + 1,
        waitMs,
        message: scrubKeys(last.message).slice(0, 200),
      });
      await new Promise((resolve) => setTimeout(resolve, waitMs));
    }
  }
  throw last ?? new GeminiError(`${what} failed`, 'internal');
}

export interface AnalyzeChunkOptions {
  startOffsetSeconds?: number;
  endOffsetSeconds?: number;
  /** Added to every timestamp the model returns, so chunked output lands on absolute time. */
  chunkOffsetSeconds?: number;
  /**
   * Frames per second to send. Null is Gemini's default of 1.
   *
   * Set to 0.2 for a video the worker classified `slides`: a deck holds a frame for tens of
   * seconds, so a fifth of the frames misses nothing and costs a fifth of the video tokens.
   * It must be passed to `countTokens` as well as to the analysis, or the measurement prices
   * a request we do not make — the same trap as media resolution.
   */
  fps?: number | null;
  signal?: AbortSignal;
  /**
   * A file Google already holds, in place of the video's YouTube address. Absent for every
   * call the shared archive makes; a visitor's upload is the only thing that sets it.
   */
  media?: MediaFile;
}

export interface MediaFile {
  uri: string;
  mimeType: string;
  /** No picture: asked as sound, with the instruction the worker uses for the same case. */
  audioOnly: boolean;
}

export interface AnalyzeChunkResult {
  result: AnalysisResult;
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
}

/** A failure that carries its classification, so the caller does not have to re-derive it. */
export class GeminiError extends Error {
  constructor(
    message: string,
    readonly kind: RunFailureKind,
    readonly retryAfterSeconds?: number,
    override readonly cause?: unknown,
  ) {
    super(message);
    this.name = 'GeminiError';
  }
}

export class GeminiArm {
  private readonly client: GoogleGenAI;

  /**
   * `reportLanguage` is the reader's setting. It becomes an extra paragraph of the system
   * instruction rather than a different prompt, so a report in French and a report in
   * English are the same analysis asked for in two languages.
   */
  constructor(
    apiKey: string,
    private readonly reportLanguage: string = DEFAULT_REPORT_LANGUAGE,
    /**
     * Set only on the one retry after a recitation block.
     *
     * A flag rather than a caller-supplied prompt string: the words are part of the contract
     * in `prompt.ts` and emitted to `schema/prompt.json`, so a caller that could pass its
     * own would be a second place reports get their wording from.
     */
    private readonly distinctive: boolean = false,
  ) {
    this.client = new GoogleGenAI({ apiKey });
  }

  private systemInstruction(audioOnly = false): string {
    const base =
      `${SYSTEM_INSTRUCTION}\n\n${outputLanguageInstruction(languageName(this.reportLanguage))}` +
      (audioOnly ? `\n\n${AUDIO_ONLY_INSTRUCTION}` : '');
    return this.distinctive ? `${base}\n\n${DISTINCTIVENESS_INSTRUCTION}` : base;
  }

  /**
   * What the model will actually charge for this clip, measured rather than predicted.
   * Called before every request so the chunking decision is made on real numbers.
   */
  async countTokens(videoId: string, options: AnalyzeChunkOptions = {}): Promise<number> {
    return withRetry('countTokens', async () => {
      const response = await this.client.models.countTokens({
        model: MODEL,
        contents: [
          {
            role: 'user',
            parts: [
              {
                fileData: options.media
                  ? { fileUri: options.media.uri, mimeType: options.media.mimeType }
                  : { fileUri: watchUrl(videoId), mimeType: 'video/*' },
                // Per-part rather than in a generationConfig: the Developer API rejects
                // that outright — "generationConfig parameter is only supported in Gemini
                // Enterprise Agent Platform mode" — and counting at the default resolution
                // would measure a request we never make.
                mediaResolution: { level: PartMediaResolutionLevel.MEDIA_RESOLUTION_LOW },
                ...(videoMetadata(options) ? { videoMetadata: videoMetadata(options)! } : {}),
              },
              { text: USER_PROMPT },
            ],
          },
        ],
      });
      const total = response.totalTokens;
      if (typeof total !== 'number') {
        throw new GeminiError('countTokens returned no total', 'internal');
      }
      return total;
    });
  }

  /**
   * Plan the split for a video, using a measured token count for the whole thing.
   *
   * Duration-based arithmetic is only the estimate shown before a job runs; the real rate
   * depends on what the model does with the frames, so the plan divides the measured total
   * rather than assuming 132 tokens a second.
   */
  async planChunks(
    videoId: string,
    durationSeconds: number,
    options: AnalyzeChunkOptions = {},
  ): Promise<ChunkPlan> {
    // Measured at the frame rate the analysis will actually use. A `slides` video at 0.2 fps
    // is well under half the tokens it is at 1, and planning on the higher figure would
    // chunk videos that no longer need chunking — three Gemini calls where one would do.
    const measured = await this.countTokens(videoId, options);
    /**
     * Estimated at the same frame rate as measured, so the two describe one request.
     *
     * This **lowers** `estimatedInputTokens` for `slides` and `still`, and that is now the
     * correct direction: while the analysis was silently billing at 1 fps, the unscaled
     * estimate happened to predict the real bill and the scaled measurement did not. With
     * the frame rate actually sent, the scaled figure is the true one and an unscaled
     * estimate beside it would be the lie.
     */
    const estimated = geminiInputTokens(durationSeconds, options.fps ?? null);

    if (measured <= INPUT_TOKEN_BUDGET) {
      return { chunks: [{ startSeconds: 0, endSeconds: durationSeconds }], measured, estimated };
    }

    const tokensPerSecond = measured / Math.max(1, durationSeconds);
    const secondsPerChunk = Math.max(60, Math.floor(INPUT_TOKEN_BUDGET / tokensPerSecond));
    const chunks: Chunk[] = [];
    for (let start = 0; start < durationSeconds; start += secondsPerChunk) {
      chunks.push({
        startSeconds: start,
        endSeconds: Math.min(durationSeconds, start + secondsPerChunk),
      });
    }
    logger.info('clipping video to fit the context window', {
      videoId,
      measured,
      estimated,
      budget: INPUT_TOKEN_BUDGET,
      chunks: chunks.length,
      secondsPerChunk,
    });
    return { chunks, measured, estimated };
  }

  async analyzeChunk(
    videoId: string,
    options: AnalyzeChunkOptions = {},
  ): Promise<AnalyzeChunkResult> {
    const interaction = await withRetry('interactions.create', () =>
      this.client.interactions.create({
        model: MODEL,
        system_instruction: this.systemInstruction(options.media?.audioOnly),
        input: [
          options.media?.audioOnly
            ? { type: 'audio', uri: options.media.uri, mime_type: options.media.mimeType }
            : {
                type: 'video',
                uri: options.media?.uri ?? watchUrl(videoId),
                resolution: RESOLUTION,
                ...staticProcessing(options),
              },
          { type: 'text', text: USER_PROMPT },
        ],
        response_format: {
          type: 'text',
          mime_type: 'application/json',
          schema: ANALYSIS_JSON_SCHEMA,
        },
      }),
    );

    const text = interaction.output_text;
    if (!text) {
      throw new GeminiError('the model returned no output', 'invalid_output');
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch (error) {
      throw new GeminiError(
        `the model returned text that is not JSON: ${text.slice(0, 200)}`,
        'invalid_output',
        undefined,
        error,
      );
    }

    const validated = AnalysisResult.safeParse(parsed);
    if (!validated.success) {
      throw new GeminiError(
        `output did not match the analysis schema: ${validated.error.issues
          .slice(0, 5)
          .map((i) => `${i.path.join('.')}: ${i.message}`)
          .join('; ')}`,
        'invalid_output',
      );
    }

    const usage = interaction.usage ?? {};
    return {
      result: validated.data,
      inputTokens: usage.total_input_tokens ?? 0,
      outputTokens: usage.total_output_tokens ?? 0,
      totalTokens: usage.total_tokens ?? 0,
    };
  }

  /**
   * The one spec both the measurement and the ask are built from.
   *
   * This is the shape of the fix from `aadb521`, moved up a layer. The fps bug was a
   * measurement and a call built separately, where the second dropped a field the first
   * sent — and the gateway's own §15.20 builds both its bodies from one normalized object
   * for the same reason. `bloomwinnowSpec` is ours.
   */
  private bloomwinnowSpec(
    videoId: string,
    options: AnalyzeChunkOptions,
  ): Omit<VideoSpec, 'requestId' | 'capUsd'> {
    const clip = clipSpec(options);
    return {
      url: watchUrl(videoId),
      prompt: `${this.systemInstruction()}\n\n${USER_PROMPT}`,
      ...(options.startOffsetSeconds != null ? { startSeconds: options.startOffsetSeconds } : {}),
      ...(options.endOffsetSeconds != null ? { endSeconds: options.endOffsetSeconds } : {}),
      fps: clip?.fps ?? null,
      resolution: RESOLUTION,
      processing: 'static',
      model: MODEL,
      outputSchema: ANALYSIS_JSON_SCHEMA as unknown as Record<string, unknown>,
    };
  }

  /**
   * Plan the split from bloomwinnow's free measurement instead of `countTokens`.
   *
   * The arithmetic below is unchanged — the same budget, the same divide — because the
   * question is the same one: how many tokens will this request actually cost. Only who
   * measures it has moved.
   */
  async planChunksViaBloomwinnow(
    videoId: string,
    durationSeconds: number,
    options: AnalyzeChunkOptions = {},
  ): Promise<ChunkPlan & { measurement: VideoMeasurement }> {
    const measurement = await measureVideo({
      ...this.bloomwinnowSpec(videoId, options),
      requestId: requestIdFor('measure', videoId, options.fps ?? 'default'),
    });
    const measured = measurement.tokens;
    const estimated = geminiInputTokens(durationSeconds, options.fps ?? null);

    if (measured <= INPUT_TOKEN_BUDGET) {
      return {
        chunks: [{ startSeconds: 0, endSeconds: durationSeconds }],
        measured,
        estimated,
        measurement,
      };
    }
    const tokensPerSecond = measured / Math.max(1, durationSeconds);
    const secondsPerChunk = Math.max(60, Math.floor(INPUT_TOKEN_BUDGET / tokensPerSecond));
    const chunks: Chunk[] = [];
    for (let start = 0; start < durationSeconds; start += secondsPerChunk) {
      chunks.push({
        startSeconds: start,
        endSeconds: Math.min(durationSeconds, start + secondsPerChunk),
      });
    }
    logger.info('clipping video to fit the context window', {
      videoId,
      measured,
      estimated,
      chunks: chunks.length,
    });
    return { chunks, measured, estimated, measurement };
  }

  /**
   * One chunk through bloomwinnow. **The create is never retried.**
   *
   * Returns `{ pending }` rather than waiting when the job outlives the deadline: no Function
   * can wait out a job the contract allows 45 minutes, so the caller records the id and a
   * scheduled Function picks it up. Re-entering later is safe and cheap because `requestId`
   * is deterministic — the same ask is given the first run back rather than starting a second
   * paid one.
   */
  async analyzeChunkViaBloomwinnow(
    videoId: string,
    chunkIndex: number,
    options: AnalyzeChunkOptions,
    capUsd: number,
    deadlineMs: number,
  ): Promise<AnalyzeChunkResult | { pending: string } | { blocked: RefusalKind; detail?: string }> {
    const spec: VideoSpec = {
      ...this.bloomwinnowSpec(videoId, options),
      requestId: requestIdFor('analysis', videoId, chunkIndex, options.fps ?? 'default'),
      capUsd,
    };

    const until = Date.now() + deadlineMs;
    let job = await askVideo(spec, 45);
    while (!job.finished && job.videoId && Date.now() < until) {
      job = await readVideoJob(job.videoId, 45);
    }

    if (job.refusal) {
      return { blocked: job.refusal.kind, detail: job.refusal.detail };
    }
    if (job.status === 'refused') {
      /**
       * A plumbing refusal leaves as a `BloomwinnowVideoError` carrying its `reason`, so the
       * caller can fall back to the direct path. Everything else keeps its existing shape: a
       * ceiling is `quota` and is retried on a clock, and any other refusal fails the run.
       *
       * The reason has to survive as a field rather than as words in a message, because the
       * caller's test has to be `reason === 'no_key'` and not a substring search.
       */
      const plumbing = plumbingReason(job.reason);
      if (plumbing) {
        throw new BloomwinnowVideoError(
          `bloomwinnow refused the ask: ${plumbing}`,
          undefined,
          { reason: plumbing },
        );
      }
      throw new GeminiError(
        `bloomwinnow refused the ask: ${job.reason ?? 'no reason given'}`,
        isHeldReason(job.reason) ? 'quota' : 'internal',
      );
    }
    if (!job.finished) {
      if (!job.videoId) throw new GeminiError('bloomwinnow gave no job to poll', 'internal');
      return { pending: job.videoId };
    }
    if (!job.answer) {
      throw new GeminiError(
        `the gateway returned no output (${job.error ?? job.status})`,
        'invalid_output',
      );
    }

    // Both ratios, ours first. See `inputTokenRatio` for why theirs cannot replace it.
    logger.info('analysis chunk through bloomwinnow', {
      videoId,
      chunkIndex,
      costUsd: job.costUsd,
      overCap: job.overCap,
      basis: job.measured?.basis,
      inputTokenRatio: inputTokenRatio(job),
      gatewayRatio: job.ratio,
    });

    const validated = AnalysisResult.safeParse(JSON.parse(job.answer));
    if (!validated.success) {
      throw new GeminiError(
        `output did not match the analysis schema: ${validated.error.issues
          .slice(0, 5)
          .map((i) => `${i.path.join('.')}: ${i.message}`)
          .join('; ')}`,
        'invalid_output',
      );
    }
    return {
      result: validated.data,
      inputTokens: job.usage?.inputTokens ?? 0,
      outputTokens: job.usage?.outputTokens ?? 0,
      totalTokens: job.usage?.totalTokens ?? 0,
    };
  }

  estimateCostUsd(durationSeconds: number): number {
    return estimateGeminiUsd(durationSeconds);
  }
}

export interface Chunk {
  startSeconds: number;
  endSeconds: number;
}

export interface ChunkPlan {
  chunks: Chunk[];
  /** What countTokens measured for the whole video. */
  measured: number;
  /** What the duration-based estimator predicted, for comparison. */
  estimated: number;
}

/**
 * What a request asks the model to look at: which slice, and how densely sampled.
 *
 * **One definition, two spellings, and the mapping below is what keeps them in step.** The
 * two calls a run makes reach the same model through different surfaces — `countTokens` is
 * the `generateContent` shape, which calls this `videoMetadata` and spells the offsets in
 * camelCase; `interactions.create` is the Interactions shape, which calls it
 * `processing: { type: 'static' }` and spells them in snake_case. Nothing about the two
 * spellings is a difference in meaning.
 *
 * It mattered that they be derived rather than written twice. They were written twice, and
 * the second one quietly omitted `fps`: for three months every `slides` and `still` video
 * was **measured** at 0.2 frames a second and **billed** at 1, because the renderer for the
 * analysis destructured the two offsets by name and never the frame rate. Nothing failed —
 * the reports were correct and slightly dearer than the numbers beside them said.
 */
interface ClipSpec {
  startOffset?: string;
  endOffset?: string;
  fps?: number;
}

/** The Interactions static block, as the API spells it. */
interface StaticBlock {
  type: 'static';
  start_offset?: string;
  end_offset?: string;
  fps?: number;
}

/**
 * Every field of a `ClipSpec`, and what the Interactions static block calls it.
 *
 * The mapped type is the point. `[K in keyof ClipSpec]-?` makes every spec field
 * **required** here, so adding one to `ClipSpec` without giving its spelling does not
 * compile; and the value type is `keyof` the block, so a typo does not either. That is the
 * guard the old code lacked — it dropped a field by not mentioning it, and not mentioning
 * something is the one mistake a type checker cannot otherwise see.
 */
const STATIC_PROCESSING_KEYS: { [K in keyof ClipSpec]-?: keyof Omit<StaticBlock, 'type'> } = {
  startOffset: 'start_offset',
  endOffset: 'end_offset',
  fps: 'fps',
};

/** The single source. `null` when the request has nothing to say about either. */
function clipSpec(options: AnalyzeChunkOptions): ClipSpec | null {
  const hasOffsets =
    options.startOffsetSeconds !== undefined || options.endOffsetSeconds !== undefined;
  if (!hasOffsets && (options.fps === undefined || options.fps === null)) {
    return null;
  }
  return {
    ...(options.startOffsetSeconds !== undefined
      ? { startOffset: `${options.startOffsetSeconds}s` }
      : {}),
    ...(options.endOffsetSeconds !== undefined
      ? { endOffset: `${options.endOffsetSeconds}s` }
      : {}),
    ...(options.fps !== undefined && options.fps !== null ? { fps: options.fps } : {}),
  };
}

/**
 * The `generateContent` rendering, for `countTokens`.
 *
 * The identity, because `ClipSpec` is already that shape — kept as a named function anyway
 * so the two call sites read alike and neither looks like the privileged one.
 */
function videoMetadata(options: AnalyzeChunkOptions): ClipSpec | null {
  return clipSpec(options);
}

/**
 * The Interactions rendering.
 *
 * Built by walking `STATIC_PROCESSING_KEYS` rather than naming fields, so it carries whatever
 * the spec holds. `fps` is accepted here by the API — `StaticMediaProcessing` in
 * `@google/genai` declares `fps?: number`, "video frame-rate sampling density", and the
 * Interactions docs give `processing: { type: 'static', fps: 0.5 }` with a range of (0, 24].
 */
function staticProcessing(options: AnalyzeChunkOptions): { processing?: StaticBlock } {
  const spec = clipSpec(options);
  if (!spec) return {};
  const processing: StaticBlock = { type: 'static' };
  for (const field of Object.keys(STATIC_PROCESSING_KEYS) as (keyof ClipSpec)[]) {
    const value = spec[field];
    if (value === undefined) continue;
    // The one cast, and it is narrow: the key comes from the mapped type above and the value
    // from the spec field it maps, so the pair is checked — only the dynamic lookup is not.
    (processing as unknown as Record<string, string | number>)[
      STATIC_PROCESSING_KEYS[field]
    ] = value;
  }
  return { processing };
}

/**
 * The JSON Schema the model is held to. Derived from the same zod schema the renderer and
 * the worker validate against, so there is exactly one definition of what a report contains.
 */
const ANALYSIS_JSON_SCHEMA = analysisJsonSchema();

/** Messages Gemini uses when it will not ingest a URL. Matched loosely and on purpose. */
const REFUSAL_SIGNALS = [
  'not supported',
  'unsupported',
  'private',
  'unlisted',
  'not available',
  'unavailable',
  'age-restricted',
  'age restricted',
  'region',
  'forbidden',
  'cannot access',
  'could not be fetched',
  'invalid youtube',
  'video is not',
];

/**
 * Phrases that mean Gemini's safety filter declined the subject matter.
 *
 * Matched on the two strings Google actually returned, quoted from the runs on 2026-10-09:
 *
 *   `400 Input blocked: This request was blocked by Gemini's filters. They can occasionally
 *    trigger by mistake on safe coding, security, or biology-related queries. Please try
 *    rephrasing your prompt.`
 *
 * `input blocked` is the specific, stable part — it is the API's own label for this condition
 * and appears at the start of the message. `blocked by` is kept as the looser second signal
 * for the same condition phrased differently, and both are narrow enough not to collide with
 * the refusal signals below: none of the fetch refusals use the word "blocked", and the live
 * messages confirm it — these three were classified `unsupported_media`, which is what a 400
 * matching no signal falls through to.
 */
const PROHIBITED_CONTENT_SIGNALS = ['input blocked', 'blocked by gemini', 'safety filter'];

/**
 * Phrases that mean the recitation (copyright) filter declined the output.
 *
 * From the third run, verbatim: `400 Request blocked due to copyright/recitation content.
 * Please modify your input and retry.` The distinguishing word is `recitation`, which is
 * Google's term for it and appears nowhere else in these messages; `copyright` is the second
 * signal because the same filter is described either way in Google's own documentation.
 */
const RECITATION_SIGNALS = ['recitation', 'copyright'];

/** Which filter, when one of them fired. Null when neither did. */
export function contentBlockReason(message: string): ContentBlockReason | null {
  const lower = message.toLowerCase();
  /**
   * Recitation first, and the order is defensive rather than load-bearing today.
   *
   * The two messages Google currently returns match one set each — the recitation one does
   * not contain `input blocked` or `blocked by gemini` — so on today's strings either order
   * gives the same answers. A mutation that swapped them survived the whole suite, which is
   * how this comment came to say what it actually does instead of what it looked like.
   *
   * It stays this way round because recitation is the more specific claim and the one with
   * an actionable remedy: a message naming both should take the distinctiveness retry, not
   * the subject-matter reading that has nothing to try. `test('a message naming both ...')`
   * pins that, so the order is now covered by something.
   */
  if (RECITATION_SIGNALS.some((signal) => lower.includes(signal))) return 'recitation';
  if (PROHIBITED_CONTENT_SIGNALS.some((signal) => lower.includes(signal))) {
    return 'prohibited_content';
  }
  return null;
}

/**
 * Turn whatever the SDK threw into something the run document can record and the UI can act
 * on. The distinction that earns its keep is `refused_url` — it is the failure that offers
 * Arm B instead of a retry button.
 */
export function classify(error: unknown): GeminiError {
  if (error instanceof GeminiError) return error;

  const message = error instanceof Error ? error.message : String(error);
  const status = statusOf(error);
  const lower = message.toLowerCase();

  if (status === 429 || lower.includes('resource_exhausted') || lower.includes('quota')) {
    return new GeminiError(message, 'quota', retryAfterOf(error) ?? 60 * 15, error);
  }
  if (status !== undefined && status >= 500) {
    return new GeminiError(message, 'transport', undefined, error);
  }
  if (status === 400 || status === 403 || status === 404) {
    /**
     * Content blocks are tested *before* the refusal signals, and the order is the point.
     *
     * A refusal routes the run to `needs_file`, where the local worker downloads the video
     * and hands Gemini the bytes. That is the right answer when the model could not reach
     * the video and the wrong answer when it reached it and declined — the file path would
     * spend a download and a second request to be refused again by the same filter. If a
     * future message ever satisfies both sets of signals, the content block has to win.
     */
    if (contentBlockReason(message)) {
      return new GeminiError(message, 'content_blocked', undefined, error);
    }
    if (REFUSAL_SIGNALS.some((signal) => lower.includes(signal))) {
      return new GeminiError(message, 'refused_url', undefined, error);
    }
    return new GeminiError(message, 'unsupported_media', undefined, error);
  }
  if (lower.includes('fetch failed') || lower.includes('etimedout') || lower.includes('socket')) {
    return new GeminiError(message, 'transport', undefined, error);
  }
  return new GeminiError(message, 'internal', undefined, error);
}

function statusOf(error: unknown): number | undefined {
  if (!error || typeof error !== 'object') return undefined;
  const record = error as Record<string, unknown>;
  for (const key of ['status', 'code', 'statusCode']) {
    const value = record[key];
    if (typeof value === 'number' && value >= 100 && value < 600) return value;
  }
  // The SDK stringifies the upstream body into the message for API errors.
  const message = typeof record.message === 'string' ? record.message : '';
  const match = /\b(4\d{2}|5\d{2})\b/.exec(message);
  return match ? Number(match[1]) : undefined;
}

function retryAfterOf(error: unknown): number | undefined {
  if (!error || typeof error !== 'object') return undefined;
  const message = typeof (error as { message?: unknown }).message === 'string'
    ? (error as { message: string }).message
    : '';
  const match = /retry(?:.{0,10})?after[^0-9]{0,10}(\d+)/i.exec(message);
  return match ? Number(match[1]) : undefined;
}
