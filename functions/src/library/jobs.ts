import { randomBytes } from 'node:crypto';
import { Timestamp, type DocumentReference, type Transaction } from 'firebase-admin/firestore';
import { HttpsError } from 'firebase-functions/v2/https';
import {
  COLLECTIONS,
  LIBRARY_BATCH_CAP,
  LIBRARY_KINDS,
  LIBRARY_RUNS,
  analysisStoragePath,
  chunkCount,
  countsFromStages,
  estimateLibraryUsd,
  eyesStoragePath,
  hasWatchUrl,
  isLibraryVideoId,
  jobStatusFrom,
  libraryRefusal,
  libraryStoragePath,
  libraryUnits,
  parseFacebookUrl,
  parseYouTubeUrl,
  reportDocId,
  reportPaths,
  satisfies,
  thumbnailFor,
  titleFromFilename,
  transcriptStoragePath,
  uploadRejection,
  type FilmotProvider,
  type JobDoc,
  type LibraryKind,
  type LibraryUpload,
  type ReportKind,
  type RunDoc,
  type SourceType,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { FilmotRapidApi } from '../lib/filmot.js';
import { MODEL } from '../lib/gemini.js';
import { storageWriter } from '../lib/storage.js';
import { expand, fetchVideosById, type ExpandedVideo } from '../lib/youtube.js';
import { libraryRef, requireOpen, reserveUnits } from './access.js';
import { openUpload, readFile } from './google.js';
import { requireKey } from './keys.js';

/** What a visitor asks of their own library. The work itself is in `run.ts`. */

export const YOUTUBE_ONLY =
  'Facebook and other sites do not hand their videos to a server. Download the video to your ' +
  'computer and drop the file here instead.';

const SOURCE_TYPE: Record<string, SourceType> = {
  video: 'video',
  playlist: 'playlist',
  channel: 'channel',
  handle: 'channel',
  user: 'channel',
  custom: 'channel',
};

/** A run in a visitor's library: the shared run's fields, and the few this lane adds. */
export interface LibraryRunDoc extends RunDoc<Timestamp> {
  videoId: string;
  ownerUid: string;
  engine: LibraryKind;
  /** The person said it is mostly slides or stills, so a fifth of the frames are sent. */
  slides: boolean;
  createdAt: Timestamp;
  /** Agentic only: how many shot-list windows have not reported back. */
  windowsLeft?: number;
  /** Agentic only: what the last window needs to finish the report. */
  notes?: { label: string; value: string }[];
}

/** A video in a visitor's library. */
export interface LibraryVideoDoc extends VideoDoc<Timestamp> {
  /** `files/…` at Google, for an upload. */
  fileName?: string;
}

export function runRef(uid: string, runId: string): DocumentReference {
  return libraryRef(uid).collection(LIBRARY_RUNS).doc(runId);
}

export function kindsFrom(value: unknown): LibraryKind[] {
  const asked = Array.isArray(value) ? value : ['gemini'];
  const kinds = LIBRARY_KINDS.filter((kind) => asked.includes(kind));
  if (!kinds.length || kinds.length !== new Set(asked).size) {
    throw new HttpsError('invalid-argument', 'Choose at least one kind of report.');
  }
  return kinds;
}

function videoIdFrom(value: unknown): string {
  if (!isLibraryVideoId(value)) throw new HttpsError('invalid-argument', 'Not a video ID.');
  return value;
}

export async function expandFor(uid: string, data: { url?: unknown }) {
  await requireOpen();
  const url = typeof data.url === 'string' ? data.url.trim().slice(0, 2000) : '';
  if (parseFacebookUrl(url)) throw new HttpsError('invalid-argument', YOUTUBE_ONLY);
  const ref = parseYouTubeUrl(url);
  if (!ref) {
    throw new HttpsError(
      'invalid-argument',
      'That does not look like a YouTube video, channel, playlist, or @handle.',
    );
  }
  const result = await expand(ref, await requireKey(uid, 'youtube'));
  const have = new Set(
    (await libraryRef(uid).collection(COLLECTIONS.reports).select().get()).docs.map((d) => d.id),
  );
  return {
    sourceType: SOURCE_TYPE[ref.kind] ?? 'video',
    sourceUrl: url,
    channelTitle: result.channelTitle,
    videos: result.videos,
    totalDurationSeconds: result.videos.reduce((sum, v) => sum + v.durationSeconds, 0),
    truncated: result.truncated,
    previewLimit: result.videos.length,
    estimatedCostUsd: {},
    alreadyAnalysed: result.videos
      .map((v) => ({ videoId: v.videoId, engines: LIBRARY_KINDS.filter((k) => covered(have, v.videoId, k)) }))
      .filter((row) => row.engines.length),
    warnings: result.videos.flatMap(warningsFor),
  };
}

function warningsFor(video: ExpandedVideo): { videoId: string; message: string }[] {
  const say = (message: string) => ({ videoId: video.videoId, message });
  if (video.isLive) return [say('Live or upcoming; there is nothing complete to analyze yet.')];
  const out = [];
  if (video.durationSeconds === 0) out.push(say('No duration reported; may not be playable.'));
  if (video.privacyStatus !== 'public') {
    out.push(
      say(`${video.privacyStatus} video: Gemini opens only public ones. Download it and drop the file instead.`),
    );
  }
  const refusal = libraryRefusal('gemini', video.durationSeconds);
  if (refusal) out.push(say(refusal));
  else if (chunkCount('gemini', video.durationSeconds) > 1) out.push(say('Will be read in parts.'));
  return out;
}

function covered(have: Set<string>, videoId: string, kind: LibraryKind): boolean {
  return LIBRARY_KINDS.some(
    (existing) => have.has(reportDocId(videoId, existing)) && satisfies(existing, kind),
  );
}

export async function searchFor(
  uid: string,
  data: { kind?: unknown; query?: unknown; page?: unknown; language?: unknown; channelId?: unknown },
) {
  await requireOpen();
  const query = typeof data.query === 'string' ? data.query.trim().slice(0, 500) : '';
  if (!query) throw new HttpsError('invalid-argument', 'query is required');
  const provider = new FilmotRapidApi(await requireKey(uid, 'filmot'));
  const text = (value: unknown) => (typeof value === 'string' && value ? value.slice(0, 100) : undefined);
  try {
    if (data.kind === 'channels') {
      const page = await provider.searchChannels(query);
      return { kind: 'channels', provider: provider.id, page, quota: provider.lastQuota };
    }
    const options: Parameters<FilmotProvider['searchSubtitles']>[1] = {
      page: typeof data.page === 'number' ? Math.min(1000, Math.max(1, Math.floor(data.page))) : 1,
      language: text(data.language),
      channelId: text(data.channelId),
    };
    const page = await provider.searchSubtitles(query, options);
    return { kind: 'subtitles', provider: provider.id, page, quota: provider.lastQuota };
  } finally {
    // A failed call still used one of their requests, so what is left is kept either way.
    if (provider.lastQuota) {
      await libraryRef(uid).set({ uid, filmotQuota: provider.lastQuota }, { merge: true });
    }
  }
}

const UPLOAD_MIME: Record<string, string> = {
  mp4: 'video/mp4',
  m4v: 'video/mp4',
  mov: 'video/quicktime',
  webm: 'video/webm',
  mkv: 'video/x-matroska',
  mp3: 'audio/mp3',
  m4a: 'audio/m4a',
  wav: 'audio/wav',
};

export async function startUploadFor(
  uid: string,
  data: { name?: unknown; sizeBytes?: unknown },
  origin: string | undefined,
): Promise<{ uploadUrl: string }> {
  await requireOpen();
  const name = typeof data.name === 'string' ? data.name : '';
  const sizeBytes = typeof data.sizeBytes === 'number' ? data.sizeBytes : 0;
  const rejection = uploadRejection(name, sizeBytes);
  if (rejection) throw new HttpsError('invalid-argument', `${name.slice(0, 200)} ${rejection}.`);
  const mimeType = UPLOAD_MIME[name.slice(name.lastIndexOf('.') + 1).toLowerCase()]!;
  const key = await requireKey(uid, 'gemini');
  return { uploadUrl: await openUpload(key, { name, sizeBytes, mimeType }, origin) };
}

export interface CreateLibraryJob {
  sourceUrl?: unknown;
  searchQuery?: unknown;
  videoIds?: unknown;
  engines?: unknown;
  slides?: unknown;
  uploads?: unknown;
}

function uploadsFrom(value: unknown): LibraryUpload[] {
  if (!Array.isArray(value)) return [];
  return value.map((item: Partial<LibraryUpload>) => {
    if (
      !isLibraryVideoId(item?.videoId) ||
      hasWatchUrl(undefined, item.videoId) ||
      typeof item.fileName !== 'string' ||
      !/^files\/[a-z0-9-]{1,60}$/.test(item.fileName) ||
      typeof item.originalName !== 'string'
    ) {
      throw new HttpsError('invalid-argument', 'That upload did not finish. Drop the file again.');
    }
    return {
      videoId: item.videoId,
      fileName: item.fileName,
      originalName: item.originalName.slice(0, 200),
    };
  });
}

export async function createJobFor(uid: string, data: CreateLibraryJob) {
  const config = await requireOpen();
  const kinds = kindsFrom(data.engines);
  const slides = data.slides === true;
  const uploads = uploadsFrom(data.uploads);
  const geminiKey = await requireKey(uid, 'gemini');
  const now = Timestamp.now();
  const skipped: { videoId: string; reason: string }[] = [];
  const videos: LibraryVideoDoc[] = [];
  let sourceUrl: string;
  let sourceType: SourceType;

  if (uploads.length) {
    if (uploads.length > LIBRARY_BATCH_CAP) throw tooMany(uploads.length);
    sourceUrl = uploads.map((u) => u.originalName).join(', ').slice(0, 500);
    sourceType = 'upload';
    for (const item of uploads) {
      const file = await readFile(geminiKey, item.fileName);
      if (!file) {
        skipped.push({ videoId: item.videoId, reason: `Google does not have ${item.originalName}.` });
        continue;
      }
      videos.push({
        videoId: item.videoId,
        title: titleFromFilename(item.originalName),
        channel: '',
        channelId: '',
        // Unknown until Google has finished reading the file; the run fills it in.
        durationSeconds: Math.round(file.durationSeconds),
        publishedAt: null,
        thumbnailUrl: null,
        thumbnail: thumbnailFor(item.videoId, 'upload'),
        fetchedAt: now,
        platform: 'upload',
        latestRunByEngine: {},
        uploadOriginalName: item.originalName,
        fileName: item.fileName,
      } as LibraryVideoDoc);
    }
  } else {
    const url = typeof data.sourceUrl === 'string' ? data.sourceUrl.trim().slice(0, 2000) : '';
    const query = typeof data.searchQuery === 'string' ? data.searchQuery.trim().slice(0, 500) : '';
    if (!url && !query) throw new HttpsError('invalid-argument', 'Nothing to work on.');
    const ref = url ? parseYouTubeUrl(url) : null;
    if (url && !ref) throw new HttpsError('invalid-argument', 'sourceUrl is not a YouTube address.');
    sourceUrl = url || `search: ${query}`;
    sourceType = ref ? (SOURCE_TYPE[ref.kind] ?? 'video') : 'search';
    const ids = [...new Set(Array.isArray(data.videoIds) ? data.videoIds.map(videoIdFrom) : [])];
    if (!ids.length) throw new HttpsError('invalid-argument', 'Select at least one video.');
    if (ids.length > LIBRARY_BATCH_CAP) throw tooMany(ids.length);
    const found = new Map(
      (await fetchVideosById(ids, await requireKey(uid, 'youtube'))).map((v) => [v.videoId, v]),
    );
    for (const videoId of ids) {
      const video = found.get(videoId);
      if (!video || video.isLive || !video.durationSeconds) {
        skipped.push({
          videoId,
          reason: video
            ? 'Live, upcoming or without a length; nothing complete to analyze.'
            : 'YouTube returned nothing for it: deleted, or private.',
        });
        continue;
      }
      videos.push({
        videoId,
        title: video.title.slice(0, 500),
        channel: video.channel,
        channelId: video.channelId,
        durationSeconds: video.durationSeconds,
        publishedAt: video.publishedAt,
        thumbnailUrl: video.thumbnailUrl,
        thumbnail: thumbnailFor(videoId, 'youtube'),
        fetchedAt: now,
        platform: 'youtube',
        description: video.description.slice(0, 10_000),
        url: video.url,
        latestRunByEngine: {},
      } as LibraryVideoDoc);
    }
  }

  const have = new Set(
    (await libraryRef(uid).collection(COLLECTIONS.reports).select().get()).docs.map((d) => d.id),
  );
  const work: { video: LibraryVideoDoc; kind: LibraryKind }[] = [];
  for (const video of videos) {
    for (const kind of kinds) {
      const refusal = libraryRefusal(kind, video.durationSeconds);
      if (refusal) skipped.push({ videoId: video.videoId, reason: refusal });
      else if (covered(have, video.videoId, kind)) {
        skipped.push({
          videoId: video.videoId,
          reason: 'Already in your library. Use re-run on the report to do it again.',
        });
      } else work.push({ video, kind });
    }
  }
  if (!work.length) {
    throw new HttpsError(
      'failed-precondition',
      `Nothing to run, and nothing has been charged. ${skipped[0]?.reason ?? ''}`.trim(),
    );
  }

  await reserveUnits(
    uid,
    work.reduce((sum, w) => sum + libraryUnits(w.kind, w.video.durationSeconds), 0),
    config,
  );

  const estimatedCostUsd: Partial<Record<ReportKind, number>> = {};
  for (const { video, kind } of work) {
    estimatedCostUsd[kind] =
      (estimatedCostUsd[kind] ?? 0) + estimateLibraryUsd(kind, video.durationSeconds, { slides });
  }
  const used = videos.filter((v) => work.some((w) => w.video === v));
  const library = libraryRef(uid);
  const jobRef = library.collection(COLLECTIONS.jobs).doc();
  const batch = db.batch();
  const job: JobDoc<Timestamp> = {
    ownerUid: uid,
    sourceUrl,
    sourceType,
    engines: kinds,
    status: 'queued',
    videoIds: used.map((v) => v.videoId),
    counts: { queued: work.length, running: 0, done: 0, failed: 0, paused: 0 },
    estimatedCostUsd,
    createdAt: now,
    updatedAt: now,
    error: null,
  };
  batch.set(library, { uid }, { merge: true });
  batch.set(jobRef, job);
  for (const video of used) {
    batch.set(library.collection(COLLECTIONS.videos).doc(video.videoId), video, { merge: true });
  }
  for (const { video, kind } of work) queueRun(batch, uid, video, kind, slides, jobRef.id, now);
  await batch.commit();
  return {
    jobId: jobRef.id,
    videoIds: job.videoIds!,
    skipped,
    estimatedCostUsd,
    taskCount: work.length,
  };
}

function tooMany(count: number): HttpsError {
  return new HttpsError(
    'failed-precondition',
    `That is ${count} videos; one job takes ${LIBRARY_BATCH_CAP}. Select fewer videos.`,
  );
}

function queueRun(
  batch: FirebaseFirestore.WriteBatch,
  uid: string,
  video: LibraryVideoDoc,
  kind: LibraryKind,
  slides: boolean,
  jobId: string | null,
  now: Timestamp,
): string {
  const ref = libraryRef(uid).collection(LIBRARY_RUNS).doc();
  const run: LibraryRunDoc = {
    runId: ref.id,
    jobId,
    videoId: video.videoId,
    ownerUid: uid,
    engine: kind,
    armVariant: video.platform === 'upload' ? 'file' : 'url',
    model: MODEL,
    stage: 'queued',
    chunkCount: 0,
    slides,
    createdAt: now,
    startedAt: now,
    finishedAt: null,
  } as LibraryRunDoc;
  batch.set(ref, run);
  batch.set(
    libraryRef(uid).collection(COLLECTIONS.videos).doc(video.videoId),
    { latestRunByEngine: { [kind]: ref.id } },
    { merge: true },
  );
  return ref.id;
}

/** A run still going this long after it began was cut off, and may be asked for again. */
export const STUCK_AFTER_MS = 20 * 60 * 1000;

export async function rerunFor(uid: string, data: { videoId?: unknown; engine?: unknown }) {
  const config = await requireOpen();
  const videoId = videoIdFrom(data.videoId);
  const [kind] = kindsFrom([data.engine]);
  await requireKey(uid, 'gemini');
  const video = (
    await libraryRef(uid).collection(COLLECTIONS.videos).doc(videoId).get()
  ).data() as LibraryVideoDoc | undefined;
  if (!video) throw new HttpsError('not-found', 'That video is not in your library.');
  const previousId = video.latestRunByEngine?.[kind!];
  const previous = previousId
    ? ((await runRef(uid, previousId).get()).data() as LibraryRunDoc | undefined)
    : undefined;
  if (
    previous &&
    previous.stage !== 'done' &&
    previous.stage !== 'failed' &&
    Date.now() - previous.startedAt.toMillis() < STUCK_AFTER_MS
  ) {
    throw new HttpsError('failed-precondition', 'That report is being made right now.');
  }
  await reserveUnits(uid, libraryUnits(kind!, video.durationSeconds), config);
  const batch = db.batch();
  const slides = previous?.slides === true;
  const jobId = previous?.jobId ?? null;
  const runId = queueRun(batch, uid, video, kind!, slides, jobId, Timestamp.now());
  await batch.commit();
  await rollUp(uid, jobId);
  return {
    runId,
    engine: kind!,
    estimatedCostUsd: estimateLibraryUsd(kind!, video.durationSeconds, { slides }),
  };
}

/** Recount a job from the newest run of each of its videos and kinds. */
export async function rollUp(uid: string, jobId: string | null): Promise<void> {
  if (!jobId) return;
  const library = libraryRef(uid);
  const jobRef = library.collection(COLLECTIONS.jobs).doc(jobId);
  await db.runTransaction(async (tx: Transaction) => {
    const [job, runs] = await Promise.all([
      tx.get(jobRef),
      tx.get(library.collection(LIBRARY_RUNS).where('jobId', '==', jobId)),
    ]);
    if (!job.exists) return;
    const newest = new Map<string, LibraryRunDoc>();
    for (const doc of runs.docs) {
      const run = doc.data() as LibraryRunDoc;
      const at = `${run.videoId}_${run.engine}`;
      const seen = newest.get(at);
      if (!seen || run.createdAt.toMillis() >= seen.createdAt.toMillis()) newest.set(at, run);
    }
    const counts = countsFromStages([...newest.values()].map((run) => run.stage));
    tx.update(jobRef, { counts, status: jobStatusFrom(counts), updatedAt: Timestamp.now() });
  });
}

/** Remove reports with every file made for them: text, analysis, shot list, transcript. */
export async function deleteReportsFor(uid: string, data: { reports?: unknown }) {
  const asked = Array.isArray(data.reports) ? data.reports : [];
  if (!asked.length || asked.length > 100) {
    throw new HttpsError('invalid-argument', 'Select between 1 and 100 reports.');
  }
  const library = libraryRef(uid);
  const writer = storageWriter();
  let deleted = 0;
  let filesRemoved = 0;
  for (const item of asked as { videoId?: unknown; engine?: unknown }[]) {
    const videoId = videoIdFrom(item?.videoId);
    const [kind] = kindsFrom([item?.engine]);
    const reportRef = library.collection(COLLECTIONS.reports).doc(reportDocId(videoId, kind!));
    const report = await reportRef.get();
    const existed = report.exists;
    const runs = await library
      .collection(LIBRARY_RUNS)
      .where('videoId', '==', videoId)
      .where('engine', '==', kind)
      .get();
    const paths = runs.docs.flatMap((d) => filesOf(uid, videoId, kind!, d.id));
    // A transcript-only report left behind by a declined analysis belongs to that other run.
    if (existed) paths.push(report.get('storagePath'), report.get('latestStoragePath'));
    filesRemoved += await writer.deleteReport(...new Set(paths));
    await reportRef.delete();
    if (existed) deleted += 1;
    const left = await library.collection(COLLECTIONS.reports).where('videoId', '==', videoId).get();
    if (left.empty) {
      filesRemoved += await writer.deleteReport(libraryFiles(uid).transcript(videoId));
    }
  }
  return {
    deleted,
    alreadyGone: asked.length - deleted,
    filesRemoved,
    tasksCancelled: 0,
    driveCopiesKept: 0,
  };
}

/** Where everything of one library is stored. */
export function libraryFiles(uid: string) {
  const at = (path: string) => libraryStoragePath(uid, path);
  return {
    report: (videoId: string, kind: ReportKind, runId: string) => {
      const { path, latestPath } = reportPaths(videoId, kind, runId);
      return { path: at(path), latestPath: at(latestPath) };
    },
    analysis: (videoId: string, kind: ReportKind, runId: string) =>
      at(analysisStoragePath(videoId, kind, runId)),
    eyes: (videoId: string, kind: ReportKind, runId: string) =>
      at(eyesStoragePath(videoId, kind, runId)),
    transcript: (videoId: string) => at(transcriptStoragePath(videoId)),
  };
}

function filesOf(uid: string, videoId: string, kind: ReportKind, runId: string): string[] {
  const files = libraryFiles(uid);
  const { path, latestPath } = files.report(videoId, kind, runId);
  return [path, latestPath, files.analysis(videoId, kind, runId), files.eyes(videoId, kind, runId)];
}

/** A link anybody can read one video's reports through, or its end. */
export async function shareFor(uid: string, data: { videoId?: unknown; op?: unknown }) {
  const videoId = videoIdFrom(data.videoId);
  const ref = libraryRef(uid).collection('shares').doc(videoId);
  if (!['get', 'create', 'revoke'].includes(data.op as string)) {
    throw new HttpsError('invalid-argument', 'Unknown share action.');
  }
  if (data.op === 'create') {
    const reports = await libraryRef(uid)
      .collection(COLLECTIONS.reports)
      .where('videoId', '==', videoId)
      .limit(1)
      .get();
    if (reports.empty) throw new HttpsError('not-found', 'No reports to share for this video.');
  }
  return db.runTransaction(async (tx) => {
    const token = (await tx.get(ref)).get('token') as string | undefined;
    if (data.op === 'get') return { token: token ?? null };
    if (data.op === 'revoke') {
      if (token) tx.delete(db.collection('reportShares').doc(token));
      tx.delete(ref);
      return { token: null };
    }
    if (token) return { token };
    const fresh = randomBytes(32).toString('hex');
    tx.set(db.collection('reportShares').doc(fresh), { uid, videoId, library: true });
    tx.set(ref, { token: fresh });
    return { token: fresh };
  });
}
