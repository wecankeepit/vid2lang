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
  WORKER_STALE_AFTER_SECONDS,
  type AnalyzedChunk,
  type GatewayRoute,
  type ProcessingNote,
  type ReportRoute,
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
import {
  MAX_CAP_USD,
  gatewayFallbackReason,
  scrubGatewayIds,
  videoAsksEnabled,
  type GatewayFallbackReason,
  type VideoMeasurement,
} from './bloomwinnowVideo.js';
import { ensureVideoTranslations } from './translateText.js';
import {
  GeminiArm,
  GeminiError,
  MODEL,
  classify,
  contentBlockReason,
  type ChunkPlan,
} from './gemini.js';
import { buildAndStoreReport } from './report.js';
import { storageWriter } from './storage.js';
import { queueAgenticEyes, queueFileAnalysis, queueWebReask } from './tasks.js';
import { workerLiveness } from './captions.js';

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
 * How long a run waits for a worker to claim its analysis task before paying instead.
 *
 * **Not derived from how long an A-prime run takes.** I measured those first, as asked: 9 real
 * billed `gemini/file` runs, 10-24 s. That basis is wrong twice over — those runs predate both
 * the download and the gateway, and the figure the grace actually needs is not "how long does
 * the work take" but "how long until we can be sure no worker will take it".
 *
 * A live worker claims within one poll (5 s). A dead one is already visible: `workerLiveness`
 * reports offline after `WORKER_STALE_AFTER_SECONDS` (240 s), and the route is only chosen
 * when it reports online. So the gap this covers is the narrow one where the worker dies
 * *after* that check and before claiming — bounded by the staleness window, plus a sweep
 * interval of margin because the sweep is what re-examines it.
 *
 * A short grace is safe here only because of the in-flight guard in `runGeminiFor` (see
 * `workerTaskInFlight`): a task already claimed or running is never overtaken, however long it
 * takes. Without that guard no grace would be safe, since the work legitimately runs for
 * minutes -- the two content-block re-asks took 586 s on a seat. Changing one means reading
 * the other.
 */
export const WORKER_WAIT_LIMIT_MS = WORKER_STALE_AFTER_SECONDS * 1000 + 15 * 60 * 1000;

/** How soon a run waiting on a worker is reconsidered. One poll, plus slack. */
export const WORKER_RETRY_MS = 30 * 1000;

/**
 * What a subscription seat takes in one go, in seconds.
 *
 * Mirrors `WEB_MAX_SECONDS` in the worker's `bloomwinnow_video.py`, read from §15.20's
 * catalog figures. **Duration only here**; the worker checks the bytes too, once it has the
 * file and can. A number here that drifts high costs a download and a seat refusal, then the
 * paid path — visible in `reportRouteWhy`, not silent.
 */
export const SEAT_MAX_SECONDS = 3600;

/**
 * What the frame-rate decision was, on the report, with the numbers behind it.
 *
 * A report that quietly used a fifth of the frames and did not say so would be impossible to
 * argue with later — "did the model miss that slide, or did it never see it?" is exactly the
 * question this line exists to answer.
 */
/**
 * How long a chunk may be waited for in-band before the run is parked.
 *
 * Short of the function's own 540 s so the parking happens here rather than the platform
 * killing the invocation mid-analysis. Most videos finish inside it; the contract allows a
 * job 45 minutes, which no Function can wait out, which is what the parking is for.
 */
