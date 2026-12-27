import type {
  AnsweredBy,
  InferenceAnswer,
  InferenceFailureReason,
  InferenceUsage,
} from '@vid2lang/shared';
import type { TextAnswer } from '../bloomwinnow.js';
import type { VideoJob } from '../bloomwinnowVideo.js';

/**
 * The generic view of a backend's result: the `InferenceAnswer` of `packages/shared/src/router.ts`.
 *
 * Nothing in stage 1 consumes these — the call sites read the clients' own types — so this
 * is the mapping stated once and tested, ready for the callers that will want one shape for
 * every backend. The rules it holds to are bloomwinnow's:
 *
 *  - **`refused` is a content refusal and nothing else.** A spend ceiling, a missing key, a
 *    held ask and a daily run limit are `failed`, each with its own reason. Mapping
 *    `over_cap` to `refused` would be the one mistake that sends a budget stop to nobody's
 *    attention as though it were a verdict on the content.
 *  - **Cost is on every outcome.** A failed answer still carries the `costUsd` the job
 *    reported.
 *  - **Nothing is invented.** A field the backend did not report is `null`, not a default
 *    that looks like a measurement.
 */

const BACKEND = 'bloomwinnow' as const;

function failed(
  reason: InferenceFailureReason,
  detail: string | undefined,
  extra: Partial<InferenceAnswer> = {},
): InferenceAnswer {
  return {
    status: 'failed',
    reason,
    ...(detail ? { detail: detail.slice(0, 300) } : {}),
    backend: BACKEND,
    answer: null,
    answeredBy: null,
    costUsd: 0,
    costComplete: true,
    overCap: false,
    passedOver: [],
    ...extra,
  };
}

/** A text ask is a subscription seat's, at no per-ask cost. The model label is the gateway's own. */
export function answerFromText(answer: TextAnswer): InferenceAnswer {
  if (answer.ceiling) {
    return failed('key_daily_cap', answer.ceiling.message);
  }
  if (answer.unavailable) {
    // Every plan with a seat was out. That is the general ask's `order_exhausted`: none could
    // serve. It carries no `passedOver`, so nothing in it reads as a refusal.
    return failed('order_exhausted', answer.unavailable.reason);
  }
  if (answer.held) {
    return failed('held', answer.held.reason);
  }
  if (answer.pending) {
    // Our own wait ran out; bloomwinnow has not said the ask failed, and may still answer it.
    // So this is not a `timeout` (bloomwinnow's word for a run that ended without finishing),
    // and it must never be taken for a reason to ask somewhere else and pay twice.
    return failed('other', 'the ask was still running when the wait ended');
  }
  if (answer.answer === null) {
    return failed('other', 'the ask finished with no answer');
  }
  const answeredBy: AnsweredBy = {
    tier: 'sub',
    plan: null,
    surface: null,
    channel: null,
    model: answer.model ?? null,
    way: null,
    fps: null,
    costUsd: 0,
    usage: null,
    costComplete: true,
  };
  return {
    status: 'done',
    backend: BACKEND,
    answer: answer.answer,
    answeredBy,
    costUsd: 0,
    costComplete: true,
    overCap: false,
    passedOver: [],
    ...(answer.schemaOk !== undefined ? { schemaOk: answer.schemaOk } : {}),
  };
}

/** Failure reasons a video job's own `reason` maps onto. Anything unrecognised is `other`. */
const VIDEO_FAILURE: Record<string, InferenceFailureReason> = {
  over_cap: 'over_cap',
  month_cap: 'month_cap',
  over_cap_stopped: 'over_cap_stopped',
  key_daily_cap: 'key_daily_cap',
  bad_file: 'bad_input',
  unknown_length: 'bad_input',
  unknown_price: 'other',
  no_key: 'other',
  key_unusable: 'other',
  deadline: 'timeout',
  timeout: 'timeout',
};

function usageFrom(job: VideoJob): InferenceUsage | null {
  if (!job.usage) return null;
  const { inputTokens, outputTokens, thoughtTokens, toolUseTokens, cachedTokens, totalTokens } =
    job.usage;
  return {
    ...(inputTokens !== undefined ? { inputTokens } : {}),
    ...(outputTokens !== undefined ? { outputTokens } : {}),
    ...(thoughtTokens !== undefined ? { thoughtTokens } : {}),
    ...(toolUseTokens !== undefined ? { toolUseTokens } : {}),
    ...(cachedTokens !== undefined ? { cachedTokens } : {}),
    ...(totalTokens !== undefined ? { totalTokens } : {}),
  };
}

/** A video job. `fps` is what the caller sent: the job does not report the rate it was billed at. */
export function answerFromVideo(job: VideoJob, sent: { fps?: number | null } = {}): InferenceAnswer {
  const costUsd = typeof job.costUsd === 'number' && job.costUsd > 0 ? job.costUsd : 0;
  const overCap = job.overCap === true;
  const cost = { costUsd, costComplete: true, overCap };

  if (job.ceiling) {
    return failed('key_daily_cap', job.ceiling.message, cost);
  }
  // A content refusal is the only thing `refused` ever means.
  if (job.refusal) {
    return {
      status: 'refused',
      reason: 'content',
      ...(job.refusal.detail ? { detail: job.refusal.detail } : {}),
      backend: BACKEND,
      answer: null,
      answeredBy: null,
      ...cost,
      passedOver: [],
    };
  }
  if (job.finished && typeof job.answer === 'string' && job.status !== 'failed') {
    const paid = costUsd > 0 || job.payment !== undefined;
    return {
      status: 'done',
      backend: BACKEND,
      answer: job.answer,
      answeredBy: {
        tier: paid ? 'paid' : 'sub',
        plan: job.payment?.from ? 'google' : null,
        surface: null,
        channel: null,
        model: null,
        way: null,
        fps: sent.fps ?? null,
        costUsd,
        usage: usageFrom(job),
        costComplete: true,
      },
      ...cost,
      passedOver: [],
      ...(job.schemaOk !== undefined ? { schemaOk: job.schemaOk } : {}),
    };
  }
  if (!job.finished) {
    // As for text: still running is not failed, and is never a reason to ask elsewhere.
    return failed('other', 'the job was still running when the wait ended', cost);
  }
  const reason = VIDEO_FAILURE[job.reason ?? ''] ?? 'other';
  return failed(reason, job.error ?? job.reason, cost);
}
