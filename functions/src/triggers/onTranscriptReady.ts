import { onDocumentUpdated } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  transcriptFingerprint,
  type ReportKind,
  type RunDoc,
  type RunStage,
  type VideoDoc,
} from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { storageWriter, transcriptParseFailure } from '../lib/storage.js';
import { buildAndStoreReport, reportLanguageSetting, wasDeleted } from '../lib/report.js';

/**
 * The transcript upgrade.
 *
 * A report written while the worker was offline carries the engine's own paraphrase, flagged
 * `gemini_nonverbatim`. When the worker later produces real captions it sets
 * `transcriptStatus: 'ready'`, and this re-renders every engine's latest report against the
 * new transcript.
 *
 * Nothing is re-analysed. The engine's raw output was stored beside the report precisely so
 * that swapping the transcript costs a render and not a bill. A new run document records the
 * upgrade and the earlier report stays where it was, which is what makes the compare view
 * able to show both.
 */
export const onTranscriptReady = onDocumentUpdated(
  {
    document: `${COLLECTIONS.videos}/{videoId}`,
    region: REGION,
    maxInstances: 3,
    timeoutSeconds: 300,
  },
  async (event) => {
    const before = event.data?.before.data() as VideoDoc | undefined;
    const after = event.data?.after.data() as VideoDoc<Timestamp> | undefined;
    if (!after) return;

    if (after.transcriptStatus !== 'ready') return;

    /**
     * Three ways a transcript becomes worth re-rendering for, and each was found by a report
     * that quietly stayed wrong.
     *
     * The status reaching `ready` is the original one. The *source* changing while already
     * `ready` is the second: the worker publishes twice on a video with no manual captions —
     * YouTube's auto track immediately, so a report has real words in it, then Whisper
     * minutes later. Both writes say `ready`, so a guard watching only the transition left
     * every such report permanently on the interim transcript while the video document
     * claimed `whisper_large_v3`. Caught on aMCy8WRfgrk.
     *
     * The third is a republish that changes neither: Whisper re-run on the same video, a
     * corrected caption track, a translation attached to a transcript that already existed.
     * The words change and nothing about the status or the source says so, and a report on
     * the old words is exactly as convincing as one on the new.
     *
     * Widening this is safe because `upgradeOne` compares content fingerprints and refuses to
     * re-render a report against words it already used.
     */
    const becameReady = before?.transcriptStatus !== 'ready';
    const sourceChanged = before?.transcriptSource !== after.transcriptSource;
    const republished = !sameInstant(before?.transcriptUpdatedAt, after.transcriptUpdatedAt);
    if (!becameReady && !sourceChanged && !republished) return;

    const videoId = event.params.videoId;
    const transcript = await storageWriter().readTranscript(videoId);
    if (!transcript) {
      /**
       * Record it on the video, not only in the log.
       *
       * On 2026-10-14 the worker began writing three new `validation.checks[].name` values
       * that the shared schema's enum did not list. Every transcript written afterwards
       * failed to parse here, this branch returned, and **the re-render was skipped in
       * silence** — nineteen ERRORs in Cloud Logging, none of them anywhere a person opens.
       * Eighteen reports stayed rendered from an older transcript and looked finished.
       *
       * So the fault goes where the fault is: on the document the page and `doctor` read. A
       * log line is a record for whoever already suspects something; a field is a record for
       * whoever does not.
       */
      const reason = transcriptParseFailure(videoId);
      logger.error('transcript marked ready but it could not be read', { videoId, reason });
      await db
        .collection(COLLECTIONS.videos)
        .doc(videoId)
        .set(
          {
            transcriptReadError: {
              at: Timestamp.now(),
              // Absent rather than a guess when the read failed for some other reason —
              // a missing object rather than a malformed one.
              detail: reason ?? 'the stored transcript could not be read',
              schemaMismatch: reason !== null,
            },
          },
          { merge: true },
        );
      return;
    }

    /**
     * Cleared on the way through, so the field means "right now" rather than "once".
     *
     * Without this the marker survives the deploy that fixes it, and a stale error beside a
     * correct report is the same class of lie as no error beside a wrong one.
     */
    if (after.transcriptReadError) {
      await db
        .collection(COLLECTIONS.videos)
        .doc(videoId)
        .set({ transcriptReadError: FieldValue.delete() }, { merge: true });
      logger.info('transcript reads cleanly again; cleared transcriptReadError', { videoId });
    }

    const kinds = Object.entries(after.latestRunByEngine ?? {}) as [ReportKind, string][];
    if (!kinds.length) {
      logger.debug('transcript ready, but no run has produced a report yet', { videoId });
      return;
    }

    for (const [kind, previousRunId] of kinds) {
      /**
       * A free report is *produced* here rather than upgraded.
       *
       * This is the whole of the free path's rendering: there is no analysis to wait for, so
       * the transcript arriving is the moment the document can exist. A free run therefore
       * sits `queued` from job creation until this fires, which is also why the same code
       * handles the later case — a better transcript replacing a worse one re-renders a free
       * report exactly as it re-renders an analysed one.
       *
       * The cast used to say `[Engine, string][]`, which was true until today. Left alone, a
       * `free` key would have gone to `upgradeOne`, found no stored analysis, logged "no
       * stored analysis to re-render" and returned — safe, and for entirely the wrong
       * reason, with the report never produced and nothing saying so.
       */
      /**
       * A report somebody deleted stays deleted.
       *
       * Both paths below would otherwise recreate it: `renderFree` re-renders on every
       * better transcript by design, and `upgradeOne` re-renders from the stored analysis.
       * Neither is wrong — a report on replaced words *should* be redrawn — but a report
       * that was deliberately removed is not stale, it is gone, and having it reappear
       * because a caption track improved is the system overruling the person using it.
       *
       * Checked here rather than inside each one, so there is a single place that answers it
       * and a single place to look when a report comes back anyway.
       */
      if (await wasDeleted(videoId, kind, previousRunId)) {
        logger.info('report was deleted; not recreating it on a transcript upgrade', {
          videoId,
          kind,
        });
        continue;
      }

      if (kind === 'free') {
        await renderFree(videoId, previousRunId, after, transcript);
        continue;
      }
      await upgradeOne(videoId, kind, previousRunId, after, transcript);
    }
  },
);

