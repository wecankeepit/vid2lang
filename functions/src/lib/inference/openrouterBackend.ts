import { logger } from 'firebase-functions';
import { monthKey, type InferenceFailureReason, type InferenceLevel } from '@vid2lang/shared';
import { db } from '../firebase.js';
import { readConnectionSecret } from '../connectionKeys.js';
import { recordUserSpend, userBudgetVerdict } from '../userBudget.js';
import type { TextAnswer, TextAsk } from '../bloomwinnow.js';
import type { VideoJob, VideoMeasurement, VideoSpec } from '../bloomwinnowVideo.js';
import { lookupModel, type ModelModality, type OpenRouterModel } from './openrouterModels.js';
import type { InferenceBackend, RouterContext } from './router.js';

/**
 * The OpenRouter backend: the user's own account, as the last paid backup in bucket iii and
 * the only answerer in bucket i. **Built, and inert**: the model table is empty, so every call
 * stops at `no_model` before it touches a key, the network or a ledger.
 *
 * Every ask, in this order, and nothing is skipped:
 *  1. a model for the modality and level, or `no_model`;
 *  2. a price for the ask, from that model's rates and the ask's size, before anything is sent;
 *  3. the user's own monthly cap (`userBudgetVerdict`) and, for video, the ask's `capUsd`;
 *  4. a refusal if this request id was already paid for, so a retried function cannot pay twice;
 *  5. the key, decrypted for this ask alone;
 *  6. the call; the cost it reports; one ledger document (`users/{uid}/spend/{requestId}`).
 *
 * Results use the clients' own shapes (`TextAnswer`, `VideoJob`) so a call site that asks
 * through the router reads the same fields whichever backend answered. A cap that stops an
 * ask is `held` for text and a `refused` job with `reason: 'month_cap'` for video, which is
 * what `isHeldReason` already turns into "retry on a clock". Nothing is logged but ids, a
 * model and a cost: never a prompt, a key or an answer.
 */

const CHAT = 'https://openrouter.ai/api/v1/chat/completions';
const DEFAULT_MAX_OUTPUT_TOKENS = 8192;
/** Four characters to a token is the usual rough rate for text, used only to price before asking. */
const CHARS_PER_TOKEN = 4;

/** An ask that could not be made, with the reason in the router's own vocabulary. */
export class InferenceError extends Error {
  constructor(
    readonly reason: InferenceFailureReason | 'refused',
    message: string,
  ) {
    super(message);
    this.name = 'InferenceError';
  }
}

function priceUsd(model: OpenRouterModel, inputTokens: number, outputTokens: number): number {
  return (inputTokens * model.inputUsdPerMTok + outputTokens * model.outputUsdPerMTok) / 1e6;
}

function nextMonth(now: Date): string {
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1)).toISOString();
}

function userOf(context: RouterContext | undefined): string {
  const uid = context?.uid;
  if (!uid) throw new InferenceError('no_backend', 'an OpenRouter ask needs to know whose account pays for it');
  return uid;
}

function modelOf(modality: ModelModality, context: RouterContext | undefined): OpenRouterModel {
  const level: InferenceLevel = context?.level ?? 'standard';
  const model = lookupModel(modality, level);
  if (!model) {
    throw new InferenceError('no_model', `no OpenRouter model is set for ${modality} at level ${level} yet`);
  }
  return model;
}

interface ChatResult {
  content: string;
  costUsd: number | null;
  generationId: string | null;
  usage: Record<string, unknown> | null;
  finishReason: string | null;
}

