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
 */

// ── the ask ──────────────────────────────────────────────────────────────────────────

export const INFERENCE_LEVELS = ['fast', 'standard', 'best'] as const;
export const InferenceLevel = z.enum(INFERENCE_LEVELS);
export type InferenceLevel = z.infer<typeof InferenceLevel>;

/** The words are aliases: `fast` = 1, `standard` = 3, `best` = 5. */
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

/** `off`: one answer. */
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

export const INFERENCE_BACKENDS = ['openrouter'] as const;
export const InferenceBackendName = z.enum(INFERENCE_BACKENDS);
export type InferenceBackendName = z.infer<typeof InferenceBackendName>;

/**
 * Why an ask ended without an answer.
 *
 * `refused` is a **content refusal and nothing else**, and it is final. Everything else that ended without an answer is
 * `failed` with one of these codes. A budget stop and "nothing could serve this" are
 * `failed`, never `refused`.
 */
export const INFERENCE_FAILURE_REASONS = [
  'no_backend',
  'no_model',
  'over_cap',
  'month_cap',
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
    /** `paid`: a per-token account. */
    tier: z.enum(['paid']),
    /** Which account. */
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
    detail: z.string().optional(),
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

// ── connections ──────────────────────────────────────────────────────────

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

export interface Connections<T = TimeLike> {
  openrouter?: OpenRouterConnection<T> | null;
}

export type ConnectionName = 'openrouter';
export const CONNECTION_NAMES: readonly ConnectionName[] = ['openrouter'];

/** Where a connection's key reference lives. Server-only: the rules close it to every client. */
export function connectionKeyPath(uid: string, name: ConnectionName): string {
  return `users/${uid}/connectionKeys/${name}`;
}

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

/**
 * Does this person pay for their own AI?
 *
 * True while they have an OpenRouter connection that has not expired. Their tasks then carry
 * their `uid`, are answered on their account, and are counted against their own monthly cap.
 * False means the work runs on the deployment owner's setup.
 */
export function paysForOwnAi(
  user: { connections?: Connections<TimeLike> | null } | null | undefined,
  now: Date = new Date(),
): boolean {
  return openrouterValid(user?.connections?.openrouter, now);
}

// ── per-user money ───────────────────────────────────────────────────────────────────

/** What a user's OpenRouter spend may reach in a UTC month before the router stops asking. */
export const DEFAULT_OPENROUTER_MONTHLY_CAP_USD = 10;

/**
 * The monthly ceiling on one user's OpenRouter spend.
 *
 * Read from the user's own connection record, which only the server writes. It is **not** the
 * owner's cap: the owner's gemini and twelvelabs spend, eyes requests and everyone's
 * runs through his keys stay in the shared pot (`budget.ts`), and nothing a user spends on
 * their own OpenRouter account is added to it or taken from it.
 */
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
  /** Who was paid. */
  backend: 'openrouter';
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

/** What of one run's (or one eyes attempt's) cost belongs in the owner's shared pot. */
export function potShareUsd(totalUsd: unknown, ledgeredUsd: unknown): number {
  const total = typeof totalUsd === 'number' && Number.isFinite(totalUsd) ? totalUsd : 0;
  const ledgered =
    typeof ledgeredUsd === 'number' && Number.isFinite(ledgeredUsd) && ledgeredUsd > 0 ? ledgeredUsd : 0;
  if (ledgered === 0) return total;
  return Math.max(0, total - Math.min(ledgered, total));
}
