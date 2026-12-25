import { HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  facebookUrl,
  thumbnailFor,
  type FacebookRef,
  type JobDoc,
  type RunDoc,
  type RunStage,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { newTask } from '../lib/tasks.js';
import { placementFor } from '../lib/placement.js';

/**
 * A job for one Facebook video.
 *
 * Everything a YouTube job gets from an API call, this cannot get at all: there is no Data
 * API here that this project can use, and a Cloud Function cannot run yt-dlp. So the job is
 * created on the strength of the URL alone, and the worker fills in the title, duration,
 * uploader and upload date when it claims the task and has the media in front of it.
 *
 * The run therefore starts at `needs_file` rather than `queued`. Gemini's URL ingestion is
 * YouTube-only, so there is no point offering the run to `onRunCreated` — the file path is
 * not a fallback here, it is the only path. Reusing `needs_file` rather than inventing a
 * state means the job monitor, the worker's task handler and the `queueFilePath` button all
 * work unchanged.
 */
export async function createFacebookJob(
  uid: string,
  sourceUrl: string,
  ref: FacebookRef,
): Promise<{ jobId: string; videoIds: string[]; taskId: string }> {
  const videoId = ref.videoId;
  const url = ref.page ? sourceUrl : facebookUrl(videoId);

  const now = Timestamp.now();
  const placement = await placementFor(uid);
  const jobRef = db.collection(COLLECTIONS.jobs).doc();
  const videoRef = db.collection(COLLECTIONS.videos).doc(videoId);
  const runRef = videoRef.collection(COLLECTIONS.runs).doc();
  const taskRef = db.collection(COLLECTIONS.tasks).doc();
  const transcriptTaskRef = db.collection(COLLECTIONS.tasks).doc();

  const existing = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
  if (existing && existing.platform !== 'facebook') {
    // A numeric id long enough to be a Facebook video is not a YouTube id, so this would
    // mean two platforms disagreeing about what a document id means. Better to refuse than
    // to overwrite someone's video document.
    throw new HttpsError('already-exists', `${videoId} already exists as a different platform.`);
  }

  const video: Omit<VideoDoc<Timestamp>, 'latestRunByEngine'> = {
    videoId,
    // Placeholders until the worker has the media. Deliberately not "Unknown": the id is
    // the one true thing we have, and a reader seeing it knows what is missing.
    title: existing?.title ?? `Facebook video ${videoId}`,
    channel: existing?.channel ?? ref.page ?? 'Facebook',
    channelId: existing?.channelId ?? ref.page ?? '',
    durationSeconds: existing?.durationSeconds ?? 0,
    publishedAt: existing?.publishedAt ?? null,
    thumbnailUrl: existing?.thumbnailUrl ?? null,
    thumbnail: existing?.thumbnail ?? thumbnailFor(videoId, 'facebook'),
    fetchedAt: now,
    platform: 'facebook',
    url,
    metadataPending: true,
    transcriptStatus: 'pending',
    transcriptSource: null,
  };

  const run: RunDoc<Timestamp> = {
    runId: runRef.id,
    jobId: jobRef.id,
    ...(placement.uid ? { ownerUid: placement.uid } : {}),
    engine: 'gemini',
    armVariant: 'file',
    model: 'gemini-3.8-flash',
    stage: 'needs_file' satisfies RunStage,
    chunkCount: 1,
    startedAt: now,
    finishedAt: null,
    // No duration yet, so no estimate. Zero would read as "free", which is worse than
    // admitting we cannot say until the file is here.
    usage: {},
    error: null,
    fileTaskId: taskRef.id,
  };

  const job: JobDoc<Timestamp> = {
    ownerUid: uid,
    sourceUrl,
    sourceType: 'facebook',
    engines: ['gemini'],
    status: 'queued',
    videoIds: [videoId],
    counts: { queued: 1, running: 0, done: 0, failed: 0, paused: 0 },
    estimatedCostUsd: {},
    createdAt: now,
    updatedAt: now,
    error: null,
  };

  const batch = db.batch();
  batch.set(videoRef, video, { merge: true });
  batch.set(videoRef, { latestRunByEngine: { gemini: runRef.id } }, { merge: true });
  batch.set(runRef, run);
  batch.set(taskRef, newTask(taskRef.id, 'gemini_file_analyze', videoId, jobRef.id, runRef.id, now, placement));
  // The transcript floor is engine-independent and Facebook serves no caption tracks, so
  // this goes straight to Whisper. These are short clips; it costs seconds.
  batch.set(
    transcriptTaskRef,
    newTask(transcriptTaskRef.id, 'transcript', videoId, jobRef.id, null, now, placement),
  );
  batch.set(jobRef, job);
  await batch.commit();

  logger.info('createJob (facebook)', {
    jobId: jobRef.id,
    uid,
    videoId,
    taskId: taskRef.id,
    transcriptTaskId: transcriptTaskRef.id,
  });
  return { jobId: jobRef.id, videoIds: [videoId], taskId: taskRef.id };
}
