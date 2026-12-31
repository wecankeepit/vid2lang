import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  jobBatchCap,
  isFreeOnly,
  chunkCount,
  estimateGeminiUsd,
  estimateJobUsd,
  MOTION_MIN_DURATION_SECONDS,
  parseFacebookUrl,
  thumbnailFor,
  parseYouTubeUrl,
  ReportKind,
  reportDocId,
  retiredEngineReason,
  satisfies,
  type UploadItem,
  type Engine,
  type JobDoc,
  type RunDoc,
  type SourceType,
  type VideoDoc,
} from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { YOUTUBE_API_KEY } from '../lib/secrets.js';
import { db } from '../lib/firebase.js';
import { newTask } from '../lib/tasks.js';
import { placementFor } from '../lib/placement.js';
import { createFacebookJob } from './createFacebookJob.js';
import { createUploadJob } from './createUploadJob.js';
import { fetchVideosById } from '../lib/youtube.js';

/**
 * Turn a selection from the preview into a job: the documents the UI watches and the tasks
 * the worker claims.
 *
 * Metadata is re-fetched here rather than taken from the request. The client already has it
 * from `expandUrl`, but durations drive both the batch cap and the cost estimate, so they
 * have to come from YouTube rather than from whatever the browser chose to send. It costs
 * one quota unit per fifty videos.
 */

export { DEFAULT_BATCH_CAP } from '@vid2lang/shared';

/**
 * Either a source URL to expand from, or the search that produced the selection. A job built
 * from caption search has no single URL behind it, and inventing one would make the job list
 * lie about where its videos came from.
 */
export interface CreateJobRequest {
  sourceUrl?: string;
  /** The caption-search query these videos were chosen from. */
  searchQuery?: string;
  videoIds: string[];
  engines?: ReportKind[];
  /**
   * Whether a free job should transcribe the audio rather than take the captions. The name is
   * historical: it once selected a local Whisper model, and now means "transcribe the audio",
   * which a subscription seat does part by part (a capped paid Gemini Flash-Lite call only as
   * a last resort).
   *
   * Off by default and deliberately so: captions for a few hundred videos are minutes and
   * transcribing the same set is hours of seat time. It is ignored when anything paid was
   * requested, because a paid analysis deserves the better transcript whatever was asked for
   * alongside it.
   */
  whisper?: boolean;
  /** Files already uploaded to the caller's own prefix in the bucket. */
  uploads?: UploadItem[];
}

export interface CreateJobResponse {
  jobId: string;
  videoIds: string[];
  /** Videos dropped before the job was written, with the reason. */
  skipped: { videoId: string; reason: string }[];
  estimatedCostUsd: Record<Engine, number>;
  taskCount: number;
}


/**
 * The job-creation logic, callable-independent.
 *
 * Extracted so the HTTPS API reaches exactly this rather than a second implementation of it.
 * A parallel copy would drift, and the drift would be invisible until the two disagreed
 * about something expensive — a batch cap, a price, which videos were skipped.
 */
