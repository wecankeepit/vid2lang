/**
 * The eyes API's decisions, kept out of the routes so they can be tested without an emulator.
 *
 * The contract is `docs/EYES-API.md`; the interface with the worker is
 * `packages/shared/src/types/eyesApi.ts`. This file is the Functions half of that interface:
 * it makes the request's id, validates what a caller sent, and turns what the worker stored
 * into what a caller gets. Two of its rules exist because the obvious implementation would be
 * wrong in a way nobody would notice until somebody relied on the answer.
 *
 *  - **Sound is removed here, from the way each window was made, and the worker is not
 *    trusted to have done it.** Only an answer made from the video file itself is credited;
 *    nothing reads a `heard` flag, because there is none to read.
 *  - **A field the worker did not deliver is absent, never an empty list.** An empty `events`
 *    array means "none were described", and a caller must not read a gap as an answer.
 */

import { createHash } from 'node:crypto';
import {
  EYES_FAILURE_RETRYABLE,
  EYES_GRAINS,
  EYES_MAX_SPAN_SECONDS,
  EYES_MIN_SPAN_SECONDS,
  EYES_MODES,
  EYES_SCHEMA_VERSION,
  EYES_TERMINAL,
  EyesStoredResult,
  EyesStoredWindow,
  isEyesFailureReason,
  type EyesFailureOut,
  type EyesFailureReason,
  type EyesGrain,
  type EyesMode,
  type EyesObject,
  type EyesOverviewOut,
  type EyesPaidOption,
  type EyesPartial,
  type EyesRequestDoc,
  type EyesSoundOut,
  type EyesStoredCoverage,
  type EyesWarning,
  type EyesWindowOut,
  type EyesWindowSound,
  type UploadItem,
} from '@vid2lang/shared';
import { invalid } from '../api/errors.js';

// ---------------------------------------------------------------------------- the request

/** Seconds, to the tenth: the precision of the id and of the request. */
export function roundTenth(seconds: number): number {
  return Math.round(seconds * 10) / 10;
}

export interface ParsedEyesRequest {
  /** An 11-character YouTube id, or an `up_` id of an uploaded video that has a document. */
  videoId: string | null;
  /** `source: { upload }`, validated for shape (not yet for ownership). */
  upload: UploadItem | null;
  mode: EyesMode;
  start: number | null;
  end: number | null;
  grain: EyesGrain;
  allowPaid: boolean;
  maxCostUsd: number | null;
  fresh: boolean;
}

const YOUTUBE_ID = /^[A-Za-z0-9_-]{11}$/;
const UPLOAD_ID = /^up_[A-Za-z0-9_-]{1,64}$/;

/**
 * Validate a `POST /eyes` body (section 3). Throws `invalid_request` with the field named.
 *
 * Strict about the fields that cost money or change what is asked, and deliberately silent
 * about unknown ones: `include` was dropped in draft 3, and a client still sending it should
 * get an answer rather than a refusal over a field that no longer does anything.
 */
