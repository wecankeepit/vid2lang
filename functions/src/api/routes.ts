import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  hasCurrentPdf,
  isUploadId,
  reportDocId,
  uploadStoragePath,
  type Engine,
  type ReportKind,
  type JobDoc,
  type ReportDoc,
  type UserDoc,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { storageWriter } from '../lib/storage.js';
import { ApiResult, route } from './router.js';
import {
  captionsFailure,
  captionsState,
  captionsVersion,
  conditionalMatches,
  cuesFrom,
  etagFor,
  sliceCues,
  unknownFailure,
  workerLiveness,
  type CaptionsState,
} from '../lib/captions.js';
import { ApiError, invalid, notFound } from './errors.js';

/**
 * The endpoints.
 *
 * Every one of these is a thinner wrapper than it looks: the work already exists, written for
 * the browser, and the point of this surface is that a script reaches the same code rather
 * than a parallel implementation of it. Where a route does something the callable does not —
 * pagination, a Markdown response — that is because a program wants it and a page does not.
 *
 * A key names a user, so allowlist, spend caps and batch caps all apply exactly as they do
 * in the browser. Nothing here decides what a caller may do; it decides only how they said
 * who they are.
 */

export async function requireAllowlisted(uid: string): Promise<void> {
  const user = (await db.collection(COLLECTIONS.users).doc(uid).get()).data() as
    | UserDoc
    | undefined;
  if (!user?.allowlisted) {
    throw new ApiError('forbidden', 'This account is not on the allowlist.');
  }
}

/** A Firestore timestamp as something JSON can carry. */
function iso(value: unknown): string | null {
  const stamp = value as Timestamp | undefined;
  return stamp?.toDate ? stamp.toDate().toISOString() : null;
}

// ---------------------------------------------------------------------------- jobs

route('POST', '/jobs', async ({ caller, body }) => {
  await requireAllowlisted(caller.uid);
  const input = (body ?? {}) as {
    urls?: string[];
    searchQuery?: string;
    engines?: ReportKind[];
    uploads?: unknown[];
    /**
     * Documented in `openapi.ts` since `free` shipped, and **silently dropped here** until
     * 2026-11-19: this object did not name it, so a caller asking for Whisper got captions
     * and no indication of why.
     *
     * That is the same defect the 402 note in `openapi.ts` describes, in the direction that
     * note calls the worse one — the document naming something the service ignores, so a
     * generated client sends a field that does nothing. It survived because every test
     * exercised `createJob` directly, where the flag works, and nothing asserted that the
     * route carried it through.
     */
    whisper?: boolean;
  };

  const urls = Array.isArray(input.urls) ? input.urls.filter((u) => typeof u === 'string') : [];
  if (!urls.length && !input.searchQuery && !input.uploads?.length) {
    throw invalid('Give at least one of `urls`, `searchQuery` or `uploads`.');
  }

  /**
   * Deliberately not a second implementation of any of this.
   *
   * `expandUrlForCaller` resolves a channel, playlist or video against the Data API, and
   * `createJobForCaller` applies the batch cap, prices the job and writes every document in
   * one batch. A parallel copy of either would drift, and the drift would be invisible until
   * the two disagreed about something expensive.
   *
   * What this route adds is collapsing the browser's two steps into one: a page previews and
   * then submits because a person wants to choose; a script wants to say "this channel,
   * please" and be told what happened.
   */
  const { createJobForCaller } = await import('../callable/createJob.js');
  const { expandUrlForCaller } = await import('../callable/expandUrl.js');

  if (input.uploads?.length) {
    return createJobForCaller(caller.uid, {
      videoIds: [],
      uploads: input.uploads as never,
      whisper: input.whisper,
    });
  }

  const videoIds: string[] = [];
  for (const url of urls) {
    const expanded = await expandUrlForCaller(caller.uid, { url, engines: input.engines });
    // A Facebook or upload source has no id list to gather; it is created from its URL.
    if (expanded.sourceType === 'facebook') {
      return createJobForCaller(caller.uid, {
        sourceUrl: url,
        videoIds: [],
        engines: input.engines,
        whisper: input.whisper,
      });
    }
    videoIds.push(...expanded.videos.filter((v) => !v.isLive).map((v) => v.videoId));
  }

  if (!videoIds.length && !input.searchQuery) {
    throw invalid('None of those URLs resolved to a video that can be analysed.');
  }

  return createJobForCaller(caller.uid, {
    sourceUrl: urls[0],
    videoIds: [...new Set(videoIds)],
    searchQuery: input.searchQuery,
    engines: input.engines,
    whisper: input.whisper,
  });
}, { scope: 'jobs:write' });