const GATEWAY_CHUNK_DEADLINE_MS = 420_000;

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

  if (kind === 'gemini' && run.reportRoute !== 'functions-url') {
    const decision = await chooseReportRoute(run as RunDoc<Timestamp>);

    if (decision.route === 'worker-file') {
      const inFlight = await workerTaskInFlight(ref.runId);
      if (inFlight) {
        await updateRun(ref, {
          stage: 'deferred' satisfies RunStage,
          retryAfter: Timestamp.fromMillis(Date.now() + WORKER_RETRY_MS),
          error: `the worker is analysing this video (task ${inFlight})`,
          failureKind: null,
        });
        logger.info('worker already has this run; not paying alongside it', {
          ...ref,
          task: inFlight,
        });
        return;
      }

      const since = (run as RunDoc<Timestamp>).workerWaitSince?.toMillis() ?? null;
      const waitedMs = since === null ? 0 : Date.now() - since;

      if (since === null || waitedMs < WORKER_WAIT_LIMIT_MS) {
        const taskId = await queueFileAnalysis(ref.videoId, ref.runId, run.jobId);
        await updateRun(ref, {
          stage: 'deferred' satisfies RunStage,
          retryAfter: Timestamp.fromMillis(Date.now() + WORKER_RETRY_MS),
          workerWaitSince: Timestamp.fromMillis(since ?? Date.now()),
          reportRoute: 'worker-file' satisfies ReportRoute,
          reportRouteWhy: null,
          fileTaskId: taskId,
          error: 'offered to a subscription seat on the worker',
          failureKind: null,
        });
        logger.info('routed to the worker', { ...ref, taskId, waitedMs });
        return;
      }

      //: Past the grace with nothing in flight. The report still has to be made, so it takes
      //: today's path and says so -- the owner accepted the dependence, not a missing report.
      logger.warn('no worker claimed this run in time; paying instead', { ...ref, waitedMs });
      await updateRun(ref, {
        reportRoute: 'functions-url' satisfies ReportRoute,
        reportRouteWhy: 'no worker claimed the task within the grace',
        workerWaitSince: null,
      });
    } else {
      await updateRun(ref, {
        reportRoute: 'functions-url' satisfies ReportRoute,
        reportRouteWhy: decision.why,
      });
    }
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
    /**
     * Phase 16: measure and analyse through bloomwinnow when the video switch is on.
     *
     * The arithmetic and the chunk budget are unchanged — only who measures has moved, from
     * `countTokens` to the gateway's free `measure:true`, which is built from the same spec
     * as the ask that follows it.
     */
    let viaGateway = await videoAsksEnabled();
    let plan: (ChunkPlan & { measurement?: VideoMeasurement }) | undefined;
    if (viaGateway) {
      try {
        plan = await arm.planChunksViaBloomwinnow(ref.videoId, video.durationSeconds, { fps });
      } catch (error) {
        /**
         * The gateway could not pay Google, so this run pays Google itself.
         *
         * Cost-neutral by construction: §15.20 bills a video ask to the calling account's own
         * Google key, which is vid2lang's, under the same $25 cap the gate above already
         * applied. The fallback spends what the gateway would have spent, without the gateway.
         * Nothing was spent on the refusal — a refusal sends nothing to Google.
         *
         * Narrow on purpose. `gatewayFallbackReason` reads `code` and `status` only, so a 400
         * about the video, a content block, a ceiling and a 503 all still behave as they did.
         */
        const reason = gatewayFallbackReason(error);
        if (!reason) throw error;
        await noteGatewayFallback(ref, reason, error);
        viaGateway = false;
      }
    }
    plan ??= await arm.planChunks(ref.videoId, video.durationSeconds, { fps });

    /**
     * A second gate, on the higher of the two estimates, before anything is paid for.
     *
     * The first gate above runs on our own duration-and-rate figure, before the measurement
     * exists. This one runs on the measurement, and takes whichever is higher: ours has been
     * wrong in both directions, and the gateway's carries a worst-case output allowance ours
     * does not. The higher of two estimates is the only one that cannot under-gate.
     */
    let chunkCapUsd = 0;
    const measurement = plan.measurement;
    if (measurement) {
      const theirs = measurement.estimatedCostUsd * plan.chunks.length;
      const ours =
        estimateGeminiUsd(video.durationSeconds, new Date(), fps) + eyesHalf;
      const gate = await budgetVerdict('gemini', Math.max(theirs, ours), {
        excludeRunId: ref.runId,
      });
      logger.info('bloomwinnow measurement', {
        ...ref,
        tokens: measurement.tokens,
        basis: measurement.basis,
        theirs,
        ours,
      });
      if (!gate.allowed) {
        await updateRun(ref, {
          stage: 'paused' satisfies RunStage,
          finishedAt: null,
          error: gate.reason,
          budget: {
            spentUsd: gate.spentUsd,
            capUsd: gate.capUsd,
            wouldAddUsd: gate.wouldAddUsd,
            unreadable: gate.unknown === true,
          },
        });
        logger.warn('arm A paused on the measured estimate', { ...ref, theirs, ours });
        return;
      }
      // A ceiling we accept per chunk, not a prediction: twice the measured estimate, held
      // under the contract's own $15, and floored so a very short clip still has room.
      chunkCapUsd = Math.min(
        MAX_CAP_USD,
        Math.max(0.5, measurement.estimatedCostUsd * 2),
      );
    }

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
      let outcome: Awaited<ReturnType<typeof arm.analyzeChunkViaBloomwinnow>> | undefined;
      if (viaGateway) {
        try {
          outcome = await arm.analyzeChunkViaBloomwinnow(
            ref.videoId,
            index,
            chunkOptions,
            chunkCapUsd,
            GATEWAY_CHUNK_DEADLINE_MS,
          );
        } catch (error) {
          // The key can lapse between the measure and a chunk, or between two chunks, so the
          // same fallback is here and not only above. Mixing is safe: the chunks are already
          // decided, and the results merge whichever path produced them.
          const reason = gatewayFallbackReason(error);
          if (!reason) throw error;
          await noteGatewayFallback(ref, reason, error);
          viaGateway = false;
        }
      }
      outcome ??= await arm.analyzeChunk(ref.videoId, chunkOptions);

      if ('blocked' in outcome) {
        // The gateway's typed refusal, carried into Phase 13's own path by the words
        // `contentBlockReason` already reads.
        throw new GeminiError(
          `bloomwinnow refused: ${outcome.blocked}${outcome.detail ? ` — ${outcome.detail}` : ''}`,
          'content_blocked',
        );
      }
      if ('pending' in outcome) {
        /**
         * The job outlived what a Function may wait, so the run is parked for the sweeper.
         *
         * `retryDeferredRuns` already reconsiders `deferred` runs on a clock and re-enters
         * this function, so there is no second scheduled function to write: re-entering is
         * safe and cheap because every `requestId` here is deterministic, which means the
         * creates are given the first run back rather than starting a second paid one.
         *
         * `retryAfter` is five minutes out, past the contract's two-minute window in which a
         * request still starting with the same id answers 409.
         */
        await updateRun(ref, {
          stage: 'deferred' satisfies RunStage,
          retryAfter: Timestamp.fromMillis(Date.now() + 5 * 60 * 1000),
          finishedAt: null,
          error: null,
          bloomwinnow: { pendingVideoId: outcome.pending, chunkIndex: index },
        });
        logger.info('analysis job still running; parked for the sweeper', {
          ...ref,
          videoId: outcome.pending,
          chunkIndex: index,
        });
        return;
      }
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

    /**
     * Title and description in the reader's language, cached on the video.
     *
     * **After the analysis, deliberately.** On Gemini these are two short calls that cost a
     * fraction of a cent once per foreign video; through bloomwinnow they may take minutes
     * each, and a 540-second function that spent its first minutes here could time out before
     * analysing anything — trading the thing the run exists for against a translated title.
     * Running it here means the analysis is already done and recorded, the step carries its
     * own budget, and anything it skips fills in on the next render from the cache on the
     * video document.
     */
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
/**
 * Record that this run left the gateway, in Firestore and in the log.
 *
 * Two readers, two needs. The log gets the gateway's own words, account id and all, because
 * that is where a diagnosis is made. The run document gets the scrubbed sentence and the
 * reason code, because that is what a person sees and what makes a lapsed key share visible
 * without anybody thinking to read Cloud Logging — a fallback nobody can see is a feature that
 * is on, doing nothing, and saying nothing.
 */
async function noteGatewayFallback(
  ref: RunRef,
  reason: GatewayFallbackReason,
  error: unknown,
): Promise<void> {
  const message = error instanceof Error ? error.message : String(error);
  logger.warn('bloomwinnow could not pay Google; falling back to the direct path', {
    ...ref,
    reason,
    from: 'bloomwinnow-api',
    to: 'gemini-direct',
    message: message.slice(0, 300),
  });
  /**
   * `error` is deliberately not touched. A fallback is not a failure of the run: this one goes
   * on to succeed and write `error: null`, and a message parked there in the meantime would
   * show a completed report as having errored. The record of the fallback is `gatewayFallback`
   * itself, whose presence is the whole signal; the words live in the log.
   */
  await updateRun(ref, {
    gatewayFallback: {
      reason,
      from: 'bloomwinnow-api' satisfies GatewayRoute,
      to: 'gemini-direct' satisfies GatewayRoute,
      at: Timestamp.now(),
    },
  });
}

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
    // The log above keeps the gateway's own words; Firestore and the UI get them without
    // bloomwinnow's internal account id, which means nothing to a reader of ours.
    error: scrubGatewayIds(error.message).slice(0, 2000),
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

  let reaskTaskId: string | null = null;
  if (lastChance) {
    reaskTaskId = await queueWebReask(ref.videoId, ref.runId, run.jobId);
  }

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
    reaskTaskId,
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
/**
 * Whether the owner's switches put video on subscriptions.
 *
 * **This file may read `videoSub`, and `gatewayFallback.test.ts` says so explicitly.** It
 * used to be fenced out of all four routing files, for a stated reason: a reader "would be
 * dead code at best, and at worst would put a channel list on a path that has no file to
 * send". the owner's 2026-12-16 decision changed that premise — "with `videoSub` off nothing
 * changes from today" cannot be honoured without reading it here. The half of the fence that
 * still holds is asserted in that test: **no Functions source names a channel.** Choosing
 * where the work goes is this file's business; choosing how to ask is the worker's.
 *
 * Both switches, as the worker requires: `videoSub` alone means nothing, it only picks
 * between seats and the paid API once `video` is on. `=== true`, never truthiness — an absent
 * field is not `false`, and reading it as such is the bug this project has hit before.
 */
async function videoOnSubscriptions(): Promise<boolean> {
  try {
    const snap = await db.collection('config').doc('bloomwinnow').get();
    const data = snap.data() ?? {};
    return data.video === true && data.videoSub === true;
  } catch (error) {
    //: Unreadable is not "on". The paid path still makes the report.
    logger.warn('could not read the bloomwinnow switches; staying on the paid path', {
      error: String(error),
    });
    return false;
  }
}

/** The one place the route is decided, so there is one list of reasons. */
async function chooseReportRoute(
  run: RunDoc<Timestamp>,
): Promise<{ route: ReportRoute; why: string | null }> {
  if (run.reportRoute === 'worker-file') return { route: 'worker-file', why: null };

  if (!(await videoOnSubscriptions())) {
    return { route: 'functions-url', why: 'subscriptions are switched off' };
  }

  /**
   * **A video over an hour is walked window by window on the worker**, as of 2026-12-16.
   *
   * It used to be refused here: A-prime asked about a whole video in one ask, so anything a
   * seat would not take whole was downloaded, refused on size or duration, and then asked of
   * the paid API as one windowless ask — worse than today's chunks. 24 of 240 videos are over
   * an hour, and they were the ones that could never be free.
   *
   * Nothing is checked here any more, and that is deliberate: **every reason to decline the
   * route needs the file.** The span depends on the bitrate, and so does whether the seats
   * save anything at all once egress is counted — the gateway reads our copy out of the
   * bucket, which above about 5 Mbps on three hours costs more than the Gemini call it
   * avoids. The worker runs that guard after the download, where the download is still free
   * ingress and nothing has been spent, and writes the bitrate into `reportRouteWhy` when it
   * declines. A duration test here would only guess at it.
   *
   * What the worker cannot do is pay for a long video in one ask, and it does not try: a
   * plan it cannot finish fails the run, which comes back through here as `worker-file` is
   * dropped and Arm A chunks it at today's price.
   */

  const workers = await db.collection('workers').get();
  const live = workerLiveness(
    workers.docs.map((d) => (d.data().lastSeenAt as Timestamp | undefined)?.toDate() ?? null),
  );
  if (!live.online) {
    return { route: 'functions-url', why: 'no worker was alive to take it' };
  }

  return { route: 'worker-file', why: null };
}

/**
 * The id of this run's analysis task if a worker still has it, else null.
 *
 * `pending` counts as in flight: a task waiting in the queue is one a live worker is about to
 * claim, and overtaking it is the double run this exists to prevent.
 */
async function workerTaskInFlight(runId: string): Promise<string | null> {
  const found = await db
    .collection(COLLECTIONS.tasks)
    .where('runId', '==', runId)
    .where('type', '==', 'gemini_file_analyze')
    .where('status', 'in', ['pending', 'claimed', 'running'])
    .limit(1)
    .get();
  return found.empty ? null : found.docs[0]!.id;
}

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
