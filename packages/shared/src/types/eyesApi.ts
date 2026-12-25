import { z } from 'zod';

/**
 * The eyes API (step D): what is stored, what the worker is asked, and what a caller gets.
 *
 * The contract is `docs/EYES-API.md` (draft 3). This file is the interface
 * **between the two halves of the build**: Functions (the routes, the envelope, the hearing
 * guard) and the worker daemon (the model prompt, the window, the typed failures). Neither
 * half imports the other; both read and write the documents described here, and both
 * therefore need the same words for the same thing.
 *
 * The worker is Python and does not import this file. Whatever it writes is validated here
 * on read (`EyesStoredResult`, `EyesStoredWindow`), so a disagreement shows up as a typed
 * `invalid_output` failure in the response instead of as a malformed answer to the caller.
 *
 * Not in the shared package: anything that hashes (`eyesId`, `version`). The package also
 * builds for the browser, and the id and the ETag are Functions' to make.
 */

export const EYES_SCHEMA_VERSION = 1;

// ------------------------------------------------------------------------------ collections

/**
 * `eyesRequests/{eyesId}`: one document per request, written by Functions on `POST` and
 * updated by the worker as the window runs.
 *
 * **Top level, keyed by the deterministic `eyesId`, not under `videos/{videoId}/`.**
 *
 *  - Idempotency is a *create-if-absent on a known key*, in one transaction. A subcollection
 *    would have to be found by query first, and "query, then create" is the race that makes
 *    two identical requests both start work (and both bill).
 *  - A request belongs to an account and may have no `videos` document at all: an upload
 *    posted straight to `POST /eyes` is described blind and never becomes a report.
 *  - Not `reports/`: that namespace means "a finished, rendered report", and a request is
 *    neither finished nor rendered while it is queued.
 *
 * Server-only. `firestore.rules` denies every client read and write; the only readers are
 * the API and the worker, both with admin credentials.
 */
export const EYES_REQUESTS = 'eyesRequests';

/**
 * `eyesSpend/{eyesId}__{attempt}`: the paid money one attempt has spent, for the month's cap.
 *
 * **Its own collection because `fresh` and a retry reuse the `eyesId`.** Both start a new
 * attempt on the same request document, and a total kept on that document would be
 * overwritten (or reset) by the attempt that follows a billed one: the $25 pool would forget
 * money it had spent. One document per attempt makes the sum over a month a plain equality
 * query on `month`, and nothing can erase it by reusing an id.
 *
 * Written by the worker only. The month's total the cap reads is
 * `Σ runs.usage.estimatedCostUsd (existing)  +  Σ eyesSpend.paidUsd where month == 'YYYY-MM'`;
 * **the worker's own cap check must count both** or eyes spend is invisible to a cap
 * that is supposed to be one pool.
 */
export const EYES_SPEND = 'eyesSpend';

export interface EyesSpendDoc<T = unknown> {
  eyesId: string;
  attempt: number;
  ownerUid: string;
  /** UTC `YYYY-MM` of the moment the attempt began: the month its money is counted in. */
  month: string;
  /**
   * Billed paid dollars this attempt: the sum of its windows' `costUsd`, **a floor** when any
   * window is `billUncertain`. Rewritten (not incremented) after every paid window, so a
   * crashed worker leaves the last figure it knew rather than none.
   */
  paidUsd: number;
  /** The part of `paidUsd` ledgered to a user's own OpenRouter spend; the pot subtracts it. */
  ledgeredUsd?: number;
  /**
   * Set (to the user's uid) when the attempt was paid for by a user's own means rather than the
   * owner's keys. The pot skips any attempt that has it. Written by the worker from the task's
   * `uid`, which Functions stamps only for a user with something of their own connected.
   */
  billedToUid?: string;
  billUncertain: boolean;
  updatedAt: T;
}

export function eyesSpendDocId(eyesId: string, attempt: number): string {
  return `${eyesId}__${attempt}`;
}

