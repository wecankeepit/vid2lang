import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  DEFAULT_REPORT_LANGUAGE,
  primaryLanguage,
  VID2LANG_VERSION,
  renderReport,
  isPaidKind,
  reportDocId,
  thumbnailFor,
  watchUrl,
  type StoredAnalysisResult,
  type StoredEyesResult,
  type StoredAnalysisPart,
  type StoredEyesPartial,
  type StoredEyesWindow,
  type ArmVariant,
  type ReportKind,
  type Engine,
  type ProcessingNote,
  type Report,
  type ReportDoc,
  type RunDoc,
  type Transcript,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { newTask } from './tasks.js';
import { placementForRun } from './placement.js';
import { ownerSettings } from './owner.js';
import { storageWriter } from './storage.js';

/**
 * Assemble, render, and store one report.
 *
 * Shared by the arm that produced the analysis and by the re-render that swaps in a better
 * transcript later, because those two must not produce subtly different files. The engine's
 * raw analysis is stored alongside so the second path never has to ask an engine anything.
 */

export interface BuildReportInput {
  videoId: string;
  /** The engine, or `free` for a report no model wrote. */
  engine: ReportKind;
  /**
   * The reader's language. Decides the report's own prose, and which of the title, the
   * source description and the transcript need a translation beside them.
   */
  reportLanguage?: string;
  runId: string;
  model: string;
  /**
   * How the engine received the video. Arm A hands over a URL and downloads nothing; Arm B
   * uploads a file the worker fetched. Recording it wrongly would make the compare view
   * unable to tell Arm A from Arm A-prime, which is the whole reason the field exists.
   */
  armVariant: ArmVariant;
  video: VideoDoc<Timestamp>;
  /**
   * Tolerant on the way in: a report may be built from a freshly produced analysis or from
   * one read back out of storage, and the stored ones predate the shot_types vocabulary.
   * Rendering only ever prints these values, so the constraint buys nothing here.
   *
   * Absent only for a free report, and the invariant is enforced below rather than trusted.
   * It is what lets every reader treat a missing analysis as "no model ran" instead of "the
   * model failed" — and a paid report that slipped through without one would quietly break
   * that for everybody.
   */
  analysis?: StoredAnalysisResult;
  /**
   * The eyes transcript, for the one kind that carries one.
   *
   * Optional and independent of `analysis`: a report can have an analysis without eyes (every
   * report before today) but an agentic report always has both. The renderer keys on its
   * presence, so a missing shot list produces the ordinary transcript rather than an empty
   * section titled "what you see".
   */
  eyes?: StoredEyesResult;
  /**
   * What each eyes window was made from, straight off the run document.
   *
   * Passed separately from `eyes` because the worker writes them to different places: the
   * shots go to storage, this stays on the run. Absent on every run written before the worker
   * recorded it, and the renderer says nothing about provenance for those.
   */
  eyesMadeFrom?: StoredEyesWindow[];
  /**
   * Straight off the run, like `eyesMadeFrom`: present only when the monthly cap ended the walk
   * through the windows early, so the renderer can say where the description stops. Absent is
   * "the whole video was described".
   */
  eyesPartial?: StoredEyesPartial;
  /** One entry per window when a long video was analysed window by window on the seats. */
  analysisParts?: StoredAnalysisPart[];
  transcript: Transcript;
  notes: ProcessingNote[];
}

export interface StoredReport {
  storagePath: string;
  latestStoragePath: string;
  analysisPath: string;
}

/**
 * Remove a free report once a paid one exists for the same video.
 *
 * Safe to do automatically for one reason and it is worth being precise about it: a free
 * report is **re-derivable at zero cost** from a transcript that is still stored. Nothing
 * irreversible is lost, which is exactly what makes this different from the user-initiated
 * delete — that one destroys something a person paid for and has to behave accordingly.
 *
 * It does not resurrect. If the paid report is later deleted the video simply has no report,
 * which is accurate, and a free job re-runs for nothing if that is wanted.
 *
 * The Drive copy goes too, and that is a change of policy for this path only. The objection
 * was to keeping a free report alongside a paid one; leaving it in Drive is keeping it, and
 * a folder quietly accumulating superseded duplicates is the thing being objected to. This
 * function cannot do it — the Google credential lives on the worker, not here — so it leaves
 * a tombstone the worker's Drive sweep acts on.
 */
