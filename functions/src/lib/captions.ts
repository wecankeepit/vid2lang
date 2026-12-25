/**
 * The captions view of a transcript, for V-tour.
 *
 * The contract is `docs/CAPTIONS-API.md`; this is the part of it that is a decision rather
 * than plumbing, kept out of the route so it can be tested without an emulator.
 *
 * Two of these rules exist because the obvious implementation would have been wrong in a way
 * nobody would notice until a tour stop played the wrong thing.
 */

import { createHash } from 'node:crypto';
import {
  buildCues,
  WORKER_STALE_AFTER_SECONDS,
  type Transcript,
  type TranscriptFailureReason,
  type TranscriptSource,
  TRANSCRIPT_FAILURE_RETRYABLE,
} from '@vid2lang/shared';

/**
 * Sources that are a record of what was said — **an allowlist, deliberately**.
 *
 * vid2lang also stores transcripts that are not speech: `gemini_nonverbatim` is an analysis
 * model's own account of a video, written so a report has words in it before captions exist.
 * That is useful in a report and wrong as captions — a tour stop would play invented wording
 * under the picture with nothing admitting it.
 *
 * Naming the acceptable sources rather than the unacceptable ones means a non-verbatim
 * source added later is excluded **by default**, instead of being served as captions until
 * somebody notices. A denylist would have had to be remembered; this has to be chosen.
 */
export const VERBATIM_SOURCES: ReadonlySet<string> = new Set<TranscriptSource>([
  'youtube_manual',
  'youtube_auto',
  'whisper_large_v3',
  'whisper_medium',
  'whisper_small',
  'whisper_base',
  'whisper_tiny',
  // It writes what was said, fillers included, so it is speech and servable as captions; it is
  // not Whisper and must not be named so.
  'audio_transcript',
]);

export function isVerbatim(source: string | null | undefined): boolean {
  return Boolean(source) && VERBATIM_SOURCES.has(source as string);
}

/** `none_no_speech` is a real answer about a video, and it is not captions. */
export const NO_SPEECH_SOURCE = 'none_no_speech';

export type CaptionsStatus = 'queued' | 'running' | 'done' | 'failed';

export interface WorkerLiveness {
  online: boolean;
  lastSeenAt: string | null;
}

/**
 * Whether any worker is alive, over **every** document in `workers/`.
 *
 * Never a lookup by hostname. The documents are keyed by host and the host comes from DHCP:
 * the same Mac mini has written under both `Example-Mac-mini.local` and `Example-Mini.lan`
 * after a network change between restarts, and both documents are in the collection now. A
 * reader that looked up one name would have reported a healthy worker as offline for as long
 * as the name stayed changed, for a reason invisible from outside the machine.
 *
 * Stale documents from former names are left alone; they are simply not fresh.
 */
export function workerLiveness(
  lastSeenAts: readonly (Date | null | undefined)[],
  now: Date = new Date(),
): WorkerLiveness {
  const seen = lastSeenAts.filter((d): d is Date => d instanceof Date);
  if (!seen.length) return { online: false, lastSeenAt: null };
  const freshest = seen.reduce((a, b) => (a.getTime() > b.getTime() ? a : b));
  return {
    online: now.getTime() - freshest.getTime() < WORKER_STALE_AFTER_SECONDS * 1000,
    lastSeenAt: freshest.toISOString(),
  };
}

/**
 * The cache key for a tour package.
 *
 * **Over the content this endpoint actually returns**: every cue, and the title and
 * description in both languages.
 *
 * The contract's build note proposed the transcript object's Storage generation plus the
 * translation timestamps. This is the same idea with the gaps closed. Storage generation is
 * unavailable in the local storage backend the tests run against, and the obvious substitute
 * — `transcriptFingerprint` — covers a segment's start, speaker and text but **not its
 * end**, so a re-transcription that moved only cue endings would not change it.
 *
 * Hashing the response has no such gap by construction: the version changes exactly when
 * what the caller receives changes, including the title and description translations, which
 * live on the video document rather than inside the transcript object.
 *
 * Never from wall-clock time: a cache key that moves on its own is not a cache key.
 */
export function captionsVersion(parts: {
  cues: readonly Cue[];
  title?: { original?: string | null; translated?: string | null } | null;
  description?: { original?: string | null; translated?: string | null } | null;
}): string {
  const hash = createHash('sha256');
  const feed = (value: string | null | undefined) => {
    // A separator, because without one ('AB','') and ('A','B') hash alike — and a title
    // edited to end in what the description began with would not change the version.
    hash.update(value ?? '');
    hash.update('\u0000');
  };
  for (const cue of parts.cues) {
    feed(String(cue.i));
    feed(String(cue.start));
    // `end` is in here and is the reason this hashes the response rather than reusing
    // `transcriptFingerprint`: that fingerprint covers a segment's start, speaker and text
    // but not its end, so a re-transcription that moved only cue endings would leave it
    // unchanged — and V-tour would keep caption timing that no longer matches the video.
    feed(String(cue.end));
    feed(cue.original);
    feed(cue.translated);
  }
  feed(parts.title?.original);
  feed(parts.title?.translated);
  feed(parts.description?.original);
  feed(parts.description?.translated);
  return `sha256:${hash.digest('hex').slice(0, 32)}`;
}

