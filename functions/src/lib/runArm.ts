import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  DEFAULT_REPORT_LANGUAGE,
  countsFromStages,
  estimateEyesUsd,
  estimateGeminiUsd,
  fpsFor,
  jobStatusFrom,
  mergeChunks,
  parseTimestamp,
  transcriptFingerprint,
  type AnalyzedChunk,
  type ProcessingNote,
  type RunDoc,
  type RunFailureKind,
  type RunStage,
  type Transcript,
  type UserSettings,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import {
  alreadySettled,
  recordVideoBlock,
  renderFreeFallback,
  retryAt,
} from './contentBlock.js';
import { ownerSettings } from './owner.js';
import { budgetVerdict } from './budget.js';
import { ensureVideoTranslations } from './translateText.js';
import {
  GeminiArm,
  GeminiError,
  MODEL,
  classify,
  contentBlockReason,
} from './gemini.js';
import { buildAndStoreReport } from './report.js';
import { storageWriter } from './storage.js';
import { queueAgenticEyes, queueFileAnalysis } from './tasks.js';

/**
 * Executing one Arm A run.
 *
 * Everything that decides *whether* to run lives in `claimRun`, which is a transaction, and
 * everything that decides *what happened* lives in the failure handling at the bottom. The
 * middle is deliberately linear.
 */

/**
 * How long a run waits for its motion classification before giving up on it.
 *
 * Twenty minutes: the measurement itself takes 15-45 seconds, so anything past this means
 * the worker is not running rather than that it is busy. Paying full price for a video is a
 * far smaller problem than a run that never produces a report.
 */
export const MOTION_WAIT_LIMIT_MS = 20 * 60 * 1000;

/** How long to wait between checks while the measurement is outstanding. */
export const MOTION_RETRY_MS = 60 * 1000;

/**
 * What the frame-rate decision was, on the report, with the numbers behind it.
 *
 * A report that quietly used a fifth of the frames and did not say so would be impossible to
 * argue with later — "did the model miss that slide, or did it never see it?" is exactly the
 * question this line exists to answer.
 */
function motionNote(video: VideoDoc<Timestamp>): ProcessingNote[] {
  const motion = video.motion;
  if (!motion) {
    return video.motionStatus && video.motionStatus !== 'ready'
      ? [{ label: 'Motion', value: `not measured (${video.motionStatus}); analysed at 1 fps` }]
      : [];
  }
  const fps = fpsFor(motion.class);
  return [
    {
      label: 'Motion',
      value:
        `${motion.class} — frame-to-frame ${motion.motionP90.toFixed(3)} (p90), ` +
        `drift ${motion.drift.toFixed(3)} over ${motion.samples} samples; ` +
        `analysed at ${fps ?? 1} fps`,
    },
  ];
}

export interface RunRef {
  videoId: string;
  runId: string;
}

/**
 * Move a run from `queued` (or a `deferred` run whose retry time has passed) to `analyzing`,
 * atomically. Returns null when someone else already has it.
 *
 * Firestore triggers can fire more than once for the same write, and a re-delivery that
 * started a second Gemini call would double the bill and race on the report. The transaction
 * is what makes a duplicate delivery a no-op instead.
 */
export async function claimRun(ref: RunRef): Promise<RunDoc | null> {
  const runRef = db
    .collection(COLLECTIONS.videos)
    .doc(ref.videoId)
    .collection(COLLECTIONS.runs)
    .doc(ref.runId);

  return db.runTransaction(async (tx) => {
    const snapshot = await tx.get(runRef);
    const run = snapshot.data() as RunDoc<Timestamp> | undefined;
    if (!run) return null;

    const claimable =
      run.stage === 'queued' ||
      (run.stage === 'deferred' && (run.retryAfter?.toMillis() ?? 0) <= Date.now()) ||
      // A paused run is claimable whenever something re-checks it; the budget test below is
      // what decides whether it actually proceeds this time.
      run.stage === 'paused';
    if (!claimable) return null;

    tx.update(runRef, {
      stage: 'analyzing' satisfies RunStage,
      attempts: FieldValue.increment(1),
      startedAt: Timestamp.now(),
      error: null,
      failureKind: null,
      retryAfter: null,
    });
    return { ...run, stage: 'analyzing', wasPaused: run.stage === 'paused' } as RunDoc & {
      wasPaused: boolean;
    };
  });
}