async function supersedeFreeReport(videoId: string): Promise<void> {
  try {
    const ref = db.collection(COLLECTIONS.reports).doc(reportDocId(videoId, 'free'));
    const snapshot = await ref.get();
    if (!snapshot.exists) return;
    const free = snapshot.data() as ReportDoc<Timestamp>;

    const writer = storageWriter();
    await writer.deleteReport(free.storagePath, free.latestStoragePath, free.pdfPath, free.latestPdfPath);

    if (free.driveFileId) {
      // Written before the document goes, because the document is where the file id lives.
      await db.collection(COLLECTIONS.driveDeletions).doc(free.driveFileId).set({
        driveFileId: free.driveFileId,
        videoId,
        kind: 'free',
        reason: 'superseded by an analysed report',
        requestedAt: Timestamp.now(),
      });
    }

    await ref.delete();

    /**
     * And the pointer, which is the half that matters more than the document.
     *
     * `onTranscriptReady` iterates `latestRunByEngine` and produces a free report for every
     * `free` key it finds. Leaving the key would have made the next transcript change — a
     * Whisper upgrade, a corrected caption track — quietly recreate the report that was just
     * superseded. Found by running this against production rather than by testing it: the
     * document was gone and the pointer was still there.
     */
    await db
      .collection(COLLECTIONS.videos)
      .doc(videoId)
      .set({ latestRunByEngine: { free: FieldValue.delete() } }, { merge: true });

    logger.info('free report superseded', { videoId, hadDriveCopy: Boolean(free.driveFileId) });
  } catch (error) {
    // Never fail the paid report over this. The analysed report is the thing that cost money
    // and the thing the reader wants; a leftover free one is untidy, not broken, and the next
    // paid render for this video tries again.
    logger.warn('could not supersede the free report', {
      videoId,
      message: error instanceof Error ? error.message : String(error),
    });
  }
}

/**
 * Whether this pair's report is missing *because somebody deleted it*.
 *
 * The first version of this asked the run's stage: report gone and stage `done` means it was
 * rendered once and removed. That was wrong, and the transcript-upgrade tests said so within
 * a minute — a run reaches `done` when its *analysis* finishes, and the upgrade path exists
 * precisely to render a report for a finished run that has not got one. The rule would have
 * silently disabled the transcript upgrade, which is a far more expensive failure than the
 * one it was guarding against.
 *
 * It is worth being exact about why the same evidence serves `createJob` and not this.
 * `createJob` asks **"has this pair already been paid for?"** and `done` answers it
 * completely: the analysis exists, so do not charge again — true whether the report was
 * deleted, never rendered, or is being written right now. This asks **"did a person remove
 * this on purpose?"**, and no stage answers that, because deletion is an event and a stage
 * is a position. Two questions that happen to look at the same document are still two
 * questions.
 *
 * So the event is recorded, on the run, by the thing that performs it. Not a tombstone
 * document — the objection to those stands, and a separate record of what does not exist is
 * a second source of truth about existence that goes stale the moment a report comes back.
 * This is a timestamp on the run that produced the report, in the collection that is already
 * the history of what happened to this pair, and it is superseded naturally: a re-render
 * creates a new run, and the new run carries no such mark.
 */
export async function wasDeleted(
  videoId: string,
  kind: ReportKind,
  runId: string,
): Promise<boolean> {
  const reportRef = db.collection(COLLECTIONS.reports).doc(reportDocId(videoId, kind));
  if ((await reportRef.get()).exists) return false;

  const run = (
    await db
      .collection(COLLECTIONS.videos)
      .doc(videoId)
      .collection(COLLECTIONS.runs)
      .doc(runId)
      .get()
  ).data() as (RunDoc<Timestamp> & { reportDeletedAt?: Timestamp }) | undefined;
  return Boolean(run?.reportDeletedAt);
}

/**
 * The owner's report language, defaulting to English.
 *
 * Its own function because three render paths need it and none of them has a caller to pass
 * it down. A failure to read it renders in English, which is what every report before this
 * setting existed was written in.
 */
export async function reportLanguageSetting(): Promise<string> {
  const settings = await ownerSettings();
  return settings?.reportLanguage || DEFAULT_REPORT_LANGUAGE;
}

/**
 * The eyes fields of a run document, as the report build wants them.
 *
 * Each is spread only when it has something to say, so a run written before the worker
 * recorded it -- or one that never stopped early -- carries nothing and the renderer says
 * nothing: no empty provenance heading, and no "stops early" notice on a whole report.
 * A function, not two lines inside the trigger, so the step from a run document to a rendered
 * report can be tested without a storage bucket.
 */