/**
 * Whether a client's `If-None-Match` names the version we hold.
 *
 * **Tolerant on the way in, strict on the way out**, because what a client echoes back is
 * not always what we sent. An intermediary may weaken a validator to `W/"…"` or append
 * `-gzip` to it for a compressed representation, and a client that faithfully returns what
 * it received would then never match a bare comparison — every conditional request would
 * answer `200`, and **nobody would notice**, because a 304 that silently becomes a 200 still
 * works and merely stops saving anything.
 *
 * Handled here: a comma-separated list, the `W/` weak prefix, quotes, any trailing suffix
 * an intermediary adds after the version, and `*`.
 *
 * **Measured, so that the reasoning above is not mistaken for an observation:** through the
 * real Firebase Hosting rewrite the `ETag` comes back byte-identical — not weakened, not
 * suffixed. None of this tolerance was needed in the response direction. It is kept as
 * defence, not as a fix for something seen. What *is* broken is the request direction, and
 * no amount of tolerance here reaches it: see `IF_NONE_MATCH_PARAM`.
 */
export function etagMatches(ifNoneMatch: string | undefined, version: string): boolean {
  if (!ifNoneMatch || !version) return false;
  for (const raw of ifNoneMatch.split(',')) {
    let tag = raw.trim();
    if (tag === '*') return true;
    if (tag.startsWith('W/')) tag = tag.slice(2);
    // Quotes are stripped rather than required: RFC 9110 says a tag is quoted, and a client
    // that drops them is still plainly naming the same version.
    if (tag.startsWith('"')) tag = tag.slice(1);
    const closing = tag.lastIndexOf('"');
    if (closing !== -1) tag = tag.slice(0, closing);
    // `sha256:…-gzip`. The suffix describes the representation an intermediary served, not
    // a different set of captions, so the version in front of it is what identifies them.
    if (tag === version || tag.startsWith(`${version}-`)) return true;
  }
  return false;
}

/** The header value, quoted as RFC 9110 requires. */
export function etagFor(version: string): string {
  return `"${version}"`;
}

/**
 * The query parameter that stands in for `If-None-Match`.
 *
 * **Because Firebase Hosting does not forward the header to a rewritten Function.** Measured
 * against the deployed service: `If-None-Match: *` — which `etagMatches` accepts
 * unconditionally — was answered `304` on the direct Cloud Run URL and `200` through
 * `your-project-id.web.app`, while Hosting's own static files answered `304`. So Hosting performs
 * conditional requests for what it serves itself and drops the condition on the rewrite hop.
 * V-tour reaches this API through that hop, so without this parameter it has no conditional
 * request at all — and would never have been told, because a 304 that becomes a 200 keeps
 * working and merely stops saving anything.
 *
 * `ifNoneMatch` rather than `version`, deliberately. It names the HTTP semantic it replaces,
 * so a reader who knows the header knows this takes a list, a weak tag and `*` as well.
 * `version` is already the name of this field **in the response body**, and a request
 * parameter called `version` reads as "serve me this version" — a request to fetch a
 * particular one, which this is not and which would be a reasonable thing to add later.
 * Leaving that name free avoids building a collision.
 */
export const IF_NONE_MATCH_PARAM = 'ifNoneMatch';

/**
 * Whether the caller already holds `version`, from the header **or** the query parameter.
 *
 * One function so both routes check both places. Two call sites each remembering to check
 * twice is the shape of defect this project keeps finding: the conditional would work on
 * `openapi.json` and silently not on captions, and only the route nobody depends on is the
 * one that can be tested without a key.
 *
 * Either source is enough. The header is still honoured because it is correct HTTP and it
 * works on a direct call; the parameter is what survives Hosting.
 */
export function conditionalMatches(
  version: string | null | undefined,
  from: {
    headers?: Record<string, string | undefined>;
    query?: Record<string, string | undefined>;
  },
): boolean {
  if (!version) return false;
  return (
    etagMatches(from.headers?.['if-none-match'], version) ||
    etagMatches(from.query?.[IF_NONE_MATCH_PARAM], version)
  );
}

export interface Cue {
  i: number;
  start: number;
  end: number;
  original: string;
  translated: string | null;
}

/**
 * Cues overlapping `[start, end]`, with their own absolute timestamps kept.
 *
 * Overlap, not containment: a cue that begins before the window and runs into it is being
 * spoken during the window, and dropping it would silence the first line of every slice. The
 * times are not shifted to zero — V-tour plays against the video's own timeline.
 */
export function sliceCues(cues: readonly Cue[], start?: number, end?: number): Cue[] {
  const from = start ?? Number.NEGATIVE_INFINITY;
  const to = end ?? Number.POSITIVE_INFINITY;
  return cues.filter((cue) => cue.end >= from && cue.start <= to);
}