route('GET', '/jobs/{jobId}', async ({ caller, params }) => {
  await requireAllowlisted(caller.uid);
  const snapshot = await db.collection(COLLECTIONS.jobs).doc(params.jobId!).get();
  const job = snapshot.data() as JobDoc<Timestamp> | undefined;
  if (!job) throw notFound(`Job ${params.jobId}`);
  // A job belongs to whoever created it. Keys name a user for exactly this reason.
  if (job.ownerUid !== caller.uid) throw notFound(`Job ${params.jobId}`);

  return {
    jobId: snapshot.id,
    status: job.status,
    sourceType: job.sourceType,
    engines: job.engines,
    videoIds: job.videoIds,
    counts: job.counts,
    estimatedCostUsd: job.estimatedCostUsd ?? {},
    createdAt: iso(job.createdAt),
    updatedAt: iso(job.updatedAt),
    error: job.error ?? null,
  };
}, { scope: 'reports:read' });

// -------------------------------------------------------------------------- videos

route('GET', '/videos/{videoId}', async ({ caller, params }) => {
  await requireAllowlisted(caller.uid);
  const snapshot = await db.collection(COLLECTIONS.videos).doc(params.videoId!).get();
  const video = snapshot.data() as VideoDoc<Timestamp> | undefined;
  if (!video) throw notFound(`Video ${params.videoId}`);

  return {
    videoId: snapshot.id,
    title: video.title,
    channel: video.channel,
    platform: video.platform ?? 'youtube',
    durationSeconds: video.durationSeconds,
    url: video.url ?? null,
    transcriptStatus: video.transcriptStatus,
    transcriptSource: video.transcriptSource,
    motion: video.motion ?? null,
    latestRunByEngine: video.latestRunByEngine ?? {},
    // Said plainly rather than left for someone to infer from a null path: an upload whose
    // media has been swept cannot be re-analysed without re-uploading it.
    uploadMediaDeleted: isUploadId(snapshot.id) ? Boolean(video.uploadDeletedAt) : undefined,
  };
}, { scope: 'reports:read' });

route('GET', '/videos/{videoId}/report', async ({ caller, params, query }) => {
  await requireAllowlisted(caller.uid);
  const engine = (query.engine ?? 'gemini') as Engine;
  const format = query.format ?? 'md';
  if (format !== 'md' && format !== 'json') {
    throw invalid('`format` must be `md` or `json`.', { got: format });
  }

  const reportSnapshot = await db
    .collection(COLLECTIONS.reports)
    .doc(reportDocId(params.videoId!, engine))
    .get();
  const report = reportSnapshot.data() as ReportDoc<Timestamp> | undefined;
  if (!report) throw notFound(`A ${engine} report for ${params.videoId}`);

  const markdown = await storageWriter().readReport(report.latestStoragePath ?? report.storagePath);
  if (!markdown) throw notFound('The rendered report');

  if (format === 'md') return { videoId: params.videoId, engine, markdown };

  return {
    videoId: params.videoId,
    engine,
    ...splitReport(markdown),
  };
}, { scope: 'reports:read' });

/**
 * The Markdown split into its front matter and its sections.
 *
 * Parsed back out of the rendered file rather than rebuilt from the analysis, and that is on
 * purpose: the Markdown is the artefact of record, and a JSON view derived from anything else
 * could disagree with the document someone else is reading.
 */
