import type { ReportKind } from './types/report.js';
import type { TimestampLike } from './types/firestore.js';
import type { UploadItem } from './upload.js';
import { GEMINI, estimateEyesUsd, estimateGeminiUsd } from './pricing.js';
import { isUploadId } from './upload.js';

/**
 * A person's own library: the product for anyone who brings their own keys.
 *
 * The archive this project began with is shared: everybody on the allowlist reads all of it, and
 * its jobs run on the site's own Gemini, YouTube and Filmot keys. A visitor gets neither. What
 * they make lives under `libraries/{uid}`, readable by that account and by nobody else, and every
 * call to Google or Filmot is made with a key they gave.
 *
 * **Nothing here may be named `runs`.** Four places read `collectionGroup('runs')` (the budget
 * twice, the retry sweep, the job roll-up) and the rules open that collection group to the whole
 * allowlist, so a visitor's run in a collection of that name would be counted against the site's
 * budget and shown to other people.
 */

export const LIBRARIES = 'libraries';
export const LIBRARY_RUNS = 'libraryRuns';
/** One document per five-minute window of a shot list; each is a Function run of its own. */
export const LIBRARY_WINDOWS = 'libraryWindows';
export const LIBRARY_USAGE = 'libraryUsage';
/** The switch and the limits. Absent means closed, so deploying this opens nothing. */
export const LIBRARY_CONFIG_PATH = 'config/library';

export const LIBRARY_KEY_NAMES = ['gemini', 'youtube', 'filmot'] as const;
export type LibraryKeyName = (typeof LIBRARY_KEY_NAMES)[number];
/** The name a visitor's key is sealed under in `users/{uid}/connectionKeys`. */
export type LibrarySecretName = `library-${LibraryKeyName}`;

export function librarySecretName(name: LibraryKeyName): LibrarySecretName {
  return `library-${name}`;
}

export interface LibraryConfig {
  open: boolean;
  /** Work units one account may start in a UTC day. See `libraryUnits`. */
  unitsPerUserPerDay: number;
  /** Work units everybody together may start in a UTC day: the ceiling on the hosting bill. */
  unitsPerDay: number;
}

export const LIBRARY_DEFAULTS: LibraryConfig = {
  open: false,
  unitsPerUserPerDay: 40,
  unitsPerDay: 300,
};

/** Read the config document, falling back to closed and to the defaults field by field. */
export function libraryConfigFrom(data: Record<string, unknown> | undefined): LibraryConfig {
  const number = (value: unknown, fallback: number) =>
    typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : fallback;
  return {
    open: data?.open === true,
    unitsPerUserPerDay: number(data?.unitsPerUserPerDay, LIBRARY_DEFAULTS.unitsPerUserPerDay),
    unitsPerDay: number(data?.unitsPerDay, LIBRARY_DEFAULTS.unitsPerDay),
  };
}

export const LIBRARY_BATCH_CAP = 20;
export const LIBRARY_KINDS = ['gemini', 'agentic', 'free'] as const satisfies readonly ReportKind[];
export type LibraryKind = (typeof LIBRARY_KINDS)[number];

/** One Function run has nine minutes, and past three hours one request does not fit the model. */
export const LIBRARY_MAX_SECONDS = GEMINI.maxDurationSeconds;
export const LIBRARY_MAX_AGENTIC_SECONDS = 2 * 60 * 60;
export const EYES_WINDOW_SECONDS = 300;

export function eyesWindows(durationSeconds: number): { start: number; end: number }[] {
  const total = Math.floor(durationSeconds);
  const out: { start: number; end: number }[] = [];
  for (let start = 0; start < total; start += EYES_WINDOW_SECONDS) {
    out.push({ start, end: Math.min(total, start + EYES_WINDOW_SECONDS) });
  }
  // A tail too short to cut into shots joins the window before it.
  const last = out[out.length - 1];
  if (out.length > 1 && last && last.end - last.start < 5) {
    out.pop();
    out[out.length - 1]!.end = total;
  }
  return out;
}