export function parseEyesRequest(body: unknown): ParsedEyesRequest {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) {
    throw invalid('The request body must be a JSON object.');
  }
  const input = body as Record<string, unknown>;

  const hasVideoId = input.videoId !== undefined && input.videoId !== null;
  const hasSource = input.source !== undefined && input.source !== null;
  if (hasVideoId === hasSource) {
    throw invalid('Give exactly one of `videoId` or `source`.', {
      videoId: hasVideoId,
      source: hasSource,
    });
  }

  let videoId: string | null = null;
  let upload: UploadItem | null = null;

  if (hasVideoId) {
    const value = typeof input.videoId === 'string' ? input.videoId.trim() : '';
    if (!YOUTUBE_ID.test(value) && !UPLOAD_ID.test(value)) {
      throw invalid(
        '`videoId` must be an 11-character YouTube id or the id of an uploaded video. A URL is not accepted.',
        { got: typeof input.videoId === 'string' ? input.videoId.slice(0, 80) : null },
      );
    }
    videoId = value;
  } else {
    const source = input.source;
    if (typeof source !== 'object' || source === null || Array.isArray(source)) {
      throw invalid('`source` must be `{ "upload": <item> }`.');
    }
    const keys = Object.keys(source);
    const item = (source as Record<string, unknown>).upload;
    if (keys.length !== 1 || keys[0] !== 'upload' || typeof item !== 'object' || item === null) {
      throw invalid('`source` must be `{ "upload": <item> }`; no other source is offered here.', {
        got: keys,
      });
    }
    const raw = item as Record<string, unknown>;
    if (
      typeof raw.videoId !== 'string' ||
      typeof raw.storagePath !== 'string' ||
      typeof raw.originalName !== 'string' ||
      typeof raw.sizeBytes !== 'number' ||
      !Number.isFinite(raw.sizeBytes)
    ) {
      throw invalid(
        '`source.upload` must be the item `POST /uploads/init` returned as `jobItem`: videoId, storagePath, originalName, sizeBytes.',
      );
    }
    upload = {
      videoId: raw.videoId,
      storagePath: raw.storagePath,
      originalName: raw.originalName,
      sizeBytes: raw.sizeBytes,
    };
  }

  const mode = input.mode === undefined || input.mode === null ? 'range' : input.mode;
  if (!(EYES_MODES as readonly unknown[]).includes(mode)) {
    throw invalid('`mode` must be `range` or `overview`.', { got: String(mode).slice(0, 40) });
  }

  const grain = input.grain === undefined || input.grain === null ? 'shot' : input.grain;
  if (!(EYES_GRAINS as readonly unknown[]).includes(grain)) {
    throw invalid('`grain` must be `shot` or `beat`.', { got: String(grain).slice(0, 40) });
  }

  const flag = (name: 'allowPaid' | 'fresh'): boolean => {
    const value = input[name];
    if (value === undefined || value === null) return false;
    if (typeof value !== 'boolean') throw invalid(`\`${name}\` must be true or false.`);
    return value;
  };
  const allowPaid = flag('allowPaid');
  const fresh = flag('fresh');

  let maxCostUsd: number | null = null;
  if (input.maxCostUsd !== undefined && input.maxCostUsd !== null) {
    if (
      typeof input.maxCostUsd !== 'number' ||
      !Number.isFinite(input.maxCostUsd) ||
      input.maxCostUsd <= 0
    ) {
      throw invalid('`maxCostUsd` must be a positive number of dollars.');
    }
    if (!allowPaid) {
      throw invalid('`maxCostUsd` only applies with `allowPaid: true`.');
    }
    maxCostUsd = input.maxCostUsd;
  }

  let start: number | null = null;
  let end: number | null = null;
  if (mode === 'overview') {
    if (input.start !== undefined && input.start !== null) {
      throw invalid('`start` is for `range` mode only; an `overview` covers the whole video.');
    }
    if (input.end !== undefined && input.end !== null) {
      throw invalid('`end` is for `range` mode only; an `overview` covers the whole video.');
    }
    if (grain === 'beat') throw invalid('`grain: "beat"` is for `range` mode only.');
  } else {
    const rawStart = input.start;
    const rawEnd = input.end;
    if (
      typeof rawStart !== 'number' ||
      typeof rawEnd !== 'number' ||
      !Number.isFinite(rawStart) ||
      !Number.isFinite(rawEnd)
    ) {
      throw invalid('`start` and `end` are required for `range` mode, as numbers of seconds.', {
        start: rawStart ?? null,
        end: rawEnd ?? null,
      });
    }
    start = roundTenth(rawStart);
    end = roundTenth(rawEnd);
    if (start < 0) throw invalid('`start` must not be negative.', { start });
    if (start >= end) throw invalid('`start` must be before `end`.', { start, end });
    const span = roundTenth(end - start);
    if (span < EYES_MIN_SPAN_SECONDS || span > EYES_MAX_SPAN_SECONDS) {
      throw invalid(
        `A range must be ${EYES_MIN_SPAN_SECONDS} to ${EYES_MAX_SPAN_SECONDS} seconds; this one is ${span}.`,
        { supported: { minSeconds: EYES_MIN_SPAN_SECONDS, maxSeconds: EYES_MAX_SPAN_SECONDS }, got: span },
      );
    }
  }

  return { videoId, upload, mode: mode as EyesMode, start, end, grain: grain as EyesGrain, allowPaid, maxCostUsd, fresh };
}