/**
 * Whether two Firestore timestamps mark the same moment.
 *
 * Compared by value rather than by identity: `before` and `after` are deserialised
 * separately, so two Timestamps for the same instant are never the same object and `!==`
 * would report every write as a republish.
 */
function sameInstant(before: unknown, after: unknown): boolean {
  const at = (value: unknown): number | null => {
    if (!value) return null;
    if (value instanceof Timestamp) return value.toMillis();
    if (value instanceof Date) return value.getTime();
    const maybe = value as { toMillis?: () => number; seconds?: number; _seconds?: number };
    if (typeof maybe.toMillis === 'function') return maybe.toMillis();
    const seconds = maybe.seconds ?? maybe._seconds;
    return typeof seconds === 'number' ? seconds * 1000 : null;
  };
  return at(before) === at(after);
}

/**
 * Produce (or re-produce) the free report for a video whose transcript is ready.
 *
 * Re-entrant on purpose: the trigger fires again when a better transcript replaces a worse
 * one, and a free report on the old words is exactly as stale as an analysed one. The
 * fingerprint check that guards `upgradeOne` is not reused because there is nothing expensive
 * to protect — rendering costs nothing, and the cheapest correct thing is to render again.
 */
async function renderFree(
  videoId: string,
  runId: string,
  video: VideoDoc<Timestamp>,
  transcript: NonNullable<Awaited<ReturnType<ReturnType<typeof storageWriter>['readTranscript']>>>,
): Promise<void> {
  const runRef = db
    .collection(COLLECTIONS.videos)
    .doc(videoId)
    .collection(COLLECTIONS.runs)
    .doc(runId);

  try {
    await buildAndStoreReport({
      videoId,
      engine: 'free',
      reportLanguage: await reportLanguageSetting(),
      runId,
      // Empty, never "none": nothing downstream should be able to print a model name for
      // work no model did.
      model: '',
      armVariant: 'url',
      video,
      transcript,
      notes: [
        { label: 'Analysis', value: 'none — this report was assembled without a model' },
        { label: 'Transcript source', value: transcript.source },
      ],
    });
    // No `usage`. A zero is a measurement and this is the absence of one; the budget sum
    // filters by engine anyway, but a zero here would still be a claim that something was
    // measured and came to nothing.
    await runRef.set({ stage: 'done', finishedAt: Timestamp.now(), error: null }, { merge: true });
    logger.info('free report stored', { videoId, runId, transcriptSource: transcript.source });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logger.error('free report failed', { videoId, runId, message });
    await runRef.set({ stage: 'failed', finishedAt: Timestamp.now(), error: message }, { merge: true });
  }
}

