import { logger } from 'firebase-functions/v2';
import { db } from './firebase.js';
import { bloomwinnowKey, nextUtcMidnight } from './bloomwinnow.js';

/**
 * The client for bloomwinnow's video asks (§15.20, `docs/BLOOMWINNOW-VIDEO.md` at `a3bb538`).
 *
 * Separate from `bloomwinnow.ts` because the two surfaces behave differently in the way that
 * matters most: a text ask is free and rationed by runs a day, while a video ask spends real
 * money on Google's own API and is rationed by a per-ask cap and a monthly one. Sharing a
 * module would invite sharing a code path, and the spend rules are exactly what must not be
 * shared by accident.
 *
 * The key and the switch come from `bloomwinnow.ts`; the switch document is the same one, so
 * text and video are turned on independently but read from one place.
 */

const BASE_URL = 'https://bloomwinnow.web.app/v1';
const MAX_WAIT_SECONDS = 45;

/**
 * How long a caller may keep polling one job before calling it broken.
 *
 * §15.20 puts a video job's own limit at 45 minutes, so this is that plus a five-minute margin
 * for the measure and whatever queue sits in front of it. A loop without a deadline is a bug on
 * its own terms: the eyes loops had none, and in the worker — which has no platform timeout to
 * save it — a job that never reported itself finished would have been polled indefinitely, with
 * a heartbeat keeping the task alive so `release_stale` never reclaimed it.
 */
export const POLL_DEADLINE_MS = 50 * 60 * 1000;
const SWITCH_CACHE_MS = 60_000;

/** The per-ask ceiling the contract enforces. Ours must never ask for more. */
export const MAX_CAP_USD = 15;

/**
 * Every basis the measurement may come back with.
 *
 * The totality guard below is the point: `a3bb538` renamed `static-upper-bound` to `static`
 * and added `agentic-calibrated`, so this list has already changed once. A basis added later
 * means the estimate's meaning changed, which is not something to absorb silently.
 */
export const VIDEO_BASES = ['static', 'agentic-calibrated', 'count'] as const;
export type Basis = (typeof VIDEO_BASES)[number];

/** Fails `tsc` if `VIDEO_BASES` and `Basis` ever drift apart. */
const BASIS_TOTALITY: { [K in Basis]: true } = {
  static: true,
  'agentic-calibrated': true,
  count: true,
};

export type RefusalKind = 'prohibited' | 'recitation' | 'safety' | 'blocked' | 'other';

/** bloomwinnow's own refusals: it decided, and nothing was sent to Google. */
export type RefusedReason =
  | 'over_cap'
  | 'month_cap'
  | 'unknown_price'
  | 'no_key'
  | 'key_unusable'
  | 'bad_file'
  | 'unknown_length';

export class BloomwinnowVideoError extends Error {
  readonly status: number | undefined;
  readonly code: string | undefined;
  /** A refused job's `reason`, when this was raised from one rather than from a status. */
  readonly reason: string | undefined;
  constructor(
    message: string,
    status?: number,
    options: { code?: string; reason?: string } = {},
  ) {
    super(message);
    this.name = 'BloomwinnowVideoError';
    this.status = status;
    this.code = options.code;
    this.reason = options.reason;
  }
}

/**
 * Reasons that mean the gateway cannot pay Google on our behalf — plumbing, not content.
 *
 * `over_cap` and `month_cap` are deliberately absent: those are spend ceilings, the work is
 * held and retried, and falling back would spend money the cap just declined. `unknown_price`
 * and `bad_file` are absent too — the first is the gateway refusing to guess at a price and
 * the second is about our file, neither of which the direct path would do better with.
 */
export const PLUMBING_REASONS = ['no_key', 'key_unusable'] as const;

/** The code bloomwinnow returns at request time when it cannot open its Google key. */
export const PLUMBING_CODE = 'failed-precondition';

export type GatewayFallbackReason = typeof PLUMBING_CODE | (typeof PLUMBING_REASONS)[number];

