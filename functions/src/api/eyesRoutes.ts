import { Timestamp } from 'firebase-admin/firestore';
import { HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  EYES_MAX_OPEN_PER_KEY,
  EYES_MAX_OVERVIEW_SECONDS,
  EYES_REQUESTS,
  EYES_SCHEMA_VERSION,
  estimateEyesV1OverviewUsd,
  estimateEyesV1Usd,
  eyesV1CapUsd,
  eyesV1OverviewCapUsd,
  eyesV1Pieces,
  eyesMonth,
  eyesTaskTypeFor,
  type EyesObject,
  type EyesPaidOption,
  type EyesRequestDoc,
  type EyesRequestParams,
  type EyesSource,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { storageWriter } from '../lib/storage.js';
import { YOUTUBE_API_KEY } from '../lib/secrets.js';
import { fetchVideosById, type ExpandedVideo } from '../lib/youtube.js';
import { capForEngine, spentThisMonthUsd } from '../lib/budget.js';
import { newTask } from '../lib/tasks.js';
import { placementFor } from '../lib/placement.js';
import {
  conditionalMatches,
  etagFor,
  isVerbatim,
  workerLiveness,
} from '../lib/captions.js';
import {
  buildEyesObject,
  eyesIdFor,
  isRetryableFailure,
  isTerminal,
  paidWouldPass,
  parseEyesRequest,
  roundTenth,
  type PaidAsk,
  type ParsedEyesRequest,
} from '../lib/eyesApi.js';
import { assertUploadItem } from '../callable/createUploadJob.js';
import { ApiError, invalid, notFound } from './errors.js';
import { ApiResult, route } from './router.js';
import { requireAllowlisted } from './routes.js';

/**
 * `POST /eyes` and `GET /eyes/{eyesId}`: the time-ranged eyes endpoint (step D).
 *
 * The contract is `docs/EYES-API.md`; what the worker writes is
 * `packages/shared/src/types/eyesApi.ts`. The decisions are in `lib/eyesApi.ts`; this is the
 * plumbing and the transaction that makes a request idempotent.
 */

/**
 * What the routes reach outside for, replaceable so a test never calls YouTube. The default
 * reads the real key, which exists only inside the deployed function.
 */
export const eyesDeps = {
  video: async (videoId: string): Promise<ExpandedVideo | null> => {
    const [found] = await fetchVideosById([videoId], YOUTUBE_API_KEY.value());
    return found ?? null;
  },
  now: (): Date => new Date(),
};

interface ResolvedSource {
  source: EyesSource;
  durationSeconds: number | null;
  /** The request cannot be answered and nothing should be queued: written already `failed`. */
  prefail: { reason: string; message: string } | null;
}

async function resolveSource(uid: string, parsed: ParsedEyesRequest): Promise<ResolvedSource> {
  if (parsed.upload) {
    const item = parsed.upload;
    try {
      assertUploadItem(uid, item);
    } catch (error) {
      // `permission-denied` here is a malformed request, not a missing scope: a 403 would tell
      // the caller to ask for access they were never missing.
      if (error instanceof HttpsError) throw invalid(error.message);
      throw error;
    }
    const existing = (await db.collection(COLLECTIONS.videos).doc(item.videoId).get()).data() as
      | VideoDoc<Timestamp>
      | undefined;
    if (existing) {
      if (existing.uploadPath !== item.storagePath) {
        throw invalid('This upload id is already in use for a different file.');
      }
      return {
        source: { kind: 'upload', ...itemFields(item), ownsMedia: false },
        durationSeconds: existing.durationSeconds > 0 ? existing.durationSeconds : null,
        prefail: null,
      };
    }
    return {
      source: { kind: 'upload', ...itemFields(item), ownsMedia: true },
      durationSeconds: null,
      prefail: null,
    };
  }

  const videoId = parsed.videoId!;
  const snapshot = await db.collection(COLLECTIONS.videos).doc(videoId).get();
  const video = snapshot.data() as VideoDoc<Timestamp> | undefined;

  if (videoId.startsWith('up_')) {
    if (!video || video.platform !== 'upload') throw invalid(`No uploaded video ${videoId}.`);
    if (!video.uploadPath) {
      throw invalid(`The media for ${videoId} has been deleted; upload it again.`, {
        uploadDeleted: true,
      });
    }
    return {
      source: {
        kind: 'upload',
        videoId,
        storagePath: video.uploadPath,
        originalName: video.uploadOriginalName ?? '',
        sizeBytes: video.uploadSizeBytes ?? 0,
        ownsMedia: false,
      },
      durationSeconds: video.durationSeconds > 0 ? video.durationSeconds : null,
      prefail: null,
    };
  }

  if (video?.platform && video.platform !== 'youtube') {
    throw invalid('Only YouTube videos and uploads are offered here.');
  }
  const source: EyesSource = { kind: 'youtube', videoId };
  if (video && video.durationSeconds > 0) {
    return { source, durationSeconds: video.durationSeconds, prefail: null };
  }

  let found: ExpandedVideo | null;
  try {
    found = await eyesDeps.video(videoId);
  } catch (error) {
    throw new ApiError(
      'upstream_unavailable',
      `YouTube did not answer: ${String(error).slice(0, 200)}. Retry with backoff.`,
    );
  }
  if (!found || found.privacyStatus === 'private') {
    return {
      source,
      durationSeconds: null,
      prefail: {
        reason: 'video_unavailable',
        message: 'This video is private, removed or not available to us.',
      },
    };
  }
  if (found.isLive) {
    return {
      source,
      durationSeconds: null,
      prefail: { reason: 'video_unavailable', message: 'A live or upcoming stream cannot be described yet.' },
    };
  }
  return { source, durationSeconds: found.durationSeconds || null, prefail: null };
}

function itemFields(item: { videoId: string; storagePath: string; originalName: string; sizeBytes: number }) {
  return {
    videoId: item.videoId,
    storagePath: item.storagePath,
    originalName: item.originalName,
    sizeBytes: item.sizeBytes,
  };
}

async function workersSeen(): Promise<(Date | null)[]> {
  const snapshot = await db.collection(COLLECTIONS.workers).get();
  return snapshot.docs.map((d) => {
    const seen = (d.data() as { lastSeenAt?: Timestamp | null }).lastSeenAt;
    return seen ? seen.toDate() : null;
  });
}

/**
 * What a paid retry would cost and whether the month has room: on `inference_unavailable` only.
 *
 * Computed on read, from the live month, so a caller who waits and asks again sees the
 * budget as it is. Null when the budget cannot be read: failing closed is right for a guard,
 * but this is advice, and an advice that guesses is worse than none.
 */
/**
 * What a paid run of this request would be estimated at, and the most it may be admitted at.
 *
 * One source: the pricing the worker prices by (`estimateEyesV1Usd` and `eyesV1CapUsd` for a
 * range, which is asked in paid pieces; the overview pair for a whole video). It was the
 * report's agentic line (`estimateEyesUsd`, `eyesWindowCapUsd`) until v1 measured its own
 * cost, and a figure printed here that the worker does not use is a figure that is wrong
 * the day they differ. No number is written in this file.
 */
export function eyesPaidCost(
  mode: 'range' | 'overview',
  spanSeconds: number,
): { estimatedCostUsd: number; capUsd: number; asks: PaidAsk[] } {
  if (mode === 'range') {
    return {
      estimatedCostUsd: estimateEyesV1Usd(spanSeconds),
      capUsd: eyesV1CapUsd(spanSeconds),
      asks: eyesV1Pieces(spanSeconds).map((piece) => ({
        estimateUsd: estimateEyesV1Usd(piece),
        capUsd: eyesV1CapUsd(piece),
      })),
    };
  }
  const estimatedCostUsd = estimateEyesV1OverviewUsd(spanSeconds);
  const capUsd = eyesV1OverviewCapUsd(spanSeconds);
  return { estimatedCostUsd, capUsd, asks: [{ estimateUsd: estimatedCostUsd, capUsd }] };
}

async function paidOptionFor(doc: EyesRequestDoc<Timestamp>): Promise<EyesPaidOption | null> {
  try {
    const request = doc.request;
    const span =
      request.mode === 'range' && request.start !== null && request.end !== null
        ? request.end - request.start
        : (request.durationSeconds ?? EYES_MAX_OVERVIEW_SECONDS);
    const { estimatedCostUsd, capUsd, asks } = eyesPaidCost(request.mode, span);
    const [spentUsd, limitUsd] = await Promise.all([
      spentThisMonthUsd('gemini', { now: eyesDeps.now() }),
      capForEngine('gemini'),
    ]);
    return {
      estimatedCostUsd: round2(estimatedCostUsd),
      capUsd: round2(capUsd),
      month: { spentUsd: round2(spentUsd), limitUsd },
      wouldPass: paidWouldPass(spentUsd, limitUsd, asks),
    };
  } catch (error) {
    logger.warn('could not read the month for paidOption', { message: String(error).slice(0, 200) });
    return null;
  }
}

function round2(n: number): number {
  return Math.round(n * 100) / 100;
}

async function transcriptTextFor(videoId: string): Promise<string | null> {
  try {
    const transcript = await storageWriter().readTranscript(videoId);
    // The words said, as vid2lang has them. A model's own account of a video is not speech.
    if (!transcript || !isVerbatim(transcript.source)) return null;
    const text = transcript.segments.map((s) => s.text.trim()).filter(Boolean).join('\n');
    return text || null;
  } catch {
    return null;
  }
}

export async function renderEyes(doc: EyesRequestDoc<Timestamp>): Promise<EyesObject> {
  const worker = workerLiveness(await workersSeen());
  const paidOption =
    doc.status === 'failed' && doc.failure?.reason === 'inference_unavailable'
      ? await paidOptionFor(doc)
      : null;
  const transcriptText =
    doc.status === 'done' && doc.request.mode === 'overview'
      ? await transcriptTextFor(doc.request.source.videoId)
      : null;
  return buildEyesObject(doc, { worker, paidOption, transcriptText });
}

const OPEN = ['queued', 'running'];

route(
  'POST',
  '/eyes',
  async ({ caller, body }) => {
    await requireAllowlisted(caller.uid);
    const parsed = parseEyesRequest(body);
    const resolved = await resolveSource(caller.uid, parsed);

    const sourceKey = resolved.source.videoId;
    const duration = resolved.durationSeconds;
    const eyesId = eyesIdFor({
      uid: caller.uid,
      sourceKey,
      mode: parsed.mode,
      start: parsed.start,
      end: parsed.end,
      grain: parsed.grain,
    });

    if (parsed.mode === 'range' && duration !== null) {
      if (parsed.start! >= duration || parsed.end! > roundTenth(duration) + 0.05) {
        throw invalid(`The range ${parsed.start}–${parsed.end} s is beyond this video, which is ${duration} s.`, {
          durationSeconds: duration,
        });
      }
    }

    let prefail = resolved.prefail;
    if (!prefail && parsed.mode === 'overview' && duration !== null && duration > EYES_MAX_OVERVIEW_SECONDS) {
      prefail = {
        reason: 'too_long_for_overview',
        message: `An overview is one ask over the whole file, up to ${EYES_MAX_OVERVIEW_SECONDS} s; this video is ${Math.round(duration)} s.`,
      };
    }

    if (parsed.maxCostUsd !== null) {
      const span =
        parsed.mode === 'range' ? parsed.end! - parsed.start! : (duration ?? EYES_MAX_OVERVIEW_SECONDS);
      const { capUsd: cap } = eyesPaidCost(parsed.mode, span);
      if (parsed.maxCostUsd > cap) {
        throw invalid(`\`maxCostUsd\` may not exceed this request's cap of $${cap.toFixed(2)}.`, {
          capUsd: round2(cap),
        });
      }
    }

    const ref = db.collection(EYES_REQUESTS).doc(eyesId);

    // The open-requests limit applies only to a request that would start work: a repeat of
    // one already in flight returns it, and is not "another open request".
    const before = (await ref.get()).data() as EyesRequestDoc<Timestamp> | undefined;
    const wouldStart =
      !before ||
      (isTerminal(before.status) && (parsed.fresh || isRetryableFailure(before)));
    if (wouldStart && !prefail) {
      const mine = await db.collection(EYES_REQUESTS).where('keyId', '==', caller.keyId).get();
      const open = mine.docs.filter(
        (d) => d.id !== eyesId && OPEN.includes((d.data() as { status?: string }).status ?? ''),
      ).length;
      if (open >= EYES_MAX_OPEN_PER_KEY) {
        throw new ApiError(
          'rate_limited',
          `This key already has ${open} open eyes requests; the limit is ${EYES_MAX_OPEN_PER_KEY}. Wait for one to finish.`,
          { open, limit: EYES_MAX_OPEN_PER_KEY },
        );
      }
    }

    const now = Timestamp.fromDate(eyesDeps.now());
    const params: EyesRequestParams = {
      source: resolved.source,
      mode: parsed.mode,
      start: parsed.start,
      end: parsed.end,
      grain: parsed.mode === 'overview' ? 'shot' : parsed.grain,
      allowPaid: parsed.allowPaid,
      maxCostUsd: parsed.maxCostUsd,
      durationSeconds: duration,
    };

    // Read before the transaction: a transaction body may be retried, and this is not state it owns.
    const placement = await placementFor(caller.uid);
    const outcome = await db.runTransaction(async (tx) => {
      const snapshot = await tx.get(ref);
      const current = snapshot.data() as EyesRequestDoc<Timestamp> | undefined;

      const restart =
        current !== undefined &&
        isTerminal(current.status) &&
        (parsed.fresh || isRetryableFailure(current));
      if (current && !restart) return { doc: current, started: false };

      if (restart && current.request.source.kind === 'upload' && current.request.source.ownsMedia && current.uploadDeletedAt) {
        throw invalid('The uploaded file for this request has been deleted; upload it again.', {
          uploadDeleted: true,
        });
      }

      const attempt = (current?.attempt ?? 0) + 1;
      const taskRef = db.collection(COLLECTIONS.tasks).doc();
      const ownsMedia = resolved.source.kind === 'upload' && resolved.source.ownsMedia;
      const doc: EyesRequestDoc<Timestamp> = {
        eyesId,
        schemaVersion: EYES_SCHEMA_VERSION,
        ownerUid: caller.uid,
        keyId: caller.keyId,
        month: current?.month ?? eyesMonth(now.toDate()),
        attempt,
        generation: (current?.generation ?? 0) + 1,
        status: prefail ? 'failed' : 'queued',
        createdAt: current?.createdAt ?? now,
        updatedAt: now,
        startedAt: null,
        finishedAt: prefail ? now : null,
        taskId: prefail ? '' : taskRef.id,
        request: params,
        windows: [],
        result: null,
        coverage: null,
        warnings: [],
        partial: null,
        failure: prefail ? { reason: prefail.reason, message: prefail.message, windows: [] } : null,
        ...(ownsMedia ? { uploadMediaPending: true, uploadDeletedAt: null } : {}),
      };
      tx.set(ref, doc);
      if (!prefail) {
        tx.set(taskRef, {
          ...newTask(taskRef.id, eyesTaskTypeFor(parsed.mode), sourceKey, '', null, now, placement),
          jobId: null,
          payload: { eyesId, attempt },
        });
      }
      return { doc, started: !prefail };
    });

    return new ApiResult(await renderEyes(outcome.doc), outcome.started ? 202 : 200, {
      'Cache-Control': 'private, no-cache',
    });
  },
  { scope: 'eyes:write' },
);

route(
  'GET',
  '/eyes/{eyesId}',
  async ({ caller, params, query, headers }) => {
    await requireAllowlisted(caller.uid);
    const snapshot = await db.collection(EYES_REQUESTS).doc(params.eyesId!).get();
    const doc = snapshot.data() as EyesRequestDoc<Timestamp> | undefined;
    // Not yours and never existed are one answer: a caller learns nothing about another
    // account's requests from the difference.
    if (!doc || doc.ownerUid !== caller.uid) throw notFound(`Eyes request ${params.eyesId}`);

    const built = await renderEyes(doc);
    const caching: Record<string, string> = { 'Cache-Control': 'private, no-cache' };
    if (conditionalMatches(built.version, { headers, query })) {
      return new ApiResult(undefined, 304, { ...caching, ETag: etagFor(built.version) });
    }
    return new ApiResult(built, 200, { ...caching, ETag: etagFor(built.version) });
  },
  { scope: 'eyes:read' },
);