/**
 * The request's id (section 2): the same request is the same id, so a repeat is free.
 *
 * Derived from the account, the **source** (a YouTube id or an `up_` id), `mode`, `start`,
 * `end`, `grain` and the schema version. **Not** from `allowPaid`, `maxCostUsd` or `fresh`:
 * those change how a request is paid for, not what it asks, and the paid retry that
 * `inference_unavailable` invites must reach the same document.
 *
 * `start` and `end` go in as fixed one-decimal strings so `70` and `70.0` and `70.04` are one
 * request. Overview carries no range and no grain: `grain` is range-only.
 */
export function eyesIdFor(input: {
  uid: string;
  sourceKey: string;
  mode: EyesMode;
  start: number | null;
  end: number | null;
  grain: EyesGrain;
  schemaVersion?: number;
}): string {
  const canonical = JSON.stringify([
    input.uid,
    input.sourceKey,
    input.mode,
    input.start === null ? null : input.start.toFixed(1),
    input.end === null ? null : input.end.toFixed(1),
    input.mode === 'overview' ? null : input.grain,
    input.schemaVersion ?? EYES_SCHEMA_VERSION,
  ]);
  return `eyes_${createHash('sha256').update(canonical, 'utf8').digest('hex').slice(0, 16)}`;
}

/**
 * `sha256:` + 32 hex over the stored generation (section 5.1). Moves exactly when the stored
 * state does (`generation` is bumped by every write), and never with wall-clock time.
 *
 * `extra` carries the one thing computed live that changes what a caller should do:
 * `paidOption.wouldPass`. The month's spent dollars are left out on purpose, or the tag would
 * move on every request and a 304 would never happen.
 */
export function eyesVersion(
  eyesId: string,
  attempt: number,
  generation: number,
  extra = '',
): string {
  return `sha256:${createHash('sha256')
    .update(`${eyesId}|${attempt}|${generation}|${extra}`, 'utf8')
    .digest('hex')
    .slice(0, 32)}`;
}

// ----------------------------------------------------------------------- hearing (6.3)

/**
 * What a window's sound is worth.
 *
 * **Frames first.** Sampled frames carry no audio whoever answered. After that, only an answer
 * the API gave from the video file is credited; anything unsaid is not.
 */
export function windowSoundCredit(window: {
  way?: string | null;
  answeredBy?: string | null;
}): EyesWindowSound {
  if (window.way === 'frames') return { credit: 'none', basis: 'frames' };
  if (window.answeredBy === 'api') return { credit: 'credited', basis: 'paid_api_file' };
  return { credit: 'none', basis: 'not_credited' };
}

// ------------------------------------------------------------------------------ building

type Stamp = { toDate(): Date } | Date | null | undefined;

function iso(value: Stamp): string | null {
  if (!value) return null;
  const date = value instanceof Date ? value : typeof value.toDate === 'function' ? value.toDate() : null;
  return date ? date.toISOString() : null;
}

export interface BuildContext {
  worker: { online: boolean; lastSeenAt: string | null };
  /** Computed by the caller for a `inference_unavailable` failure; `null` when unreadable. */
  paidOption: EyesPaidOption | null;
  /** The text of vid2lang's own transcript, for `overview.heard.speech`; `null` if none. */
  transcriptText: string | null;
}

export function failureOut(
  stored: { reason?: unknown; message?: unknown; windows?: unknown } | null | undefined,
  paidOption: EyesPaidOption | null,
): EyesFailureOut {
  const known = isEyesFailureReason(stored?.reason);
  /**
   * **A reason nobody told us about is `invalid_output`, retryable.** The alternative, passing
   * it through, would hand a caller a code its own table cannot classify, and treating an
   * unknown one as final would mislabel a transient failure as permanent. Never derived from
   * the message text.
   */
  const reason: EyesFailureReason = known ? (stored!.reason as EyesFailureReason) : 'invalid_output';
  const message =
    typeof stored?.message === 'string' && stored.message
      ? stored.message
      : 'The request could not be answered.';
  const windows = Array.isArray(stored?.windows)
    ? stored!.windows.filter((n): n is number => Number.isInteger(n) && n >= 0)
    : [];
  const out: EyesFailureOut = {
    reason,
    message: known ? message : `${message} (worker reason: ${String(stored?.reason).slice(0, 60)})`,
    retryable: EYES_FAILURE_RETRYABLE[reason],
    windows,
  };
  if (reason === 'inference_unavailable' && paidOption) out.paidOption = paidOption;
  return out;
}