export async function runGeminiFor(
  ref: RunRef,
  apiKey: string,
  kind: 'gemini' | 'agentic' = 'gemini',
): Promise<void> {
  const run = await claimRun(ref);
  if (!run) {
    logger.debug('run not claimable, another delivery has it', ref);
    return;
  }

  /**
   * A run that was held is back in the queue the moment it is claimed, whether or not it
   * goes on to run this time. Doing it here rather than only on success keeps the pairing
   * with the pause below exact: every claim of a held run decrements, and every pause
   * increments, so the two cancel however many times the sweep reconsiders it.
   */
  if ((run as RunDoc & { wasPaused?: boolean }).wasPaused) {
    await rollUpJob(run.jobId);
  }

  const videoRef = db.collection(COLLECTIONS.videos).doc(ref.videoId);
  const video = (await videoRef.get()).data() as VideoDoc<Timestamp> | undefined;
  if (!video) {
    await failRun(ref, run, new GeminiError('no video snapshot for this run', 'internal'));
    return;
  }

  /**
   * Gemini has already declined this video and used its retry. Do not ask a third time.
   *
   * Checked here, after the claim and before anything is spent, because the run that gets
   * this far may be a brand new one: a channel sweep, a dedupe pass or a re-submitted URL
   * all create fresh run documents that know nothing about a block recorded weeks ago. The
   * video document is the only thing that remembers, which is why the record lives there.
   *
   * The free report is ensured rather than assumed — the block may have been recorded before
   * this fallback existed, which is true of the three videos it was built for — and the run
   * settles as `content_blocked` without a request, so it costs nothing and reads honestly.
   * A person who wants it tried anyway goes through `rerunEngine`, which clears the record.
   */
  if (alreadySettled(video) && video.contentBlock?.engine === 'gemini') {
    const reason = video.contentBlock.reason;
    const fallback = await renderFreeFallback(ref.videoId, run as RunDoc<Timestamp>, reason);
    await updateRun(ref, {
      stage: 'failed' satisfies RunStage,
      finishedAt: Timestamp.now(),
      error: `Gemini declined this video's content on an earlier run and the one retry was ` +
        `also declined (${reason}). Not asked again; the transcript-only report stands.`,
      failureKind: 'content_blocked' satisfies RunFailureKind,
      contentBlock: {
        reason,
        attempt: 2,
        firstBlockedAt: video.contentBlock.firstBlockedAt as Timestamp,
        reportRendered: fallback.reportRendered,
        fallbackDetail: fallback.reportRendered ? null : fallback.detail,
      },
      retryAfter: null,
    });
    await rollUpJob(run.jobId);
    logger.info('skipped a video gemini has already declined', {
      ...ref,
      reason,
      reportRendered: fallback.reportRendered,
    });
    return;
  }

  /**
   * Wait for the worker to say what kind of video this is.
   *
   * A Cloud Function cannot run ffmpeg, so whether to ask for a fifth of the frames is a
   * question only the worker can answer, and asking Gemini before the answer arrives spends
   * the full amount on a video that did not need it. The run goes back to `deferred` with a
   * short retry rather than failing; `onMotionMeasured` picks it straight back up when the
   * worker writes, and the fifteen-minute sweep is the backstop if that write never comes.
   *
   * Bounded, because a run that waits forever is worse than one that pays full price: after
   * `MOTION_WAIT_LIMIT_MS` the video is analysed as ordinary video and the reason is on the
   * run document.
   */
  if (video.motionStatus === 'pending') {
    const since = (run as RunDoc<Timestamp>).motionWaitSince?.toMillis() ?? Date.now();
    const waitedMs = Date.now() - since;
    if (waitedMs < MOTION_WAIT_LIMIT_MS) {
      await updateRun(ref, {
        stage: 'deferred' satisfies RunStage,
        retryAfter: Timestamp.fromMillis(Date.now() + MOTION_RETRY_MS),
        motionWaitSince: Timestamp.fromMillis(since),
        error: 'waiting for the worker to measure how much this video moves',
        failureKind: null,
      });
      logger.info('deferring until motion is measured', { ...ref, waitedMs });
      return;
    }
    logger.warn('motion never arrived; analysing as ordinary video', { ...ref, waitedMs });
  }

  /**
   * The cap is checked after claiming and before spending anything. Doing it here rather
   * than at job creation is deliberate: a twenty-video job is priced once at submit, then
   * runs one at a time over minutes or hours, and the twentieth video should be stopped by
   * the money the first nineteen actually cost.
   */
  /**
   * The whole run's cost, not half of it.
   *
   * An agentic run buys two things on the same key: this analysis, and the eyes pass the
   * worker runs afterwards. Checking only the analysis here admitted a run on half its
   * price — it would spend on the analysis, then meet the cap at the eyes task and pause
   * there, having already bought the half nobody can get a refund on. The eyes task keeps
   * its own check for the case where the cap moves in between.
   *
   * `estimateEyesUsd` is the fitted duration model, deliberately high and floored at $0.35,
   * because density is not knowable before the run and an estimate that comes in under the
   * bill is the one that hurts. It is not derived from `EYES_MODEL_RATES`: those rates price
   * tokens after the fact, and this is the figure a gate is checked against beforehand.
   */
  const eyesHalf = kind === 'agentic' ? estimateEyesUsd(video.durationSeconds) : 0;
  const verdict = await budgetVerdict(
    'gemini',
    // The class is known by now — that is what the wait above was for — so the cap is
    // applied to what this run will actually cost rather than to the full-frame-rate figure
    // the new-job page had to guess with.
    estimateGeminiUsd(video.durationSeconds, new Date(), fpsFor(video.motion?.class)) + eyesHalf,
    { excludeRunId: ref.runId },
  );
  if (!verdict.allowed) {
    await updateRun(ref, {
      stage: 'paused' satisfies RunStage,
      finishedAt: null,
      error: verdict.reason,
      failureKind: null,
      budget: {
        spentUsd: verdict.spentUsd,
        capUsd: verdict.capUsd,
        wouldAddUsd: verdict.wouldAddUsd,
        unreadable: verdict.unknown === true,
      },
    });
    /**
     * The run has just been claimed, which already moved it out of the held bucket, so this
     * is always `queued -> paused` and never a double count. A re-pause on a later sweep is
     * claim (paused -> queued) then this (queued -> paused), which nets to nothing — the
     * pairing is what makes the arithmetic idempotent rather than a check for it being one.
     */
    await rollUpJob(run.jobId);
    logger.warn(
      verdict.unknown ? 'arm A paused: budget unreadable' : 'arm A paused: over budget',
      { ...ref, ...verdict },
    );
    return;
  }

  const settings = await settingsOfOwner();
  const reportLanguage = settings?.reportLanguage || DEFAULT_REPORT_LANGUAGE;
  /**
   * The retry after a recitation block asks for the analysis more distinctively.
   *
   * Read off the run rather than passed in, because the retry arrives through
   * `retryDeferredRuns` → `runGeminiFor` exactly like a quota retry: there is no caller to
   * carry a flag, and the run document is already the record of what happened to it. Only
   * `recitation` gets it — Google's guidance for that filter is about phrasing, while a
   * prohibited-content block is about the subject matter and rewording the instruction would
   * be a guess dressed as a remedy.
   */
  const distinctive = run.contentBlock?.reason === 'recitation';
  const arm = new GeminiArm(apiKey, reportLanguage, distinctive);

  /**
   * A fifth of the frames for a video the worker classified `slides`.
   *
   * `null` for everything else, which is Gemini's own default of one frame a second and the
   * behaviour every report so far was produced under.
   */
  const fps = fpsFor(video.motion?.class);
  if (fps !== null) {
    logger.info('reduced frame rate for a slides video', { ...ref, fps, class: video.motion?.class });
  }

  try {
    const plan = await arm.planChunks(ref.videoId, video.durationSeconds, { fps });

    // Event-driven functions are capped at 540 s. One chunk is fine; several in series may
    // not be, and a timeout leaves the run stuck at `analyzing` rather than reporting
    // anything useful, so say so up front and on the document.
    if (plan.chunks.length > 1) {
      logger.warn('multi-chunk run may exceed the event function timeout', {
        ...ref,
        chunks: plan.chunks.length,
      });
    }
    await updateRun(ref, {
      chunkCount: plan.chunks.length,
      'usage.measuredInputTokens': plan.measured,
      'usage.estimatedInputTokens': plan.estimated,
    });

    const analyzed: AnalyzedChunk[] = [];
    for (const [index, chunk] of plan.chunks.entries()) {
      logger.info('analyzing chunk', {
        ...ref,
        chunk: index + 1,
        of: plan.chunks.length,
        startSeconds: chunk.startSeconds,
      });
      const chunkOptions = {
        // Offsets are omitted entirely for a single-chunk video: an unclipped request is
        // what the free tier's YouTube path is documented for, and adding a full-length
        // window is a difference without a purpose.
        ...(plan.chunks.length > 1
          ? { startOffsetSeconds: chunk.startSeconds, endOffsetSeconds: chunk.endSeconds }
          : {}),
        fps,
      };
      const outcome = await arm.analyzeChunk(ref.videoId, chunkOptions);

      analyzed.push({
        offsetSeconds: chunk.startSeconds,
        endSeconds: chunk.endSeconds,
        result: outcome.result,
      });
      await updateRun(ref, {
        'usage.inputTokens': FieldValue.increment(outcome.inputTokens),
        'usage.outputTokens': FieldValue.increment(outcome.outputTokens),
      });
    }

    const analysis = mergeChunks(analyzed);

    /** Title and description in the reader's language, cached on the video. */
    Object.assign(
      video,
      await ensureVideoTranslations(apiKey, ref.videoId, video, reportLanguage),
    );

    await updateRun(ref, { stage: 'rendering' satisfies RunStage });

    const existingTranscript = await storageWriter().readTranscript(ref.videoId);

    /**
     * The degradation path from the plan: with no worker transcript yet, the report still
     * ships, carrying the engine's own words and flagged as non-verbatim. The worker's
     * transcript task replaces this section later and records a new run.
     */
    const transcript: Transcript = existingTranscript ?? {
      source: 'gemini_nonverbatim',
      language: analysis.language_spoken ?? null,
      detail: MODEL,
      segments: (analysis.engine_transcript ?? []).map((segment) => ({
        start_seconds: secondsOf(segment.start),
        text: segment.text,
        speaker: segment.speaker ?? null,
      })),
    };

    /**
     * Agentic stops here, with the analysis stored and the pictures still to come.
     *
     * Rendering now would produce a report without the timeline and then need a second
     * render when the worker lands it. The run stays at `analyzing`; the eyes task finishes
     * by moving it to `rendering` with an `eyesPath`, which is what `onAnalysisReady` waits
     * for. The fallback transcript is not stored: the trigger rebuilds it from the analysis
     * if the worker has not supplied a real one by then.
     */
    if (kind === 'agentic') {
      const analysisPath = await storageWriter().writeAnalysis(
        ref.videoId,
        'agentic',
        ref.runId,
        analysis,
      );
      const taskId = await queueAgenticEyes(ref.videoId, ref.runId, run.jobId ?? null);
      await updateRun(ref, {
        stage: 'analyzing' satisfies RunStage,
        analysisPath,
        model: MODEL,
        armVariant: 'url',
      });
      logger.info('arm A analysis stored; eyes queued', { ...ref, analysisPath, taskId });
      return;
    }

    await updateRun(ref, { stage: 'uploading' satisfies RunStage });
    const stored = await buildAndStoreReport({
      videoId: ref.videoId,
      engine: 'gemini',
      runId: ref.runId,
      model: MODEL,
      armVariant: 'url',
      video,
      analysis,
      transcript,
      reportLanguage,
      notes: [
        { label: 'Chunks', value: String(plan.chunks.length) },
        { label: 'Input tokens (measured)', value: plan.measured.toLocaleString('en-US') },
        { label: 'Input tokens (estimated)', value: plan.estimated.toLocaleString('en-US') },
        {
          // From the duration-and-rate model, never from countTokens: countTokens
          // over-reports what is actually billed by 13-17%, and this line is a number a
          // person reads. See geminiInputTokens.
          label: 'Estimated cost',
          value: `$${estimateGeminiUsd(video.durationSeconds, new Date(), fps).toFixed(3)}`,
        },
        ...motionNote(video),
      ],
    });

    await finishRun(ref, run, plan, stored.storagePath, transcript);
    logger.info('arm A finished', { ...ref, path: stored.storagePath });
  } catch (error) {
    const classified = classify(error);
    /**
     * A blocked video still gets its free report, and that report shows a title.
     *
     * Moving the metadata translation to after the analysis means a run that never reaches
     * the analysis never translates — and the content-block path renders a report anyway,
     * from a fresh read of the video document (`renderFreeFallback`, then `report.ts:228`).
     * Without this the free report for a blocked foreign-language video would carry its
     * original-language title where it used to carry a translated one. Best-effort and
     * budgeted: a failure here must not cost the fallback.
     */
    if (classified.kind === 'content_blocked' && video) {
      try {
        await ensureVideoTranslations(apiKey, ref.videoId, video, reportLanguage, 30_000);
      } catch (translationError) {
        logger.warn('could not translate metadata before the free fallback', {
          ...ref,
          message: String(translationError).slice(0, 200),
        });
      }
    }
    await failRun(ref, run, classified);
  }
}

