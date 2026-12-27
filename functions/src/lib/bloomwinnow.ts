import { logger } from 'firebase-functions/v2';
import { FieldValue } from 'firebase-admin/firestore';
import { db } from './firebase.js';

/**
 * The client for bloomwinnow's text asks (§15.18 and §15.19 A, `docs/BLOOMWINNOW-TEXT.md`).
 *
 * Phase 16 moves vid2lang's inference onto bloomwinnow, the owner's own gateway. This module
 * is the whole of vid2lang's side for text: every call site keeps its existing Gemini path
 * and takes this one only when the switch is on.
 *
 * **The key is read from `process.env`, not `defineSecret().value()`.** It is now declared in
 * `secrets.ts` and bound on every function that can reach here — the secret was created on
 * 2026-12-15, which is what made declaring it safe — but the read stays on the environment,
 * because that is where a bound secret arrives and it keeps this module free of a dependency
 * on Functions params. The same client then works unchanged under the emulator, which
 * supplies the value through `.secret.local`.
 *
 * What the binding does *not* do is announce itself when it is missing. With no key in the
 * environment `textAsksEnabled()` returns false before it reads the switch, so an unbound
 * function stays on Gemini and says nothing about it — identical, from outside, to the
 * feature being switched off. `test/bloomwinnowBinding.test.ts` walks the imports and fails
 * on any function that could ask and has no key to ask with.
 */

const BASE_URL = 'https://bloomwinnow.web.app/v1';

/** The longest `wait` Hosting will hold a request open for (§15.18). */
const MAX_WAIT_SECONDS = 45;

/** How long a cached switch reading is trusted. One read per instance per minute. */
const SWITCH_CACHE_MS = 60_000;

export type Urgency = 'interactive' | 'batch';

export interface TextAsk {
  /**
   * The whole prompt. **A system instruction has to be folded in here**: `POST /v1/ask`
   * takes `prompt`, `panel`, `level`, `channel` and `wait` and refuses anything else by
   * name, so there is nowhere else for one to go. Every call site that passes
   * `system_instruction` to Gemini today has to join it to the prompt for this path.
   */
  prompt: string;
  /**
   * Idempotent for 24 hours against this key, so a retried Function invocation rejoins the
   * first run instead of starting a second. Required here rather than optional: every call
   * site has a stable identity for its unit of work, and a request without one is a request
   * that can be billed twice against the key's daily ceiling.
   */
  requestId: string;
  /** `interactive` (the default) gets a 503 when the plans are out; `batch` is held. */
  urgency?: Urgency;
  /** Checked loosely on the way back: the gateway appends it to the prompt and verifies a
   * subset (`type`, `properties`, `required`, `items`, `enum`) with no retry. Validation
   * stays the caller's job. */
  outputSchema?: Record<string, unknown>;
  /** Seconds to hold the request open, capped at 45. */
  waitSeconds?: number;
}

export interface TextAnswer {
  /** The answer text, or null when there is none to read yet or at all. */
  answer: string | null;
  /** The gateway's own loose schema check, when a schema was sent. */
  schemaOk?: boolean;
  schemaErrors?: string[];
  /** Set when a batch ask was held instead of started. Read it later by `askId`. */
  held?: { askId: string; reason?: string; until?: string };
  /** Set when an interactive ask found no plan with a seat free. */
  unavailable?: { reason?: string; until?: string };
  /**
   * Set when the ask was refused for being over a run ceiling (§15.2). **Not a failure**: the
   * runs come back at 00:00 UTC, so this is held work with a known reset.
   *
   * `kind` matters. `key` is this key's own daily ceiling, which the owner can raise on
   * bloomwinnow's keys screen. `account` is the account-wide allowance for an account with no
   * OpenRouter key, which raising the key's ceiling would not fix — so the two are reported in
   * different words rather than collapsed into one "rate limited".
   */
  ceiling?: { kind: 'key' | 'account'; message: string; until: string };
  /** Still running when we stopped waiting; `runId` reads it again. */
  pending?: { runId: string };
  /** Passed through exactly as the program reported it. Never summed or invented. */
  usage?: unknown;
  /**
   * What answered, for the record a report keeps beside a translation. The gateway names a
   * harness ("Codex") and sometimes a model; a default seat that reads none back leaves
   * "default" as asked, so this is a label rather than a model id.
   */
  model?: string;
  runId?: string;
}

export class BloomwinnowError extends Error {
  readonly status: number | undefined;
  readonly code: string | undefined;
  constructor(message: string, status?: number, code?: string) {
    super(message);
    this.name = 'BloomwinnowError';
    this.status = status;
    this.code = code;
  }
}

function key(): string | undefined {
  const value = process.env.BLOOMWINNOW_KEY?.trim();
  return value ? value : undefined;
}

/** The key, for the video client, which shares it. See the note at the top of this file. */
export function bloomwinnowKey(): string | undefined {
  return key();
}

let switchCache: { at: number; text: boolean } | undefined;