/** One paid ask of a request: what it is expected to bill and what it is admitted at. */
export interface PaidAsk {
  estimateUsd: number;
  capUsd: number;
}

/**
 * Whether a paid run is likely to **finish**, given what the month has spent: the one rule
 * behind `paidOption.wouldPass`.
 *
 * The worker admits a paid ask only while `spent + billed so far + that ask's cap` fits the
 * limit, one ask after another. So the last ask is the one that binds, and the question is
 * not whether the sum of every cap fits (a ceiling nobody reaches: bills follow usage, and
 * the cap clears the price of the whole output allowance) but whether every
 * ask before the last bills about its estimate and the last is then still admitted at its
 * cap. A single ask (an overview, or a range of one piece) is just `spent + cap`.
 *
 * Advice, not a gate: it can be wrong in either direction, and a request admitted this way
 * can still stop partway at the month limit (it is then `done` with the unasked span in
 * `coverage.gaps`, never a half-failed one).
 */
export function paidWouldPass(spentUsd: number, limitUsd: number, asks: readonly PaidAsk[]): boolean {
  if (!asks.length) return false;
  const last = asks[asks.length - 1]!;
  const billedBefore = asks.slice(0, -1).reduce((sum, ask) => sum + ask.estimateUsd, 0);
  return spentUsd + billedBefore + last.capUsd <= limitUsd + 1e-9;
}

/** Whether a stored request could be started again by posting it. */
export function isRetryableFailure(doc: Pick<EyesRequestDoc, 'status' | 'failure'>): boolean {
  return doc.status === 'failed' && failureOut(doc.failure, null).retryable;
}

function windowsOut(stored: unknown[]): { out: EyesWindowOut[]; bad: boolean } {
  const out: EyesWindowOut[] = [];
  let bad = false;
  for (const [index, raw] of stored.entries()) {
    const parsed = EyesStoredWindow.safeParse(raw);
    if (!parsed.success) {
      bad = true;
      continue;
    }
    const w = parsed.data;
    const made = w.madeFrom;
    out.push({
      index,
      start: w.start,
      end: w.end,
      status: w.status,
      route: w.route ?? null,
      costUsd: w.costUsd,
      billUncertain: w.billUncertain,
      madeFrom: {
        channel: made.answeredBy ?? null,
        service: made.modelSurface ?? null,
        way: made.way ?? null,
        saw: made.saw ?? null,
        fps: made.fps ?? null,
        model: made.model ?? null,
        modelIsDefault: made.modelIsDefault ?? null,
        transcriptLines: made.transcriptLines ?? null,
        clip: made.clip ?? null,
      },
      sound: windowSoundCredit(made),
    });
  }
  return { out, bad };
}

function warningsOut(
  stored: EyesWarning[] | undefined,
  windows: EyesWindowOut[],
  coverage: EyesStoredCoverage | null,
  finished = false,
  allowPaid = false,
): EyesWarning[] {
  const warnings: EyesWarning[] = [];
  const seen = new Set<string>();
  const add = (warning: EyesWarning) => {
    const key = `${warning.code}|${warning.window ?? ''}`;
    if (seen.has(key)) return;
    seen.add(key);
    warnings.push(warning);
  };
  for (const w of stored ?? []) {
    if (w && typeof w.code === 'string' && typeof w.message === 'string') add(w);
  }
  /**
   * The worker names them, and when it does not, the pending entries are enough to name them here: a
   * caller must never have to infer a short answer from a missing tail. Pending cannot mean anything
   * else on a request that is finished.
   */
  const pendingWindows = finished ? windows.filter((w) => w.status === 'pending') : [];
  const unasked = pendingWindows.map((w) => w.index);
  const partwayCodes = ['spend_held_partway', 'inference_unavailable_partway'];
  const named = warnings.some((w) => partwayCodes.includes(w.code));
  const heldPartway = unasked.length > 0 || named;
  if (unasked.length && !named) {
    const span = `${pendingWindows[0]!.start}\u2013${pendingWindows[pendingWindows.length - 1]!.end} s`;
    const count = `${unasked.length} piece${unasked.length === 1 ? '' : 's'}`;
    add(
      allowPaid
        ? {
            code: 'spend_held_partway',
            message: `The month limit or this request's cost ceiling stopped the paid pieces partway: ${count} (${span}) were never asked and are not in this answer.`,
            windows: unasked,
          }
        : {
            code: 'inference_unavailable_partway',
            message: `Nothing could answer the rest without spending, and paid was not allowed: ${count} (${span}) were never answered and are not in this answer.`,
            windows: unasked,
          },
    );
  }
  if (!heldPartway && coverage?.gaps.length && !warnings.some((w) => w.code === 'tail_uncovered')) {
    // A gap is reported, never filled.
    for (const gap of coverage.gaps) {
      warnings.push({
        code: 'tail_uncovered',
        message: `No shot covers ${gap.start}–${gap.end} s.`,
      });
    }
  }
  for (const w of windows) {
    if (w.madeFrom.transcriptLines === 0) {
      add({
        code: 'transcript_missing',
        message: 'No transcript was available for this window; the model was told so.',
        window: w.index,
      });
    }
    if (w.madeFrom.clip && !w.madeFrom.clip.offsetExact) {
      add({
        code: 'offset_inexact',
        message: 'Where the clip began is not exactly known; no time here is held to 1 s.',
        window: w.index,
      });
    }
  }
  return warnings;
}