async function finishRun(
  ref: RunRef,
  run: RunDoc,
  plan: { measured: number; estimated: number; chunks: unknown[] },
  storagePath: string,
  transcript: Transcript,
): Promise<void> {
  await updateRun(ref, {
    stage: 'done' satisfies RunStage,
    finishedAt: Timestamp.now(),
    chunkCount: plan.chunks.length,
    storagePath,
    // Recorded on the first render too, not just on upgrades: these are what stop
    // `onTranscriptReady` re-rendering a report against words it already used.
    transcriptSourceAtRender: transcript.source,
    transcriptFingerprintAtRender: transcriptFingerprint(transcript),
    error: null,
    failureKind: null,
    'usage.measuredInputTokens': plan.measured,
    'usage.estimatedInputTokens': plan.estimated,
  });
  await rollUpJob(run.jobId);
}

/**
 * Exported for the emulator tests: the refused-URL transition is the interesting behaviour
 * in this file and there is no way to provoke it from outside without a real refusal from
 * Gemini.
 */
export async function failRun(ref: RunRef, run: RunDoc, error: GeminiError): Promise<void> {
  /**
   * Quota is not failure. The free tier's daily YouTube allowance and its per-minute limits
   * both recover on a clock, so the run is parked with a retry time and the dispatcher picks
   * it up again rather than a person having to.
   */
  const deferred = error.kind === 'quota';

  /**
   * A refused URL is not failure either. Gemini will not *fetch* a private, unlisted,
   * region-locked or age-gated video, but it will analyse the same video from a file — so
   * the run parks at `needs_file` and the local worker takes it from there (Arm A-prime).
   * The only thing standing between the run and a report is bytes the cloud cannot reach,
   * and the worker can.
   */
  const needsFile = error.kind === 'refused_url';

  /**
   * A declined video is not a failed job, and it is not a candidate for the file path.
   *
   * `refused_url` parks at `needs_file` because the bytes are the obstacle. A content block
   * is the opposite: the model got the bytes and said no, so downloading them changes
   * nothing and the only two useful moves are to publish what we already have and to ask
   * once more later. Both happen here.
   */
  if (error.kind === 'content_blocked') {
    await failContentBlocked(ref, run, error);
    return;
  }

  const stage: RunStage = deferred ? 'deferred' : needsFile ? 'needs_file' : 'failed';
  const parked = deferred || needsFile;

  let taskId: string | null = null;
  if (needsFile && (await autoFilePathEnabled())) {
    taskId = await queueFileAnalysis(ref.videoId, ref.runId, run.jobId);
  }

  await updateRun(ref, {
    stage,
    finishedAt: parked ? null : Timestamp.now(),
    error: error.message.slice(0, 2000),
    failureKind: error.kind satisfies RunFailureKind,
    ...(deferred
      ? {
          retryAfter: Timestamp.fromMillis(
            Date.now() + (error.retryAfterSeconds ?? 900) * 1000,
          ),
        }
      : {}),
    ...(needsFile ? { fileTaskId: taskId } : {}),
  });

  if (!parked) await rollUpJob(run.jobId);

  logger[parked ? 'warn' : 'error']('arm A run did not complete', {
    ...ref,
    kind: error.kind,
    deferred,
    needsFile,
    taskId,
    message: error.message.slice(0, 500),
  });
}

