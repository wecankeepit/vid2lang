import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { watchUrl, eyesModelRates } from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { BLOOMWINNOW_KEY, GEMINI_API_KEY } from '../lib/secrets.js';
import { scrubGatewayIds } from '../lib/bloomwinnowVideo.js';
import {
  analyzeEyes,
  EYES_MODEL,
  type EyesAnalyzeResult,
  type EyesProcessing,
} from '../lib/geminiEyes.js';

/**
 * Run the eyes arm over a window and hand the result straight back.
 *
 * **This is a preview, not a report.** Nothing is written to Firestore or Storage: no video
 * document, no run, no task, no `latest.md`. That is deliberate. The prompt's quality is the
 * only thing worth testing on day one, and every one of those writes would have to be
 * designed, deployed and then cleaned up before the first useful answer came back.
 *
 * When the output is agreed, `analyzeEyes` becomes the engine behind a report arm unchanged —
 * this callable is the thin part, and the thin part is the part that gets thrown away.
 *
 * Cost: the preview is not free. Agentic runs bill tool-use tokens, which for a five-minute
 * window measured 176 k against a static 21 k. `estimatedCostUsd` here is an **upper bound**:
 * cached tokens bill below the input rate and are not discounted, because the exact cache
 * rate is not documented for this endpoint and a number that is quietly too low is worse
 * than one that is visibly conservative.
 */

/** A window long enough to be a real test and short enough to answer synchronously. */
const MAX_WINDOW_SECONDS = 600;

/**
 * Models measured for this task. A free-text model field would let a typo spend money on a
 * model nobody compared, and the comparison is the reason the default is what it is.
 */
const ALLOWED_MODELS = new Set([
  EYES_MODEL,
  'gemini-4-carbon',
  'gemini-4-hydrogen',
  'gemini-3.8-flash',
]);

export interface PreviewEyesRequest {
  videoId: string;
  /** The video's real duration, from `expandUrl`. Required to validate the window. */
  durationSeconds: number;
  startSeconds?: number;
  endSeconds?: number;
  mode?: EyesProcessing;
  model?: string;
}

export interface PreviewEyesResponse extends EyesAnalyzeResult {
  videoId: string;
  startSeconds: number;
  endSeconds: number;
  /** Upper bound; see the note above. */
  estimatedCostUsd: number;
  /** The token rates the estimate used, so the page can show what it assumed. */
  rates: { inputPerMillion: number; outputPerMillion: number };
}

export const previewEyes = onCall<PreviewEyesRequest, Promise<PreviewEyesResponse>>(
  { ...CALLABLE_OPTIONS, secrets: [GEMINI_API_KEY, BLOOMWINNOW_KEY], timeoutSeconds: 900, memory: '1GiB' },
  async (request) => {
    await requireOwnerAccount(request);

    const videoId = request.data?.videoId?.trim();
    if (!videoId || !/^[A-Za-z0-9_-]{11}$/.test(videoId)) {
      throw new HttpsError('invalid-argument', 'a YouTube video id is required');
    }

    const duration = Math.floor(Number(request.data?.durationSeconds));
    if (!Number.isFinite(duration) || duration < 2) {
      throw new HttpsError('invalid-argument', 'durationSeconds must be the real duration');
    }

    const startSeconds = Math.max(0, Math.floor(Number(request.data?.startSeconds ?? 0)));
    const endSeconds = Math.min(duration, Math.floor(Number(request.data?.endSeconds ?? duration)));
    if (endSeconds - startSeconds < 2) {
      throw new HttpsError('invalid-argument', 'the window must be at least two seconds');
    }
    if (endSeconds - startSeconds > MAX_WINDOW_SECONDS) {
      throw new HttpsError(
        'invalid-argument',
        `a preview window is capped at ${MAX_WINDOW_SECONDS} seconds; use a report run for more`,
      );
    }

    const mode: EyesProcessing = request.data?.mode === 'static' ? 'static' : 'agentic';
    const model = request.data?.model?.trim() || EYES_MODEL;
    if (!ALLOWED_MODELS.has(model)) {
      throw new HttpsError('invalid-argument', `model must be one of ${[...ALLOWED_MODELS].join(', ')}`);
    }

    try {
      const result = await analyzeEyes(GEMINI_API_KEY.value(), {
        uri: watchUrl(videoId),
        startSeconds,
        endSeconds,
        mode,
        model,
      });

      // Tool use and thought tokens are where an agentic run's cost actually lands; an
      // estimate from `input_tokens` alone is off by an order of magnitude. Neon is also
      // four times the analysis model's rate, so the estimate comes from the per-model
      // table rather than from `GEMINI` — the first version of this used 3.8 Flash's rates
      // for a Neon run and under-reported by 4x while calling itself an upper bound.
      const rates = eyesModelRates(model);
      if (!rates) {
        throw new HttpsError('internal', `no published rates for ${model}`);
      }
      const inputTokens = result.usage.input_tokens + result.usage.tool_use_tokens;
      const outputTokens = result.usage.output_tokens + result.usage.thought_tokens;
      const estimatedCostUsd =
        (inputTokens * rates.inputPerMillion + outputTokens * rates.outputPerMillion) / 1_000_000;

      logger.info('eyes preview', {
        videoId,
        mode,
        model,
        window: [startSeconds, endSeconds],
        shots: result.shots.length,
        complete: result.coverage.complete,
        tokens: result.usage.total_tokens,
        elapsedMs: result.elapsedMs,
      });

      return {
        ...result,
        videoId,
        startSeconds,
        endSeconds,
        estimatedCostUsd: Math.round(estimatedCostUsd * 1000) / 1000,
        rates,
      };
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      // The log keeps the gateway's own words; the browser gets them without bloomwinnow's
      // internal account id, which is an identifier inside somebody else's system and means
      // nothing to the person reading the preview.
      logger.error('eyes preview failed', { videoId, mode, model, message });
      throw new HttpsError('internal', scrubGatewayIds(message).slice(0, 500));
    }
  },
);