/**
 * Why this run should fall back to the direct Gemini path, or null to let the error stand.
 *
 * **Keyed on `code` and `status`, never on the message**, and deliberately narrow: a 400 with
 * any other code, or any other status, is not plumbing and must keep failing as it does. The
 * one assumption is that `failed-precondition` is always about the key rather than the video;
 * if that ever stops being true the fix is to narrow this, not to widen the catch around it.
 */
export function gatewayFallbackReason(error: unknown): GatewayFallbackReason | null {
  if (!(error instanceof BloomwinnowVideoError)) return null;
  if (error.code === PLUMBING_CODE && error.status === 400) return PLUMBING_CODE;
  return plumbingReason(error.reason);
}

/** The same question asked of a refused job's `reason`. */
export function plumbingReason(reason: string | undefined): GatewayFallbackReason | null {
  return (PLUMBING_REASONS as readonly string[]).includes(reason ?? '')
    ? (reason as GatewayFallbackReason)
    : null;
}

/**
 * bloomwinnow's own account ids, out of anything we store or show.
 *
 * `google-0a1b2c3d` is an identifier inside somebody else's system. It has no meaning to a
 * reader of ours, and it reached a run document's `error` field and a browser error before
 * this existed. The raw message still goes to Cloud Logging, which is where a diagnosis
 * belongs; Firestore and the UI get the sentence without the id.
 *
 * Since bloomwinnow `2c32e46` their messages name the provider rather than the account entry,
 * so this is now defence rather than a live need — kept because it costs one regex to be wrong
 * about, and because the fixtures from before that commit are the shape it was written for.
 */
export function scrubGatewayIds(text: string): string {
  return text.replace(/\b(google|openai|anthropic)-[0-9a-f]{4,}\b/gi, '$1-[account]');
}

export interface VideoSpec {
  /** A YouTube watch URL, or an https GCS link to a downloaded file. */
  url: string;
  prompt: string;
  requestId: string;
  startSeconds?: number;
  endSeconds?: number;
  /** Refused with agentic. Null or undefined sends none. */
  fps?: number | null;
  resolution?: 'low' | 'medium' | 'high';
  processing?: 'static' | 'agentic';
  model?: string;
  outputSchema?: Record<string, unknown>;
  maxOutputTokens?: number;
  /** Required on a real ask, at most `MAX_CAP_USD`. Not needed to measure. */
  capUsd?: number;
}

export interface VideoMeasurement {
  tokens: number;
  estimatedCostUsd: number;
  basis: Basis;
  staticEstimatedCostUsd?: number;
  agenticMinutes?: number;
  maxOutputTokens?: number;
}

export interface VideoUsage {
  inputTokens?: number;
  outputTokens?: number;
  thoughtTokens?: number;
  toolUseTokens?: number;
  cachedTokens?: number;
  totalTokens?: number;
  inputByModality?: { video?: number; audio?: number; text?: number };
}

export interface VideoJob {
  videoId?: string;
  status: string;
  finished: boolean;
  answer?: string;
  schemaOk?: boolean;
  schemaErrors?: string[];
  usage?: VideoUsage;
  costUsd?: number;
  overCap?: boolean;
  measured?: VideoMeasurement;
  /**
   * bloomwinnow's own ratio: billed ÷ **estimate**. Not ours — see `inputTokenRatio`.
   *
   * `costUsd` ÷ the measured estimate, per job. On the job read as of §15.20 at `5c8b4c8`.
   *
   * It was missing at first — only on bloomwinnow's own 90-day comparison record — which is why
   * vid2lang's first real video job saw `null`, and which they called a gap rather than a
   * design. **Still optional here**: a job answered before their deploy of that change carries
   * none, and `undefined` must read as "this job did not carry one" rather than as a ratio of
   * zero, which would look like a free call.
   *
   * **Not comparable across processing modes.** Group by `measured.basis` before reading it; no
   * per-mode figure is published to compare against, so the grouping is ours. On the first real
   * video job their figure was 0.5888, agreeing with our own actual-over-estimate.
   */
  ratio?: number;
  /**
   * Which key paid: `{ from: 'sealed' | 'store', accountId?, fellBack? }`.
   *
   * In the contract's answer and we were dropping it — the first real video job's payment row
   * had to be read out of the raw HTTP body by hand to report it.
   */
  payment?: { from?: string; accountId?: string; fellBack?: boolean };
  refusal?: { kind: RefusalKind; detail?: string };
  reason?: RefusedReason | string;
  retryable?: boolean;
  error?: string;
  /** Set when a run ceiling refused the ask. Video asks do not count, so this is rare. */
  ceiling?: { kind: 'key' | 'account'; message: string; until: string };
}