/** `YYYY-MM`, UTC. One definition, so Functions and the worker bucket a month the same way. */
export function eyesMonth(at: Date): string {
  return `${at.getUTCFullYear()}-${String(at.getUTCMonth() + 1).padStart(2, '0')}`;
}

// ------------------------------------------------------------------------------------ limits

/** Seconds. The worker's window is 300 s, so one window: v1 has no cross-window identity. */
export const EYES_MIN_SPAN_SECONDS = 2;
export const EYES_MAX_SPAN_SECONDS = 300;
export const EYES_MAX_OVERVIEW_SECONDS = 3600;
/** Open (`queued` or `running`) requests one key may hold. */
export const EYES_MAX_OPEN_PER_KEY = 4;
/** A stored result, and an upload's media, are kept this long (contract section 8). */
export const EYES_RETENTION_DAYS = 30;
/** Times are rounded to this many seconds in the id and in the request. */
export const EYES_TIME_STEP_SECONDS = 0.1;

/**
 * The paid window cap rule, mirrored from `eyes.window_cap_usd` in the worker:
 * `min(MAX_CAP_USD, AGENTIC_OVERRUN × estimate)`.
 *
 * The rule itself lives in Python and in `functions/src/lib/geminiEyes.ts`; Functions reuses
 * those (`eyesWindowCapUsd`), and this comment is here so a change to one is looked for in
 * the other. Named in this file so the figure `paidOption.capUsd` is derived from is not a
 * literal in a route.
 */
export const EYES_WINDOW_CAP_RULE = 'min($15, 3 x estimate)';

// ------------------------------------------------------------------------ request, as stored

export const EYES_MODES = ['range', 'overview'] as const;
export type EyesMode = (typeof EYES_MODES)[number];

export const EYES_GRAINS = ['shot', 'beat'] as const;
export type EyesGrain = (typeof EYES_GRAINS)[number];

/**
 * Where the media comes from, resolved by Functions so the worker never parses a request.
 *
 *  - `youtube`: an 11-character id; the worker downloads it (yt-dlp, 3 attempts).
 *  - `upload`: a file already in our bucket at `storagePath`, which the worker reads
 *    directly. `ownsMedia` is true when the request itself brought the file (`source.upload`)
 *    and so is responsible for deleting it once terminal; false when the file belongs to an
 *    uploaded video that already has a `videos/` document and its own sweep.
 */
export type EyesSource =
  | { kind: 'youtube'; videoId: string }
  | {
      kind: 'upload';
      videoId: string;
      storagePath: string;
      originalName: string;
      sizeBytes: number;
      ownsMedia: boolean;
    };

/** The request as validated and normalised: what the worker reads to know what to do. */
export interface EyesRequestParams {
  source: EyesSource;
  mode: EyesMode;
  /** Seconds on the video's own timeline, rounded to 0.1. Both `null` on `overview`. */
  start: number | null;
  end: number | null;
  grain: EyesGrain;
  allowPaid: boolean;
  /** `null` is "the worker's per-window cap". Only ever non-null with `allowPaid`. */
  maxCostUsd: number | null;
  /** Seconds, when Functions knew it (YouTube metadata or the `videos` document); else null. */
  durationSeconds: number | null;
}

// -------------------------------------------------------------------------------- statuses

export const EYES_STATUSES = ['queued', 'running', 'done', 'failed'] as const;
export type EyesStatus = (typeof EYES_STATUSES)[number];
export const EYES_TERMINAL: readonly EyesStatus[] = ['done', 'failed'];

// ------------------------------------------------------------------------------- failures

/**
 * Typed failure reasons (contract section 7) and whether a retry could help.
 *
 * **Functions derives `retryable` from this table; the worker writes only `reason`.** One
 * table, so the meaning of "retryable" cannot drift between the two halves, and a reason the
 * worker invents that is not here is read as `invalid_output` (retryable) rather than as a
 * permanent refusal: a new failure mode must never arrive mislabelled as final.
 */
