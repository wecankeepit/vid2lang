import type { LibrarySecretName } from './library.js';
import { z } from 'zod';

/**
 * The inference router's vocabulary (docs/MULTI-USER.md §3.3), shared by the Functions
 * router, the worker's Python twin and the web app.
 *
 * A client says what it needs in generic terms: how strong a model, what goes in and what
 * comes back, how exact the times must be, whether several models should answer and be
 * combined, and whether money may be spent. It never names a site, a program, a model or a
 * price table. The router turns that into a list of places that could serve it and walks
 * the list; the answer always says who answered and what it cost.
 *
 * Modelled on bloomwinnow's general-ask draft (`docs/general-ask-draft.md` in that repo),
 * so the day it ships the mapping is a rename and not a redesign. Two differences, both
 * deliberate: the level is a word here (`fast` | `standard` | `best`; bloomwinnow accepts
 * those as aliases of 1, 3 and 5), and `crowd: 'judge'` is not in the type at all.
 */

// ── the ask ──────────────────────────────────────────────────────────────────────────

export const INFERENCE_LEVELS = ['fast', 'standard', 'best'] as const;
export const InferenceLevel = z.enum(INFERENCE_LEVELS);
export type InferenceLevel = z.infer<typeof InferenceLevel>;

/** bloomwinnow's own 1–5 scale. The words are aliases: `fast` = 1, `standard` = 3, `best` = 5. */
export const INFERENCE_LEVEL_NUMBER: Record<InferenceLevel, 1 | 3 | 5> = {
  fast: 1,
  standard: 3,
  best: 5,
};

export const INFERENCE_MODALITIES = ['text', 'image', 'audio', 'video'] as const;
export const InferenceModality = z.enum(INFERENCE_MODALITIES);
export type InferenceModality = z.infer<typeof InferenceModality>;

/**
 * What the caller wants back. `transcript` is timed segments in absolute seconds (audio, and
 * speech in video); `json` needs the caller's own schema. Images, audio and video out are
 * not offered.
 */
export const INFERENCE_OUTPUTS = ['text', 'json', 'transcript'] as const;
export const InferenceOutput = z.enum(INFERENCE_OUTPUTS);
export type InferenceOutput = z.infer<typeof InferenceOutput>;

/** `off`: one answer. `synthesize`: several seats respond, grade each other, one combines. */
export const INFERENCE_CROWDS = ['off', 'synthesize'] as const;
export const InferenceCrowd = z.enum(INFERENCE_CROWDS);
export type InferenceCrowd = z.infer<typeof InferenceCrowd>;

export const InferenceTime = z
  .object({
    /** The error the caller can accept on any time it is given, in seconds. */
    precisionS: z.number().positive().optional(),
    /** `required`: only a way that can promise it. `preferred`: that way first. */
    frameExact: z.enum(['required', 'preferred']).optional(),
  })
  .strict();
export type InferenceTime = z.infer<typeof InferenceTime>;

export const InferenceAsk = z
  .object({
    level: InferenceLevel,
    in: z.array(InferenceModality).min(1),
    out: InferenceOutput,
    time: InferenceTime.optional(),
    crowd: InferenceCrowd.default('off'),
    /**
     * The most this ask may spend, in USD. Checked before each paid step against the
     * step's budget, then best-effort while it runs. Not a hard ceiling: a bill can land
     * above it, and the answer says `overCap` when it does. Required when `allowPaid`.
     */
    ceilingUsd: z.number().nonnegative().optional(),
    /** `false` (the default) means subscriptions and free routes only. */
    allowPaid: z.boolean().default(false),
  })
  .strict()
  .refine((ask) => !ask.allowPaid || ask.ceilingUsd !== undefined, {
    message: 'allowPaid needs a ceilingUsd',
    path: ['ceilingUsd'],
  })
  .refine((ask) => ask.in.includes('text'), {
    message: 'every ask carries text',
    path: ['in'],
  });
export type InferenceAsk = z.input<typeof InferenceAsk>;

// ── the answer ───────────────────────────────────────────────────────────────────────

export const INFERENCE_BACKENDS = ['bloomwinnow', 'openrouter'] as const;
export const InferenceBackendName = z.enum(INFERENCE_BACKENDS);
export type InferenceBackendName = z.infer<typeof InferenceBackendName>;

