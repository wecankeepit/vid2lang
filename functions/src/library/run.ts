import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  DEFAULT_REPORT_LANGUAGE,
  LIBRARY_WINDOWS,
  REDUCED_FPS,
  StoredEyesResult,
  Transcript,
  chunkCount,
  estimateLibraryUsd,
  eyesWindows,
  languageName,
  libraryRefusal,
  mergeChunks,
  parseTimestamp,
  primaryLanguage,
  renderReport,
  reportDocId,
  scrubKeys,
  watchUrl,
  type AnalysisResult,
  type EyesShot,
  type LibraryDoc,
  type ProcessingNote,
  type ReportDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import {
  GeminiArm,
  GeminiError,
  MODEL,
  classify,
  contentBlockReason,
  type MediaFile,
} from '../lib/gemini.js';
import { EYES_MODEL, analyzeEyesDirect } from '../lib/geminiEyes.js';
import { assembleReport } from '../lib/report.js';
import { storageWriter } from '../lib/storage.js';
import { libraryConfig, libraryRef, reserveUnits } from './access.js';
import {
  deleteFile,
  readFile,
  transcribe,
  translateMetadata,
  videoRef,
  type Transcribed,
} from './google.js';
import {
  libraryFiles,
  rollUp,
  runRef,
  type LibraryRunDoc,
  type LibraryVideoDoc,
} from './jobs.js';
import { requireKey } from './keys.js';

/**
 * One report in a visitor's library, start to finish, on the visitor's own Gemini key.
 *
 * The analysis and the prompts are the shared archive's own (`GeminiArm`, `renderReport`). What
 * differs is where the words come from: the archive's worker fetches YouTube's captions, but this
 * runs in a data centre, which is not served them, so here Gemini writes down what it hears.
 *
 * Nothing in this file may call the gateway, read a secret or touch a root collection. The tests
 * in `library.test.ts` hold it to that.
 */

/** Inside the Function's 540 seconds, with room left to write down what happened. */
const RUN_LIMIT_MS = 500_000;

class TookTooLong extends GeminiError {
  constructor() {
    super('This took longer than one run here may last. Running it again often works.', 'transport');
  }
}

async function within<T>(ms: number, work: Promise<T>): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new TookTooLong()), ms);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/** Take a queued run, so that a second delivery of the same event does nothing and bills nothing. */
async function claim(uid: string, runId: string): Promise<LibraryRunDoc | null> {
  const ref = runRef(uid, runId);
  return db.runTransaction(async (tx) => {
    const run = (await tx.get(ref)).data() as LibraryRunDoc | undefined;
    if (run?.stage !== 'queued') return null;
    tx.update(ref, { stage: 'analyzing', startedAt: Timestamp.now() });
    return run;
  });
}

export async function runLibrary(uid: string, runId: string): Promise<void> {
  const run = await claim(uid, runId);
  if (!run) return;
  await rollUp(uid, run.jobId);
  let key: string | undefined;
  try {
    key = await requireKey(uid, 'gemini');
    await within(RUN_LIMIT_MS, make(uid, run, key));
  } catch (error) {
    await fail(uid, run, error, key);
  }
  await rollUp(uid, run.jobId);
  if (key) await tidyUpload(uid, run.videoId, key);
}

async function videoOf(uid: string, videoId: string): Promise<LibraryVideoDoc> {
  const snapshot = await libraryRef(uid).collection(COLLECTIONS.videos).doc(videoId).get();
  if (!snapshot.exists) throw new GeminiError('That video is no longer in your library.', 'internal');
  return snapshot.data() as LibraryVideoDoc;
}

/** The video as Google will open it: its address, or the uploaded file once it is ready. */
async function mediaOf(
  uid: string,
  video: LibraryVideoDoc,
  key: string,
): Promise<{ media: MediaFile; upload: MediaFile | undefined; durationSeconds: number }> {
  if (video.platform !== 'upload') {
    return {
      media: videoRef(watchUrl(video.videoId)),
      upload: undefined,
      durationSeconds: video.durationSeconds,
    };
  }
  const until = Date.now() + 240_000;
  for (;;) {
    const file = await readFile(key, video.fileName ?? '');
    if (!file || file.state === 'FAILED') {
      throw new GeminiError(
        file
          ? 'Google could not read this file.'
          : 'Google no longer has this file: it keeps an upload for two days. Drop it on New job again.',
        'unsupported_media',
      );
    }
    if (file.state === 'ACTIVE') {
      let durationSeconds = Math.round(file.durationSeconds) || video.durationSeconds;
      if (!durationSeconds) {
        // Sound carries no duration in the file's record. Google counts 32 tokens a second.
        const tokens = await new GeminiArm(key).countTokens(video.videoId, { media: file.media });
        durationSeconds = Math.max(1, Math.round(tokens / 32));
      }
      if (durationSeconds !== video.durationSeconds) {
        await libraryRef(uid).collection(COLLECTIONS.videos).doc(video.videoId).update({ durationSeconds });
        video.durationSeconds = durationSeconds;
      }
      return { media: file.media, upload: file.media, durationSeconds };
    }
    if (Date.now() > until) throw new TookTooLong();
    await new Promise((resolve) => setTimeout(resolve, 4000));
  }
}

