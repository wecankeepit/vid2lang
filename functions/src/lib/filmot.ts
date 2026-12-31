import { HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { scrubKeys } from '@vid2lang/shared';
import type {
  CaptionHit,
  ChannelHit,
  FilmotCapabilities,
  FilmotProvider,
  SearchPage,
  SubtitleSearchOptions,
} from '@vid2lang/shared';

/**
 * The official Filmot API, via RapidAPI. The reference implementation of `FilmotProvider`.
 *
 * Response shapes are taken from filmot-cli's `api_contract.py` and its recorded fixtures
 * rather than guessed: the upstream API adds fields without notice, so this reads the ones
 * it needs and ignores the rest, exactly as that contract does.
 *
 * Quota is the thing to watch. The plan is 1,000 requests a month across all endpoints, with
 * a separate 1,000 subtitle searches and 100,000 result rows. Every response carries the
 * remaining counts in headers, so the ledger is read from the service rather than guessed at
 * locally — a local counter would drift the moment anything else used the key.
 */

const HOST = 'filmot-tube-metadata-archive.p.rapidapi.com';
const BASE = `https://${HOST}`;

/** 50 results per page is the documented maximum. */
export const RESULTS_PER_PAGE = 50;

/**
 * `hitFormat` 1 returns each hit with the surrounding transcript `lines`; 0 returns
 * `ctx_before` / `ctx_after` strings. Lines carry their own timestamps, which is what lets a
 * snippet deep-link to the second it was said.
 */
const HIT_FORMAT_LINES = 1;

export interface FilmotQuota {
  requestsLimit: number | null;
  requestsRemaining: number | null;
  requestsResetSeconds: number | null;
  subtitleSearchesLimit: number | null;
  subtitleSearchesRemaining: number | null;
  /** Reported in hundreds of rows; multiplied out here so the UI shows rows. */
  resultRowsLimit: number | null;
  resultRowsRemaining: number | null;
  observedAt: string;
}

export class FilmotRapidApi implements FilmotProvider {
  readonly id = 'rapidapi' as const;

  /** Quota as of the most recent call. Null until one has been made. */
  lastQuota: FilmotQuota | null = null;

  constructor(
    private readonly apiKey: string,
    private readonly fetchImpl: typeof fetch = fetch,
  ) {}

  capabilities(): FilmotCapabilities {
    return {
      operators: true,
      timestamps: true,
      // The official API exposes no cross-language endpoint; filmot.com's Transverso search
      // is a site feature, not an API one. Saying so is better than a method that 404s.
      transverso: false,
      channelSearch: true,
      pagination: true,
    };
  }

  async searchSubtitles(
    query: string,
    options: SubtitleSearchOptions = {},
  ): Promise<SearchPage<CaptionHit>> {
    const page = Math.max(1, options.page ?? 1);
    const payload = await this.get<SubtitlesResponse>('getsearchsubtitles', {
      query,
      page,
      lang: options.language,
      channelID: options.channelId,
      startDuration: options.minDurationSeconds,
      endDuration: options.maxDurationSeconds,
      hitFormat: HIT_FORMAT_LINES,
    });

    const videos = Array.isArray(payload?.result) ? payload.result : [];
    const results = videos.flatMap(toCaptionHits);
    const total = typeof payload?.totalresultcount === 'number' ? payload.totalresultcount : null;

    return {
      results,
      page,
      // `totalresultcount` counts videos, not hits, so paging is decided on videos returned.
      hasMore: total === null ? videos.length >= RESULTS_PER_PAGE : page * RESULTS_PER_PAGE < total,
      quotaRemaining: this.lastQuota?.requestsRemaining ?? null,
    };
  }

  async searchChannels(query: string): Promise<SearchPage<ChannelHit>> {
    const payload = await this.get<ChannelsResponse>('getsearchchannels', { term: query });
    const candidates = Array.isArray(payload)
      ? payload
      : (payload?.channels ?? payload?.items ?? payload?.result ?? []);

    return {
      results: candidates.map(toChannelHit).filter((hit): hit is ChannelHit => hit !== null),
      page: 1,
      hasMore: false,
      quotaRemaining: this.lastQuota?.requestsRemaining ?? null,
    };
  }

  async searchTransverso(): Promise<SearchPage<CaptionHit>> {
    throw new HttpsError(
      'unimplemented',
      'Cross-language search is a filmot.com site feature; the API does not expose it.',
    );
  }

  /** Metadata for specific video ids, which is how a saved search is refreshed. */
  async getVideos(videoIds: string[]): Promise<CaptionHit[]> {
    if (!videoIds.length) return [];
    const payload = await this.get<VideosResponse>('getvideos', { id: videoIds.join(',') });
    const records = Array.isArray(payload) ? payload : (payload?.result ?? []);
    return records.map((video) => ({
      videoId: video.id,
      title: video.title ?? null,
      channel: video.channelname ?? null,
      channelId: video.channelid ?? null,
      publishedAt: video.uploaddate ?? null,
      durationSeconds: typeof video.duration === 'number' ? video.duration : null,
      snippet: null,
      startSeconds: null,
      language: null,
    }));
  }

  private async get<T>(endpoint: string, params: Record<string, unknown>): Promise<T> {
    const url = new URL(`${BASE}/${endpoint}`);
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null || value === '') continue;
      url.searchParams.set(key, String(value));
    }

    const response = await this.fetchImpl(url, {
      headers: {
        'x-rapidapi-host': HOST,
        'x-rapidapi-key': this.apiKey,
        accept: 'application/json',
      },
    });

    this.lastQuota = readQuota(response.headers);

    if (!response.ok) {
      const body = await response.text();
      logger.error('filmot api error', {
        endpoint,
        status: response.status,
        body: scrubKeys(body.slice(0, 400), [this.apiKey]),
      });
      throw httpsErrorFor(response.status, body);
    }

    const payload = (await response.json()) as T & { error?: string };
    // Filmot answers some failures with HTTP 200 and an error envelope.
    if (payload && typeof payload === 'object' && 'error' in payload && payload.error) {
      throw new HttpsError('internal', `Filmot: ${String(payload.error).slice(0, 200)}`);
    }
    return payload;
  }
}