export async function createJobForCaller(
  uid: string,
  data: CreateJobRequest,
): Promise<CreateJobResponse> {

    const sourceUrl = data?.sourceUrl?.trim();
    const searchQuery = data?.searchQuery?.trim();
    const uploads = data?.uploads ?? [];

    /**
     * Uploads first, and then out. They share nothing with the path below — no Data API
     * lookup, no URL parsing, no channel expansion — and the media is already in our bucket
     * rather than needing fetching, so branching here is what keeps the YouTube path
     * unchanged. Same shape as the Facebook branch immediately below.
     */
    if (uploads.length) {
      const created = await createUploadJob(uid, uploads);
      return {
        jobId: created.jobId,
        videoIds: created.videoIds,
        skipped: [],
        // Unknown until the worker reads each file's duration.
        estimatedCostUsd: {} as Record<Engine, number>,
        taskCount: created.taskCount,
      };
    }

    if (!sourceUrl && !searchQuery) {
      throw new HttpsError('invalid-argument', 'sourceUrl, searchQuery or uploads is required');
    }

    /**
     * Facebook first, and then out. It shares none of the path below — no Data API lookup,
     * no channel expansion, no URL arm — so branching here rather than threading a platform
     * flag through is what keeps the YouTube path unchanged.
     */
    const facebook = sourceUrl ? parseFacebookUrl(sourceUrl) : null;
    if (facebook) {
      const created = await createFacebookJob(uid, sourceUrl!, facebook);
      return {
        jobId: created.jobId,
        videoIds: created.videoIds,
        skipped: [],
        // Unknown until the worker has the file and can read the duration off it.
        estimatedCostUsd: {} as Record<Engine, number>,
        taskCount: 2,
      };
    }

    const ref = sourceUrl ? parseYouTubeUrl(sourceUrl) : null;
    if (sourceUrl && !ref) {
      throw new HttpsError(
        'invalid-argument',
        'sourceUrl is not a YouTube or Facebook video reference.',
      );
    }

    const requested = [...new Set(data?.videoIds ?? [])];
    if (!requested.length) throw new HttpsError('invalid-argument', 'Select at least one video.');

    const engines = normalizeEngines(data?.engines);
    const whisperRequested = data?.whisper === true;
    const skipped: CreateJobResponse['skipped'] = [];

    /**
     * What is already in the archive, before anything is counted or priced.
     *
     * Nothing checked this, so re-submitting a channel re-billed all of it: the same 48
     * videos, the same model, the same reports, charged again. The precedent is twenty lines
     * below, where `alreadyMeasured` skips motion measurement for a video that carries one —
     * the same question was being asked about a measurement and not about the report.
     *
     * **The key is the pair, not the video.** A video with a Gemini report still needs work
     * if Twelve Labs was asked for, and when the free class lands it will occupy this same
     * slot: a free report will not satisfy a request for a paid one. Deduping on `videoId`
     * alone would silently drop exactly the videos a second engine was requested for.
     *
     * **Before the batch cap**, because a re-sync of 214 videos with two new ones is two
     * videos of work and must not be refused for exceeding a cap it never needed. And before
     * the YouTube fetch, which means a re-submission costs no Data API quota either.
     */
    const wanted = await db.getAll(
      ...requested.flatMap((videoId) =>
        // Every kind, not only the requested ones: whether a request is already answered
        // depends on what exists, and a paid report answers a request for a free one.
        ReportKind.options.map((kind) =>
          db.collection(COLLECTIONS.reports).doc(reportDocId(videoId, kind)),
        ),
      ),
    );
    const haveReport = new Set(wanted.filter((d) => d.exists).map((d) => d.id));
    /**
     * What still needs doing for this video.
     *
     * `satisfies` rather than equality, because the relation is a partial order: a paid
     * report contains everything a free one would, so asking for `free` on a video that has
     * been analysed is asking for a subset of what is already there. Expressed once in
     * `shared` so the next kind added answers the question in one place instead of three.
     */
    const missingEngines = (videoId: string) =>
      engines.filter(
        (requestedKind) =>
          !ReportKind.options.some(
            (existing) =>
              haveReport.has(reportDocId(videoId, existing)) &&
              satisfies(existing, requestedKind),
          ),
      );

    /**
     * A pair with no report may still have an analysis, and that is the difference between
     * skipping and re-billing.
     *
     * Deleting a report keeps the analysis on purpose — recovery is a free re-render rather
     * than paying the model again. But dedupe asked "is there a report", so a deleted report
     * read as "needs analysing" and the next submission would have called the engine for an
     * analysis still sitting in the bucket. **Keying on the analysis is the money fix** and
     * it is right whatever else is decided about delete.
     *
     * The run document is where that is asked, and it is asked **per pair against the pair's
     * own current run**. `latestRunByEngine` is a pointer, not evidence: it survives
     * deletion, supersession and cleanup, and production carries two pairs pointing at runs
     * that no longer exist. A missing run therefore means "never analysed", which is the
     * honest reading of a pointer with nothing behind it.
     *
     * No tombstone. The run's stage is written by the thing that did the work — `done` is set
     * only after a report was stored — so it cannot disagree with the world in the way a
     * marker written by the deleter could.
     */
    const pairsWithoutReports = requested.flatMap((videoId) =>
      missingEngines(videoId).map((kind) => ({ videoId, kind })),
    );
    // `getAll` refuses an empty argument list rather than returning nothing, and every pair
    // already having a report is the *normal* case for a re-submission — the one this whole
    // block exists to serve. An existing test caught it, which is the second time today that
    // the empty case has been the one that breaks.
    const videoIds = [...new Set(pairsWithoutReports.map((p) => p.videoId))];
    const videoDocs = videoIds.length
      ? await db.getAll(...videoIds.map((id) => db.collection(COLLECTIONS.videos).doc(id)))
      : [];
    const pointers = new Map(
      videoDocs.map((d) => [d.id, (d.data() as VideoDoc | undefined)?.latestRunByEngine ?? {}]),
    );
    const runRefs = pairsWithoutReports
      .map(({ videoId, kind }) => ({
        videoId,
        kind,
        runId: (pointers.get(videoId) as Record<string, string> | undefined)?.[kind],
      }))
      .filter((p): p is { videoId: string; kind: ReportKind; runId: string } => Boolean(p.runId));
    const runDocs = runRefs.length
      ? await db.getAll(
          ...runRefs.map((p) =>
            db
              .collection(COLLECTIONS.videos)
              .doc(p.videoId)
              .collection(COLLECTIONS.runs)
              .doc(p.runId),
          ),
        )
      : [];
    const runByPair = new Map(
      runRefs.map((p, index) => [`${p.videoId}_${p.kind}`, runDocs[index]]),
    );

    /** Why this pair needs no work, or null when it does. */
    const alreadyPaidFor = (videoId: string, kind: ReportKind): string | null => {
      const run = runByPair.get(`${videoId}_${kind}`);
      // No pointer, or a pointer to a run that is gone: never analysed, so do the work.
      if (!run?.exists) return null;
      const data = run.data() as RunDoc<Timestamp>;
      if (data.stage === 'done') {
        return `Already analysed by ${kind}; its report was deleted. The analysis is kept, so re-creating the report costs nothing — nothing has been charged.`;
      }
      if (data.stage === 'rendering') {
        // A fault rather than a choice: the analysis was produced and the render never
        // finished. Worth saying so, because somebody may be waiting for a report that is
        // not coming, and re-analysing would pay twice for the same thing.
        return `Already analysed by ${kind}; its report was never rendered. That is a fault worth reporting — nothing has been charged.`;
      }
      return null;
    };

    const toProcess: string[] = [];
    for (const videoId of requested) {
      const missing = missingEngines(videoId);
      const stillNeeded = missing.filter((kind) => !alreadyPaidFor(videoId, kind));
      for (const kind of missing) {
        const paidFor = alreadyPaidFor(videoId, kind);
        if (paidFor) skipped.push({ videoId, reason: paidFor });
      }
      if (stillNeeded.length) {
        toProcess.push(videoId);
        continue;
      }
      if (!missing.length) {
        // Said, not silently dropped. A job that quietly does less than was asked is the
        // failure this project has spent a week removing.
        skipped.push({
          videoId,
          reason: `Already analysed by ${engines.join(' and ')}. Use re-run on the report to do it again.`,
        });
      }
    }

    if (!toProcess.length) {
      throw new HttpsError(
        'failed-precondition',
        `Every one of those ${requested.length} video(s) already has a ${engines.join(' and ')} ` +
          'report. Nothing to do, and nothing has been charged.',
      );
    }

    const placement = await placementFor(uid);
    const batchCap = await batchCapFor(uid, engines);
    if (toProcess.length > batchCap) {
      throw new HttpsError(
        'failed-precondition',
        `That is ${toProcess.length} videos needing work; the cap is ${batchCap}. Select fewer videos.`,
      );
    }

    const videos = await fetchVideosById(toProcess, YOUTUBE_API_KEY.value());
    const found = new Map(videos.map((v) => [v.videoId, v]));

    const accepted = [];
    for (const videoId of toProcess) {
      const video = found.get(videoId);
      if (!video) {
        skipped.push({ videoId, reason: 'YouTube returned nothing for it: deleted, or private.' });
        continue;
      }
      if (video.isLive) {
        skipped.push({ videoId, reason: 'Live or upcoming; nothing complete to analyze.' });
        continue;
      }
      accepted.push(video);
    }

    if (!accepted.length) {
      throw new HttpsError('failed-precondition', 'None of the selected videos can be analyzed.');
    }

    /**
     * Priced over the work that will actually happen, per pair.
     *
     * Not `estimateJobUsd(engines, durations)`: that assumes every accepted video runs on
     * every engine, which stopped being true the moment one of them could already have a
     * report for one engine and not the other. Summing the same per-run call the loop below
     * makes is also what keeps the number shown to a person equal to the sum of what the runs
     * record, rather than two calculations that agree until they do not.
     */
    // Every engine, not only the requested ones — the shape is `Record<Engine, number>` and
    // a consumer reading `estimatedCostUsd.twelvelabs` should get the zero it means rather
    // than `undefined`. `estimateJobUsd` has always returned it that way; an existing test
    // caught this the moment the total stopped going through it.
    const estimatedCostUsd = estimateJobUsd([], []);
    for (const video of accepted) {
      for (const engine of missingEngines(video.videoId)) {
        // A free report is priced at nothing because it costs nothing — no engine is called.
        // Skipped rather than added as zero so the total is a sum over work that bills.
        // A pair already paid for is priced at nothing too, for the same reason: it will not
        // call an engine.
        if (engine === 'free' || alreadyPaidFor(video.videoId, engine)) continue;
        estimatedCostUsd[engine] += estimateJobUsd([engine], [video.durationSeconds])[engine];
      }
    }

    const now = Timestamp.now();
    const jobRef = db.collection(COLLECTIONS.jobs).doc();
    let batch = db.batch();
    const batches = [batch];
    let taskCount = 0;

    const job: JobDoc<Timestamp> = {
      ownerUid: uid,
      sourceUrl: sourceUrl ?? `search: ${searchQuery}`,
      sourceType: ref ? sourceTypeFor(ref.kind) : 'search',
      engines,
      status: 'queued',
      videoIds: accepted.map((v) => v.videoId),
      counts: {
        queued: accepted.reduce((total, video) => total + missingEngines(video.videoId)
          .filter((kind) => !alreadyPaidFor(video.videoId, kind)).length, 0),
        running: 0, done: 0, failed: 0, paused: 0,
      },
      estimatedCostUsd,
      createdAt: now,
      updatedAt: now,
      error: null,
    };

    /**
     * Which of these videos still need measuring for motion.
     *
     * Read rather than assumed, because the video documents are merged into: a video that
     * came through an earlier job already carries its measurement, and stamping `pending`
     * over it would throw the answer away and make Arm A wait for it to be worked out again.
     */
    const existing = await db.getAll(
      ...accepted.map((v) => db.collection(COLLECTIONS.videos).doc(v.videoId)),
    );
    const alreadyMeasured = new Set(
      existing.filter((d) => (d.data() as VideoDoc | undefined)?.motion).map((d) => d.id),
    );
    /**
     * The same argument as `alreadyMeasured`, for the transcript — and it was not being made.
     *
     * The snapshot below wrote `transcriptStatus: 'pending'` and `transcriptSource: null`
     * unconditionally. `merge: true` does not save them: they are in the payload, so they
     * overwrite. Re-submitting a video that already has a transcript therefore threw away
     * the *description* of that transcript while the transcript itself stayed in the bucket
     * — the document then claiming there is nothing stored, with six segments of it sitting
     * at the path in the very next field.
     *
     * The consequence is not cosmetic. `onTranscriptReady` returns at `status !== 'ready'`,
     * so a video in that state can never be re-rendered by a transcript upgrade again: its
     * report keeps whatever words it had, and nothing anywhere says why. Found on
     * `jNQXAC9IVRw`, one of forty-four, while trying to re-render it.
     */
    const alreadyTranscribed = new Set(
      existing
        .filter((d) => {
          const video = d.data() as VideoDoc | undefined;
          return video?.transcriptStatus === 'ready' && Boolean(video.transcriptSource);
        })
        .map((d) => d.id),
    );
    const wantsMotion = (video: { videoId: string; durationSeconds: number }) =>
      engines.includes('gemini') &&
      video.durationSeconds >= MOTION_MIN_DURATION_SECONDS &&
      !alreadyMeasured.has(video.videoId);

    // The job exists before any worker task can be claimed. Large free jobs use
    // bounded batches, keeping each video, run, pointer and transcript task together.
    batch.set(jobRef, job);
    let videosInBatch = 0;
    for (const video of accepted) {
      if (isFreeOnly(engines) && videosInBatch === 50) {
        batch = db.batch();
        batches.push(batch);
        videosInBatch = 0;
      }
      videosInBatch += 1;
      const videoRef = db.collection(COLLECTIONS.videos).doc(video.videoId);
      /**
       * A merge patch, not a whole document — and the type now says so.
       *
       * It claimed to be the complete `VideoDoc` minus one field, which was a fiction the
       * moment anything became conditional: the transcript fields are omitted for a video
       * that already has a transcript, precisely so the merge leaves the existing ones
       * alone. Spelling that out is what makes the compiler agree, and it is also the honest
       * description of what is written.
       */
      const videoDoc: Omit<
        VideoDoc<Timestamp>,
        'latestRunByEngine' | 'transcriptStatus' | 'transcriptSource'
      > &
        Partial<Pick<VideoDoc<Timestamp>, 'transcriptStatus' | 'transcriptSource'>> = {
        videoId: video.videoId,
        title: video.title,
        description: video.description,
        thumbnail: thumbnailFor(video.videoId, 'youtube'),
        channel: video.channel,
        channelId: video.channelId,
        durationSeconds: video.durationSeconds,
        publishedAt: video.publishedAt,
        thumbnailUrl: video.thumbnailUrl,
        fetchedAt: now,
        // Omitted entirely for a video that already has one, so the merge leaves the
        // existing description in place rather than overwriting it with a denial.
        ...(alreadyTranscribed.has(video.videoId)
          ? {}
          : { transcriptStatus: 'pending' as const, transcriptSource: null }),
        /**
         * `pending` is what holds Arm A back until the worker has looked at the frames. A
         * video too short for the saving to be worth the wait is marked `skipped` here and
         * analysed immediately, exactly as before.
         */
        ...(alreadyMeasured.has(video.videoId)
          ? {}
          : { motionStatus: wantsMotion(video) ? 'pending' : 'skipped' }),
      };
      // Merge: a video may already be here from an earlier job, with runs of its own.
      batch.set(videoRef, videoDoc, { merge: true });

      // Only the kinds this video does not already have *and* has not already paid for. A
      // video accepted because Twelve Labs was missing must not get a second Gemini run it
      // was not asked for, and one whose report was deleted must not be re-analysed.
      for (const engine of missingEngines(video.videoId).filter(
        (kind) => !alreadyPaidFor(video.videoId, kind),
      )) {
        const runRef = videoRef.collection(COLLECTIONS.runs).doc();
        const free = engine === 'free';
        const run: RunDoc<Timestamp> = {
          runId: runRef.id,
          jobId: jobRef.id,
          // Only for a user with their own means; the pot skips such runs (docs/USER-SPEND.md).
          ...(placement.uid ? { ownerUid: placement.uid } : {}),
          engine,
          // Arm A hands Gemini a URL; Arm B uploads the file the worker downloaded.
          armVariant: engine === 'twelvelabs' ? 'file' : 'url',
          // Empty for a free run, never "none": nothing downstream should be able to print a
          // model name for work no model did.
          model: free
            ? ''
            : engine === 'twelvelabs'
              ? 'twelvelabs/pegasus-1.5'
              : 'gemini-3.8-flash',
          stage: 'queued',
          chunkCount: free ? 0 : chunkCount(engine, video.durationSeconds),
          startedAt: now,
          finishedAt: null,
          /**
           * No `usage` at all for a free run.
           *
           * A zero is a measurement and this is the absence of one — the same distinction
           * that separates a missing `counts` from a `counts` of zeros. `spentThisMonthUsd`
           * filters by engine so a free run cannot reach the spend sum either way, but a
           * zero here would still be a claim that something was measured and came to nothing.
           */
          ...(free
            ? {}
            : {
                usage: {
                  /**
                   * For an agentic run this is the analysis half only. The eyes actual is
                   * added by the worker when it finishes, and seeding the full estimate here
                   * counted the eyes twice: one 11-minute run reported $3.42 against $1.91 of
                   * eyes work, and the monthly cap reads this field.
                   */
                  estimatedCostUsd:
                    engine === 'agentic'
                      ? estimateGeminiUsd(video.durationSeconds)
                      : estimateJobUsd([engine], [video.durationSeconds])[engine],
                },
              }),
          error: null,
        };
        batch.set(runRef, run);
        batch.set(videoRef, { latestRunByEngine: { [engine]: runRef.id } }, { merge: true });

        // Arm A runs in a Cloud Function, so it needs no worker task. Arm B does.
        if (engine === 'twelvelabs') {
          const taskRef = db.collection(COLLECTIONS.tasks).doc();
          batch.set(
            taskRef,
            newTask(taskRef.id, 'twelvelabs_analyze', video.videoId, jobRef.id, runRef.id, now, placement),
          );
          taskCount += 1;
        }
      }

      if (wantsMotion(video)) {
        const motionTaskRef = db.collection(COLLECTIONS.tasks).doc();
        batch.set(
          motionTaskRef,
          newTask(motionTaskRef.id, 'classify_motion', video.videoId, jobRef.id, null, now, placement),
        );
        taskCount += 1;
      }

      /**
       * The transcript floor is engine-independent and always needed, whichever arms ran.
       *
       * `captionsOnly` carries the one choice a free job makes about it. Transcribing the
       * audio of a channel of a few hundred videos is hours of seat time against minutes for
       * captions, so it is opt-in — and only for a job that is *entirely* free, because a
       * paid analysis deserves the better transcript regardless of what was asked for
       * alongside it.
       */
      const captionsOnly =
        !whisperRequested && missingEngines(video.videoId).every((kind) => kind === 'free');
      const transcriptTaskRef = db.collection(COLLECTIONS.tasks).doc();
      batch.set(transcriptTaskRef, {
        ...newTask(transcriptTaskRef.id, 'transcript', video.videoId, jobRef.id, null, now, placement),
        ...(captionsOnly ? { payload: { captionsOnly: true } } : {}),
      });
      taskCount += 1;
    }

    let committed = 0;
    try {
      for (const part of batches) {
        await part.commit();
        committed += 1;
      }
    } catch (error) {
      if (committed) {
        await jobRef.update({
          error: 'Queueing stopped partway through. Some videos may still process; review this job before retrying.',
          updatedAt: Timestamp.now(),
        });
        throw new HttpsError('internal', `Queueing stopped partway through. Review job ${jobRef.id} before retrying.`, { jobId: jobRef.id });
      }
      throw error;
    }

    logger.info('createJob', {
      jobId: jobRef.id,
      uid,
      videos: accepted.length,
      skipped: skipped.length,
      engines,
      tasks: taskCount,
      estimatedCostUsd,
    });

    return {
      jobId: jobRef.id,
      videoIds: job.videoIds ?? [],
      skipped,
      estimatedCostUsd,
      taskCount,
    };
}