async function languageOf(uid: string): Promise<string> {
  const doc = (await libraryRef(uid).get()).data() as LibraryDoc | undefined;
  return doc?.language || DEFAULT_REPORT_LANGUAGE;
}

async function analyse(
  key: string,
  language: string,
  video: LibraryVideoDoc,
  upload: MediaFile | undefined,
  fps: number | null,
): Promise<{ analysis: AnalysisResult; parts: number; inputTokens: number; outputTokens: number }> {
  const ask = async (distinctive: boolean) => {
    const arm = new GeminiArm(key, language, distinctive);
    const options = { ...(upload ? { media: upload } : {}), fps: upload?.audioOnly ? null : fps };
    // Counting is free and decides the split, so it is asked only where a split is possible.
    const chunks =
      upload?.audioOnly || (chunkCount('gemini', video.durationSeconds) === 1 && video.durationSeconds < 7200)
        ? [{ startSeconds: 0, endSeconds: video.durationSeconds }]
        : (await arm.planChunks(video.videoId, video.durationSeconds, options)).chunks;
    const answers = await Promise.all(
      chunks.map((chunk) =>
        arm.analyzeChunk(video.videoId, {
          ...options,
          ...(chunks.length > 1
            ? { startOffsetSeconds: chunk.startSeconds, endOffsetSeconds: chunk.endSeconds }
            : {}),
        }),
      ),
    );
    return {
      analysis: mergeChunks(
        answers.map((answer, i) => ({
          offsetSeconds: chunks[i]!.startSeconds,
          endSeconds: chunks[i]!.endSeconds,
          result: answer.result,
        })),
      ),
      parts: chunks.length,
      inputTokens: answers.reduce((sum, a) => sum + a.inputTokens, 0),
      outputTokens: answers.reduce((sum, a) => sum + a.outputTokens, 0),
    };
  };
  try {
    return await ask(false);
  } catch (error) {
    // The archive's one remedy for the copyright filter: ask for the reader's own words.
    if (contentBlockReason(classify(error).message) === 'recitation') return ask(true);
    throw error;
  }
}

async function make(uid: string, run: LibraryRunDoc, key: string): Promise<void> {
  const video = await videoOf(uid, run.videoId);
  const lengthWasKnown = video.durationSeconds > 0;
  const { media, upload, durationSeconds } = await mediaOf(uid, video, key);
  const refusal = libraryRefusal(run.engine, durationSeconds);
  if (refusal) throw new GeminiError(refusal, 'unsupported_media');
  if (run.engine === 'agentic' && !lengthWasKnown) {
    // Counted now: when the job was made, nobody knew how many windows this file needs.
    await reserveUnits(uid, eyesWindows(durationSeconds).length, await libraryConfig());
  }
  const language = await languageOf(uid);
  const fps = run.slides ? REDUCED_FPS : null;

  const [words, seen, translated] = await Promise.allSettled([
    transcribe(key, media, durationSeconds, language),
    run.engine === 'free' ? Promise.resolve(null) : analyse(key, language, video, upload, fps),
    withTranslations(uid, video, key, language),
  ]);
  if (translated.status === 'fulfilled') Object.assign(video, translated.value);

  if (seen.status === 'rejected') {
    const why = classify(seen.reason);
    // Declined by a filter, with the words in hand: keep what there is, as the archive does.
    if (why.kind === 'content_blocked' && words.status === 'fulfilled') {
      await store(uid, { ...run, engine: 'free' }, video, {
        language,
        transcript: words.value.transcript,
        notes: notesFor(run, durationSeconds, words.value),
      });
    }
    throw why;
  }
  if (run.engine === 'free' && words.status === 'rejected') throw classify(words.reason);

  const analysis = seen.value?.analysis;
  const transcribed: Transcribed =
    words.status === 'fulfilled'
      ? words.value
      : { transcript: engineWords(analysis!), missing: [{ start: 0, end: durationSeconds }] };
  const notes = notesFor(run, durationSeconds, transcribed, seen.value?.parts);
  if (seen.value) {
    await runRef(uid, run.runId).update({
      chunkCount: seen.value.parts,
      'usage.inputTokens': seen.value.inputTokens,
      'usage.outputTokens': seen.value.outputTokens,
    });
  }

  if (run.engine === 'agentic') {
    await openWindows(uid, run, analysis!, transcribed.transcript, notes, durationSeconds, language);
    return;
  }
  await store(uid, run, video, { language, transcript: transcribed.transcript, analysis, notes });
  await finish(uid, run);
}