function httpsErrorFor(status: number, body: string): HttpsError {
  if (status === 429) {
    return new HttpsError(
      'resource-exhausted',
      'The Filmot plan is out of requests for this period.',
    );
  }
  if (status === 401 || status === 403) {
    return new HttpsError('permission-denied', 'Filmot refused the key.');
  }
  if (status >= 500) {
    return new HttpsError('unavailable', `Filmot is unavailable (${status}).`);
  }
  return new HttpsError('internal', `Filmot returned ${status}: ${body.slice(0, 200)}`);
}

/**
 * Read the plan's remaining allowance off the response.
 *
 * RapidAPI reports rows in hundreds, which is a trap worth defusing here rather than in the
 * UI: a raw 1000 is a hundred thousand rows, and showing the raw number would understate the
 * budget by two orders of magnitude.
 */
export function readQuota(headers: Headers): FilmotQuota {
  const number = (name: string): number | null => {
    const raw = headers.get(name);
    if (raw === null) return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  };
  const hundreds = (name: string): number | null => {
    const value = number(name);
    return value === null ? null : value * 100;
  };

  return {
    requestsLimit: number('x-ratelimit-requests-limit'),
    requestsRemaining: number('x-ratelimit-requests-remaining'),
    requestsResetSeconds: number('x-ratelimit-requests-reset'),
    subtitleSearchesLimit: number('x-ratelimit-subtitle-searches-limit'),
    subtitleSearchesRemaining: number('x-ratelimit-subtitle-searches-remaining'),
    resultRowsLimit: hundreds('x-ratelimit-exported_row_hundreds-limit'),
    resultRowsRemaining: hundreds('x-ratelimit-exported_row_hundreds-remaining'),
    observedAt: new Date().toISOString(),
  };
}

/**
 * One video's hits become one CaptionHit each: the unit a person searches for is a moment in
 * a video, not a video, and collapsing them would throw away every timestamp but the first.
 */
function toCaptionHits(video: SubtitlesVideo): CaptionHit[] {
  const base = {
    videoId: video.id,
    title: video.title ?? null,
    channel: video.channelname ?? null,
    channelId: video.channelid ?? null,
    publishedAt: video.uploaddate ?? null,
    durationSeconds: typeof video.duration === 'number' ? video.duration : null,
    language: video.lang ?? null,
  };

  const hits = Array.isArray(video.hits) ? video.hits : [];
  if (!hits.length) {
    return [{ ...base, snippet: null, startSeconds: null }];
  }

  return hits.map((hit) => ({
    ...base,
    snippet: snippetOf(hit),
    startSeconds: typeof hit.start === 'number' ? hit.start : null,
  }));
}

function snippetOf(hit: SubtitlesHit): string | null {
  if (Array.isArray(hit.lines) && hit.lines.length) {
    return hit.lines
      .map((line) => line.text?.trim())
      .filter(Boolean)
      .join(' ');
  }
  const before = hit.ctx_before ?? '';
  const after = hit.ctx_after ?? '';
  const token = hit.token ?? '';
  const joined = `${before}${token}${after}`.trim();
  return joined || null;
}

function toChannelHit(candidate: ChannelCandidate): ChannelHit | null {
  const channelId = candidate.value ?? candidate.channelid ?? candidate.id;
  if (typeof channelId !== 'string' || !channelId) return null;
  return {
    channelId,
    name: candidate.label ?? candidate.name ?? candidate.title ?? null,
    subscriberCount: typeof candidate.subcount === 'number' ? candidate.subcount : null,
    videoCount: typeof candidate.videocount === 'number' ? candidate.videocount : null,
    thumbnailUrl: candidate.thumbnailurl ?? null,
  };
}

/* Upstream shapes, narrowed to what is read. Everything else is deliberately ignored. */

interface SubtitlesHitLine {
  start?: number;
  text?: string;
}
interface SubtitlesHit {
  start?: number;
  token?: string;
  lines?: SubtitlesHitLine[];
  ctx_before?: string;
  ctx_after?: string;
}
interface SubtitlesVideo {
  id: string;
  title?: string;
  duration?: number;
  uploaddate?: string;
  channelid?: string;
  channelname?: string;
  lang?: string;
  hits?: SubtitlesHit[];
}
interface SubtitlesResponse {
  result?: SubtitlesVideo[];
  totalresultcount?: number;
}
interface ChannelCandidate {
  value?: string;
  channelid?: string;
  id?: string;
  label?: string;
  name?: string;
  title?: string;
  subcount?: number;
  videocount?: number;
  thumbnailurl?: string;
}
type ChannelsResponse =
  | ChannelCandidate[]
  | { channels?: ChannelCandidate[]; items?: ChannelCandidate[]; result?: ChannelCandidate[] };
interface VideosRecord {
  id: string;
  title?: string;
  duration?: number;
  uploaddate?: string;
  channelid?: string;
  channelname?: string;
}
type VideosResponse = VideosRecord[] | { result?: VideosRecord[] };