let switchCache: { at: number; video: boolean } | undefined;

/** Whether video asks go to bloomwinnow. No key means off, having read nothing. */
export async function videoAsksEnabled(): Promise<boolean> {
  if (!bloomwinnowKey()) return false;
  const now = Date.now();
  if (switchCache && now - switchCache.at < SWITCH_CACHE_MS) return switchCache.video;
  try {
    const snapshot = await db.doc('config/bloomwinnow').get();
    const video = snapshot.data()?.video === true;
    switchCache = { at: now, video };
    return video;
  } catch (error) {
    logger.warn('could not read the bloomwinnow video switch; staying on Gemini', {
      message: String(error).slice(0, 200),
    });
    return false;
  }
}

/** Forget the cached switch reading. Tests only. */
export function resetVideoSwitchCache(): void {
  switchCache = undefined;
}

/**
 * The `video` object for an ask, with our own invariants enforced before it is sent.
 *
 * These throw rather than letting the gateway decide, because the gateway's failure modes
 * here are expensive or silent:
 *
 *  - **An agentic ask without a window** is not refused. The contract says the minutes then
 *    come from the counted tokens and "err long" — a three-hour video estimates at about
 *    $30.70 and is refused by the $15 cap. So an eyes run on a long video would fail for a
 *    reason that looks like a spend problem and is actually a missing field.
 *  - **`fps` with agentic** is refused outright, which is a 400 per chunk.
 *  - **A cap over $15** is refused, and asking for one means we have miscalculated rather
 *    than that the gateway is strict.
 */
export function videoObject(spec: VideoSpec): Record<string, unknown> {
  const processing = spec.processing ?? 'static';
  const video: Record<string, unknown> = { url: spec.url };

  if (processing === 'agentic') {
    if (spec.fps != null) {
      throw new BloomwinnowVideoError('fps is refused with agentic processing');
    }
    if (spec.startSeconds == null || spec.endSeconds == null) {
      throw new BloomwinnowVideoError(
        'an agentic ask must declare its window: without one the estimate is taken from the ' +
          'counted tokens and errs long, and a long video is then refused by the cap',
      );
    }
  }

  if (spec.startSeconds != null) video.start = spec.startSeconds;
  if (spec.endSeconds != null) video.end = spec.endSeconds;
  if (processing === 'static' && spec.fps != null) video.fps = spec.fps;
  if (spec.resolution) video.resolution = spec.resolution;
  if (spec.processing) video.processing = spec.processing;
  if (spec.model) video.model = spec.model;
  return video;
}

function body(spec: VideoSpec, measure: boolean): Record<string, unknown> {
  const out: Record<string, unknown> = {
    kind: 'video',
    prompt: spec.prompt,
    video: videoObject(spec),
    requestId: spec.requestId,
  };
  if (measure) {
    out.measure = true;
  } else {
    const cap = spec.capUsd;
    if (cap == null || !(cap > 0)) {
      throw new BloomwinnowVideoError('a video ask needs a spend cap above 0');
    }
    if (cap > MAX_CAP_USD) {
      throw new BloomwinnowVideoError(
        `a cap of $${cap.toFixed(2)} is over the $${MAX_CAP_USD} per-ask ceiling`,
      );
    }
    out.spend = { capUsd: cap };
  }
  if (spec.outputSchema) out.outputSchema = spec.outputSchema;
  if (spec.maxOutputTokens) out.maxOutputTokens = spec.maxOutputTokens;
  return out;
}

