import { Timestamp } from 'firebase-admin/firestore';
import { getStorage } from 'firebase-admin/storage';
import { logger } from 'firebase-functions';
import {
  EYES_REQUESTS,
  EYES_RETENTION_DAYS,
  type EyesRequestDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { isTerminal } from './eyesApi.js';

/**
 * Housekeeping for the eyes API: an upload's media, and a stored result's 30 days.
 *
 * Two jobs, both because nothing else will do them:
 *
 *  - **An upload that came with the request (`source.upload`) has no `videos/` document**, so
 *    `sweepUploads` never sees it and its object would sit in the bucket for good. The request
 *    holds it (`uploadMediaPending`) until the request is terminal, then this deletes it.
 *  - **A stored result is kept 30 days** (contract section 8), from its creation.
 *
 * The spend ledger (`eyesSpend`) is deliberately *not* swept here: it is the record the
 * monthly cap reads, tiny, and nothing is gained by forgetting a month's billing early.
 */

export type DeleteObject = (storagePath: string) => Promise<void>;

export const deleteFromBucket: DeleteObject = async (storagePath) => {
  await getStorage().bucket().file(storagePath).delete({ ignoreNotFound: true });
};

export interface EyesSweepResult {
  mediaDeleted: number;
  mediaFailed: number;
  expired: number;
}

export async function runEyesSweep(
  deleteObject: DeleteObject = deleteFromBucket,
  now: Date = new Date(),
): Promise<EyesSweepResult> {
  const cutoff = Timestamp.fromMillis(now.getTime() - EYES_RETENTION_DAYS * 86_400_000);
  const result: EyesSweepResult = { mediaDeleted: 0, mediaFailed: 0, expired: 0 };

  // 1. Media held for a request that is over, or has been waiting past the retention window
  // (a worker that never came back must not keep somebody's file forever).
  const pending = await db.collection(EYES_REQUESTS).where('uploadMediaPending', '==', true).get();
  for (const document of pending.docs) {
    const request = document.data() as EyesRequestDoc<Timestamp>;
    const stale = request.createdAt.toMillis() < cutoff.toMillis();
    if (!isTerminal(request.status) && !stale) continue;
    const source = request.request.source;
    if (source.kind !== 'upload' || !source.ownsMedia) {
      // Never a path this request does not own: a bad flag must not delete somebody's upload.
      await document.ref.update({ uploadMediaPending: false });
      continue;
    }
    try {
      await deleteObject(source.storagePath);
      await document.ref.update({
        uploadMediaPending: false,
        uploadDeletedAt: Timestamp.fromDate(now),
      });
      result.mediaDeleted += 1;
    } catch (error) {
      // One stubborn object must not stop the sweep; it is a candidate again tomorrow.
      result.mediaFailed += 1;
      logger.warn('could not delete an eyes upload', {
        eyesId: document.id,
        message: String(error).slice(0, 300),
      });
    }
  }

  // 2. Results past retention. Their media was handled above, in the same pass: a request is
  // only deleted once it holds no object.
  const old = await db.collection(EYES_REQUESTS).where('createdAt', '<', cutoff).get();
  for (const document of old.docs) {
    const request = document.data() as EyesRequestDoc<Timestamp>;
    if (request.uploadMediaPending) {
      const again = (await document.ref.get()).data() as EyesRequestDoc<Timestamp> | undefined;
      if (again?.uploadMediaPending) continue;
    }
    await document.ref.delete();
    result.expired += 1;
  }

  logger.info('eyes sweep finished', result);
  return result;
}

/**
 * Whether a request for this video is queued or running.
 *
 * `sweepUploads` asks before it deletes an upload's media: an uploaded video that already has
 * a document and a finished report is eligible for deletion after its retention window, and
 * an eyes request started against it a minute ago must not have the file taken from under the
 * worker. A single-field equality on a nested map field is automatically indexed.
 */
export async function hasLiveEyesRequest(videoId: string): Promise<boolean> {
  const snapshot = await db
    .collection(EYES_REQUESTS)
    .where('request.source.videoId', '==', videoId)
    .get();
  return snapshot.docs.some((d) => {
    const status = (d.data() as { status?: string }).status ?? '';
    return status === 'queued' || status === 'running';
  });
}
