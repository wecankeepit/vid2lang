import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  contentBlockSentence,
  type ContentBlockReason,
  type RunDoc,
  type RunStage,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { buildAndStoreReport, reportLanguageSetting } from './report.js';
import { storageWriter } from './storage.js';

/**
 * What happens when Gemini declines a video's content.
 *
 * The shape is the one the transcript path already uses: **publish what we have, then let a
 * better report supersede it.** A content block leaves a video with a finished Whisper
 * transcript and no report at all, which is the worst of the available outcomes — the words
 * are on disk, they cost real CPU to produce, and the job reads as a failure. Rendering the
 * free report immediately costs nothing, because no model is called, and the supersession
 * rule means a retry that succeeds replaces it without anybody doing anything.
 *
 * Three runs sat in that state from 2026-10-06 until this existed.
 */

/** How long before the one retry. */
const RETRY_DELAY_HOURS = 6;

export const CONTENT_BLOCK_RETRY_DELAY_MS = RETRY_DELAY_HOURS * 60 * 60 * 1000;

/**
 * Hours rather than minutes, and it is not a guess about when a filter changes its mind.
 *
 * Both filters are deterministic enough that an immediate retry is just the same request
 * again: the safety filter reads the subject matter, which does not change, and recitation
 * reads the phrasing, which the retry alters itself. The delay buys two things that are
 * real — it puts the retry outside the window of whatever model or filter revision is
 * currently deployed, and it keeps a blocked video from occupying the dispatcher's
 * concurrency while a human might still be watching the job. There is exactly one retry
 * either way, so a longer wait costs nothing but latency on a report that already exists.
 */
export function retryAt(now: Date = new Date()): Timestamp {
  return Timestamp.fromMillis(now.getTime() + CONTENT_BLOCK_RETRY_DELAY_MS);
}

export interface FallbackOutcome {
  /** Whether a free report now exists for this video. */
  reportRendered: boolean;
  /** Why not, when it does not. Recorded on the run so the reason is never only in a log. */
  detail: string;
}

/**
 * Render the free report for a video whose analysis was declined.
 *
 * Writes a **separate `free` run** rather than reusing the blocked one, and that is a
 * correctness requirement rather than tidiness. `latestRunByEngine` maps a report kind to the
 * run that produced it, and `onTranscriptReady` iterates it: pointing `free` at the Gemini
 * run would make the next better transcript call `renderFree` on that run and overwrite its
 * stage to `done`, erasing the record of the block and the retry along with it.
 */
export async function renderFreeFallback(
  videoId: string,
  blockedRun: RunDoc<Timestamp>,
  reason: ContentBlockReason,
): Promise<FallbackOutcome> {
  const videoRef = db.collection(COLLECTIONS.videos).doc(videoId);
  const video = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
  if (!video) return { reportRendered: false, detail: 'no video snapshot to render from' };

  /**
   * No transcript, no fallback, and the run says so rather than claiming a report exists.
   *
   * The three videos that prompted this all had `transcriptStatus: ready` before the block,
   * because Whisper runs on the worker and finishes long before the analysis is dispatched.
   * That ordering is the normal case and not a guarantee: a video blocked before its
   * transcript lands has nothing to assemble, and inventing a report from a title would be
   * worse than a failure that is labelled accurately.
   */
  if (video.transcriptStatus !== 'ready') {
    return {
      reportRendered: false,
      detail: `no transcript to fall back to (transcript is ${video.transcriptStatus})`,
    };
  }

  const transcript = await storageWriter().readTranscript(videoId);
  if (!transcript) {
    return { reportRendered: false, detail: 'transcript is marked ready but could not be read' };
  }

  // Reuse the video's existing free run when there is one — a free report may already have
  // been asked for alongside the analysis — so this cannot leave two free runs pointing at
  // one report.
  const existingFreeRunId = video.latestRunByEngine?.free;
  const runRef = existingFreeRunId
    ? videoRef.collection(COLLECTIONS.runs).doc(existingFreeRunId)
    : videoRef.collection(COLLECTIONS.runs).doc();

  if (!existingFreeRunId) {
    const run: RunDoc<Timestamp> = {
      runId: runRef.id,
      jobId: blockedRun.jobId,
      engine: 'free',
      armVariant: 'url',
      // Empty, never a model name: no model wrote this and nothing downstream should be able
      // to print one for work none did.
      model: '',
      stage: 'rendering' satisfies RunStage,
      chunkCount: 0,
      startedAt: Timestamp.now(),
      finishedAt: null,
      error: null,
      // No `usage`. A zero is a measurement and this is the absence of one.
    };
    await runRef.set(run);
  }

  try {
    await buildAndStoreReport({
      videoId,
      engine: 'free',
      reportLanguage: await reportLanguageSetting(),
      runId: runRef.id,
      model: '',
      armVariant: 'url',
      video,
      transcript,
      /**
       * The provenance goes in the processing notes, which the renderer prints in the
       * document itself.
       *
       * Not in `front_matter`: that is a strict zod schema shared with 108 stored reports,
       * and this project has already made every one of them unreadable once by tightening a
       * field they were written before. The notes are the existing mechanism for exactly
       * this — chunking, warnings, cost — and they travel with the report, so a reader who
       * has only the shared link still sees why there is no visual section.
       */
      notes: [
        { label: 'Analysis', value: `none — ${contentBlockSentence(reason)}` },
        { label: 'Fallback', value: 'gemini_content_blocked' },
        { label: 'Block reason', value: reason },
        { label: 'Attempted at', value: new Date().toISOString() },
        { label: 'Transcript source', value: transcript.source },
      ],
    });
    await runRef.set(
      { stage: 'done' satisfies RunStage, finishedAt: Timestamp.now(), error: null },
      { merge: true },
    );
    logger.info('free report stored in place of a blocked analysis', { videoId, reason });
    return { reportRendered: true, detail: contentBlockSentence(reason) };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    await runRef.set(
      { stage: 'failed' satisfies RunStage, finishedAt: Timestamp.now(), error: message },
      { merge: true },
    );
    logger.error('the free fallback itself failed', { videoId, reason, message });
    return { reportRendered: false, detail: `the free fallback failed: ${message}` };
  }
}

/**
 * Record on the video that an engine declined it, so a later job does not re-ask.
 *
 * `settled` flips on the second block, which is the one that ends it. Written with `merge`
 * and never deleted: a channel sweep months later reads this and skips the engine, and the
 * only thing that should clear it is a person deciding to try again.
 */
export async function recordVideoBlock(
  videoId: string,
  reason: ContentBlockReason,
  { settled }: { settled: boolean },
): Promise<void> {
  const videoRef = db.collection(COLLECTIONS.videos).doc(videoId);
  const existing = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
  await videoRef.set(
    {
      contentBlock: {
        engine: 'gemini' as const,
        reason,
        // Preserved across the retry: the first block is when this started, and overwriting
        // it would make the record say the block happened at the moment it was given up on.
        firstBlockedAt: existing?.contentBlock?.firstBlockedAt ?? Timestamp.now(),
        settled,
      },
    },
    { merge: true },
  );
}

/** Whether this video has already used up its one retry for this engine. */
export function alreadySettled(video: Pick<VideoDoc<unknown>, 'contentBlock'>): boolean {
  return video.contentBlock?.settled === true;
}

/** Clears the record, for the manual "try again anyway" path. Exported for the callable. */
export async function clearVideoBlock(videoId: string): Promise<void> {
  await db
    .collection(COLLECTIONS.videos)
    .doc(videoId)
    .set({ contentBlock: FieldValue.delete() }, { merge: true });
}