export const EYES_FAILURE_RETRYABLE = {
  video_unavailable: false,
  fetch_failed: true,
  blocked_prohibited: false,
  blocked_recitation: false,
  inference_unavailable: true,
  spend_held: true,
  invalid_output: true,
  too_long_for_overview: false,
  /**
   * The range lies past the end of the file. Known at POST for a YouTube video and for an
   * upload that already has a `videos/` document; for an upload that came with the request
   * only the worker learns the duration, so it writes this, naming the real duration.
   * Never retryable: the same range is beyond the same file.
   */
  range_beyond_video: false,
  timed_out: true,
} as const satisfies Record<string, boolean>;

export type EyesFailureReason = keyof typeof EYES_FAILURE_RETRYABLE;

export const EYES_FAILURE_REASONS = Object.keys(EYES_FAILURE_RETRYABLE) as EyesFailureReason[];

export function isEyesFailureReason(value: unknown): value is EyesFailureReason {
  return typeof value === 'string' && Object.hasOwn(EYES_FAILURE_RETRYABLE, value);
}

/**
 * What the worker writes on `failed`. No `retryable`: see `EYES_FAILURE_RETRYABLE`.
 * `windows` are indexes into `windows[]`, `[]` when the request failed before any window.
 */
export interface EyesStoredFailure {
  reason: string;
  message: string;
  windows: number[];
}

// ---------------------------------------------------------------------------- warnings

export const EYES_WARNING_CODES = [
  'tail_uncovered',
  'spend_held_partway',
  'inference_unavailable_partway',
  'clipped_to_window',
  'transcript_missing',
  'offset_inexact',
  'identity_not_offered',
  'grain_order_only',
] as const;

export interface EyesWarning {
  code: string;
  message: string;
  window?: number;
  /** `spend_held_partway` and `inference_unavailable_partway`: the indexes of the `windows[]` entries never asked. */
  windows?: number[];
}

// ---------------------------------------------------------------- the judgement vocabulary

/**
 * Every judgement call: `{ text, certainty }`, and `cannot_tell` **if and only if** the text
 * is null. The "not visible / cannot tell" marker is a full answer, and a model that
 * cannot see a mover's feet must say so rather than be graded on a plausible sentence.
 */
export const EyesCertainty = z.enum(['clear', 'unsure', 'cannot_tell']);
export type EyesCertainty = z.infer<typeof EyesCertainty>;

const judgedFields = {
  text: z.string().min(1).nullable(),
  certainty: EyesCertainty,
};
const cannotTellIffNull = (value: { text: string | null; certainty: string }) =>
  (value.certainty === 'cannot_tell') === (value.text === null);
const CANNOT_TELL_MESSAGE = '`cannot_tell` goes with `text: null`, and only with it';

export const EyesJudged = z.object(judgedFields).refine(cannotTellIffNull, CANNOT_TELL_MESSAGE);
export type EyesJudged = z.infer<typeof EyesJudged>;

/** `facing` v1 is camera-relative only; a room-relative value is a contract break. */
export const EyesFramedJudged = z
  .object({ frame: z.literal('camera_relative'), ...judgedFields })
  .refine(cannotTellIffNull, CANNOT_TELL_MESSAGE);
export type EyesFramedJudged = z.infer<typeof EyesFramedJudged>;

// ---------------------------------------------------------------------------------- time

export const EYES_TIME_BASES = [
  'model_read_clock',
  'frame_index',
  'shot_boundary',
  'transcript_line',
  'order_only',
] as const;
export type EyesTimeBasis = (typeof EYES_TIME_BASES)[number];

/**
 * How a time was got, and how far to trust it. **Never better than 1 s**, and `null` where
 * it cannot be said (`order_only`, or a window whose clip offset was not exact).
 *
 * `precisionSeconds < 1` fails the parse: a precision the project has not measured is not
 * something to publish.
 */
export const EyesTime = z.object({
  basis: z.enum(EYES_TIME_BASES),
  precisionSeconds: z.number().min(1).nullable(),
});
export type EyesTime = z.infer<typeof EyesTime>;