export function eyesInputsFromRun(
  run: Pick<RunDoc<Timestamp>, 'eyesMadeFrom' | 'eyesPartial'>,
): Pick<BuildReportInput, 'eyesMadeFrom' | 'eyesPartial'> {
  return {
    ...(run.eyesMadeFrom?.length ? { eyesMadeFrom: run.eyesMadeFrom } : {}),
    ...(run.eyesPartial ? { eyesPartial: run.eyesPartial } : {}),
  };
}

/**
 * The `Report` a build input describes, with nothing stored and nothing read.
 *
 * Lifted out of `buildAndStoreReport` so the step between a run document and a rendered
 * report can be tested without a bucket: this suite has no storage emulator, and a field that
 * is carried in by the trigger but dropped here would otherwise only show up in a real report.
 */
export function assembleReport(input: BuildReportInput): Report {
  const { videoId, engine, runId, model, video, analysis, transcript, notes } = input;

  const reportLanguage = input.reportLanguage || DEFAULT_REPORT_LANGUAGE;
  const titleTranslation = video.titleTranslations?.[primaryLanguage(reportLanguage)];
  const descriptionTranslation =
    video.descriptionTranslations?.[primaryLanguage(reportLanguage)];

  return {
    front_matter: {
      video_id: videoId,
      title: video.title,
      // Only when it is actually a translation. A field holding the same string as `title`
      // would make every English report claim to have been translated.
      ...(titleTranslation?.text && titleTranslation.text !== video.title
        ? { title_translated: titleTranslation.text }
        : {}),
      report_language: reportLanguage,
      channel: video.channel,
      channel_id: video.channelId,
      published_at: video.publishedAt,
      duration_seconds: video.durationSeconds,
      // The video's own URL where it has one — a YouTube watch URL is a pure function of
      // the id, a Facebook one is not, so the doc carries it.
      // An uploaded file has no page anywhere. Empty rather than a fabricated watch URL:
      // `watchUrl` would happily build one for an id YouTube has never heard of, and every
      // timestamp in the report would then link somewhere that 404s.
      url: video.platform === 'upload' ? '' : (video.url ?? watchUrl(videoId)),
      // The model's judgement when there is one, otherwise whatever the transcript
      // detected. A free report still knows what language was spoken, because Whisper or
      // the caption track said so.
      language_spoken: analysis?.language_spoken ?? transcript.language ?? null,
      engine,
      model,
      arm_variant: input.armVariant,
      transcript_source: transcript.source,
      generated_at: new Date().toISOString(),
      run_id: runId,
      vid2lang_version: VID2LANG_VERSION,
    },
    ...(analysis ? { analysis } : {}),
    ...(input.eyes ? { eyes: input.eyes } : {}),
    ...(input.eyesMadeFrom?.length ? { eyes_made_from: input.eyesMadeFrom } : {}),
    ...(input.eyesPartial ? { eyes_partial: input.eyesPartial } : {}),
    //: Spread conditionally for the same reason: a single-ask run must carry no empty array,
    //: so the renderer says nothing about provenance rather than printing an empty heading.
    ...(input.analysisParts?.length ? { analysis_parts: input.analysisParts } : {}),
    transcript,
    source_description: video.description
      ? {
          original: video.description,
          language: video.descriptionLanguage ?? null,
          translated: descriptionTranslation?.text ?? null,
          model: descriptionTranslation?.model ?? null,
        }
      : null,
    // Straight off the video document, where the worker put it. The renderer decides whether
    // it says anything worth a section; this only has to not lose it.
    heatmap: video.heatmap ?? null,
    processing_notes: notes,
  };
}

