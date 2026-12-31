import { httpsCallable, type HttpsCallable } from 'firebase/functions';
import type { ApiScope, ApiKeySummary, Engine, LibraryUpload, ReportKind, SourceType, UploadItem } from '@vid2lang/shared';
import { functions } from './firebase.js';
import { callLibrary, inOwnLibrary } from './library.js';

/**
 * Typed handles on the callables. Request and response shapes are duplicated from
 * `functions/src/callable/*` rather than imported: the functions package is a deploy
 * artifact, not a library, and importing it here would drag firebase-admin into the browser
 * bundle. The shapes are small and stable; the schemas that actually matter live in
 * `@vid2lang/shared`.
 */

export interface ExpandedVideo {
  videoId: string;
  title: string;
  channel: string;
  channelId: string;
  durationSeconds: number;
  publishedAt: string | null;
  thumbnailUrl: string | null;
  privacyStatus: 'public' | 'unlisted' | 'private' | 'unknown';
  url: string;
  isLive: boolean;
}

export interface ExpandUrlResponse {
  sourceType: SourceType;
  sourceUrl: string;
  channelTitle: string | null;
  videos: ExpandedVideo[];
  totalDurationSeconds: number;
  truncated: boolean;
  previewLimit: number;
  estimatedCostUsd: Record<Engine, number>;
  /** Videos that already have a report, per engine — the ones a job would skip. */
  alreadyAnalysed?: { videoId: string; engines: ReportKind[] }[];
  warnings: { videoId: string; message: string }[];
  /**
   * What is left of this month's cap per engine, so the page can say so before the job runs.
   *
   * Optional, and an engine may be missing from it: absent means the spend could not be read,
   * which is a different statement from zero remaining and must stay different. Rendering an
   * unreadable budget as "$0.00 left" would send somebody to raise a cap that was never the
   * problem.
   */
  budget?: Partial<Record<Engine, { spentUsd: number; capUsd: number; remainingUsd: number }>>;
}

export interface CaptionHit {
  videoId: string;
  title: string | null;
  channel: string | null;
  channelId: string | null;
  publishedAt: string | null;
  durationSeconds: number | null;
  snippet: string | null;
  startSeconds: number | null;
  language: string | null;
}

export interface ChannelHit {
  channelId: string;
  name: string | null;
  subscriberCount: number | null;
  videoCount: number | null;
  thumbnailUrl: string | null;
}

export interface FilmotQuota {
  requestsLimit: number | null;
  requestsRemaining: number | null;
  requestsResetSeconds: number | null;
  subtitleSearchesLimit: number | null;
  subtitleSearchesRemaining: number | null;
  resultRowsLimit: number | null;
  resultRowsRemaining: number | null;
  observedAt: string;
}

export interface SearchPage<T> {
  results: T[];
  page: number;
  hasMore: boolean;
  quotaRemaining?: number | null;
}

export type FilmotSearchResponse =
  | { kind: 'subtitles'; provider: string; page: SearchPage<CaptionHit>; quota: FilmotQuota | null }
  | { kind: 'channels'; provider: string; page: SearchPage<ChannelHit>; quota: FilmotQuota | null };

export interface CreateJobResponse {
  jobId: string;
  videoIds: string[];
  skipped: { videoId: string; reason: string }[];
  estimatedCostUsd: Record<Engine, number>;
  taskCount: number;
}

function callable<Req, Res>(
  name: string,
  options?: { timeout?: number },
): HttpsCallable<Req, Res> {
  if (!functions) throw new Error('Firebase is not configured.');
  return httpsCallable<Req, Res>(functions, name, options);
}

export async function expandUrl(url: string, engines: ReportKind[]): Promise<ExpandUrlResponse> {
  if (inOwnLibrary()) return callLibrary('expand', { url });
  const call = callable<{ url: string; engines: ReportKind[] }, ExpandUrlResponse>('expandUrl');
  return (await call({ url, engines })).data;
}