/**
 * Whether text asks go to bloomwinnow.
 *
 * Two gates, cheapest first. With no key this returns false having read nothing at all,
 * which is the state today and the reason every path is unchanged. The switch itself lives
 * in Firestore rather than in a deploy parameter so that turning it on is not a deploy:
 * `config/bloomwinnow.text`, absent meaning off.
 */
export async function textAsksEnabled(): Promise<boolean> {
  if (!key()) return false;
  const now = Date.now();
  if (switchCache && now - switchCache.at < SWITCH_CACHE_MS) return switchCache.text;
  try {
    const snapshot = await db.doc('config/bloomwinnow').get();
    const text = snapshot.data()?.text === true;
    switchCache = { at: now, text };
    return text;
  } catch (error) {
    // A switch that cannot be read is off. Failing closed keeps a Firestore blip from
    // moving traffic onto a path nobody has verified.
    logger.warn('could not read the bloomwinnow switch; staying on Gemini', {
      message: String(error).slice(0, 200),
    });
    return false;
  }
}

/** Forget the cached switch reading. Tests only. */
export function resetSwitchCache(): void {
  switchCache = undefined;
}

async function call(
  method: 'GET' | 'POST',
  path: string,
  body?: unknown,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const secret = key();
  if (!secret) throw new BloomwinnowError('no bloomwinnow key');
  const response = await fetch(`${BASE_URL}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${secret}`,
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  let payload: Record<string, unknown> = {};
  try {
    payload = (await response.json()) as Record<string, unknown>;
  } catch {
    // A body that is not JSON is still a status worth reporting.
  }
  return { status: response.status, payload };
}

/** The next 00:00 UTC, when a daily run ceiling resets. */
export function nextUtcMidnight(now: Date = new Date()): string {
  const reset = new Date(
    Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1, 0, 0, 0, 0),
  );
  return reset.toISOString();
}

/**
 * Which ceiling a 429 is about.
 *
 * bloomwinnow names the account-wide allowance in words — "today's 40 free runs" — and that
 * distinction is the whole point of reading the message: a key ceiling is the owner raising a
 * number, an account ceiling is not. Anything unrecognised is reported as the key's, which is
 * the commoner case and the one with a remedy.
 */
function ceilingFrom(payload: Record<string, unknown>): TextAnswer['ceiling'] {
  const error = payload.error as Record<string, unknown> | undefined;
  const message = String(error?.message ?? 'over the daily run ceiling').slice(0, 300);
  const accountWide = /free runs?/i.test(message);
  return {
    kind: accountWide ? 'account' : 'key',
    message,
    until: nextUtcMidnight(),
  };
}

/**
 * Count one started run, in a counter of its own.
 *
 * Deliberately not `spentThisMonthUsd`: a subscription ask costs nothing, and writing it there
 * as $0 would leave the cap blind to text usage altogether. The scarce resource is runs a day
 * against the key's ceiling (§15.2), so the counter is per UTC day, which is the window the
 * ceiling is measured in.
 *
 * A counter that fails to write must not fail the ask — the work is already done.
 */
async function writeCount(day: string): Promise<void> {
  await db
    .collection('bloomwinnowAsks')
    .doc(day)
    .set({ asks: FieldValue.increment(1), lastAt: FieldValue.serverTimestamp() }, { merge: true });
}

/** The writer, swappable so a test can assert what was counted without a Firestore. */
let counter: (day: string) => Promise<void> = writeCount;

/** Replace the counter. Tests only; pass nothing to restore the real one. */
export function setAskCounterForTest(fn?: (day: string) => Promise<void>): void {
  counter = fn ?? writeCount;
}

async function countAsk(): Promise<void> {
  const day = new Date().toISOString().slice(0, 10);
  try {
    await counter(day);
  } catch (error) {
    logger.warn('could not count a bloomwinnow ask', { message: String(error).slice(0, 200) });
  }
}

function unavailableFrom(payload: Record<string, unknown>): TextAnswer['unavailable'] {
  const error = payload.error as Record<string, unknown> | undefined;
  return {
    reason: typeof error?.reason === 'string' ? error.reason : undefined,
    until: typeof error?.until === 'string' ? error.until : undefined,
  };
}

function modelFrom(payload: Record<string, unknown>): string | undefined {
  const writer = typeof payload.writer === 'string' ? payload.writer : undefined;
  const seats = Array.isArray(payload.seats) ? (payload.seats as Record<string, unknown>[]) : [];
  const seat = seats.find((s) => s.seat === writer) ?? seats[0];
  if (!seat) return undefined;
  const harness = typeof seat.harness === 'string' ? seat.harness : undefined;
  const model = typeof seat.model === 'string' ? seat.model : undefined;
  if (harness && model) return `${harness} (${model})`;
  return harness ?? model;
}