/** The analysis's own account of the speech, for when nobody could write the speech down. */
function engineWords(analysis: AnalysisResult): Transcript {
  return {
    source: 'gemini_nonverbatim',
    language: analysis.language_spoken ?? null,
    detail: MODEL,
    segments: (analysis.engine_transcript ?? []).map((s) => {
      let start = 0;
      try {
        start = parseTimestamp(s.start);
      } catch {
        // A time the model wrote badly: the line is worth more than its place.
      }
      return { start_seconds: start, text: s.text, speaker: s.speaker ?? null };
    }),
  };
}

function clock(seconds: number): string {
  return new Date(seconds * 1000).toISOString().slice(11, 19);
}

function notesFor(
  run: LibraryRunDoc,
  durationSeconds: number,
  words: Transcribed,
  parts = 1,
): ProcessingNote[] {
  return [
    { label: 'Keys', value: "every model call was made with the reader's own Gemini key" },
    ...(parts > 1 ? [{ label: 'Chunks', value: String(parts) }] : []),
    ...(run.slides ? [{ label: 'Motion', value: `marked as slides; analysed at ${REDUCED_FPS} fps` }] : []),
    ...(words.missing.length
      ? [
          {
            label: 'Not written down',
            value: words.missing.map((m) => `${clock(m.start)} to ${clock(m.end)}`).join(', '),
          },
        ]
      : []),
    {
      label: 'Estimated cost',
      value: `$${estimateLibraryUsd(run.engine, durationSeconds, { slides: run.slides }).toFixed(3)}`,
    },
  ];
}

async function withTranslations(
  uid: string,
  video: LibraryVideoDoc,
  key: string,
  language: string,
): Promise<Partial<LibraryVideoDoc>> {
  const at = primaryLanguage(language);
  if (video.titleLanguage && (video.titleTranslations?.[at] || video.titleLanguage === at)) return {};
  const answer = await translateMetadata(key, video, language);
  if (!answer) return {};
  const field = (text: string) => ({ text, model: MODEL, translatedAt: Timestamp.now() });
  const update: Partial<LibraryVideoDoc> = {
    titleLanguage: primaryLanguage(answer.title_language),
    descriptionLanguage: primaryLanguage(answer.description_language),
    ...(answer.title ? { titleTranslations: { ...video.titleTranslations, [at]: field(answer.title) } } : {}),
    ...(answer.description
      ? { descriptionTranslations: { ...video.descriptionTranslations, [at]: field(answer.description) } }
      : {}),
  };
  await libraryRef(uid).collection(COLLECTIONS.videos).doc(video.videoId).update(update);
  return update;
}

interface Made {
  language: string;
  transcript: Transcript;
  analysis?: AnalysisResult;
  eyes?: StoredEyesResult;
  notes: ProcessingNote[];
}