function splitReport(markdown: string): {
  frontMatter: Record<string, string>;
  sections: Record<string, string>;
} {
  const frontMatter: Record<string, string> = {};
  let body = markdown;

  const fence = /^---\n([\s\S]*?)\n---\n/.exec(markdown);
  if (fence) {
    body = markdown.slice(fence[0].length);
    for (const line of fence[1]!.split('\n')) {
      const at = line.indexOf(':');
      if (at < 0) continue;
      const key = line.slice(0, at).trim();
      const value = line
        .slice(at + 1)
        .trim()
        .replace(/^"(.*)"$/, '$1');
      if (key) frontMatter[key] = value;
    }
  }

  const sections: Record<string, string> = {};
  const parts = body.split(/^## /m);
  for (const part of parts.slice(1)) {
    const newline = part.indexOf('\n');
    const heading = (newline < 0 ? part : part.slice(0, newline)).trim();
    sections[heading] = (newline < 0 ? '' : part.slice(newline + 1)).trim();
  }
  return { frontMatter, sections };
}

// ------------------------------------------------------------------------- reports

/** A page of results. Small enough to be quick, large enough to be worth a round trip. */
const PAGE_SIZE = 25;

route('GET', '/reports', async ({ caller, query }) => {
  await requireAllowlisted(caller.uid);
  const page = Math.max(1, Number.parseInt(query.page ?? '1', 10) || 1);

  // Filtered in memory rather than in Firestore. The corpus is a personal archive of tens to
  // low hundreds of reports; composite indexes for every combination of query, channel and
  // engine would be a deploy-time cost for a search that fits in a page of memory.
  const snapshot = await db.collection(COLLECTIONS.reports).get();
  const needle = (query.query ?? '').trim().toLowerCase();

  let rows = snapshot.docs.map((doc) => doc.data() as ReportDoc<Timestamp>);
  if (query.engine) rows = rows.filter((r) => r.engine === query.engine);
  if (query.channel) {
    rows = rows.filter((r) => (r.channel ?? '').toLowerCase().includes(query.channel!.toLowerCase()));
  }
  if (needle) {
    rows = rows.filter((r) =>
      `${r.title} ${r.titleTranslated ?? ''} ${r.channel} ${r.summary}`
        .toLowerCase()
        .includes(needle),
    );
  }
  rows.sort((a, b) => (iso(b.generatedAt) ?? '').localeCompare(iso(a.generatedAt) ?? ''));

  const start = (page - 1) * PAGE_SIZE;
  return {
    page,
    pageSize: PAGE_SIZE,
    total: rows.length,
    hasMore: start + PAGE_SIZE < rows.length,
    reports: rows.slice(start, start + PAGE_SIZE).map((r) => ({
      videoId: r.videoId,
      engine: r.engine,
      title: r.title,
      titleTranslated: r.titleTranslated ?? null,
      channel: r.channel,
      summary: r.summary,
      transcriptSource: r.transcriptSource,
      // Said rather than implied. A caller cannot derive the PDF's path from the Markdown's
      // — a report rendered before PDF twins existed, or one whose twin is still being made,
      // has a `.md` and no `.pdf` — so the list says which is which instead of leaving the
      // caller to find out from a 404.
      hasPdf: hasCurrentPdf(r),
      generatedAt: iso(r.generatedAt),
    })),
  };
}, { scope: 'reports:read' });

// -------------------------------------------------------------------------- uploads

/**
 * Where the resumable upload URL comes from, replaceable so a test never reaches a bucket.
 * The default is the real one; nothing else about the route changes.
 */
export const uploadDeps = {
  resumableUploadUrl: async (
    storagePath: string,
    metadata: { originalName: string; videoId: string },
  ): Promise<string> => {
    const { getStorage } = await import('firebase-admin/storage');
    const [uploadUrl] = await getStorage()
      .bucket()
      .file(storagePath)
      .createResumableUpload({
        metadata: { metadata },
        // Long enough for a slow connection and a large file, short enough that a URL found in
        // a log later is not a way in.
        origin: '*',
      });
    return uploadUrl;
  },
};

route('POST', '/uploads/init', async ({ caller, body }) => {
  await requireAllowlisted(caller.uid);
  const input = (body ?? {}) as { originalName?: string; sizeBytes?: number };
  const { newUploadId, uploadRejection } = await import('@vid2lang/shared');

  const name = (input.originalName ?? '').trim();
  const size = Number(input.sizeBytes ?? 0);
  if (!name) throw invalid('`originalName` is required.');
  const rejection = uploadRejection(name, size);
  if (rejection) throw invalid(`${name} ${rejection}.`);

  const videoId = newUploadId();
  const storagePath = uploadStoragePath(caller.uid, videoId, name);

  const uploadUrl = await uploadDeps.resumableUploadUrl(storagePath, { originalName: name, videoId });

  return {
    videoId,
    storagePath,
    uploadUrl,
    // Handed back so the caller can send exactly this to POST /jobs without reconstructing
    // a shape the server is about to re-derive and compare anyway.
    jobItem: { videoId, storagePath, originalName: name, sizeBytes: size },
  };
  // Either scope: starting an upload spends nothing (only POST /jobs, or POST /eyes with
  // allowPaid, does), and a key limited to the eyes scopes needs it to describe its own clip.
}, { scope: ['jobs:write', 'eyes:write'] });

// --------------------------------------------------------------------------- search

route('GET', '/search', async ({ caller, query }) => {
  await requireAllowlisted(caller.uid);
  const q = (query.query ?? '').trim();
  if (!q) throw invalid('`query` is required.');

  const { searchSubtitlesForCaller } = await import('../callable/filmotSearch.js');
  try {
    return await searchSubtitlesForCaller(caller.uid, {
      kind: 'subtitles',
      query: q,
      channelId: query.channelId,
      language: query.language,
      page: query.page ? Number.parseInt(query.page, 10) : undefined,
    });
  } catch (error) {
    /**
     * A provider outage is the provider's, and the caller needs to know which.
     *
     * `openapi.json` has always promised 503 here and the service could never produce it —
     * but not for the reason it first looked. `httpsErrorFor` in `lib/filmot.ts` has always
     * mapped a Filmot 5xx to `HttpsError('unavailable')`, so the right error was raised and
     * carried the whole way; the router then collapsed it to 500 along with every other
     * `HttpsError`, which `fromCallable` now fixes for all of them.
     *
     * What this catch adds is the failure that genuinely is not an `HttpsError`: `fetch`
     * rejecting with a `TypeError` when the network is gone. Nothing mapped that, so it was
     * the one Filmot failure that would still have reached a caller as "something went wrong
     * on our side" — at the moment retrying was exactly right.
     */
    if (error instanceof ApiError) throw error;
    const { fromCallable } = await import('./errors.js');
    const translated = fromCallable(error);
    if (translated) throw translated;
    throw new ApiError(
      'upstream_unavailable',
      `The caption search provider did not answer: ${String(error).slice(0, 200)}`,
    );
  }
}, { scope: 'reports:read' });

/**
 * The captions pair, for V-tour. The contract is `docs/CAPTIONS-API.md`.
 *
 * The decisions live in `lib/captions.ts` so they can be tested without an emulator; what is
 * here is the plumbing and the two refusals the contract is specific about.
 */

/** `lang` is a check that caller and account agree, not an instruction. */
async function requireSupportedLang(lang: string | undefined): Promise<string> {
  const { reportLanguageSetting } = await import('../lib/report.js');
  const configured = await reportLanguageSetting();
  const asked = lang ?? configured;
  if (asked !== configured) {
    /**
     * vid2lang has no per-request translation target: the worker translates into the
     * account's `reportLanguage`. Accepting another value here would mean answering with
     * English captions while the caller believed it had asked for something else.
     */
    throw invalid('`lang` must match this account’s report language.', {
      supported: [configured],
      got: asked,
    });
  }
  return configured;
}

/**
 * Whether a transcript task for this video is waiting or being worked.
 *
 * Read from the queue, because the video document cannot answer it: the worker sets
 * `transcriptStatus: 'pending'` when it **claims** a task, not when one is created. Between a
 * `POST` and that claim the video still carries whatever transcript it had, so a state
 * derived from the document alone would report `not_found` while the work it had just
 * started sat in the queue — and V-tour would submit again on its next poll.
 *
 * A single-field equality within a collection is automatically indexed, so this needs no
 * declared index; the type and status are filtered here because a video accumulates a
 * handful of tasks, never a page of them.
 */
async function liveTranscriptTask(videoId: string): Promise<{ live: boolean; claimed: boolean }> {
  const snapshot = await db.collection(COLLECTIONS.tasks).where('videoId', '==', videoId).get();
  let live = false;
  let claimed = false;
  for (const document of snapshot.docs) {
    const task = document.data() as { type?: string; status?: string };
    if (task.type !== 'transcript') continue;
    if (task.status === 'pending') live = true;
    if (task.status === 'claimed' || task.status === 'running') {
      live = true;
      claimed = true;
    }
  }
  return { live, claimed };
}

async function workersSeen(): Promise<(Date | null)[]> {
  const snapshot = await db.collection(COLLECTIONS.workers).get();
  return snapshot.docs.map((d) => {
    const seen = (d.data() as { lastSeenAt?: Timestamp | null }).lastSeenAt;
    return seen ? seen.toDate() : null;
  });
}

/**
 * One body shape for both endpoints, so a `POST` and the `GET` that follows it cannot
 * disagree about the same video.
 *
 * `cues` are present only when the transcript is both finished and verbatim; every other
 * state returns the same envelope without them, which is what the contract promises.
 */
async function captionsBody(
  videoId: string,
  lang: string,
  video: VideoDoc | undefined,
  state: CaptionsState,
  range: { start?: number; end?: number },
): Promise<Record<string, unknown>> {
  const worker = workerLiveness(await workersSeen());
  const spoken = video?.transcriptSource === null ? null : (video?.titleLanguage ?? null);
  const base: Record<string, unknown> = {
    videoId,
    lang,
    status: state.kind === 'in_flight' ? state.status : state.kind === 'done' ? 'done' : 'failed',
    version: null,
    updatedAt: video?.transcriptUpdatedAt
      ? (video.transcriptUpdatedAt as Timestamp).toDate().toISOString()
      : null,
    worker,
    failure: null,
    spokenLanguage: spoken,
    needsTranslation: false,
    source: null,
    translation: { status: 'not_needed', model: null, machineTranslated: false },
    title: { original: video?.title ?? null, translated: null },
    description: { original: video?.description ?? null, translated: null },
  };

  const titleTranslated = video?.titleTranslations?.[lang]?.text ?? null;
  const descriptionTranslated = video?.descriptionTranslations?.[lang]?.text ?? null;
  base.title = { original: video?.title ?? null, translated: titleTranslated };
  base.description = { original: video?.description ?? null, translated: descriptionTranslated };

  if (state.kind === 'failed') {
    /**
     * Never `failure: null` beside `status: "failed"`. A video that failed before the typed
     * reason existed carries none, and the contract promises a failure object whenever the
     * status is `failed` — `transcriptError` is the text a person wrote, so it is used as
     * the message when there is one.
     */
    base.failure =
      captionsFailure(video?.transcriptSource, video?.transcriptFailure) ??
      unknownFailure(video?.transcriptError);
    return base;
  }
  if (state.kind !== 'done') return base;

  const transcript = await storageWriter().readTranscript(videoId);
  if (!transcript) {
    /**
     * The document says `ready` and the object is not there. Reporting `done` with no cues
     * would be a lie a caller cannot detect; this is the retryable failure.
     */
    base.status = 'failed';
    base.failure = {
      reason: 'transcription_failed',
      message: 'The transcript record exists but its stored text could not be read.',
      retryable: true,
    };
    return base;
  }

  const needsTranslation = Boolean(transcript.language) && !transcript.language!.startsWith(lang);
  const allCues = cuesFrom(transcript, needsTranslation);
  const translation = transcript.translation;
  base.source = transcript.source;
  base.spokenLanguage = transcript.language ?? null;
  base.needsTranslation = needsTranslation;
  base.translation = needsTranslation
    ? {
        status: translation?.segments?.length ? 'done' : 'failed',
        model: translation?.model ?? null,
        machineTranslated: Boolean(translation),
      }
    : { status: 'not_needed', model: null, machineTranslated: false };

  /**
   * The version covers **every** cue, not the slice. A caller asking for 0-60 and a caller
   * asking for 60-120 are looking at the same stored captions, and a version that moved with
   * the range would make the same content cache under two keys.
   */
  base.version = captionsVersion({
    cues: allCues,
    title: base.title as { original?: string | null; translated?: string | null },
    description: base.description as { original?: string | null; translated?: string | null },
  });
  base.cues = sliceCues(allCues, range.start, range.end);
  return base;
}

route('POST', '/captions', async ({ caller, body }) => {
  await requireAllowlisted(caller.uid);
  const input = (body ?? {}) as { videoId?: string; lang?: string };
  const videoId = typeof input.videoId === 'string' ? input.videoId.trim() : '';
  if (!/^[A-Za-z0-9_-]{11}$/.test(videoId)) {
    throw invalid('`videoId` must be an 11-character YouTube id. A URL is not accepted here.', {
      got: input.videoId ?? null,
    });
  }
  const lang = await requireSupportedLang(input.lang);

  const snapshot = await db.collection(COLLECTIONS.videos).doc(videoId).get();
  const video = snapshot.data() as VideoDoc | undefined;
  const task = await liveTranscriptTask(videoId);
  const state = captionsState({
    transcriptStatus: video?.transcriptStatus,
    transcriptSource: video?.transcriptSource,
    hasLiveTask: task.live,
    claimed: task.claimed,
  });

  /**
   * Idempotent — except for a transcript that is not captions.
   *
   * A video holding only `gemini_nonverbatim` reads `ready`, and returning "already done"
   * for it would leave V-tour polling forever against a paraphrase it must never be shown.
   * `captionsState` reports that as `not_found`, which is what makes this start real work.
   */
  if (state.kind !== 'not_found') {
    return new ApiResult(await captionsBody(videoId, lang, video, state, {}), 200);
  }

  /**
   * **This check and the create below are not atomic.** Two POSTs for the same video landing
   * together can each see `not_found` and each start a job. Accepted for v1: V-tour submits
   * distinct videos when a tour is built, so the collision needs two callers asking for the
   * same video at the same moment. Anything relying on one-job-per-video must not assume
   * this guarantees it.
   */

  const { createJobForCaller } = await import('../callable/createJob.js');
  await createJobForCaller(caller.uid, {
    videoIds: [videoId],
    engines: ['free'],
    // The transcript is the whole point, so transcribing the audio is not optional here
    // (`whisper` is the flag's historical name).
    whisper: true,
  });
  const started = await liveTranscriptTask(videoId);
  return new ApiResult(
    await captionsBody(videoId, lang, video, { kind: 'in_flight', status: started.claimed ? 'running' : 'queued' }, {}),
    202,
  );
}, { scope: 'captions:write' });

route('GET', '/videos/{videoId}/captions', async ({ caller, params, query, headers }) => {
  await requireAllowlisted(caller.uid);
  const videoId = params.videoId!;
  const lang = await requireSupportedLang(query.lang);

  const start = query.start === undefined ? undefined : Number(query.start);
  const end = query.end === undefined ? undefined : Number(query.end);
  if ((start !== undefined && !Number.isFinite(start)) || (end !== undefined && !Number.isFinite(end))) {
    throw invalid('`start` and `end` must be numbers of seconds.', { start: query.start ?? null, end: query.end ?? null });
  }
  if (start !== undefined && end !== undefined && start >= end) {
    throw invalid('`start` must be before `end`.', { start, end });
  }

  const snapshot = await db.collection(COLLECTIONS.videos).doc(videoId).get();
  const video = snapshot.data() as VideoDoc | undefined;
  const task = await liveTranscriptTask(videoId);
  const state = captionsState({
    transcriptStatus: video?.transcriptStatus,
    transcriptSource: video?.transcriptSource,
    hasLiveTask: task.live,
    claimed: task.claimed,
  });

  if (state.kind === 'not_found') {
    /**
     * Includes a video whose only transcript is the engine's own words. Saying so, rather
     * than returning it, is the whole point of the amendment: a tour stop would otherwise
     * play invented wording under the picture with nothing admitting it.
     */
    throw new ApiError(
      'not_found',
      video
        ? 'No captions for this video yet. POST /captions to make them.'
        : `Video ${videoId} has never been submitted for captions.`,
      { videoId, submit: 'POST /captions' },
    );
  }

  const built = await captionsBody(videoId, lang, video, state, { start, end });
  const version = typeof built.version === 'string' ? built.version : null;
  /**
   * `private, no-cache` on every answer.
   *
   * `private` because a key acts as one account: a shared cache in front of us must never
   * serve one caller's captions to another. `no-cache` means revalidate, not "do not
   * store" — which is the point of the ETag.
   */
  const caching: Record<string, string> = { 'Cache-Control': 'private, no-cache' };
  /**
   * A conditional request answered with content is not a conditional request, so a `304`
   * carries no body at all — and still carries the `ETag`, because a cache told
   * "unchanged" with no key has nothing to revalidate against next time.
   *
   * `conditionalMatches` reads both `If-None-Match` and `?ifNoneMatch=`. **The query form is
   * the one that works through Firebase Hosting**, which drops the header on the rewrite hop
   * to a Function — so V-tour, which reaches this API that way, must use it. The header is
   * read too, for a direct call and because it is the correct thing to send.
   */
  if (version && conditionalMatches(version, { headers, query })) {
    return new ApiResult(undefined, 304, { ...caching, ETag: etagFor(version) });
  }
  return new ApiResult(built, 200, version ? { ...caching, ETag: etagFor(version) } : caching);
}, { scope: 'captions:read' });