/**
 * Why an ask ended without an answer.
 *
 * `refused` is a **content refusal and nothing else**: final, never routed to a paid tier
 * here or at the client's own backup. Everything else that ended without an answer is
 * `failed` with one of these codes. A budget stop and "nothing could serve this" are
 * `failed`, never `refused`.
 */
export const INFERENCE_FAILURE_REASONS = [
  'order_exhausted',
  'no_backend',
  'no_model',
  'over_cap',
  'month_cap',
  'key_daily_cap',
  'over_cap_stopped',
  'timeout',
  'unavailable',
  'held',
  'bad_input',
  'bad_mime',
  'part_too_long',
  'other',
] as const;
export const InferenceFailureReason = z.enum(INFERENCE_FAILURE_REASONS);
export type InferenceFailureReason = z.infer<typeof InferenceFailureReason>;

export const InferenceUsage = z
  .object({
    inputTokens: z.number().optional(),
    outputTokens: z.number().optional(),
    thoughtTokens: z.number().optional(),
    toolUseTokens: z.number().optional(),
    cachedTokens: z.number().optional(),
    totalTokens: z.number().optional(),
  })
  .passthrough();
export type InferenceUsage = z.infer<typeof InferenceUsage>;

export const AnsweredBy = z
  .object({
    /** `sub`: a subscription seat ($0). `paid`: a per-token account. */
    tier: z.enum(['sub', 'paid']),
    /** Which plan or account: `google`, `openai`, … */
    plan: z.string().nullable(),
    surface: z.string().nullable(),
    channel: z.string().nullable(),
    model: z.string().nullable(),
    /** `file`: the media itself. `frames`: sampled frames. Null for text. */
    way: z.enum(['file', 'frames']).nullable(),
    fps: z.number().nullable(),
    costUsd: z.number().nonnegative(),
    usage: InferenceUsage.nullable(),
    /** False when `costUsd` is only a best reading (a cancelled call whose bill is unreported). */
    costComplete: z.boolean(),
  })
  .strict();
export type AnsweredBy = z.infer<typeof AnsweredBy>;

export const InferenceAnswer = z
  .object({
    status: z.enum(['done', 'refused', 'failed']),
    /** `content` when refused; a failure code when failed; absent when done. */
    reason: z.union([z.literal('content'), InferenceFailureReason]).optional(),
    /** The refusing seat's own words, or the failure in words. */
    detail: z.string().optional(),
    /** Who sent this answer back: our router's backend, not a seat. */
    backend: InferenceBackendName,
    answer: z.string().nullable(),
    answeredBy: AnsweredBy.nullable(),
    /** The total of every paid step, on every outcome. */
    costUsd: z.number().nonnegative(),
    costComplete: z.boolean(),
    overCap: z.boolean(),
    passedOver: z.array(z.object({ surface: z.string(), why: z.string() }).strict()),
    schemaOk: z.boolean().optional(),
  })
  .strict()
  .superRefine((value, ctx) => {
    if (value.status === 'done' && value.reason !== undefined) {
      ctx.addIssue({ code: 'custom', message: 'a done answer has no reason', path: ['reason'] });
    }
    if (value.status === 'refused' && value.reason !== 'content') {
      ctx.addIssue({
        code: 'custom',
        message: 'refused means a content refusal and nothing else',
        path: ['reason'],
      });
    }
    if (value.status === 'failed' && (value.reason === undefined || value.reason === 'content')) {
      ctx.addIssue({
        code: 'custom',
        message: 'a failed answer carries a failure code, never "content"',
        path: ['reason'],
      });
    }
  });
export type InferenceAnswer = z.infer<typeof InferenceAnswer>;

// ── connections and buckets ──────────────────────────────────────────────────────────

/**
 * The part of a connection the account holder may read: `users/{uid}.connections.{name}`.
 *
 * **Never the key.** Firestore rules grant whole documents, not fields, so a `keyRef` on this
 * document would be readable by the browser. The secret lives in
 * `users/{uid}/connectionKeys/{name}` (`connectionKeyPath`), which no client can read or
 * write and which holds an encrypted envelope (`ConnectionSecretDoc`). A plain key is stored
 * nowhere.
 */