// ----------------------------------------------------------------------------- content

/**
 * Closed vocabularies, with `null` for "cannot tell". Callers must tolerate a value outside
 * the list (and the stored schema accepts any string so a new value is not a failed parse);
 * the lists are the part most likely to grow.
 */
export const EYES_CAMERA_VOCAB = {
  size: ['extreme_wide', 'wide', 'medium', 'close', 'extreme_close', 'insert'],
  angle: ['eye_level', 'high', 'low', 'overhead', 'dutch'],
  movement: ['static', 'pan', 'tilt', 'zoom', 'track', 'handheld', 'other'],
  transitionIn: ['cut', 'dissolve', 'fade', 'wipe', 'none'],
} as const;

export const EyesCamera = z.object({
  size: z.string().nullable(),
  angle: z.string().nullable(),
  movement: z.string().nullable(),
  transitionIn: z.string().nullable(),
});
export type EyesCamera = z.infer<typeof EyesCamera>;

/**
 * One mover in one shot (section 5.4.1). Every field but `id` is **optional: absent means
 * "not delivered"** and is listed in `partial.missing`; `cannot_tell` with `text: null` is a
 * *delivered* answer. Delivery order, if one prompt cannot carry all six:
 * doing, position, attention, manner, travel, speaking.
 */
export const EyesShotMover = z.object({
  id: z.string().min(1),
  doing: EyesJudged.optional(),
  manner: EyesJudged.optional(),
  position: EyesFramedJudged.optional(),
  travel: EyesFramedJudged.optional(),
  attention: EyesJudged.optional(),
  speaking: EyesJudged.optional(),
});
export type EyesShotMover = z.infer<typeof EyesShotMover>;

/**
 * A shot as the worker writes it: **absolute seconds already** (the worker converts once),
 * in absolute order. `i` is not stored; Functions assigns it from the array position, which
 * is also what `events[].shot` indexes. **Functions never drops or reorders a shot**, so the
 * index a worker wrote is the index a caller reads.
 */
export const EyesStoredShot = z.object({
  start: z.number().min(0),
  end: z.number().min(0),
  visible: z.string().min(1),
  /** Absent: not delivered (`partial.missing` has `camera`). */
  camera: EyesCamera.optional(),
  /** Absent: not delivered. `[]` means "no mover visible in this shot". */
  movers: z.array(EyesShotMover).optional(),
});
export type EyesStoredShot = z.infer<typeof EyesStoredShot>;

export const EYES_MOVER_KINDS = ['person', 'animal', 'machine', 'object', 'group'] as const;

export const EyesStoredMover = z.object({
  /** `m1`, `m2`, ... stable within this request and meaningless outside it. */
  id: z.string().min(1),
  /** Any string: callers tolerate kinds beyond `EYES_MOVER_KINDS`. */
  kind: z.string().min(1),
  /** `kind: "group"` only: a rough size in words ("a dozen"). */
  groupSize: z.string().min(1).optional(),
  label: z.string().min(1),
  look: z.string().min(1),
  firstSeen: z.number().min(0),
  manner: z.object({
    energy: EyesJudged,
    tempo: EyesJudged,
    weight: EyesJudged,
    hesitation: EyesJudged,
    comicTiming: EyesJudged,
  }),
  facing: EyesFramedJudged,
});
export type EyesStoredMover = z.infer<typeof EyesStoredMover>;

export const EyesStoredEvent = z.object({
  id: z.string().min(1),
  /** Index into `shots`. The worker guard has already dropped events outside that shot. */
  shot: z.number().int().min(0),
  mover: z.string().min(1).nullable(),
  what: z.string().min(1),
  start: z.number().min(0),
  end: z.number().min(0).nullable(),
  /** Required. An event with no stated way its time was got is not published. */
  time: EyesTime,
});
export type EyesStoredEvent = z.infer<typeof EyesStoredEvent>;

