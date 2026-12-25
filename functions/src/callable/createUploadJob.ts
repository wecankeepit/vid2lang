import { HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  MOTION_MIN_DURATION_SECONDS,
  isAudioOnlyUpload,
  isUploadId,
  thumbnailFor,
  titleFromFilename,
  uploadRejection,
  uploadStoragePath,
  type UploadItem,
  type JobDoc,
  type RunDoc,
  type RunStage,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { newTask } from '../lib/tasks.js';
import { placementFor } from '../lib/placement.js';

/**
 * A job for one or more files someone uploaded from their own disk.
 *
 * Shaped deliberately like the Facebook path, which already solved the same problem: no API
 * to ask about the media, and a Cloud Function that cannot open it. The run starts at
 * `needs_file` with a `gemini_file_analyze` task, `metadataPending` is set, and the worker
 * fills in duration, dimensions and a thumbnail when it has the bytes. Reusing that shape
 * rather than inventing an upload-specific one is what keeps the job monitor, the task
 * handler and the retry paths working unchanged.
 *
 * The differences from Facebook are the ones that are genuinely different: there is no URL
 * at all (so timestamps render as plain times rather than dead links), the title comes from
 * the filename because that is the only thing the person chose, and the media is already in
 * our bucket rather than needing to be fetched.
 */

/** Most files in one job. The batch cap covers URLs; this is the same idea for bytes. */
const MAX_UPLOADS_PER_JOB = 20;

/**
 * Whether one upload item is what the caller should have sent. Shared by `createUploadJob`
 * and the eyes API, so an item is accepted or refused identically wherever it arrives: a
 * second copy of these three checks is how the eyes endpoint would end up trusting a path the
 * job route would have refused.
 */
export function assertUploadItem(uid: string, item: UploadItem): void {
  /**
   * Every field is checked against what the client should have sent, because the client
   * chose the id and the path. The Storage rule already stops anyone writing outside their
   * own prefix — this stops a job document *claiming* a path the uploader does not own,
   * which would otherwise point the worker at somebody else's bytes.
   */
  if (!isUploadId(item.videoId)) {
    throw new HttpsError('invalid-argument', `${item.videoId} is not an upload id.`);
  }
  const expected = uploadStoragePath(uid, item.videoId, item.originalName);
  if (item.storagePath !== expected) {
    throw new HttpsError(
      'permission-denied',
      `${item.originalName} claims a storage path that is not its own.`,
    );
  }
  const rejection = uploadRejection(item.originalName, item.sizeBytes);
  if (rejection) {
    throw new HttpsError('invalid-argument', `${item.originalName} ${rejection}.`);
  }
}

export async function createUploadJob(
  uid: string,
  uploads: UploadItem[],
): Promise<{ jobId: string; videoIds: string[]; taskCount: number }> {
  if (!uploads.length) {
    throw new HttpsError('invalid-argument', 'No files were given.');
  }
  if (uploads.length > MAX_UPLOADS_PER_JOB) {
    throw new HttpsError(
      'invalid-argument',
      `${uploads.length} files in one job; the limit is ${MAX_UPLOADS_PER_JOB}.`,
    );
  }

  for (const item of uploads) assertUploadItem(uid, item);
  const placement = await placementFor(uid);

  const now = Timestamp.now();
  const jobRef = db.collection(COLLECTIONS.jobs).doc();
  const batch = db.batch();
  let taskCount = 0;

  for (const item of uploads) {
    const videoRef = db.collection(COLLECTIONS.videos).doc(item.videoId);
    const existing = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
    if (existing) {
      // Ids are generated per upload, so a collision means a replayed request rather than a
      // second file. Refusing is right: the alternative is overwriting a video document
      // whose report may already exist.
      throw new HttpsError('already-exists', `${item.videoId} already exists.`);
    }

    const runRef = videoRef.collection(COLLECTIONS.runs).doc();
    const fileTaskRef = db.collection(COLLECTIONS.tasks).doc();

    const video: Omit<VideoDoc<Timestamp>, 'latestRunByEngine'> = {
      videoId: item.videoId,
      title: titleFromFilename(item.originalName),
      channel: 'Uploads',
      channelId: '',
      // Zero until the worker reads it. Deliberately not a guess: the estimate shown to
      // someone before they spend is derived from duration, and a wrong duration is a wrong
      // price rather than a missing one.
      durationSeconds: 0,
      publishedAt: null,
      thumbnailUrl: null,
      thumbnail: thumbnailFor(item.videoId, 'upload'),
      fetchedAt: now,
      platform: 'upload',
      metadataPending: true,
      transcriptStatus: 'pending',
      transcriptSource: null,
      uploadPath: item.storagePath,
      uploadOriginalName: item.originalName,
      uploadSizeBytes: item.sizeBytes,
      /**
       * An audio-only file has no frames to classify, so it is a `still` by definition and
       * the measurement is skipped. Marking it here rather than letting the worker discover
       * it keeps Arm A from waiting on a classification that will never arrive.
       */
      motionStatus: isAudioOnlyUpload(item.originalName) ? 'skipped' : 'pending',
    };

    const run: RunDoc<Timestamp> = {
      runId: runRef.id,
      jobId: jobRef.id,
      ...(placement.uid ? { ownerUid: placement.uid } : {}),
      engine: 'gemini',
      armVariant: 'file',
      model: 'gemini-3.8-flash',
      // Gemini's URL ingestion is YouTube-only and this file has no URL at all, so the file
      // path is not a fallback here — it is the only path.
      stage: 'needs_file' satisfies RunStage,
      chunkCount: 1,
      startedAt: now,
      finishedAt: null,
      // No duration yet, so no estimate. Zero would read as "free".
      usage: {},
      error: null,
      fileTaskId: fileTaskRef.id,
    };

    batch.set(videoRef, video, { merge: true });
    batch.set(videoRef, { latestRunByEngine: { gemini: runRef.id } }, { merge: true });
    batch.set(runRef, run);
    batch.set(
      fileTaskRef,
      newTask(fileTaskRef.id, 'gemini_file_analyze', item.videoId, jobRef.id, runRef.id, now, placement),
    );
    taskCount += 1;

    // An uploaded file serves no caption tracks, so the transcript task goes straight to
    // Whisper — the same shape Facebook takes.
    const transcriptRef = db.collection(COLLECTIONS.tasks).doc();
    batch.set(transcriptRef, newTask(transcriptRef.id, 'transcript', item.videoId, jobRef.id, null, now, placement));
    taskCount += 1;

    /**
     * Motion is measured for anything with frames, and the duration floor cannot be applied
     * yet because nobody knows the duration. Queuing it unconditionally is the cheaper
     * mistake: the measurement costs a few seconds of ffmpeg on a local file, and skipping
     * it would make every long upload pay the full frame rate.
     */
    if (video.motionStatus === 'pending') {
      const motionRef = db.collection(COLLECTIONS.tasks).doc();
      batch.set(motionRef, newTask(motionRef.id, 'classify_motion', item.videoId, jobRef.id, null, now, placement));
      taskCount += 1;
    }
  }

  const job: JobDoc<Timestamp> = {
    ownerUid: uid,
    sourceUrl: '',
    sourceType: 'upload',
    engines: ['gemini'],
    status: 'queued',
    videoIds: uploads.map((u) => u.videoId),
    counts: { queued: uploads.length, running: 0, done: 0, failed: 0, paused: 0 },
    // Unknown until the worker reads each duration, exactly as for Facebook.
    estimatedCostUsd: {},
    createdAt: now,
    updatedAt: now,
    error: null,
  };
  batch.set(jobRef, job);
  await batch.commit();

  logger.info('createJob (upload)', {
    jobId: jobRef.id,
    uid,
    files: uploads.length,
    tasks: taskCount,
  });

  return { jobId: jobRef.id, videoIds: job.videoIds ?? [], taskCount };
}

/** Exported for the caller's duration floor, so the two cannot disagree about it. */
export const UPLOAD_MOTION_FLOOR_SECONDS = MOTION_MIN_DURATION_SECONDS;