async function upgradeOne(
  videoId: string,
  engine: ReportKind,
  previousRunId: string,
  video: VideoDoc<Timestamp>,
  transcript: Awaited<ReturnType<ReturnType<typeof storageWriter>['readTranscript']>>,
): Promise<void> {
  if (!transcript) return;

  const writer = storageWriter();
  const analysis = await writer.readAnalysis(videoId, engine, previousRunId);
  if (!analysis) {
    logger.warn('no stored analysis to re-render; leaving the earlier report alone', {
      videoId,
      engine,
      previousRunId,
    });
    return;
  }

  // An agentic report's shot list is worth keeping across a transcript upgrade: the pictures
  // did not change, and re-running the eyes arm would cost money to get the same shots back.
  const eyes = engine === 'agentic' ? await writer.readEyes(videoId, engine, previousRunId) : null;

  const videoRef = db.collection(COLLECTIONS.videos).doc(videoId);
  const previous = (
    await videoRef.collection(COLLECTIONS.runs).doc(previousRunId).get()
  ).data() as RunDoc<Timestamp> | undefined;
  /**
   * Has this report already been rendered against these words?
   *
   * The fingerprint answers it when there is one. Runs written before the fingerprint
   * existed have only the source name, and for those the old comparison is still the best
   * evidence available — but a run with neither is treated as needing a render, because the
   * only thing worse than an unnecessary re-render is a reader looking at a transcript that
   * was replaced and never redrawn.
   */
  const fingerprint = transcriptFingerprint(transcript);
  if (previous?.transcriptFingerprintAtRender) {
    if (previous.transcriptFingerprintAtRender === fingerprint) return;
  } else if (previous?.transcriptSourceAtRender === transcript.source) {
    return;
  }

  const runRef = videoRef.collection(COLLECTIONS.runs).doc();
  const run: RunDoc<Timestamp> & {
    transcriptSourceAtRender: string;
    transcriptFingerprintAtRender: string;
  } = {
    runId: runRef.id,
    jobId: previous?.jobId ?? null,
    engine,
    armVariant: previous?.armVariant ?? 'url',
    model: previous?.model ?? '',
    /**
     * Created at `rendering`, never `queued`. `onRunCreated` fires on this write too, and
     * `claimRun` only takes a run that is queued — so starting anywhere else is what stops
     * an upgrade from turning into a second analysis of the same video.
     */
    stage: 'rendering' satisfies RunStage,
    chunkCount: previous?.chunkCount ?? 1,
    startedAt: Timestamp.now(),
    finishedAt: null,
    usage: {},
    error: null,
    transcriptSourceAtRender: transcript.source,
    transcriptFingerprintAtRender: fingerprint,
  };
  await runRef.set(run);

  // The shot list is reused, not recomputed, so the new run must own a copy of it. Without
  // this the report contains Seen entries that no reader can find beside the run: the page
  // looks at `{runId}.eyes.json`, finds nothing, and silently drops the visual half.
  const eyesPath =
    engine === 'agentic' && eyes ? await writer.writeEyes(videoId, engine, runRef.id, eyes) : null;

  const stored = await buildAndStoreReport({
    videoId,
    engine,
    runId: runRef.id,
    model: run.model,
    armVariant: run.armVariant,
    video,
    analysis,
    ...(eyes ? { eyes } : {}),
    transcript,
    // Whatever is cached on the video. This path has no Gemini key by design — a
    // re-render is meant to be free — so it renders the translations that exist and
    // nothing more. `backfill-translations` is what fills them for an older video.
    reportLanguage: await reportLanguageSetting(),
    notes: [
      { label: 'Rendered from', value: `analysis of run ${previousRunId}` },
      { label: 'Transcript upgraded to', value: transcript.source },
    ],
  });

  await runRef.update({
    stage: 'done' satisfies RunStage,
    finishedAt: Timestamp.now(),
    storagePath: stored.storagePath,
    ...(eyesPath ? { eyesPath } : {}),
  });

  logger.info('transcript upgraded and report re-rendered', {
    videoId,
    engine,
    previousRunId,
    runId: runRef.id,
    source: transcript.source,
  });
}