async function call(
  method: 'GET' | 'POST',
  path: string,
  payload?: unknown,
): Promise<{ status: number; body: Record<string, unknown> }> {
  const secret = bloomwinnowKey();
  if (!secret) throw new BloomwinnowVideoError('no bloomwinnow key');
  const response = await fetch(`${BASE_URL}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${secret}`,
      ...(payload ? { 'Content-Type': 'application/json' } : {}),
    },
    ...(payload ? { body: JSON.stringify(payload) } : {}),
  });
  let parsed: Record<string, unknown> = {};
  try {
    parsed = (await response.json()) as Record<string, unknown>;
  } catch {
    // A body that is not JSON is still a status worth reporting.
  }
  return { status: response.status, body: parsed };
}

function basisOf(value: unknown): Basis {
  if (typeof value === 'string' && (VIDEO_BASES as readonly string[]).includes(value)) {
    return value as Basis;
  }
  /**
   * A hard error, not a default.
   *
   * A basis names how the estimate was arrived at, and the cap decisions are made on that
   * estimate. An unrecognised one means the gateway is computing something this client has
   * never seen, and guessing which of the known three it resembles would be a spend decision
   * made on a guess.
   */
  throw new BloomwinnowVideoError(
    `unknown measurement basis ${JSON.stringify(value)}; expected one of ${VIDEO_BASES.join(', ')}`,
  );
}

function measurementFrom(payload: Record<string, unknown>): VideoMeasurement {
  const tokens = Number(payload.tokens);
  const estimated = Number(payload.estimatedCostUsd);
  if (!Number.isFinite(tokens) || !Number.isFinite(estimated)) {
    throw new BloomwinnowVideoError('a measurement without tokens or a cost is not a measurement');
  }
  const out: VideoMeasurement = {
    tokens,
    estimatedCostUsd: estimated,
    basis: basisOf(payload.basis),
  };
  if (Number.isFinite(Number(payload.staticEstimatedCostUsd))) {
    out.staticEstimatedCostUsd = Number(payload.staticEstimatedCostUsd);
  }
  if (Number.isFinite(Number(payload.agenticMinutes))) {
    out.agenticMinutes = Number(payload.agenticMinutes);
  }
  if (Number.isFinite(Number(payload.maxOutputTokens))) {
    out.maxOutputTokens = Number(payload.maxOutputTokens);
  }
  return out;
}

/**
 * One error from a response body, carrying `code` as well as the message.
 *
 * One place, so a path cannot quietly keep less than the others — `readVideoJob` used to
 * throw a bare status with no body read at all.
 */
function errorFrom(
  payload: Record<string, unknown>,
  status: number,
  what: string,
): BloomwinnowVideoError {
  const error = payload.error as Record<string, unknown> | undefined;
  const code = typeof error?.code === 'string' ? error.code : undefined;
  return new BloomwinnowVideoError(
    String(error?.message ?? `bloomwinnow answered ${status} ${what}`).slice(0, 300),
    status,
    { code },
  );
}

/**
 * What a request would cost, measured rather than predicted. Free, and starts no job.
 *
 * This replaces `countTokens` on the gateway path, and it is built from the same `VideoSpec`
 * as the ask that follows — which is the whole point. The fps bug of 2026-09 was a
 * measurement and a call built separately, where one dropped a field the other sent.
 */
export async function measureVideo(spec: VideoSpec): Promise<VideoMeasurement> {
  const { status, body: payload } = await call('POST', '/ask', body(spec, true));
  if (status >= 400) throw errorFrom(payload, status, 'measuring');
  return measurementFrom(payload);
}