function answerFrom(payload: Record<string, unknown>): TextAnswer {
  const answer = typeof payload.answer === 'string' ? payload.answer : null;
  return {
    answer,
    model: modelFrom(payload),
    runId: typeof payload.run_id === 'string' ? payload.run_id : undefined,
    schemaOk: typeof payload.schemaOk === 'boolean' ? payload.schemaOk : undefined,
    schemaErrors: Array.isArray(payload.schemaErrors)
      ? payload.schemaErrors.map((e) => String(e)).slice(0, 10)
      : undefined,
    usage: payload.usage,
  };
}

export async function askText(ask: TextAsk): Promise<TextAnswer> {
  const wait = Math.min(ask.waitSeconds ?? MAX_WAIT_SECONDS, MAX_WAIT_SECONDS);
  const body: Record<string, unknown> = {
    prompt: ask.prompt,
    requestId: ask.requestId,
    kind: 'text',
    wait,
  };
  // Only fields §15.18 and §15.19 A name: anything else is refused by name.
  if (ask.urgency) body.urgency = ask.urgency;
  if (ask.outputSchema) body.outputSchema = ask.outputSchema;

  const { status, payload } = await call('POST', '/ask', body);

  if (status === 429) return { answer: null, ceiling: ceilingFrom(payload) };
  if (status === 503) return { answer: null, unavailable: unavailableFrom(payload) };
  if (status === 202 && payload.held === true) {
    return {
      answer: null,
      held: {
        askId: String(payload.ask_id ?? ''),
        reason: typeof payload.reason === 'string' ? payload.reason : undefined,
        until: typeof payload.until === 'string' ? payload.until : undefined,
      },
    };
  }
  if (status >= 400) {
    const error = payload.error as Record<string, unknown> | undefined;
    throw new BloomwinnowError(
      String(error?.message ?? `bloomwinnow answered ${status}`).slice(0, 300),
      status,
      typeof error?.code === 'string' ? error.code : undefined,
    );
  }

  // A run was started, so it has spent one of the key's daily runs. Refusals above start
  // nothing and are given back, which is why they are not counted.
  await countAsk();

  if (payload.finished === true) return answerFrom(payload);

  const runId = typeof payload.run_id === 'string' ? payload.run_id : undefined;
  if (!runId) throw new BloomwinnowError('bloomwinnow answered without a run to read');
  return { answer: null, pending: { runId }, runId };
}

/**
 * Read a run again. A read, so this one may be repeated.
 *
 * Returns the answer once `finished`, or `pending` again while it is not.
 */
export async function readAsk(runId: string, waitSeconds = MAX_WAIT_SECONDS): Promise<TextAnswer> {
  const wait = Math.min(waitSeconds, MAX_WAIT_SECONDS);
  const { status, payload } = await call('GET', `/ask/${encodeURIComponent(runId)}?wait=${wait}`);
  if (status >= 400) {
    throw new BloomwinnowError(`bloomwinnow answered ${status} reading ${runId}`, status);
  }
  if (payload.finished === true) return answerFrom(payload);
  return { answer: null, pending: { runId }, runId };
}

/**
 * Ask, then wait for the answer within a deadline.
 *
 * The caller's deadline matters more than the gateway's: a callable with 60 seconds cannot
 * wait out an ask that takes minutes, and the honest result there is "no answer yet" rather
 * than a thrown error, so every call site can fall back to what it does today.
 */
export async function askTextAndWait(ask: TextAsk, deadlineMs: number): Promise<TextAnswer> {
  const until = Date.now() + deadlineMs;
  const first = await askText({ ...ask, waitSeconds: Math.min(45, Math.ceil(deadlineMs / 1000)) });
  if (!first.pending) return first;
  let latest = first;
  while (Date.now() < until) {
    const left = Math.ceil((until - Date.now()) / 1000);
    if (left <= 0) break;
    latest = await readAsk(first.pending.runId, Math.min(left, MAX_WAIT_SECONDS));
    if (!latest.pending) return latest;
  }
  return latest;
}

/**
 * The ceiling, in words, for a log line — or nothing when no ceiling was hit.
 *
 * The account-wide allowance is called out explicitly because it means something different
 * from the key's: no number the owner can raise on the keys screen will move it.
 */
export function ceilingLog(answer: TextAnswer): Record<string, unknown> {
  if (!answer.ceiling) return {};
  return {
    ceiling:
      answer.ceiling.kind === 'account'
        ? "the account-wide daily allowance, not this key's ceiling: raising the key's " +
          'ceiling will not move it'
        : "this key's daily run ceiling, which can be raised on bloomwinnow's keys screen",
    ceilingMessage: answer.ceiling.message,
    runsReturnAt: answer.ceiling.until,
  };
}

/**
 * A stable id for one unit of work, so a retried invocation rejoins its first run.
 *
 * Deliberately not a random id: the whole value of `requestId` is that the same work asks
 * the same question twice and is given the first answer rather than a second bill.
 */
export function requestIdFor(...parts: (string | number)[]): string {
  const joined = parts.map((p) => String(p).replace(/[^A-Za-z0-9._:-]/g, '-')).join(':');
  return joined.slice(0, 128);
}