export interface OpenRouterConnection<T = TimeLike> {
  /** The name on OpenRouter's key page (`vid2lang`). */
  label: string;
  /** The spend limit the user set on the key, in USD. Null when none was set. */
  limitUsd: number | null;
  /** When OpenRouter stops honouring the key. Null for none. */
  expiresAt: T | null;
  connectedAt: T;
  /**
   * Our own monthly ceiling for this user's OpenRouter spend, in USD. Server-written, so a
   * user cannot raise it (the rules let a client change `settings` only). Absent means
   * `DEFAULT_OPENROUTER_MONTHLY_CAP_USD`. OpenRouter's own `limitUsd` on the key is a second,
   * independent backstop.
   */
  monthlyCapUsd?: number | null;
  /** How the key arrived: through OpenRouter's consent page, or pasted by the user. */
  source?: 'oauth' | 'pasted';
  /**
   * Where the user revokes this key on OpenRouter, `https://openrouter.ai/keys/{sha256 hex}`.
   * A regular key cannot revoke itself through the API, so disconnecting here forgets the key
   * and points them at this page for the other half. The hash is not the key.
   */
  keyUrl?: string | null;
}

export interface BloomwinnowConnection<T = TimeLike> {
  endpoint: string;
  /** The user's machine running the local worker. */
  machineId: string | null;
  connectedAt: T;
  source?: 'owner-config';
}

export interface Connections<T = TimeLike> {
  openrouter?: OpenRouterConnection<T> | null;
  bloomwinnow?: BloomwinnowConnection<T> | null;
}

export type ConnectionName = 'openrouter' | 'bloomwinnow';
export const CONNECTION_NAMES: readonly ConnectionName[] = ['openrouter', 'bloomwinnow'];

/** Where a connection's key reference lives. Server-only: the rules close it to every client. */
export function connectionKeyPath(uid: string, name: ConnectionName | LibrarySecretName): string {
  return `users/${uid}/connectionKeys/${name}`;
}

/** `users/{uid}.settings.inferenceRoute`: `auto` (the default) or send AI straight to OpenRouter. */
export const INFERENCE_ROUTES = ['auto', 'openrouter'] as const;
export const InferenceRoute = z.enum(INFERENCE_ROUTES);
export type InferenceRoute = z.infer<typeof InferenceRoute>;

/**
 * The bucket (§1): which of the three kinds of user this is.
 *
 * - `i`: OpenRouter only.
 * - `ii`: bloomwinnow only.
 * - `iii`: both.
 * - `none`: neither, so nothing can be asked.
 *
 * Computed, never stored, so it cannot drift from what is connected. A connection counts
 * only if it exists and is still valid at `now`: an OpenRouter key past its `expiresAt` is
 * not a connection. bloomwinnow has no expiry.
 */
export type Bucket = 'i' | 'ii' | 'iii' | 'none';

export type TimeLike = Date | string | number | { toMillis(): number } | { seconds: number } | null | undefined;

function millis(value: TimeLike): number | null {
  if (value === null || value === undefined) return null;
  if (value instanceof Date) return value.getTime();
  if (typeof value === 'number') return value;
  if (typeof value === 'string') {
    const parsed = Date.parse(value);
    return Number.isNaN(parsed) ? null : parsed;
  }
  if ('toMillis' in value && typeof value.toMillis === 'function') return value.toMillis();
  if ('seconds' in value && typeof value.seconds === 'number') return value.seconds * 1000;
  return null;
}

export function openrouterValid(
  connection: OpenRouterConnection<TimeLike> | null | undefined,
  now: Date,
): boolean {
  if (!connection) return false;
  const expires = millis(connection.expiresAt);
  // An expiry we cannot read is not a licence to keep using the key: treat it as expired.
  if (connection.expiresAt !== null && connection.expiresAt !== undefined && expires === null) {
    return false;
  }
  return expires === null || expires > now.getTime();
}

export function bucketOf(
  connections: Connections<TimeLike> | null | undefined,
  now: Date = new Date(),
): Bucket {
  const router = openrouterValid(connections?.openrouter, now);
  const bloom = Boolean(connections?.bloomwinnow);
  if (router && bloom) return 'iii';
  if (router) return 'i';
  if (bloom) return 'ii';
  return 'none';
}