/**
 * The window an entry was read from, by its start time.
 *
 * Paid ranges arrive in pieces (30 s today, up to ten windows; the size may change), so this has to choose.
 * An entry that falls inside no window (a gap between pieces, or a time the worker placed
 * oddly) is **not** guessed onto the first window: it is the entry's precision that would
 * ride on that guess, so it takes the least trusting reading, and `undefined` here means the
 * caller treats any inexact window as covering it.
 */
function windowAt(windows: readonly EyesWindowOut[], seconds: number): EyesWindowOut | undefined {
  const inside = windows.find((w) => seconds >= w.start - 0.5 && seconds <= w.end + 0.5);
  if (inside) return inside;
  return windows.find((w) => w.madeFrom.clip?.offsetExact === false);
}

/**
 * A time is never better than the clip it was converted from. When a window's clip offset was
 * not exact, **every** `precisionSeconds` in it is null (contract 5.2), whatever the worker
 * wrote.
 */
function withHonestPrecision<T extends { start: number; time: { precisionSeconds: number | null } }>(
  entry: T,
  windows: readonly EyesWindowOut[],
  windowIndex?: number,
): T {
  const window = windowIndex !== undefined ? windows[windowIndex] : windowAt(windows, entry.start);
  if (window?.madeFrom.clip?.offsetExact === false && entry.time.precisionSeconds !== null) {
    return { ...entry, time: { ...entry.time, precisionSeconds: null } };
  }
  return entry;
}

/**
 * The Eyes object (section 5), from what the worker stored.
 *
 * Pure: the caller supplies worker liveness, the budget figure and the transcript text.
 * `null`, never absent, for what a mode or a state cannot have; **absent is reserved for a
 * field inside an entry that was not delivered**, which is `partial`'s to say.
 */