export const EyesStoredOnScreenText = z.object({
  /** Exactly as it appears: original script, no paraphrase, no translation. */
  text: z.string().min(1),
  start: z.number().min(0),
  end: z.number().min(0),
  time: EyesTime,
});
export type EyesStoredOnScreenText = z.infer<typeof EyesStoredOnScreenText>;

/**
 * Sound, as the worker writes it. **Every entry names its `window`**, and Functions keeps an
 * entry only when that window is credited with hearing (section 6.3): the worker is
 * not trusted to decide it. A worker should not ask for sound on a route that cannot be
 * credited (W7), but one that wrote it anyway is dropped here, not repaired.
 */
export const EyesStoredSoundEvent = z.object({
  window: z.number().int().min(0),
  start: z.number().min(0),
  /** `null` for a point sound (a click), as for `events`. */
  end: z.number().min(0).nullable(),
  kind: z.string().min(1),
  words: z.string().min(1),
  time: EyesTime,
});
export type EyesStoredSoundEvent = z.infer<typeof EyesStoredSoundEvent>;

export const EyesStoredMusic = z.object({
  window: z.number().int().min(0),
  start: z.number().min(0),
  end: z.number().min(0),
  playing: z.boolean(),
  words: z.string().min(1).nullable(),
});
export type EyesStoredMusic = z.infer<typeof EyesStoredMusic>;

export const EyesStoredSound = z.object({
  events: z.array(EyesStoredSoundEvent),
  music: z.array(EyesStoredMusic),
});
export type EyesStoredSound = z.infer<typeof EyesStoredSound>;

/** `overview`: one whole-file ask (section 5.9). `heard.speech` and `credit` are Functions'. */
export const EyesStoredOverview = z.object({
  arc: z.string().min(1),
  parts: z.array(
    z.object({
      start: z.number().min(0),
      end: z.number().min(0),
      title: z.string().min(1),
      summary: z.string().min(1),
    }),
  ),
  turns: z.array(z.object({ at: z.number().min(0), what: z.string().min(1) })),
  ending: z.string().min(1),
  cast: z.array(
    z.object({
      label: z.string().min(1),
      look: z.string().min(1),
      kind: z.string().min(1),
      role: z.string().min(1),
      firstSeen: z.number().min(0),
    }),
  ),
  /** Kept only when the (single) window is credited; the worker writes what it was given. */
  heard: z
    .object({
      music: z.object({ text: z.string().min(1) }).nullable().optional(),
      sounds: z.object({ text: z.string().min(1) }).nullable().optional(),
    })
    .nullable()
    .optional(),
  /** `precisionSeconds: null` in v1: part boundaries are orientation. */
  time: EyesTime,
});
export type EyesStoredOverview = z.infer<typeof EyesStoredOverview>;

/**
 * What the worker writes to `eyesRequests/{id}.result`. Content only: provenance is in
 * `windows`, the envelope is Functions'. A field that is `undefined` is **not delivered** and
 * is named in `partial.missing`; an empty array is a real answer ("none were described").
 *
 * `range` mode fills `shots`, `movers`, `events`, `onScreenText`, `sound`; `overview` mode
 * fills `overview` alone. A worker never writes a field its mode does not own.
 */
export const EyesStoredResult = z.object({
  shots: z.array(EyesStoredShot).optional(),
  movers: z.array(EyesStoredMover).optional(),
  events: z.array(EyesStoredEvent).optional(),
  onScreenText: z.array(EyesStoredOnScreenText).optional(),
  sound: EyesStoredSound.optional(),
  overview: EyesStoredOverview.optional(),
});
export type EyesStoredResult = z.infer<typeof EyesStoredResult>;

/** The fields `partial.missing` may name. */
export const EYES_CONTENT_FIELDS = [
  'shots',
  'movers',
  'events',
  'onScreenText',
  'sound',
  'overview',
  'camera',
  'shots.movers',
] as const;

export interface EyesPartial {
  missing: string[];
  reason: string;
}

// ---------------------------------------------------------------------------- windows

/**
 * One window's provenance, as the worker stores it.
 */