async function chat(key: string, body: Record<string, unknown>): Promise<ChatResult> {
  let response: Response;
  try {
    response = await fetch(CHAT, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${key}`,
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://your-project-id.web.app',
        'X-Title': 'vid2lang',
      },
      body: JSON.stringify(body),
    });
  } catch {
    throw new InferenceError('unavailable', 'OpenRouter could not be reached');
  }
  const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const message = String((payload.error as { message?: unknown } | undefined)?.message ?? '').slice(0, 200);
    if (response.status === 401 || response.status === 403) {
      throw new InferenceError('other', 'OpenRouter rejected the connected key; reconnect it in settings');
    }
    if (response.status === 402) {
      throw new InferenceError('other', 'the OpenRouter account is out of credit');
    }
    if (response.status === 429 || response.status >= 500) {
      throw new InferenceError('unavailable', `OpenRouter answered ${response.status}`);
    }
    throw new InferenceError('bad_input', `OpenRouter answered ${response.status}: ${message}`);
  }
  const choice = (payload.choices as { message?: { content?: unknown }; finish_reason?: unknown }[] | undefined)?.[0];
  const usage = (payload.usage as Record<string, unknown> | undefined) ?? null;
  const cost = usage?.cost;
  return {
    content: typeof choice?.message?.content === 'string' ? choice.message.content : '',
    costUsd: typeof cost === 'number' && Number.isFinite(cost) && cost >= 0 ? cost : null,
    generationId: typeof payload.id === 'string' ? payload.id : null,
    usage,
    finishReason: typeof choice?.finish_reason === 'string' ? choice.finish_reason : null,
  };
}

/** Steps 3 to 6, shared by text and video. */
async function paid(
  uid: string,
  requestId: string,
  model: OpenRouterModel,
  kind: 'text' | 'video',
  estimateUsd: number,
  extraCapUsd: number | undefined,
  body: Record<string, unknown>,
): Promise<{ result: ChatResult; costUsd: number } | { stopped: 'month_cap' | 'over_cap'; detail: string }> {
  if (extraCapUsd !== undefined && estimateUsd > extraCapUsd) {
    return { stopped: 'over_cap', detail: `estimated at $${estimateUsd.toFixed(2)}, over this ask's cap of $${extraCapUsd.toFixed(2)}` };
  }
  const verdict = await userBudgetVerdict(uid, estimateUsd);
  if (!verdict.allowed) return { stopped: 'month_cap', detail: verdict.reason ?? 'over the monthly cap' };

  if ((await db.doc(`users/${uid}/spend/${requestId}`).get()).exists) {
    throw new InferenceError('other', 'this request was already paid for on OpenRouter and its answer was not kept');
  }
  const key = await readConnectionSecret(uid, 'openrouter');
  if (!key) throw new InferenceError('no_backend', 'no OpenRouter key is connected');

  const result = await chat(key, body);
  const costUsd = result.costUsd ?? estimateUsd;
  await recordUserSpend(uid, {
    requestId,
    model: model.id,
    costUsd,
    costComplete: result.costUsd !== null,
    estimateUsd,
    generationId: result.generationId,
    taskId: null,
    runId: null,
    kind,
    via: 'functions',
  });
  logger.info('openrouter ask', { uid, kind, model: model.id, costUsd, month: monthKey(new Date()) });
  return { result, costUsd };
}

async function askText(ask: TextAsk, context: RouterContext | undefined): Promise<TextAnswer> {
  const model = modelOf('text', context);
  const uid = userOf(context);
  const maxTokens = DEFAULT_MAX_OUTPUT_TOKENS;
  const estimate = priceUsd(model, Math.ceil(ask.prompt.length / CHARS_PER_TOKEN), maxTokens);
  const outcome = await paid(uid, ask.requestId, model, 'text', estimate, undefined, {
    model: model.id,
    messages: [{ role: 'user', content: ask.prompt }],
    max_tokens: maxTokens,
    ...(ask.outputSchema
      ? { response_format: { type: 'json_schema', json_schema: { name: 'answer', strict: false, schema: ask.outputSchema } } }
      : {}),
  });
  if ('stopped' in outcome) {
    return { answer: null, held: { askId: '', reason: outcome.stopped, until: nextMonth(new Date()) } };
  }
  const { result } = outcome;
  if (result.finishReason === 'content_filter') {
    throw new InferenceError('refused', 'OpenRouter reported the answer was filtered');
  }
  return {
    answer: result.content || null,
    model: `openrouter:${model.id}`,
    runId: result.generationId ?? undefined,
    usage: result.usage ?? undefined,
  };
}

function videoSeconds(spec: VideoSpec): number {
  if (spec.startSeconds == null || spec.endSeconds == null || !(spec.endSeconds > spec.startSeconds)) {
    throw new InferenceError('bad_input', 'a window is needed to price a video ask on OpenRouter');
  }
  return spec.endSeconds - spec.startSeconds;
}

function videoEstimate(model: OpenRouterModel, spec: VideoSpec): VideoMeasurement {
  if (model.videoTokensPerSecond === undefined) {
    throw new InferenceError('no_model', `no video token rate is recorded for ${model.id}`);
  }
  const tokens = Math.ceil(videoSeconds(spec) * model.videoTokensPerSecond) + Math.ceil(spec.prompt.length / CHARS_PER_TOKEN);
  const maxOutputTokens = spec.maxOutputTokens ?? DEFAULT_MAX_OUTPUT_TOKENS;
  return {
    tokens,
    estimatedCostUsd: priceUsd(model, tokens, maxOutputTokens),
    basis: 'static',
    maxOutputTokens,
  };
}

async function askVideo(spec: VideoSpec, context: RouterContext | undefined): Promise<VideoJob> {
  const model = modelOf('video', context);
  const uid = userOf(context);
  const measured = videoEstimate(model, spec);
  const window =
    spec.startSeconds != null && spec.endSeconds != null
      ? `\n\nOnly the part of the video from ${spec.startSeconds} s to ${spec.endSeconds} s is in question; times in the answer are seconds from the start of the video.`
      : '';
  const outcome = await paid(uid, spec.requestId, model, 'video', measured.estimatedCostUsd, spec.capUsd, {
    model: model.id,
    messages: [
      {
        role: 'user',
        content: [
          { type: 'text', text: `${spec.prompt}${window}` },
          { type: 'video_url', video_url: { url: spec.url } },
        ],
      },
    ],
    max_tokens: measured.maxOutputTokens,
    ...(spec.outputSchema
      ? { response_format: { type: 'json_schema', json_schema: { name: 'answer', strict: false, schema: spec.outputSchema } } }
      : {}),
  });
  if ('stopped' in outcome) {
    return { status: 'refused', finished: false, reason: outcome.stopped, error: outcome.detail.slice(0, 300), measured };
  }
  const { result, costUsd } = outcome;
  const usage = result.usage ?? {};
  return {
    status: 'done',
    finished: true,
    answer: result.content,
    usage: {
      inputTokens: typeof usage.prompt_tokens === 'number' ? usage.prompt_tokens : undefined,
      outputTokens: typeof usage.completion_tokens === 'number' ? usage.completion_tokens : undefined,
      totalTokens: typeof usage.total_tokens === 'number' ? usage.total_tokens : undefined,
    },
    costUsd,
    measured,
  };
}

export const openrouterBackend: InferenceBackend = {
  name: 'openrouter',
  askTextAndWait: (ask, _deadlineMs, context) => askText(ask, context),
  askVideo: (spec, _waitSeconds, context) => askVideo(spec, context),
  // An OpenRouter video ask answers in the same call, so there is never a job to read later.
  readVideoJob: async () => {
    throw new InferenceError('bad_input', 'OpenRouter jobs finish in the call that makes them; there is nothing to read');
  },
  measureVideo: async (spec, context) => videoEstimate(modelOf('video', context), spec),
};