interface CreateJobRequest {
  sourceUrl?: string;
  searchQuery?: string;
  videoIds: string[];
  /** Absent for an upload job: uploads are Gemini-only, and the Function decides. */
  engines?: ReportKind[];
  /** Free jobs only: transcribe the audio (by a subscription seat) instead of using captions. The name is historical. */
  whisper?: boolean;
  /** Files already uploaded to this user's own prefix in the bucket. */
  uploads?: UploadItem[] | LibraryUpload[];
  /** A visitor's library only: mostly slides or stills, so a fifth of the frames are sent. */
  slides?: boolean;
}

export async function createJob(request: CreateJobRequest): Promise<CreateJobResponse> {
  if (inOwnLibrary()) return callLibrary('createJob', request);
  const call = callable<CreateJobRequest, CreateJobResponse>('createJob');
  return (await call(request)).data;
}

/**
 * Paragraph breaks for the prose view. Only called once a reader has turned timestamps off;
 * the default view is the stored Markdown and costs nothing.
 */
export async function shapeParagraphs(
  text: string,
  mode: 'seen' | 'heard',
): Promise<number[]> {
  if (inOwnLibrary()) return (await callLibrary<{ starts: number[] }>('shape', { text, mode })).starts;
  // 600 s, matching the function's own timeout. The SDK's default is 70 s, which would
  // abandon a call the function is still paying for and still caching the answer of —
  // the reader would see unshaped prose and the next reader would get the cached shape.
  const call = callable<{ text: string; mode: string }, { starts: number[] }>(
    'shapeParagraphs',
    { timeout: 600_000 },
  );
  return (await call({ text, mode })).data.starts;
}

export async function searchSubtitles(
  query: string,
  options: { page?: number; language?: string; channelId?: string } = {},
): Promise<Extract<FilmotSearchResponse, { kind: 'subtitles' }>> {
  if (inOwnLibrary()) return callLibrary('search', { kind: 'subtitles', query, ...options });
  const call = callable<
    { kind: 'subtitles'; query: string; page?: number; language?: string; channelId?: string },
    FilmotSearchResponse
  >('filmotSearch');
  const response = (await call({ kind: 'subtitles', query, ...options })).data;
  if (response.kind !== 'subtitles') throw new Error('unexpected response kind');
  return response;
}

export async function searchChannels(
  query: string,
): Promise<Extract<FilmotSearchResponse, { kind: 'channels' }>> {
  if (inOwnLibrary()) return callLibrary('search', { kind: 'channels', query });
  const call = callable<{ kind: 'channels'; query: string }, FilmotSearchResponse>('filmotSearch');
  const response = (await call({ kind: 'channels', query })).data;
  if (response.kind !== 'channels') throw new Error('unexpected response kind');
  return response;
}

/**
 * Callable errors arrive as FirebaseError with the server's message intact. Surface that
 * rather than a generic failure: the messages are written to be read.
 */
export function messageFor(error: unknown): string {
  if (error && typeof error === 'object' && 'message' in error) {
    return String((error as { message: unknown }).message);
  }
  return String(error);
}

export interface RerunResponse {
  runId: string;
  engine: ReportKind;
  estimatedCostUsd: number;
}

export async function rerunEngine(videoId: string, engine: ReportKind): Promise<RerunResponse> {
  if (inOwnLibrary()) return callLibrary('rerun', { videoId, engine });
  const call = callable<{ videoId: string; engine: ReportKind }, RerunResponse>('rerunEngine');
  return (await call({ videoId, engine })).data;
}

export interface QueueFilePathResponse {
  taskId: string;
}

/**
 * Ask the local worker to fetch a video Gemini would not, and analyse it from the file.
 *
 * Only reachable for a run parked at `needs_file` with `autoFilePath` off; with the setting
 * on, the dispatcher has already queued the task and there is nothing to press.
 */
export async function queueFilePath(
  videoId: string,
  runId: string,
): Promise<QueueFilePathResponse> {
  const call = callable<{ videoId: string; runId: string }, QueueFilePathResponse>(
    'queueFilePath',
  );
  return (await call({ videoId, runId })).data;
}

export interface WebReaskStatus {
  available: boolean;
  why: string | null;
  alreadyAsked: boolean;
}