/**
 * Publish the transcript-only report, then schedule the single retry — or stop.
 *
 * Exactly one retry, and the count is kept on the run's own `contentBlock.attempt` rather
 * than derived from `attempts`. `attempts` counts dispatcher claims: the three runs this was
 * built for each read `attempts: 2` having made one request to Google, so anything deciding
 * "have we retried yet" from that field answers yes before the retry has happened.
 */
async function failContentBlocked(
  ref: RunRef,
  run: RunDoc,
  error: GeminiError,
): Promise<void> {
  const reason = contentBlockReason(error.message) ?? 'prohibited_content';
  const attempt = (run.contentBlock?.attempt ?? 0) + 1;
  const lastChance = attempt >= 2;

  // The report first. It costs nothing, it does not depend on the retry, and if the write
  // below fails the video is still left with something a reader can open.
  const fallback = await renderFreeFallback(ref.videoId, run as RunDoc<Timestamp>, reason);

  await updateRun(ref, {
    stage: (lastChance ? 'failed' : 'deferred') satisfies RunStage,
    finishedAt: lastChance ? Timestamp.now() : null,
    error: error.message.slice(0, 2000),
    failureKind: 'content_blocked' satisfies RunFailureKind,
    contentBlock: {
      reason,
      attempt,
      firstBlockedAt: run.contentBlock?.firstBlockedAt ?? Timestamp.now(),
      reportRendered: fallback.reportRendered,
      fallbackDetail: fallback.reportRendered ? null : fallback.detail,
    },
    ...(lastChance ? { retryAfter: null } : { retryAfter: retryAt() }),
  });

  await recordVideoBlock(ref.videoId, reason, { settled: lastChance });

  /**
   * Rolled up either way, unlike the other parked stages.
   *
   * `deferred` counts as `queued`, so the job reads `running` while the retry is pending and
   * `done` once the free report lands beside a settled block — `jobStatusFrom` returns `done`
   * for a job that is part done and part failed, which is exactly right here: there is a
   * report. Without this call the job would sit at `failed` from the first block with a
   * finished report underneath it, which is the state that prompted the whole task.
   */
  await rollUpJob(run.jobId);

  logger.warn('gemini declined the content; published the transcript-only report', {
    ...ref,
    reason,
    attempt,
    settled: lastChance,
    reportRendered: fallback.reportRendered,
    detail: fallback.detail,
    message: error.message.slice(0, 500),
  });
}