export const EyesStoredWindow = z.object({
  /** Absolute seconds of this window on the video's timeline. */
  start: z.number().min(0),
  end: z.number().min(0),
  status: z.enum(['done', 'failed', 'pending']),
  route: z.enum(['paid']).nullable().optional(),
  /** This window's own billed figure. A floor when `billUncertain`. */
  costUsd: z.number().min(0).default(0),
  billUncertain: z.boolean().default(false),
  madeFrom: z
    .object({
      /** `api`: the model was asked over an API with the file. */
      answeredBy: z.string().nullable().optional(),
      /** The service that was asked: `openrouter`. */
      modelSurface: z.string().nullable().optional(),
      /** `file` | `frames`. **null is never read as `file`.** */
      way: z.string().nullable().optional(),
      /** Unsaid is never shown as visual. */
      saw: z.string().nullable().optional(),
      fps: z.number().nullable().optional(),
      model: z.string().nullable().optional(),
      modelIsDefault: z.boolean().nullable().optional(),
      /** null: none sent; 0: an empty one sent; the count otherwise. */
      transcriptLines: z.number().int().min(0).nullable().optional(),
      /** Times were converted from this once. */
      clip: z
        .object({ startSeconds: z.number().min(0), offsetExact: z.boolean() })
        .nullable()
        .optional(),
    })
    .default({}),
});
export type EyesStoredWindow = z.infer<typeof EyesStoredWindow>;

export interface EyesStoredCoverage {
  complete: boolean;
  gaps: { start: number; end: number }[];
  droppedEntries: number;
}

// ------------------------------------------------------------------- the request document

export interface EyesRequestDoc<T = unknown> {
  eyesId: string;
  schemaVersion: number;
  ownerUid: string;
  /** The key that created it, for the open-requests limit. Never returned. */
  keyId: string;
  /** UTC `YYYY-MM` of creation, for retention bookkeeping. Spend is in `eyesSpend`. */
  month: string;

  /**
   * **Fencing.** Starts at 1. `fresh`, or a re-post of a retryable `failed` request, bumps it
   * and queues a new task carrying the new number. A worker write whose task `attempt` is not
   * this value is stale (a superseded run still finishing) and **must not be applied**:
   * condition every write on it, in the same transaction that reads it.
   */
  attempt: number;
  /**
   * Bumped by **every** write, by Functions and by the worker alike
   * (`FieldValue.increment(1)` / `firestore.Increment(1)`). `version` in the response is a
   * hash over `(eyesId, attempt, generation)`, so it moves exactly when the stored state does
   * and never with wall-clock time.
   */
  generation: number;

  status: EyesStatus;
  createdAt: T;
  updatedAt: T;
  startedAt: T | null;
  finishedAt: T | null;

  /** The task Functions queued for this attempt. */
  taskId: string;
  request: EyesRequestParams;

  /** One per window; `[]` until the first window is planned. Length 1 in v1. */
  windows: z.input<typeof EyesStoredWindow>[];
  /** The content, once there is any. `null` while queued, and on a failure with no answer. */
  result: z.input<typeof EyesStoredResult> | null;
  coverage: EyesStoredCoverage | null;
  /** Worker-originated warnings. Functions adds its own (`transcript_missing`...). */
  warnings: EyesWarning[];
  /** A `done` result missing a field it asked for. Absent fields never become empty lists. */
  partial: EyesPartial | null;
  failure: EyesStoredFailure | null;

  /**
   * An upload that came with the request (`source.upload`) is held until the request is
   * terminal. `true` while its object is still in the bucket; the sweep (`sweepEyes`)
   * deletes it and clears this. Absent / false for a YouTube source and for an upload that
   * has its own `videos/` document.
   */
  uploadMediaPending?: boolean;
  uploadDeletedAt?: T | null;
}

// ----------------------------------------------------------------------------- the task

/**
 * The tasks Functions queues, claimed by the worker from `tasks/` like any other.
 *
 * Two types so the worker can route a range window and a whole-file overview to different
 * handlers (and later to different concurrency) without reading the document first.
 */