export const createJob = onCall<CreateJobRequest, Promise<CreateJobResponse>>(
  { ...CALLABLE_OPTIONS, secrets: [YOUTUBE_API_KEY], timeoutSeconds: 120 },
  async (request) => {
    const uid = await requireOwnerAccount(request);
    return createJobForCaller(uid, request.data);
  },
);

/**
 * A pending task, carrying its own document id in the body. The worker reads `taskId` off
 * the data rather than the snapshot, so the two must not disagree.
 */
/**
 * What was asked for, filtered to what exists.
 *
 * `free` is accepted and is **never the default**: a request with no `engines` still means
 * Gemini, because that is what it has always meant and a silent change of default would turn
 * somebody's paid job into a free one or the reverse. Asking for it is deliberate.
 */
function normalizeEngines(requested: ReportKind[] | undefined): ReportKind[] {
  const allowed = ReportKind.options;
  /**
   * **A retired engine is refused, not filtered.** The filter below drops anything it does not
   * recognise, which for a retired engine would be the worst available behaviour: asked for
   * `['gemini', 'twelvelabs']` the caller would get a Gemini report and no indication that half
   * the request vanished, and asked for `['twelvelabs']` alone they would get
   * "No valid engine selected", which is true of a typo and misleading about an engine that
   * existed last week and whose reports they can still read.
   */
  for (const engine of requested ?? []) {
    const reason = retiredEngineReason(engine);
    if (reason) throw new HttpsError('failed-precondition', reason);
  }
  const kinds = (requested ?? ['gemini']).filter((e): e is ReportKind => allowed.includes(e));
  if (!kinds.length) throw new HttpsError('invalid-argument', 'No valid engine selected.');
  return [...new Set(kinds)];
}

function sourceTypeFor(kind: string): SourceType {
  if (kind === 'playlist') return 'playlist';
  if (kind === 'video') return 'video';
  return 'channel';
}

async function batchCapFor(uid: string, engines: ReportKind[]): Promise<number> {
  const snapshot = await db.collection(COLLECTIONS.users).doc(uid).get();
  const cap = snapshot.get('settings.batchCap');
  return jobBatchCap(engines, cap);
}
