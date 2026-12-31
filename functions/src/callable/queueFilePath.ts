import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type RunDoc } from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { queueFileAnalysis } from '../lib/tasks.js';

/**
 * Ask the local worker to take the file path for a run Gemini refused to fetch.
 *
 * The button behind `autoFilePath: false`. With the setting on, `failRun` queues this itself
 * and nothing calls here; with it off the run still parks at `needs_file` and waits to be
 * asked, because downloading a video is the one part of Arm A-prime that touches the user's
 * own bandwidth and disk.
 *
 * Only `needs_file` runs are accepted. Queueing a file task for a run that is running, done,
 * or failed for some other reason would have the worker analyse and bill for a video whose
 * report already exists.
 */

export interface QueueFilePathRequest {
  videoId: string;
  runId: string;
}

export interface QueueFilePathResponse {
  taskId: string;
}

export const queueFilePath = onCall<QueueFilePathRequest, Promise<QueueFilePathResponse>>(
  CALLABLE_OPTIONS,
  async (request) => {
    await requireOwnerAccount(request);

    const { videoId, runId } = request.data ?? {};
    if (!videoId || !runId) {
      throw new HttpsError('invalid-argument', 'videoId and runId are both required');
    }

    const runRef = db
      .collection(COLLECTIONS.videos)
      .doc(videoId)
      .collection(COLLECTIONS.runs)
      .doc(runId);
    const run = (await runRef.get()).data() as RunDoc | undefined;

    if (!run) throw new HttpsError('not-found', 'no such run');
    if (run.stage !== 'needs_file') {
      throw new HttpsError(
        'failed-precondition',
        `this run is ${run.stage}, not waiting for a file`,
      );
    }

    const taskId = await queueFileAnalysis(videoId, runId, run.jobId);
    if (!taskId) throw new HttpsError('internal', 'could not queue the file task');

    await runRef.update({ fileTaskId: taskId });
    logger.info('file path queued by hand', { videoId, runId, taskId });

    return { taskId };
  },
);