export function effectiveConnections<T extends TimeLike = TimeLike>(
  user: { owner?: boolean; connections?: Connections<T> | null } | null | undefined,
  ownerEndpoint = 'https://bloomwinnow.web.app/v1',
): Connections<T | null> {
  const stored: Connections<T | null> = { ...(user?.connections ?? {}) };
  if (user?.owner === true && !stored.bloomwinnow) {
    stored.bloomwinnow = {
      endpoint: ownerEndpoint,
      machineId: null,
      connectedAt: null,
      source: 'owner-config',
    };
  }
  return stored;
}

// ── who runs what (§2) ───────────────────────────────────────────────────────────────

export type Runner = 'local' | 'cloud';

/** The two questions asked per job: where the deterministic work runs, and who answers the AI. */
export interface InferencePlan {
  runner: Runner | null;
  /** In order: each is tried only when the one before could not answer. */
  inference: InferenceBackendName[];
}

/**
 * §2's table as a function. Pure. Stage 1 only reads it; nothing writes a `runner` yet.
 *
 * `machineOnline` matters only to bucket iii: with its machine offline the job moves to the
 * cloud, on OpenRouter. Bucket ii has no cloud to move to and waits.
 */
export function inferencePlan(
  bucket: Bucket,
  route: InferenceRoute = 'auto',
  machineOnline = true,
): InferencePlan {
  switch (bucket) {
    case 'i':
      return { runner: 'cloud', inference: ['openrouter'] };
    case 'ii':
      return { runner: 'local', inference: ['bloomwinnow'] };
    case 'iii':
      if (!machineOnline) return { runner: 'cloud', inference: ['openrouter'] };
      return {
        runner: 'local',
        inference: route === 'openrouter' ? ['openrouter'] : ['bloomwinnow', 'openrouter'],
      };
    case 'none':
      return { runner: null, inference: [] };
  }
}

/** The toggle shows, and is honoured, only in bucket iii. */
export function routeApplies(bucket: Bucket): boolean {
  return bucket === 'iii';
}

// ── per-user money ───────────────────────────────────────────────────────────────────

/** What a user's OpenRouter spend may reach in a UTC month before the router stops asking. */
export const DEFAULT_OPENROUTER_MONTHLY_CAP_USD = 10;

export function openrouterMonthlyCapUsd(
  connection: Pick<OpenRouterConnection, 'monthlyCapUsd'> | null | undefined,
): number {
  const cap = connection?.monthlyCapUsd;
  return typeof cap === 'number' && Number.isFinite(cap) && cap >= 0
    ? cap
    : DEFAULT_OPENROUTER_MONTHLY_CAP_USD;
}

/**
 * A user's own monthly spend cap, in dollars: `settings.spendCapUsd` when they have set one,
 * else the figure a connection carried (`connections.openrouter.monthlyCapUsd`, stage 3), else
 * ten. **Not `settings.monthlySpendCapUsd`**: that name already holds the owner's per-engine
 * pot (`{gemini, twelvelabs}`), written onto every account at creation and dormant on all but
 * the owner's, and a number in the same field would be read as a map by everything that knows
 * the old shape. Zero is a cap that stops everything; garbage is the default.
 */
export function userMonthlyCapUsd(
  user: {
    settings?: { spendCapUsd?: unknown } | null;
    connections?: { openrouter?: Pick<OpenRouterConnection, 'monthlyCapUsd'> | null } | null;
  } | null | undefined,
): number {
  const own = user?.settings?.spendCapUsd;
  if (typeof own === 'number' && Number.isFinite(own) && own >= 0) return own;
  return openrouterMonthlyCapUsd(user?.connections?.openrouter);
}

/** The most a user may set their own cap to; a typo of a few zeros is not a cap. */
export const MAX_USER_SPEND_CAP_USD = 10_000;

/** Where one paid ask is recorded: `users/{uid}/spend/{requestId}`, created once. */
export function spendPath(uid: string, requestId: string): string {
  return `users/${uid}/spend/${requestId}`;
}

/**
 * One paid OpenRouter ask. Written once with `create()` so a retried ask cannot count twice.
 * Written by Functions and by the worker, never by a client.
 */