async function store(
  uid: string,
  run: LibraryRunDoc,
  video: LibraryVideoDoc,
  made: Made,
): Promise<void> {
  // Deleted while it was being made: writing now would put back what they asked to be gone.
  if (!(await runRef(uid, run.runId).get()).exists) return;
  const { videoId, engine, runId } = run;
  const writer = storageWriter();
  const files = libraryFiles(uid);
  const json = (value: unknown) => JSON.stringify(value);
  const markdown = renderReport(
    assembleReport({
      videoId,
      engine,
      reportLanguage: made.language,
      runId,
      model: engine === 'free' ? 'none' : MODEL,
      armVariant: run.armVariant,
      video,
      analysis: made.analysis,
      eyes: made.eyes,
      transcript: made.transcript,
      notes: made.notes,
    }),
  );
  const { path, latestPath } = files.report(videoId, engine, runId);
  const text = 'text/markdown; charset=utf-8';
  await Promise.all([
    writer.writeObject(path, markdown, text),
    writer.writeObject(latestPath, markdown, text),
    writer.writeObject(files.transcript(videoId), json(made.transcript), 'application/json'),
    ...(made.analysis
      ? [writer.writeObject(files.analysis(videoId, engine, runId), json(made.analysis), 'application/json')]
      : []),
    ...(made.eyes
      ? [writer.writeObject(files.eyes(videoId, engine, runId), json(made.eyes), 'application/json')]
      : []),
  ]);
  const titleTranslated = video.titleTranslations?.[primaryLanguage(made.language)]?.text;
  const report: ReportDoc<Timestamp> = {
    videoId,
    engine,
    runId,
    storagePath: path,
    latestStoragePath: latestPath,
    transcriptSource: made.transcript.source,
    model: engine === 'free' ? 'none' : MODEL,
    armVariant: run.armVariant,
    summary: (made.analysis?.summary ?? video.description ?? '').slice(0, 1000),
    ...(titleTranslated && titleTranslated !== video.title ? { titleTranslated } : {}),
    reportLanguage: made.language,
    thumbnail: video.thumbnail,
    title: video.title,
    channel: video.channel,
    generatedAt: Timestamp.now(),
  };
  const library = libraryRef(uid);
  const batch = db.batch();
  batch.set(library.collection(COLLECTIONS.reports).doc(reportDocId(videoId, engine)), report);
  batch.set(
    library.collection(COLLECTIONS.videos).doc(videoId),
    { transcriptStatus: 'ready', transcriptSource: made.transcript.source },
    { merge: true },
  );
  await batch.commit();
}

async function finish(uid: string, run: LibraryRunDoc): Promise<void> {
  const ref = runRef(uid, run.runId);
  if (!(await ref.get()).exists) return;
  await ref.update({ stage: 'done', finishedAt: Timestamp.now(), error: null, failureKind: null });
}

const ADVICE: Partial<Record<string, string>> = {
  quota:
    'Your Gemini key is out of requests or credit for now. Wait, or raise its limit in Google AI ' +
    'Studio, then run this again.',
  refused_url:
    'Gemini could not open this video (private, age-restricted or blocked in some countries). ' +
    'Download it and drop the file on New job instead.',
  content_blocked: "Gemini declined this video's content.",
};

async function fail(uid: string, run: LibraryRunDoc, error: unknown, key?: string): Promise<void> {
  const why = classify(error);
  const message = scrubKeys(why.message, [key]).slice(0, 600);
  logger.warn('library run failed', { runId: run.runId, kind: why.kind, message });
  const ref = runRef(uid, run.runId);
  if (!(await ref.get()).exists) return;
  const kept =
    why.kind === 'content_blocked' &&
    run.engine !== 'free' &&
    (await libraryRef(uid).collection(COLLECTIONS.reports).doc(reportDocId(run.videoId, 'free')).get()).exists;
  await ref.update({
    stage: 'failed',
    finishedAt: Timestamp.now(),
    failureKind: why.kind,
    error: [
      ADVICE[why.kind],
      kept ? 'The transcript-only report is in your library.' : undefined,
      why.kind === 'quota' ? undefined : message,
    ]
      .filter(Boolean)
      .join(' '),
  });
}

/** Delete the uploaded file at Google as soon as nothing is left that needs it. */
async function tidyUpload(uid: string, videoId: string, key: string): Promise<void> {
  const videoRefDoc = libraryRef(uid).collection(COLLECTIONS.videos).doc(videoId);
  const video = (await videoRefDoc.get()).data() as LibraryVideoDoc | undefined;
  if (!video?.fileName) return;
  const runs = await libraryRef(uid).collection('libraryRuns').where('videoId', '==', videoId).get();
  if (runs.docs.some((d) => d.get('stage') !== 'done')) return;
  await deleteFile(key, video.fileName);
  await videoRefDoc.update({ uploadDeletedAt: Timestamp.now() });
}

/* The shot list of an agentic report. One window can take minutes, so each is its own run. */

export interface LibraryWindowDoc {
  runId: string;
  start: number;
  end: number;
  state: 'queued' | 'running' | 'done' | 'failed';
  shots?: EyesShot[];
  error?: string;
  language: string;
}