export async function buildAndStoreReport(input: BuildReportInput): Promise<StoredReport> {
  const { videoId, engine, runId, model, video, analysis, transcript } = input;

  /**
   * Free means no analysis, and no analysis means free. Stated here because the whole design
   * rests on it: the renderer omits the model-written sections when the analysis is missing,
   * and every reader is told it may treat that as "no model ran". A paid report stored
   * without one would make that inference wrong everywhere at once, silently, and a free
   * report carrying one would print sections the document says do not exist.
   */
  if ((engine === 'free') !== (analysis === undefined)) {
    throw new Error(
      `report ${videoId}/${engine}: a free report must have no analysis and a paid one must ` +
        `have one (analysis ${analysis ? 'present' : 'absent'})`,
    );
  }

  const writer = storageWriter();

  const report = assembleReport(input);
  const reportLanguage = input.reportLanguage || DEFAULT_REPORT_LANGUAGE;
  const titleTranslation = video.titleTranslations?.[primaryLanguage(reportLanguage)];

  const written = await writer.writeReport({
    videoId,
    engine,
    runId,
    markdown: renderReport(report),
  });
  // Nothing to store for a free report, and an empty object would be a file claiming an
  // analysis exists.
  const analysisPath = analysis
    ? await writer.writeAnalysis(videoId, engine as Engine, runId, analysis)
    : '';

  /**
   * The identity of the Drive file, carried across the re-render.
   *
   * The write below is a plain `set` on purpose — the PDF fields describe the run that just
   * became the previous one and must not survive. `driveFileId` is different in kind: it
   * names a *file*, and that file is still there, still holding whatever link somebody
   * pasted into a document. Dropped, the next sweep sees a report with no Drive copy and
   * uploads a second one, leaving the first orphaned under a name nothing points at.
   *
   * This is not hypothetical and it is not the supersession incident it was mistaken for.
   * Two orphans were found in Drive during the flat rename — an MKBHD report and the Andrew
   * Ng course — and both are files whose report documents had been re-rendered out from
   * under them. The second of those is one of the two reports about to be re-rendered again
   * for the heatmap, which is how this was noticed: by asking what the re-render would do
   * before running it.
   *
   * `driveSyncedRunId` is deliberately *not* carried. It names the run whose PDF is in the
   * file, and that is exactly what has just stopped being true — leaving it would tell the
   * sweep this file is current when its contents are a render behind.
   */
  const previous = (
    await db.collection(COLLECTIONS.reports).doc(reportDocId(videoId, engine)).get()
  ).data() as ReportDoc<Timestamp> | undefined;

  const reportDoc: ReportDoc<Timestamp> = {
    videoId,
    engine,
    runId,
    ...(previous?.driveFileId
      ? {
          driveFileId: previous.driveFileId,
          driveFileLink: previous.driveFileLink ?? null,
          driveFileName: previous.driveFileName ?? null,
        }
      : {}),
    storagePath: written.path,
    latestStoragePath: written.latestPath,
    transcriptSource: transcript.source,
    model,
    armVariant: input.armVariant,
    /**
     * What the list shows under the title.
     *
     * The model's summary when there is one. For a free report it is the uploader's own
     * description, because the list needs a line and that is the closest true thing — and
     * the row already carries the kind, so where the text came from is visible rather than
     * implied. A generated-looking summary on a report that says no model ran would be the
     * worse of the two lies available here.
     */
    summary: (analysis?.summary ?? video.description ?? '').slice(0, 1000),
    ...(titleTranslation?.text && titleTranslation.text !== video.title
      ? { titleTranslated: titleTranslation.text }
      : {}),
    reportLanguage,
    thumbnail: video.thumbnail ?? thumbnailFor(videoId, video.platform),
    title: video.title,
    channel: video.channel,
    generatedAt: Timestamp.now(),
  };

  const batch = db.batch();
  // A plain `set`, so a re-render drops the previous run's `pdfPath`, `latestPdfPath` and
  // `pdfRunId` rather than carrying them onto a document they no longer describe. The
  // reader is offered nothing until the task below puts a current PDF back.
  batch.set(db.collection(COLLECTIONS.reports).doc(reportDocId(videoId, engine)), reportDoc);
  batch.set(
    db.collection(COLLECTIONS.videos).doc(videoId),
    { latestRunByEngine: { [engine]: runId } },
    { merge: true },
  );

  // The PDF twin is made on the Mac, from the Markdown this function just wrote. See the
  // `render_pdf` task type for why it cannot be made here: fonts, not architecture.
  const pdfTaskRef = db.collection(COLLECTIONS.tasks).doc();
  batch.set(pdfTaskRef, {
    ...newTask(pdfTaskRef.id, 'render_pdf', videoId, '', runId, Timestamp.now(), await placementForRun(videoId, runId)),
    payload: { engine, storagePath: written.path },
  });

  await batch.commit();

  if (isPaidKind(engine)) await supersedeFreeReport(videoId);

  logger.info('report stored', {
    videoId,
    engine,
    runId,
    path: written.path,
    transcriptSource: transcript.source,
    storage: writer.kind,
  });

  return {
    storagePath: written.path,
    latestStoragePath: written.latestPath,
    analysisPath,
  };
}
