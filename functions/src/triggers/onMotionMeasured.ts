import { onDocumentUpdated } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import { COLLECTIONS, type RunDoc, type VideoDoc } from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { BLOOMWINNOW_KEY, GEMINI_API_KEY } from '../lib/secrets.js';
import { db } from '../lib/firebase.js';
import { runGeminiFor } from '../lib/runArm.js';

/**
 * Pick a run back up the moment its video has been classified.
 *
 * `runGeminiFor` sends a run back to `deferred` while `motionStatus` is `pending`, because a
 * Cloud Function cannot run ffmpeg and asking Gemini before the worker has looked at the
 * frames spends full price on a video that did not need it. Something has to notice when the
 * answer arrives.
 *
 * `retryDeferredRuns` would eventually — it sweeps every fifteen minutes — but the
 * measurement takes 15 to 45 seconds, and a quarter of an hour of dead time on every long
 * video to save twenty cents is a bad trade. This turns the wait into roughly the length of
 * the measurement. The sweep stays as the backstop for the case where this delivery is lost.
 */
export const onMotionMeasured = onDocumentUpdated(
  {
    document: `${COLLECTIONS.videos}/{videoId}`,
    region: REGION,
    secrets: [GEMINI_API_KEY, BLOOMWINNOW_KEY],
    // Deliberately the same ceiling as `onRunCreated`: this dispatches the same work by
    // another door, and two doors with separate limits would let twice as many runs through.
    maxInstances: 2,
    concurrency: 1,
    timeoutSeconds: 540,
    memory: '1GiB',
    retry: false,
  },
  async (event) => {
    const before = event.data?.before.data() as VideoDoc | undefined;
    const after = event.data?.after.data() as VideoDoc | undefined;
    if (!after) return;

    // Only the transition out of `pending`, and only once. Any terminal status will do —
    // `failed` and `skipped` mean "analyse it as ordinary video", which is still an answer.
    if (before?.motionStatus !== 'pending' || after.motionStatus === 'pending') return;

    const videoId = event.params.videoId;
    const waiting = await db
      .collection(COLLECTIONS.videos)
      .doc(videoId)
      .collection(COLLECTIONS.runs)
      .where('stage', '==', 'deferred')
      .get();

    for (const doc of waiting.docs) {
      const run = doc.data() as RunDoc<Timestamp>;
      // Only the runs parked by this wait. A run deferred for quota has its own retry time
      // and taking it early would walk straight back into the rate limit.
      if (!run.motionWaitSince || run.engine !== 'gemini') continue;

      logger.info('motion measured; resuming', {
        videoId,
        runId: doc.id,
        class: after.motion?.class ?? null,
        status: after.motionStatus,
      });
      // Clear the retry time first, or `claimRun` will refuse a run whose minute is not up.
      await doc.ref.update({ retryAfter: null, motionWaitSince: null });
      await runGeminiFor({ videoId, runId: doc.id }, GEMINI_API_KEY.value());
    }
  },
);