async function openWindows(
  uid: string,
  run: LibraryRunDoc,
  analysis: AnalysisResult,
  transcript: Transcript,
  notes: ProcessingNote[],
  durationSeconds: number,
  language: string,
): Promise<void> {
  const files = libraryFiles(uid);
  const writer = storageWriter();
  await Promise.all([
    writer.writeObject(
      files.analysis(run.videoId, run.engine, run.runId),
      JSON.stringify(analysis),
      'application/json',
    ),
    writer.writeObject(files.transcript(run.videoId), JSON.stringify(transcript), 'application/json'),
  ]);
  const windows = eyesWindows(durationSeconds);
  const batch = db.batch();
  batch.update(runRef(uid, run.runId), { windowsLeft: windows.length, notes });
  for (const window of windows) {
    batch.set(
      libraryRef(uid)
        .collection(LIBRARY_WINDOWS)
        .doc(`${run.runId}_${String(window.start).padStart(6, '0')}`),
      { runId: run.runId, ...window, state: 'queued', language } satisfies LibraryWindowDoc,
    );
  }
  await batch.commit();
}

export async function runWindow(uid: string, windowId: string): Promise<void> {
  const ref = libraryRef(uid).collection(LIBRARY_WINDOWS).doc(windowId);
  const window = await db.runTransaction(async (tx) => {
    const doc = (await tx.get(ref)).data() as LibraryWindowDoc | undefined;
    if (doc?.state !== 'queued') return null;
    tx.update(ref, { state: 'running' });
    return doc;
  });
  if (!window) return;
  const run = (await runRef(uid, window.runId).get()).data() as LibraryRunDoc | undefined;
  if (!run) return;

  let key: string | undefined;
  try {
    key = await requireKey(uid, 'gemini');
    const { media } = await mediaOf(uid, await videoOf(uid, run.videoId), key);
    const answer = await within(
      RUN_LIMIT_MS,
      analyzeEyesDirect(key, {
        uri: media.uri,
        startSeconds: window.start,
        endSeconds: window.end,
        reportLanguage: languageName(window.language),
      }),
    );
    await ref.update({
      state: 'done',
      shots: answer.coverage.shots.map((shot) => ({
        ...shot,
        start: shot.start + window.start,
        end: shot.end + window.start,
      })),
    });
  } catch (error) {
    const message = scrubKeys(classify(error).message, [key]).slice(0, 400);
    logger.warn('library window failed', { windowId, message });
    await ref.update({ state: 'failed', error: message }).catch(() => undefined);
  }

  // Counted down once each; whoever takes the last one writes the report.
  const last = await db.runTransaction(async (tx) => {
    const at = runRef(uid, window.runId);
    const left = (await tx.get(at)).get('windowsLeft') as number | undefined;
    if (left === undefined) return false;
    tx.update(at, { windowsLeft: FieldValue.increment(-1) });
    return left === 1;
  });
  if (!last) return;
  try {
    await finishAgentic(uid, run, window.language);
  } catch (error) {
    await fail(uid, run, error, key);
  }
  await rollUp(uid, run.jobId);
  if (key) await tidyUpload(uid, run.videoId, key);
}

async function finishAgentic(uid: string, run: LibraryRunDoc, language: string): Promise<void> {
  const windowDocs = await libraryRef(uid)
    .collection(LIBRARY_WINDOWS)
    .where('runId', '==', run.runId)
    .get();
  const windows = windowDocs.docs
    .map((d) => d.data() as LibraryWindowDoc)
    .sort((a, b) => a.start - b.start);
  const done = windows.filter((w) => w.state === 'done');
  if (!done.length) {
    throw new GeminiError(windows[0]?.error ?? 'No part of the shot list came back.', 'internal');
  }
  const undescribed = windows.filter((w) => w.state !== 'done');
  const writer = storageWriter();
  const files = libraryFiles(uid);
  const [analysis, transcript] = await Promise.all([
    writer.readReport(files.analysis(run.videoId, run.engine, run.runId)),
    writer.readReport(files.transcript(run.videoId)),
  ]);
  if (!analysis || !transcript) return; // Deleted meanwhile.
  const video = await videoOf(uid, run.videoId);
  await store(uid, run, video, {
    language,
    transcript: Transcript.parse(JSON.parse(transcript)),
    analysis: JSON.parse(analysis) as AnalysisResult,
    eyes: StoredEyesResult.parse({ shots: done.flatMap((w) => w.shots ?? []) }),
    notes: [
      ...(run.notes ?? []),
      { label: 'Shot list', value: `${EYES_MODEL}, ${windows.length} windows` },
      ...(undescribed.length
        ? [
            {
              label: 'Not described',
              value: undescribed
                .map((w) => `${clock(w.start)} to ${clock(w.end)} (${w.error ?? 'no answer'})`)
                .join('; ')
                .slice(0, 1000),
            },
          ]
        : []),
    ],
  });
  await finish(uid, run);
  const batch = db.batch();
  for (const doc of windowDocs.docs) batch.delete(doc.ref);
  await batch.commit();
}