/**
 * The cues a transcript carries, in the contract's shape.
 *
 * **Built on `buildCues`, not beside it.** The watch page already needs a cue's timing, and
 * the rule for a segment with no `end_seconds` is not obvious: use the next segment's start
 * where there is one, and four seconds only for the last cue, because stretching an
 * eight-word line to the next start left it on screen through the silence after it. A second
 * implementation here would have been a second rule, and the two would have disagreed about
 * the same video — exactly the gap this project keeps finding defects in.
 *
 * `translated` is `null` rather than the original when there is no translation. The contract
 * has V-tour fall back to the untranslated video with a note; putting the Greek in the field
 * labelled `translated` would make that decision impossible to take.
 */
export function cuesFrom(
  transcript: Pick<Transcript, 'segments' | 'translation'>,
  needsTranslation: boolean,
): Cue[] {
  return buildCues(transcript).map((cue) => ({
    i: cue.index,
    start: cue.startSeconds,
    end: cue.endSeconds,
    original: cue.original,
    translated: needsTranslation ? cue.translated : null,
  }));
}

export interface CaptionsFailure {
  reason: TranscriptFailureReason | 'no_speech';
  message: string;
  retryable: boolean;
}

/**
 * The failure a caller sees, from what the worker recorded.
 *
 * `no_speech` is produced here and not by the worker, on purpose. Internally a video with
 * nothing said in it is a *successful* transcript whose source is `none_no_speech` — a true
 * account of the audio. For somebody asking for captions there will never be any, and `done`
 * with zero cues does not say that.
 */
export function captionsFailure(
  source: string | null | undefined,
  recorded: { reason?: string; message?: string } | null | undefined,
): CaptionsFailure | null {
  if (source === NO_SPEECH_SOURCE) {
    return {
      reason: 'no_speech',
      message: 'Voice detection and every caption source found no speech in this video.',
      retryable: false,
    };
  }
  if (!recorded?.reason) return null;
  const reason = (
    Object.hasOwn(TRANSCRIPT_FAILURE_RETRYABLE, recorded.reason)
      ? recorded.reason
      : 'transcription_failed'
  ) as TranscriptFailureReason;
  return {
    reason,
    message: recorded.message ?? 'The transcript could not be made.',
    retryable: TRANSCRIPT_FAILURE_RETRYABLE[reason],
  };
}

/**
 * The failure to report when the state is `failed` and nothing typed was recorded.
 *
 * Found by running the endpoint against production: `M6JTzO2afC4` carries
 * `transcriptStatus: "failed"` from before the typed field existed, so `captionsFailure`
 * returned null and the response claimed `status: "failed"` with `failure: null` — a
 * combination the contract says cannot happen, and one a caller would read as "no reason
 * given" rather than "unknown reason".
 *
 * `transcription_failed` for the same reason the worker uses it as its fallback: it is the
 * **retryable** one, so an unexplained failure invites another attempt rather than closing
 * the door on a video that might transcribe fine.
 */
export function unknownFailure(message?: string | null): CaptionsFailure {
  return {
    reason: 'transcription_failed',
    message: message || 'The transcript could not be made, and no reason was recorded.',
    retryable: true,
  };
}

export type CaptionsState =
  | { kind: 'not_found' }
  | { kind: 'in_flight'; status: 'queued' | 'running' }
  | { kind: 'failed' }
  | { kind: 'done' };

/**
 * What a video's stored state means for captions.
 *
 * **A non-verbatim transcript counts as no transcript at all**, which is what makes the
 * `transcriptStatus` field insufficient on its own: a video holding `gemini_nonverbatim`
 * reads `ready`, and reporting that as `done` would serve the paraphrase.
 *
 * `hasLiveTask` is the other half, and it is why this takes the queue as an argument rather
 * than reading `transcriptStatus` alone. The worker sets `pending` when it **claims** a task,
 * not when one is created — so between a `POST` and the claim, a video holding a paraphrase
 * still reads `ready`, and a status derived from the video document alone would answer
 * `not_found` while the work it just started was sitting in the queue.
 */
export function captionsState(video: {
  transcriptStatus?: string | null;
  transcriptSource?: string | null;
  hasLiveTask: boolean;
  claimed?: boolean;
}): CaptionsState {
  const { transcriptStatus, transcriptSource, hasLiveTask } = video;

  if (transcriptStatus === 'ready' && isVerbatim(transcriptSource)) return { kind: 'done' };
  if (transcriptSource === NO_SPEECH_SOURCE) return { kind: 'failed' };
  if (hasLiveTask) {
    return { kind: 'in_flight', status: video.claimed ? 'running' : 'queued' };
  }
  if (transcriptStatus === 'pending') return { kind: 'in_flight', status: 'running' };
  if (transcriptStatus === 'failed') return { kind: 'failed' };
  return { kind: 'not_found' };
}