/**
 * Whether a subscription seat can be asked about a content-blocked video, and why not.
 *
 * Asked before the button is drawn. The worker re-reads the switch when the task runs and
 * refuses on its own if it has gone off since, so a stale `available: true` here costs a
 * queued task that settles as "not offered", never a paid call.
 */
export async function webReaskStatus(videoId: string, runId: string): Promise<WebReaskStatus> {
  const call = callable<{ videoId: string; runId: string }, WebReaskStatus>('webReaskStatus');
  return (await call({ videoId, runId })).data;
}

export async function startWebReask(
  videoId: string,
  runId: string,
): Promise<{ taskId: string }> {
  const call = callable<{ videoId: string; runId: string }, { taskId: string }>('startWebReask');
  return (await call({ videoId, runId })).data;
}

/**
 * API key management.
 *
 * Callables rather than the HTTPS API on purpose: the credentials that authenticate that API
 * should not themselves be authenticated by one, and creating a credential is exactly the
 * operation worth having App Check on.
 */
export async function createApiKey(
  name: string,
  scopes: readonly ApiScope[],
): Promise<{ token: string; key: ApiKeySummary }> {
  const call = callable<{ name: string; scopes: string[] }, { token: string; key: ApiKeySummary }>(
    'createApiKey',
  );
  //: Always sent, even when it is every scope. The callable treats an *omitted* list as "all",
  //: for older callers, and a key minted that way is indistinguishable afterwards from one
  //: somebody deliberately gave everything to. Sending it means the record always says what
  //: was chosen.
  return (await call({ name, scopes: [...scopes] })).data;
}

export async function listApiKeys(): Promise<{ keys: ApiKeySummary[] }> {
  const call = callable<void, { keys: ApiKeySummary[] }>('listApiKeysCallable');
  return (await call()).data;
}

export async function revokeApiKey(keyId: string): Promise<{ revoked: boolean }> {
  const call = callable<{ keyId: string }, { revoked: boolean }>('revokeApiKeyCallable');
  return (await call({ keyId })).data;
}

/**
 * Connecting OpenRouter (docs/MULTI-USER.md §3.2). None of these ever returns a key: the page
 * sees a label and a link. The key is checked and encrypted on the server; the only place it
 * exists in the browser is the paste box, and it is cleared the moment it is sent.
 */
export async function startOpenRouterConnect(): Promise<{ url: string }> {
  const call = callable<{ origin: string }, { url: string }>('startOpenRouterConnect');
  return (await call({ origin: window.location.origin })).data;
}

export async function finishOpenRouterConnect(code: string, state: string): Promise<{ label: string }> {
  const call = callable<{ code: string; state: string }, { label: string }>('finishOpenRouterConnect');
  return (await call({ code, state })).data;
}

export async function connectOpenRouterWithKey(key: string): Promise<{ label: string }> {
  const call = callable<{ key: string }, { label: string }>('connectOpenRouterWithKey');
  return (await call({ key })).data;
}

export async function disconnectOpenRouter(): Promise<{ revokeUrl: string | null }> {
  const call = callable<void, { revokeUrl: string | null }>('disconnectOpenRouter');
  return (await call()).data;
}

export interface DeleteReportsResponse {
  deleted: number;
  alreadyGone: number;
  filesRemoved: number;
  tasksCancelled: number;
  driveCopiesKept: number;
}

/**
 * Remove reports, and only reports.
 *
 * The analysis and the runs stay, so getting one back is a re-render that costs nothing.
 * Google Drive is not touched. The confirmation the user sees has to say both of those, which
 * is why the response carries `driveCopiesKept` rather than leaving the page to guess.
 */
export async function deleteReports(
  reports: { videoId: string; engine: ReportKind }[],
): Promise<DeleteReportsResponse> {
  if (inOwnLibrary()) return callLibrary('deleteReports', { reports });
  const call = callable<
    { reports: { videoId: string; engine: ReportKind }[] },
    DeleteReportsResponse
  >('deleteReports');
  return (await call({ reports })).data;
}