export const EYES_TASK_TYPES = ['eyes_range', 'eyes_overview'] as const;
export type EyesTaskType = (typeof EYES_TASK_TYPES)[number];

/**
 * `TaskDoc.payload` for both types. **Everything else the worker needs is in
 * `eyesRequests/{eyesId}.request`**; the payload is only the pointer and the fence, so a
 * request and its task cannot disagree about what was asked.
 *
 * `TaskDoc` fields for these tasks: `videoId` is `source.videoId`; `jobId` and `runId` are
 * `null` (no job, no run: that is what makes a range request not a report).
 */
export interface EyesTaskPayload {
  eyesId: string;
  attempt: number;
}

export function eyesTaskTypeFor(mode: EyesMode): EyesTaskType {
  return mode === 'overview' ? 'eyes_overview' : 'eyes_range';
}

// ------------------------------------------------------------------- the response

/**
 * What a caller gets. **Illustrative of the contract, which is `docs/EYES-API.md` section 5**;
 * these types are the program-readable form and are generated by `buildEyesObject` in
 * Functions, never by the worker.
 */
export interface EyesTimed {
  start: number;
  end: number | null;
  time: EyesTime;
}

export interface EyesWindowSound {
  credit: 'credited' | 'none';
  basis: 'paid_api_file' | 'frames' | 'not_credited';
}

export interface EyesWindowOut {
  index: number;
  start: number;
  end: number;
  status: 'done' | 'failed' | 'pending';
  route: 'paid' | null;
  costUsd: number;
  billUncertain: boolean;
  madeFrom: {
    channel: string | null;
    service: string | null;
    way: string | null;
    saw: string | null;
    fps: number | null;
    model: string | null;
    modelIsDefault: boolean | null;
    transcriptLines: number | null;
    clip: { startSeconds: number; offsetExact: boolean } | null;
  };
  sound: EyesWindowSound;
}

export interface EyesPaidOption {
  estimatedCostUsd: number;
  capUsd: number;
  month: { spentUsd: number; limitUsd: number };
  wouldPass: boolean;
}

export interface EyesFailureOut {
  reason: EyesFailureReason;
  message: string;
  retryable: boolean;
  windows: number[];
  /** `inference_unavailable` only. */
  paidOption?: EyesPaidOption;
}

export interface EyesCostOut {
  usd: number;
  paidUsd: number;
  windowsPaid: number;
}

export interface EyesMoverOut extends EyesStoredMover {
  identity: { scope: 'this_request'; acrossRequests: 'not_offered' };
}

export interface EyesShotOut extends EyesStoredShot {
  i: number;
}

export interface EyesSoundOut {
  events: (EyesStoredSoundEvent & { window: number })[];
  music: EyesStoredMusic[];
}

export interface EyesOverviewOut extends Omit<EyesStoredOverview, 'heard'> {
  heard: {
    speech: { source: 'vid2lang_transcript'; text: string } | null;
    music: { text: string } | null;
    sounds: { text: string } | null;
    credit: EyesWindowSound['credit'];
  };
}

/** The Eyes object. `null`, never absent, for what a mode or a failure cannot have. */
export interface EyesObject {
  eyesId: string;
  schemaVersion: number;
  videoId: string;
  mode: EyesMode;
  status: EyesStatus;
  version: string;
  createdAt: string | null;
  updatedAt: string | null;
  range: { start: number; end: number } | null;
  worker: { online: boolean; lastSeenAt: string | null };
  failure: EyesFailureOut | null;
  partial: EyesPartial | null;
  warnings: EyesWarning[];
  windows: EyesWindowOut[];
  cost: EyesCostOut;
  coverage: EyesStoredCoverage | null;
  shots: EyesShotOut[] | null;
  movers: EyesMoverOut[] | null;
  events: EyesStoredEvent[] | null;
  onScreenText: EyesStoredOnScreenText[] | null;
  sound: EyesSoundOut | null;
  overview: EyesOverviewOut | null;
}
