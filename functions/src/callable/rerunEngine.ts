import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  chunkCount,
  estimateUsd,
  retiredEngineReason,
  type Engine,
  type RunDoc,
  type RunStage,
  type TaskDoc,
  type VideoDoc,
} from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { clearVideoBlock } from '../lib/contentBlock.js';
import { placementFor } from '../lib/placement.js';

/**
 * Run one engine again over a video that already has a report.
 *
 * A re-run adds a run rather than replacing one. The earlier report stays at its own path and
 * only `latest.md` moves, which is what lets the compare view show a model's output from
 * before and after a prompt change — and what makes a disappointing re-run recoverable.
 *
 * The work itself is dispatched the same way a first run is: Arm A by the `onRunCreated`
 * trigger, Arm B by the worker claiming the task. Nothing here calls an engine.
 */

export interface RerunEngineRequest {
  videoId: string;
  engine: Engine;
}

export interface RerunEngineResponse {
  runId: string;
  engine: Engine;
  estimatedCostUsd: number;
}

export const rerunEngine = onCall<RerunEngineRequest, Promise<RerunEngineResponse>>(
  { ...CALLABLE_OPTIONS, timeoutSeconds: 60 },
  async (request) => {
    const uid = await requireOwnerAccount(request);
    const placement = await placementFor(uid);

    const videoId = request.data?.videoId?.trim();
    const engine = request.data?.engine;
    if (!videoId) throw new HttpsError('invalid-argument', 'videoId is required');
    if (engine !== 'gemini' && engine !== 'twelvelabs') {
      throw new HttpsError('invalid-argument', 'engine must be gemini or twelvelabs');
    }
    /**
     * Re-running is new work, so a retired engine is refused here too — even though the report
     * being re-run may well be one of its own. Reading an old Twelve Labs report and asking for
     * a fresh Twelve Labs analysis are different requests, and only the second one stops.
     */
    const retired = retiredEngineReason(engine);
    if (retired) throw new HttpsError('failed-precondition', retired);

    const videoRef = db.collection(COLLECTIONS.videos).doc(videoId);
    const video = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
    if (!video) {
      throw new HttpsError('not-found', `No video snapshot for ${videoId}; run a job first.`);
    }

    /**
     * Refuse while one is already going. Two runs of the same engine over the same video at
     * once would race on `latest.md` and bill twice for one answer.
     */
    const inFlight = await videoRef
      .collection(COLLECTIONS.runs)
      .where('engine', '==', engine)
      .where('stage', 'in', ['queued', 'downloading', 'analyzing', 'rendering', 'uploading'])
      .limit(1)
      .get();
    if (!inFlight.empty) {
      throw new HttpsError('failed-precondition', `A ${engine} run is already under way.`);
    }

    /**
     * A person asking for this engine again overrides a recorded content block.
     *
     * The block record exists to stop *automatic* re-asking — a channel sweep should not
     * rediscover it once a video. A human pressing the button has seen the reason on the
     * page and is choosing to spend the money anyway, so the record is cleared and the run
     * dispatches normally. Without this, the dispatcher's own guard would settle the new run
     * without a request and the button would appear to do nothing.
     */
    if (engine === 'gemini') await clearVideoBlock(videoId);

    const now = Timestamp.now();
    const runRef = videoRef.collection(COLLECTIONS.runs).doc();
    const estimatedCostUsd = estimateUsd(engine, video.durationSeconds);

    const run: RunDoc<Timestamp> = {
      runId: runRef.id,
      jobId: null,
      // Only for a user who is not the owner: a rerun has no job to say whose it is.
      ...(placement.uid ? { ownerUid: placement.uid } : {}),
      engine,
      armVariant: engine === 'gemini' ? 'url' : 'file',
      model: engine === 'gemini' ? 'gemini-3.8-flash' : 'twelvelabs/pegasus-1.5',
      stage: 'queued' satisfies RunStage,
      chunkCount: chunkCount(engine, video.durationSeconds),
      startedAt: now,
      finishedAt: null,
      usage: { estimatedCostUsd },
      error: null,
    };

    const batch = db.batch();
    batch.set(runRef, run);

    if (engine === 'twelvelabs') {
      const taskRef = db.collection(COLLECTIONS.tasks).doc();
      const task: TaskDoc<Timestamp> = {
        taskId: taskRef.id,
        type: 'twelvelabs_analyze',
        videoId,
        jobId: null,
        runId: runRef.id,
        status: 'pending',
        claimedBy: null,
        claimedAt: null,
        heartbeatAt: null,
        attempts: 0,
        payload: {},
        createdAt: now,
        error: null,
        ...(placement.uid ? { uid: placement.uid } : {}),
        ...(placement.runner ? { runner: placement.runner } : {}),
      };
      batch.set(taskRef, task);
    }

    await batch.commit();
    logger.info('re-run queued', { videoId, engine, runId: runRef.id, estimatedCostUsd });

    return { runId: runRef.id, engine, estimatedCostUsd };
  },
);
