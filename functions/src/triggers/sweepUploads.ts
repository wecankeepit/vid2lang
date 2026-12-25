import { onSchedule } from 'firebase-functions/v2/scheduler';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import { getStorage } from 'firebase-admin/storage';
import {
  COLLECTIONS,
  DEFAULT_UPLOAD_RETENTION_DAYS,
  type VideoDoc,
} from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { ownerSettings } from '../lib/owner.js';
import { hasLiveEyesRequest } from '../lib/eyesSweep.js';

/**
 * Delete uploaded media once its report exists and has had time to be checked.
 *
 * The report is the durable artefact; the media is an input we happened to need. A bucket
 * that keeps every two-gigabyte upload beside every report is a personal archive that turns
 * into an expensive one, and nobody notices until the bill.
 *
 * Two conditions, both required. The upload must be **processed** — a finished run, so the
 * analysis exists and deleting the source cannot strand it — and **older than the retention
 * window**, so there is a period in which a run that went wrong can be retried without
 * anyone re-uploading. Neither alone is enough: an unprocessed upload deleted on age would
 * destroy work that never happened, and a processed one deleted immediately would make the
 * retry button a lie.
 *
 * The video document is kept and marked, never removed. A reader who finds a report and
 * wonders where the video went should be able to see that it was deleted and when.
 */
export const sweepUploads = onSchedule(
  {
    schedule: 'every 24 hours',
    region: REGION,
    timeoutSeconds: 540,
    memory: '512MiB',
  },
  async () => {
    await runUploadSweep();
  },
);

/** Deletes one object. Replaceable so a test can watch what would be deleted. */
export type DeleteUpload = (storagePath: string) => Promise<void>;

const deleteFromBucket: DeleteUpload = async (storagePath) => {
  await getStorage().bucket().file(storagePath).delete({ ignoreNotFound: true });
};

export async function runUploadSweep(deleteUpload: DeleteUpload = deleteFromBucket): Promise<void> {
    const retentionDays = await retentionSetting();
    const cutoff = Date.now() - retentionDays * 24 * 60 * 60 * 1000;

    const uploads = await db
      .collection(COLLECTIONS.videos)
      .where('platform', '==', 'upload')
      .get();

    let deleted = 0;
    let kept = 0;
    let failed = 0;

    for (const doc of uploads.docs) {
      const video = doc.data() as VideoDoc<Timestamp>;
      if (!video.uploadPath) {
        // Already swept, or never had media. Either way there is nothing to do and the
        // marker below records which.
        continue;
      }

      const fetchedAt = video.fetchedAt?.toMillis?.() ?? Date.now();
      if (fetchedAt > cutoff) {
        kept += 1;
        continue;
      }

      /**
       * Processed means a run that finished. Checked against the runs rather than against
       * `transcriptStatus`, because the analysis is what cannot be recreated from the report
       * — the transcript could be redone from the media, and the media is what we are about
       * to delete.
       */
      const runs = await doc.ref.collection(COLLECTIONS.runs).where('stage', '==', 'done').get();
      if (runs.empty) {
        kept += 1;
        logger.info('upload kept: nothing has finished analysing it yet', { videoId: doc.id });
        continue;
      }

      /**
       * **An eyes request in flight holds the file.** The report being finished and the
       * retention window being over say nothing about a request the eyes API queued against
       * this upload an hour ago; deleting the object then fails that request with a file
       * that was there when it was posted. Checked after the cheaper tests, so it costs one
       * query only for an upload that would otherwise be deleted.
       */
      if (await hasLiveEyesRequest(doc.id)) {
        kept += 1;
        logger.info('upload kept: an eyes request is still using it', { videoId: doc.id });
        continue;
      }

      try {
        await deleteUpload(video.uploadPath);
        await doc.ref.update({
          // Cleared rather than left pointing at bytes that are gone: every later read of
          // this field would otherwise look like a failure rather than a deletion.
          uploadPath: null,
          uploadDeletedAt: Timestamp.now(),
        });
        deleted += 1;
        logger.info('upload deleted after retention', {
          videoId: doc.id,
          ageDays: Math.round((Date.now() - fetchedAt) / 86_400_000),
        });
      } catch (error) {
        // One stubborn object must not stop the sweep; it will be a candidate again tomorrow.
        failed += 1;
        logger.warn('could not delete an upload', {
          videoId: doc.id,
          message: String(error).slice(0, 300),
        });
      }
    }

    logger.info('upload sweep finished', { retentionDays, deleted, kept, failed });
}

/**
 * The owner's retention window, defaulting to a week.
 *
 * A failure to read it returns the default rather than skipping the sweep: the setting
 * decides *when* media is deleted, and a sweep that silently stops running is how a bucket
 * fills up without anyone being told.
 */
async function retentionSetting(): Promise<number> {
  try {
    // The owner's, not any account's: retention is a property of this bucket, not a
    // preference of whoever happens to sort first.
    const settings = await ownerSettings();
    const days = settings?.uploadRetentionDays;
    return typeof days === 'number' && days > 0 ? days : DEFAULT_UPLOAD_RETENTION_DAYS;
  } catch {
    return DEFAULT_UPLOAD_RETENTION_DAYS;
  }
}