/**
 * The owner's settings, or undefined when they cannot be read.
 *
 * Same single-user shortcut the `autoFilePath` lookup has always taken. Read here rather
 * than passed in because the dispatcher is a Firestore trigger with no caller to carry it.
 */
async function settingsOfOwner(): Promise<UserSettings | undefined> {
  const settings = await ownerSettings();
  if (!settings) logger.warn('could not read owner settings; using defaults');
  return settings;
}

/**
 * The owner's `autoFilePath` setting, defaulting to on.
 *
 * Read here rather than passed in because the dispatcher is a Firestore trigger with no
 * caller to carry it. A failure to read the setting queues the task: the alternative is a
 * run that parks silently and waits for someone to notice, and the task costs nothing until
 * a worker claims it.
 */
async function autoFilePathEnabled(): Promise<boolean> {
  try {
    const settings = await ownerSettings();
    return settings?.autoFilePath !== false;
  } catch (error) {
    logger.warn('could not read autoFilePath; queueing the file task anyway', {
      message: String(error).slice(0, 300),
    });
    return true;
  }
}

/**
 * Keep `jobs/{jobId}.counts` in step. Read-modify-write inside a transaction rather than two
 * increments, because a count going negative on a re-delivery is worse than a slow write.
 */
export async function rollUpJob(jobId: string | null): Promise<void> {
  if (!jobId) return;
  const jobRef = db.collection(COLLECTIONS.jobs).doc(jobId);

  /**
   * Read the runs, count them, write the answer. Not an increment.
   *
   * The increments drifted, and the way they drifted is worth keeping: settling clamped its
   * source bucket at zero so a re-delivered trigger could not drive a count negative, while
   * the destination was incremented unconditionally. Whenever the cache and the runs already
   * disagreed — a document written before `paused` existed, a seeded fixture, a hand edit —
   * the clamp swallowed the decrement, the increment still happened, and the total grew by
   * one with nothing raised anywhere. A three-video job reported four, which is how it was
   * found, and the only reason it was found is that three and four are small numbers.
   *
   * Recomputing has no such mode. Re-delivery is a no-op because counting twice gives the
   * same answer, a stale document heals itself on the next settle, and there is no "which
   * bucket did this come from" to get wrong. The cost is one indexed query per settle over
   * at most a batch cap's worth of runs.
   *
   * The query is inside the transaction so the count and the write see one state; reading
   * first and writing after is the gap that made the increments necessary in the first place.
   */
  await db.runTransaction(async (tx) => {
    if (!(await tx.get(jobRef)).exists) return;
    const runs = await tx.get(
      db.collectionGroup(COLLECTIONS.runs).where('jobId', '==', jobId),
    );
    const counts = countsFromStages(
      runs.docs.map((document) => (document.data() as RunDoc).stage),
    );
    tx.update(jobRef, { counts, status: jobStatusFrom(counts), updatedAt: Timestamp.now() });
  });
}

function runDocRef(ref: RunRef) {
  return db
    .collection(COLLECTIONS.videos)
    .doc(ref.videoId)
    .collection(COLLECTIONS.runs)
    .doc(ref.runId);
}

async function updateRun(ref: RunRef, fields: Record<string, unknown>): Promise<void> {
  await runDocRef(ref).update(fields);
}

/** A model-supplied timestamp that will not parse is worth zero, not worth crashing over. */
function secondsOf(timestamp: string): number {
  try {
    return parseTimestamp(timestamp);
  } catch {
    return 0;
  }
}