function jobFrom(payload: Record<string, unknown>): VideoJob {
  const job: VideoJob = {
    videoId: typeof payload.video_id === 'string' ? payload.video_id : undefined,
    status: String(payload.status ?? 'unknown'),
    finished: payload.finished === true,
  };
  if (typeof payload.answer === 'string') job.answer = payload.answer;
  if (typeof payload.schemaOk === 'boolean') job.schemaOk = payload.schemaOk;
  if (Array.isArray(payload.schemaErrors)) {
    job.schemaErrors = payload.schemaErrors.map((e) => String(e)).slice(0, 10);
  }
  if (payload.usage && typeof payload.usage === 'object') job.usage = payload.usage as VideoUsage;
  if (Number.isFinite(Number(payload.costUsd))) job.costUsd = Number(payload.costUsd);
  if (typeof payload.overCap === 'boolean') job.overCap = payload.overCap;
  if (payload.measured && typeof payload.measured === 'object') {
    job.measured = measurementFrom(payload.measured as Record<string, unknown>);
  }
  if (Number.isFinite(Number(payload.ratio))) job.ratio = Number(payload.ratio);
  if (payload.payment && typeof payload.payment === 'object') {
    job.payment = payload.payment as VideoJob['payment'];
  }
  if (payload.refusal && typeof payload.refusal === 'object') {
    const refusal = payload.refusal as Record<string, unknown>;
    job.refusal = {
      kind: String(refusal.kind ?? 'other') as RefusalKind,
      detail: typeof refusal.detail === 'string' ? refusal.detail.slice(0, 300) : undefined,
    };
  }
  if (typeof payload.reason === 'string') job.reason = payload.reason;
  if (typeof payload.retryable === 'boolean') job.retryable = payload.retryable;
  if (typeof payload.error === 'string') job.error = payload.error.slice(0, 300);
  return job;
}

/**
 * Create one video ask. **Never retried, by anyone, ever.**
 *
 * The contract says a paid create is never repeated on bloomwinnow's side and an interrupted
 * start fails rather than retrying — so a repeat from here would be a second paid job, not a
 * second attempt at the first. `requestId` is what makes a deliberate repeat safe, and it is
 * required on `VideoSpec` for exactly that reason.
 */
export async function askVideo(spec: VideoSpec, waitSeconds = MAX_WAIT_SECONDS): Promise<VideoJob> {
  const payload = body(spec, false);
  payload.wait = Math.min(waitSeconds, MAX_WAIT_SECONDS);
  const { status, body: answer } = await call('POST', '/ask', payload);

  if (status === 429) {
    const error = answer.error as Record<string, unknown> | undefined;
    const message = String(error?.message ?? 'over the daily run ceiling').slice(0, 300);
    return {
      status: 'refused',
      finished: false,
      ceiling: {
        kind: /free runs?/i.test(message) ? 'account' : 'key',
        message,
        until: nextUtcMidnight(),
      },
    };
  }
  if (status >= 400) throw errorFrom(answer, status, 'asking');
  return jobFrom(answer);
}

/** Read a job. A read, so this one may be repeated. */
export async function readVideoJob(videoId: string, waitSeconds = 0): Promise<VideoJob> {
  const wait = Math.min(waitSeconds, MAX_WAIT_SECONDS);
  const { status, body: payload } = await call(
    'GET',
    `/ask/video/${encodeURIComponent(videoId)}${wait > 0 ? `?wait=${wait}` : ''}`,
  );
  // A read carries the code too. The key can lapse between the create and the read, and a
  // read that threw a bare status would have hidden which kind of failure it was.
  if (status >= 400) throw errorFrom(payload, status, `reading video job ${videoId}`);
  return jobFrom(payload);
}

/**
 * Our own detector, kept beside theirs.
 *
 * `job.ratio` is billed ÷ **estimate**, and the estimate carries `maxOutputTokens` as a
 * worst-case output allowance — on a typical chunk about a quarter of the figure — so it is
 * diluted by a term that has nothing to do with the frame rate. This is billed input tokens
 * ÷ measured input tokens, which read **0.884** when the two described the same request and
 * **1.97** for the three months they did not. That ratio is the only thing that caught the
 * fps bug, and it is the one check that survives the move unchanged.
 *
 * Null when either side is missing: a missing field is not a zero, and a ratio computed
 * against one would read as a spectacular saving.
 */
export function inputTokenRatio(job: VideoJob): number | null {
  const billed = job.usage?.inputTokens;
  const measured = job.measured?.tokens;
  if (typeof billed !== 'number' || typeof measured !== 'number' || measured <= 0) return null;
  return billed / measured;
}

/** True when a run should be held and tried again rather than failed. */
export function isHeldReason(reason: string | undefined): boolean {
  return reason === 'over_cap' || reason === 'month_cap';
}

export { BASIS_TOTALITY };