export interface SpendDoc<T = TimeLike> {
  requestId: string;
  /**
   * Who was paid. `openrouter` is written by the OpenRouter backends; `bloomwinnow` by the worker
   * when a user with their own means finishes a run (docs/USER-SPEND.md), so one ledger and one
   * cap cover every paid route of that user.
   */
  backend: 'openrouter' | 'bloomwinnow';
  model: string;
  /** What OpenRouter reported (`usage.cost`), or the estimate when it reported none. */
  costUsd: number;
  /** False when `costUsd` is the estimate standing in for a bill that was not reported. */
  costComplete: boolean;
  /** What was checked against the cap before the ask. */
  estimateUsd: number;
  generationId: string | null;
  taskId: string | null;
  runId: string | null;
  kind: 'text' | 'video' | 'audio';
  via: 'worker' | 'functions';
  /** `YYYY-MM`, UTC. What the monthly sum is taken over. */
  month: string;
  at: T;
}

// ── what may go on to OpenRouter (bucket iii) ────────────────────────────────────────

/**
 * Words in a `passedOver` entry that read as a content refusal.
 *
 * bloomwinnow (2026-12-19) does not yet recognise a web seat's refusal on video or a text
 * seat's refusal as content, so those can arrive as `failed` with the refusal only visible in
 * why a seat was passed over. Until it does, an `order_exhausted` with such an entry is a
 * refusal in disguise and must not be re-asked on a paid route.
 */
export const REFUSAL_WORDS = /refus|block|safety|polic|recit|prohibit|content|declin|not allowed/i;

/** The failure reasons that mean "money or availability", which OpenRouter may answer instead. */
const FORWARDABLE_REASONS: ReadonlySet<string> = new Set([
  'over_cap',
  'month_cap',
  'key_daily_cap',
  'timeout',
]);

/**
 * Whether a bloomwinnow result may be sent on to OpenRouter in bucket iii.
 *
 * `refused` never. A `failed` goes on for a spend ceiling, a daily ceiling and a timeout, and
 * for `order_exhausted` only when no seat was passed over for a reason that reads as a
 * refusal. Everything else stops: a bad input would fail again, and an unknown reason is not
 * evidence that spending somewhere else would help.
 */
export function mayForwardToOpenRouter(result: {
  status: string;
  reason?: string | null;
  passedOver?: readonly Record<string, unknown>[] | null;
}): boolean {
  if (result.status !== 'failed') return false;
  const reason = result.reason ?? '';
  if (FORWARDABLE_REASONS.has(reason)) return true;
  if (reason === 'order_exhausted') {
    // An entry reads as a refusal when any of its text does, the surface's name or the reason
    // it was passed over (the rule is shared with the worker through one fixture).
    return !(result.passedOver ?? []).some((entry) =>
      Object.values(entry ?? {}).some((value) => typeof value === 'string' && REFUSAL_WORDS.test(value)),
    );
  }
  return false;
}

/**
 * What of one run's (or one eyes attempt's) cost belongs in the owner's shared pot.
 *
 * A cost an OpenRouter ask paid is written to that user's own ledger (`users/{uid}/spend`),
 * and the run that asked still records it in `usage.estimatedCostUsd`. Without this the same
 * dollar would be counted in the user's cap and again in the owner's $25 pot. The part ledgered
 * (`usage.ledgeredUsd`, `eyesSpend.ledgeredUsd`) comes off; the rest, which bloomwinnow or
 * Gemini billed, stays. Absent, zero, negative or not a number mean nothing was ledgered, so
 * every document written before multi-user sums exactly as it did. Never below zero, and never
 * more than was recorded: a ledgered figure larger than the total cannot create credit.
 */
export function potShareUsd(totalUsd: unknown, ledgeredUsd: unknown): number {
  const total = typeof totalUsd === 'number' && Number.isFinite(totalUsd) ? totalUsd : 0;
  const ledgered =
    typeof ledgeredUsd === 'number' && Number.isFinite(ledgeredUsd) && ledgeredUsd > 0 ? ledgeredUsd : 0;
  if (ledgered === 0) return total;
  return Math.max(0, total - Math.min(ledgered, total));
}
