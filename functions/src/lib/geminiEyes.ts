import { GoogleGenAI } from '@google/genai';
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
