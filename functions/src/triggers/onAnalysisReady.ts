import { onDocumentUpdated } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  StoredAnalysisResult,
  COLLECTIONS,
  costNote,
  estimateUsd,
  type RunDoc,
  type RunStage,
  type Transcript,
  type VideoDoc,
  transcriptFingerprint,
} from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { db } from '../lib/firebase.js';
// Arm B settles runs for the same jobs Arm A does, so it uses Arm A's roll-up rather than a
// copy of it. The copy existed, character for character, and would have had to learn about
// held runs at the same moment or a job's status would depend on which arm wrote last.
import { rollUpJob } from '../lib/runArm.js';
import { storageWriter } from '../lib/storage.js';
import { buildAndStoreReport, eyesInputsFromRun, reportLanguageSetting } from '../lib/report.js';

/**
 * Render what the worker analysed.
 *
 * Arm B runs on the local machine — it downloads, chunks, and asks Pegasus — but it stops at
 * the analysis and writes it to storage. This picks it up. One renderer produces every
 * report whichever arm produced the analysis, which is the only way the compare view is
 * comparing engines rather than comparing two renderers.
 *
 * The signal is a run moving to `rendering` with an `analysisPath` on it.
 */
export const onAnalysisReady = onDocumentUpdated(
  {
    document: `${COLLECTIONS.videos}/{videoId}/${COLLECTIONS.runs}/{runId}`,
    region: REGION,
    maxInstances: 3,
    timeoutSeconds: 300,
  },
  async (event) => {
    const before = event.data?.before.data() as RunDoc | undefined;
    const after = event.data?.after.data() as RunDoc<Timestamp> | undefined;
    if (!after) return;

    // Arm A also passes through `rendering`, but it renders inline and never publishes an
    // analysis path for someone else to pick up — so the path is the discriminator, not the
    // stage alone. An agentic run publishes the analysis first and the eyes later; the
    // second arrival changes `eyesPath` rather than `analysisPath`, and both must render.
    const path = after.analysisPath;
    if (!path || after.stage !== 'rendering') return;
    const eyesArrived = Boolean(after.eyesPath) && after.eyesPath !== before?.eyesPath;
    if (before?.analysisPath === path && !eyesArrived) return;

    const { videoId, runId } = event.params;
    const writer = storageWriter();

    const raw = await writer.readReport(path);
    if (!raw) {
      await fail(videoId, runId, `no analysis stored at ${path}`);
      return;
    }

    // Tolerant, like every other read of stored data. The strict schema is enforced where
    // it belongs — the worker validates the engine's output against the emitted JSON Schema
    // before writing — and applying it again here would reject any analysis written before
    // the shot_types vocabulary existed, which is a re-render failing for a reason that has
    // nothing to do with the analysis.
    const parsed = StoredAnalysisResult.safeParse(JSON.parse(raw));
    if (!parsed.success) {
      // The worker validates before writing, so reaching here means the two sides have
      // drifted — worth saying so rather than rendering something half-shaped.
      await fail(
        videoId,
        runId,
        `stored analysis does not match the schema: ${parsed.error.issues
          .slice(0, 3)
          .map((i) => `${i.path.join('.')}: ${i.message}`)
          .join('; ')}`,
      );
      return;
    }

    const video = (
      await db.collection(COLLECTIONS.videos).doc(videoId).get()
    ).data() as VideoDoc<Timestamp> | undefined;
    if (!video) {
      await fail(videoId, runId, 'no video snapshot for this run');
      return;
    }

    const analysis = parsed.data;
    const stored = await writer.readTranscript(videoId);
    const transcript: Transcript = stored ?? {
      source: 'gemini_nonverbatim',
      language: analysis.language_spoken ?? null,
      detail: after.model,
      segments: (analysis.engine_transcript ?? []).map((segment) => ({
        start_seconds: secondsOf(segment.start),
        text: segment.text,
        speaker: segment.speaker ?? null,
      })),
    };

    const eyes = after.eyesPath ? await writer.readEyes(videoId, after.engine, runId) : null;
    if (after.engine === 'agentic' && !eyes) {
      await fail(videoId, runId, `no eyes transcript stored at ${after.eyesPath ?? '(no path)'}`);
      return;
    }

    const result = await buildAndStoreReport({
      videoId,
      engine: after.engine,
      runId,
      model: after.model,
      armVariant: after.armVariant,
      video,
      analysis,
      ...(eyes ? { eyes } : {}),
      // Straight off the run, where the worker writes the record of a stop on the spending cap.
      ...eyesInputsFromRun(after),
      transcript,
      reportLanguage: await reportLanguageSetting(),
      notes: [
        { label: 'Chunks', value: String(after.chunkCount ?? 1) },
        {
          label: 'Analyzed minutes',
          value: String(after.usage?.analyzedMinutes ?? '—'),
        },
        //: The run's own figure, not a fresh estimate. The estimate is only the fallback for a
        //: run that recorded none, where it is still labelled an estimate.
        ...costNote(after.usage, estimateUsd(after.engine, video.durationSeconds)),
        ...(eyes
          ? [
              {
                label: 'Eyes transcript',
                value: `${eyes.shots.length} shots · gemini-4-neon · agentic`,
              },
            ]
          : []),
      ],
    });

    await runRef(videoId, runId).update({
      stage: 'done' satisfies RunStage,
      finishedAt: Timestamp.now(),
      storagePath: result.storagePath,
      transcriptSourceAtRender: transcript.source,
      transcriptFingerprintAtRender: transcriptFingerprint(transcript),
      error: null,
    });
    await rollUpJob(after.jobId ?? null);

    logger.info('arm B rendered', {
      videoId,
      runId,
      engine: after.engine,
      path: result.storagePath,
      transcriptSource: transcript.source,
    });
  },
);

function runRef(videoId: string, runId: string) {
  return db
    .collection(COLLECTIONS.videos)
    .doc(videoId)
    .collection(COLLECTIONS.runs)
    .doc(runId);
}

async function fail(videoId: string, runId: string, message: string): Promise<void> {
  logger.error('could not render an analysis', { videoId, runId, message });
  await runRef(videoId, runId).update({
    stage: 'failed' satisfies RunStage,
    finishedAt: Timestamp.now(),
    error: message.slice(0, 2000),
    failureKind: 'invalid_output',
  });
}

function secondsOf(timestamp: string): number {
  const parts = timestamp.split(':').map(Number);
  if (parts.some((n) => !Number.isFinite(n))) return 0;
  return parts.length === 3
    ? parts[0]! * 3600 + parts[1]! * 60 + parts[2]!
    : (parts[0] ?? 0) * 60 + (parts[1] ?? 0);
}