/** What a report costs in Function runs: one, and one more per shot-list window. */
export function libraryUnits(kind: LibraryKind, durationSeconds: number): number {
  return kind === 'agentic' ? 1 + eyesWindows(durationSeconds).length : 1;
}

/** Why this video cannot be done in a visitor's library, or null. */
export function libraryRefusal(kind: LibraryKind, durationSeconds: number): string | null {
  const max = kind === 'agentic' ? LIBRARY_MAX_AGENTIC_SECONDS : LIBRARY_MAX_SECONDS;
  if (durationSeconds <= max) return null;
  return `Longer than ${max / 3600} hours, which is the most a ${kind} report can take here.`;
}

/** Frame rate for the pass that writes the words down: sound is what it is for. */
export const TRANSCRIBE_FPS = 0.2;
/** Words, times and JSON for speech at an ordinary pace. An estimate, not a measurement. */
const TRANSCRIBE_OUTPUT_TOKENS_PER_SECOND = 6;

/** What the transcript pass costs on the visitor's own Gemini key. */
export function estimateTranscribeUsd(durationSeconds: number, on: Date = new Date()): number {
  const seconds = Math.max(0, durationSeconds);
  if (!seconds) return 0;
  const after = on > new Date(`${GEMINI.usdPerMillionInput.until}T23:59:59Z`);
  const input = after ? GEMINI.usdPerMillionInput.after : GEMINI.usdPerMillionInput.current;
  const output = after ? GEMINI.usdPerMillionOutput.after : GEMINI.usdPerMillionOutput.current;
  const tokensIn =
    seconds * (GEMINI.videoTokensPerSecond * TRANSCRIBE_FPS + GEMINI.audioTokensPerSecond);
  return (tokensIn * input + seconds * TRANSCRIBE_OUTPUT_TOKENS_PER_SECOND * output) / 1_000_000;
}

/** An estimate of one report on the visitor's own Gemini key, transcript included. */
export function estimateLibraryUsd(
  kind: LibraryKind,
  durationSeconds: number,
  options: { slides?: boolean; on?: Date } = {},
): number {
  const on = options.on ?? new Date();
  const words = estimateTranscribeUsd(durationSeconds, on);
  if (kind === 'free') return words;
  const analysis = estimateGeminiUsd(durationSeconds, on, options.slides ? 0.2 : null);
  return words + analysis + (kind === 'agentic' ? estimateEyesUsd(durationSeconds) : 0);
}

export function libraryDocPath(uid: string): string {
  return `${LIBRARIES}/${uid}`;
}

/** The same object layout as the shared archive, under the visitor's own prefix. */
export function libraryStoragePath(uid: string, path: string): string {
  return `${LIBRARIES}/${uid}/${path}`;
}

/** What `libraries/{uid}` holds. Its owner may read it, so no key is ever on it. */
export interface LibraryDoc<T = TimestampLike> {
  uid: string;
  /** Only the last four characters, so a person can tell which key they saved. */
  keys?: Partial<Record<LibraryKeyName, { last4: string; savedAt: T }>>;
  language?: string;
  filmotQuota?: Record<string, unknown> | null;
}

/** An uploaded file, once Google has it. Nothing of it is kept by this site. */
export interface LibraryUpload extends Pick<UploadItem, 'videoId' | 'originalName'> {
  /** Google's name for the file, `files/…`, in the project the visitor's own key belongs to. */
  fileName: string;
}

export function isLibraryVideoId(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    (/^[\w-]{11}$/.test(value) || (isUploadId(value) && /^up_[a-f0-9]{18}$/.test(value)))
  );
}

/** Remove anything that looks like a key from words that will be stored, logged or shown. */
export function scrubKeys(text: string, keys: readonly (string | null | undefined)[] = []): string {
  let out = text;
  for (const key of keys) if (key) out = out.split(key).join('[key]');
  return out.replace(/AIza[\w-]{10,}/g, '[key]').replace(/([?&]key=)[^&\s"']+/g, '$1[key]');
}