export function buildEyesObject(
  doc: EyesRequestDoc<Stamp>,
  context: BuildContext,
): EyesObject {
  const request = doc.request;
  const base = {
    eyesId: doc.eyesId,
    schemaVersion: doc.schemaVersion,
    videoId: request.source.videoId,
    mode: request.mode,
    createdAt: iso(doc.createdAt),
    updatedAt: iso(doc.updatedAt),
    range:
      request.mode === 'range' && request.start !== null && request.end !== null
        ? { start: request.start, end: request.end }
        : null,
    worker: context.worker,
  };

  const { out: windows, bad: badWindows } = windowsOut(doc.windows ?? []);
  const cost = {
    usd: round6(windows.reduce((sum, w) => sum + w.costUsd, 0)),
    paidUsd: round6(windows.filter((w) => w.route === 'paid').reduce((sum, w) => sum + w.costUsd, 0)),
    windowsPaid: windows.filter((w) => w.route === 'paid' && w.status === 'done').length,
  };
  const empty = { shots: null, movers: null, events: null, onScreenText: null, sound: null, overview: null };

  const failedWith = (stored: Parameters<typeof failureOut>[0], paid: EyesPaidOption | null): EyesObject => {
    const failure = failureOut(stored, paid);
    return {
      ...base,
      status: 'failed',
      version: eyesVersion(doc.eyesId, doc.attempt, doc.generation, failure.paidOption ? `p${failure.paidOption.wouldPass}` : ''),
      failure,
      partial: null,
      warnings: warningsOut(doc.warnings, windows, null),
      windows,
      cost,
      coverage: null,
      ...empty,
    };
  };

  if (doc.status === 'failed') return failedWith(doc.failure, context.paidOption);

  if (doc.status === 'queued' || doc.status === 'running') {
    return {
      ...base,
      status: doc.status,
      version: eyesVersion(doc.eyesId, doc.attempt, doc.generation),
      failure: null,
      partial: null,
      warnings: [],
      windows,
      cost,
      coverage: null,
      ...empty,
    };
  }

  // done
  const parsed = EyesStoredResult.safeParse(doc.result);
  if (!parsed.success || badWindows || !windows.length) {
    /**
     * A `done` the worker wrote that does not validate is not shown. The caller gets a typed,
     * retryable failure instead of a document it cannot trust, and nothing from the bad
     * result escapes (no partial content).
     */
    return failedWith(
      {
        reason: 'invalid_output',
        message: !parsed.success
          ? `The stored answer did not validate: ${parsed.error.issues[0]?.path.join('.') || 'result'}: ${parsed.error.issues[0]?.message ?? 'invalid'}.`
          : 'The stored answer has no readable window.',
        windows: [],
      },
      null,
    );
  }

  const result = parsed.data;
  const credited = windows.map((w) => w.sound.credit !== 'none');
  const anyCredited = credited.some(Boolean);

  const sound: EyesSoundOut | null =
    request.mode === 'range' && anyCredited && result.sound
      ? {
          events: result.sound.events
            .filter((e) => credited[e.window] === true)
            .map((e) => withHonestPrecision(e, windows, e.window)),
          music: result.sound.music.filter((m) => credited[m.window] === true),
        }
      : null;

  const shots =
    request.mode === 'range' && result.shots
      ? result.shots.map((shot, i) => ({ i, ...shot }))
      : null;

  const overview: EyesOverviewOut | null =
    request.mode === 'overview' && result.overview
      ? (() => {
          const window = windows[0]!;
          const heard = window.sound.credit !== 'none' ? (result.overview.heard ?? null) : null;
          const { heard: _discarded, ...rest } = result.overview;
          void _discarded;
          return {
            ...rest,
            heard: {
              speech: context.transcriptText
                ? { source: 'vid2lang_transcript' as const, text: context.transcriptText }
                : null,
              music: heard?.music ?? null,
              sounds: heard?.sounds ?? null,
              credit: window.sound.credit,
            },
          };
        })()
      : null;

  // `sound` that was deliberately removed is not a missing field.
  let partial: EyesPartial | null = doc.partial;
  if (partial) {
    const missing = partial.missing.filter((name) => !(name === 'sound' && !anyCredited));
    partial = missing.length ? { missing, reason: partial.reason } : null;
  }

  return {
    ...base,
    status: 'done',
    version: eyesVersion(doc.eyesId, doc.attempt, doc.generation),
    failure: null,
    partial,
    warnings: warningsOut(doc.warnings, windows, doc.coverage, true, doc.request.allowPaid),
    windows,
    cost,
    coverage: doc.coverage ?? null,
    shots,
    movers:
      request.mode === 'range' && result.movers
        ? result.movers.map((m) => ({
            ...m,
            identity: { scope: 'this_request' as const, acrossRequests: 'not_offered' as const },
          }))
        : null,
    events:
      request.mode === 'range' && result.events
        ? result.events.map((e) => withHonestPrecision(e, windows))
        : null,
    onScreenText:
      request.mode === 'range' && result.onScreenText
        ? result.onScreenText.map((t) => withHonestPrecision(t, windows))
        : null,
    sound,
    // Part boundaries are orientation, never measurement: `precisionSeconds` is null in v1
    // whatever the worker wrote.
    overview: overview ? { ...overview, time: { ...overview.time, precisionSeconds: null } } : null,
  };
}

function round6(n: number): number {
  return Math.round(n * 1e6) / 1e6;
}

export function isTerminal(status: string): boolean {
  return (EYES_TERMINAL as readonly string[]).includes(status);
}
