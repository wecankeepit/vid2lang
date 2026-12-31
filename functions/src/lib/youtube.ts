import { HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { parseIso8601Duration, scrubKeys, watchUrl, type YouTubeRef } from '@vid2lang/shared';

/**
 * A thin YouTube Data API v3 client, only as much as `expandUrl` needs.
 *
 * Quota is the constraint that shapes this: the project gets 10,000 units a day, and
 * `search.list` costs 100 of them while `videos.list`, `channels.list`, and
 * `playlistItems.list` cost 1 each. So every path here avoids search except the one that
 * genuinely has no alternative — a legacy `/c/custom-name` URL, which the API exposes no
 * direct lookup for.
 */

const API = 'https://www.googleapis.com/youtube/v3';

/** Default preview size; free-only requests explicitly expand up to their larger job cap. */
export const PREVIEW_LIMIT = 200;

/** videos.list accepts 50 ids per call. */
const IDS_PER_CALL = 50;

export interface ExpandedVideo {
  videoId: string;
  title: string;
  /** The post text as the platform serves it. Source-provided, so never trusted as markup. */
  description: string;
  channel: string;
  channelId: string;
  durationSeconds: number;
  publishedAt: string | null;
  thumbnailUrl: string | null;
  privacyStatus: 'public' | 'unlisted' | 'private' | 'unknown';
  url: string;
  /** Live or upcoming streams have no usable duration and cannot be analyzed yet. */
  isLive: boolean;
}

export interface ExpandResult {
  videos: ExpandedVideo[];
  channelTitle: string | null;
  /** True when the source has more videos than PREVIEW_LIMIT. */
  truncated: boolean;
  /** Quota units this expansion consumed, so the caller can log it. */
  quotaUnits: number;
}

interface Api {
  key: string;
  quotaUnits: number;
  previewLimit?: number;
}

export async function expand(ref: YouTubeRef, apiKey: string, previewLimit = PREVIEW_LIMIT): Promise<ExpandResult> {
  const api: Api = { key: apiKey, quotaUnits: 0, previewLimit };

  switch (ref.kind) {
    case 'video': {
      const videos = await fetchVideos(api, [ref.videoId]);
      if (!videos.length) {
        throw new HttpsError('not-found', `No video found for ${ref.videoId}.`);
      }
      return { videos, channelTitle: videos[0]?.channel ?? null, truncated: false, quotaUnits: api.quotaUnits };
    }
    case 'playlist': {
      const { ids, truncated } = await fetchPlaylistItemIds(api, ref.playlistId);
      const videos = await fetchVideos(api, ids);
      return { videos, channelTitle: null, truncated, quotaUnits: api.quotaUnits };
    }
    case 'channel':
    case 'handle':
    case 'user':
    case 'custom': {
      const channel = await resolveChannel(api, ref);
      const { ids, truncated } = await fetchPlaylistItemIds(api, channel.uploadsPlaylistId);
      const videos = await fetchVideos(api, ids);
      return { videos, channelTitle: channel.title, truncated, quotaUnits: api.quotaUnits };
    }
  }
}

/** Statuses worth trying again: overload and rate limiting, never a refusal. */
const RETRYABLE = new Set([429, 500, 502, 503, 504]);
const MAX_ATTEMPTS = 3;

async function call<T>(api: Api, path: string, params: Record<string, string>, cost: number) {
  const url = new URL(`${API}/${path}`);
  for (const [key, value] of Object.entries(params)) url.searchParams.set(key, value);
  url.searchParams.set('key', api.key);

  let response!: Response;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    response = await fetch(url, { headers: { accept: 'application/json' } });
    api.quotaUnits += cost;
    if (response.ok || !RETRYABLE.has(response.status) || attempt === MAX_ATTEMPTS) break;

    const backoffMs = 250 * 2 ** (attempt - 1);
    logger.warn('youtube api transient failure, retrying', {
      path,
      status: response.status,
      attempt,
      backoffMs,
    });
    await new Promise((resolve) => setTimeout(resolve, backoffMs));
  }

  if (!response.ok) {
    const body = await response.text();
    logger.error('youtube api error', { path, status: response.status, body: scrubKeys(body.slice(0, 500), [api.key]) });
    if (response.status === 403 && body.includes('quotaExceeded')) {
      throw new HttpsError('resource-exhausted', 'The YouTube API daily quota is used up.');
    }
    if (response.status === 403) {
      throw new HttpsError('permission-denied', `YouTube refused the request: ${scrubKeys(body.slice(0, 200), [api.key])}`);
    }
    if (response.status === 404) {
      throw new HttpsError('not-found', 'YouTube has nothing at that address.');
    }
    throw new HttpsError('internal', `YouTube API ${response.status}: ${scrubKeys(body.slice(0, 200), [api.key])}`);
  }
  return (await response.json()) as T;
}

interface ChannelResolution {
  channelId: string;
  title: string;
  uploadsPlaylistId: string;
}

async function resolveChannel(api: Api, ref: YouTubeRef): Promise<ChannelResolution> {
  const params: Record<string, string> = { part: 'snippet,contentDetails' };

  switch (ref.kind) {
    case 'channel':
      params.id = ref.channelId;
      break;
    case 'handle':
      params.forHandle = `@${ref.handle}`;
      break;
    case 'user':
      params.forUsername = ref.username;
      break;
    case 'custom': {
      // No direct lookup exists for legacy /c/ URLs, so this is the one path that pays the
      // 100-unit search cost. Worth saying out loud in the log.
      logger.info('resolving a legacy /c/ name via search.list (100 quota units)', {
        name: ref.name,
      });
      const found = await call<{ items?: { id?: { channelId?: string } }[] }>(
        api,
        'search',
        { part: 'snippet', type: 'channel', q: ref.name, maxResults: '1' },
        100,
      );
      const channelId = found.items?.[0]?.id?.channelId;
      if (!channelId) throw new HttpsError('not-found', `No channel matches "${ref.name}".`);
      params.id = channelId;
      break;
    }
    default:
      throw new HttpsError('invalid-argument', 'Not a channel reference.');
  }

  const result = await call<{
    items?: {
      id: string;
      snippet?: { title?: string };
      contentDetails?: { relatedPlaylists?: { uploads?: string } };
    }[];
  }>(api, 'channels', params, 1);

  const channel = result.items?.[0];
  const uploads = channel?.contentDetails?.relatedPlaylists?.uploads;
  if (!channel || !uploads) {
    throw new HttpsError('not-found', 'No channel found, or it publishes no uploads playlist.');
  }
  return { channelId: channel.id, title: channel.snippet?.title ?? '', uploadsPlaylistId: uploads };
}

async function fetchPlaylistItemIds(
  api: Api,
  playlistId: string,
): Promise<{ ids: string[]; truncated: boolean }> {
  const limit = api.previewLimit ?? PREVIEW_LIMIT;
  const ids: string[] = [];
  let pageToken: string | undefined;

  do {
    const page = await call<{
      items?: { contentDetails?: { videoId?: string } }[];
      nextPageToken?: string;
    }>(
      api,
      'playlistItems',
      {
        part: 'contentDetails',
        playlistId,
        maxResults: '50',
        ...(pageToken ? { pageToken } : {}),
      },
      1,
    );

    for (const item of page.items ?? []) {
      const id = item.contentDetails?.videoId;
      if (id) ids.push(id);
    }
    pageToken = page.nextPageToken;
  } while (pageToken && ids.length < limit);

  const truncated = ids.length > limit || Boolean(pageToken);
  return { ids: ids.slice(0, limit), truncated };
}

/**
 * Authoritative metadata for a specific set of ids. `createJob` uses this rather than
 * trusting what the browser sends back from the preview: durations drive both the batch cap
 * and the cost estimate.
 */
export async function fetchVideosById(
  videoIds: string[],
  apiKey: string,
): Promise<ExpandedVideo[]> {
  return fetchVideos({ key: apiKey, quotaUnits: 0 }, videoIds);
}

async function fetchVideos(api: Api, videoIds: string[]): Promise<ExpandedVideo[]> {
  const videos: ExpandedVideo[] = [];

  for (let i = 0; i < videoIds.length; i += IDS_PER_CALL) {
    const batch = videoIds.slice(i, i + IDS_PER_CALL);
    const result = await call<{ items?: YouTubeVideoItem[] }>(
      api,
      'videos',
      { part: 'snippet,contentDetails,status,liveStreamingDetails', id: batch.join(',') },
      1,
    );
    for (const item of result.items ?? []) videos.push(toExpandedVideo(item));
  }

  // videos.list drops ids it cannot return (deleted, private, region-blocked) rather than
  // reporting them, so the order is re-imposed from the request instead of trusted.
  const byId = new Map(videos.map((v) => [v.videoId, v]));
  return videoIds.map((id) => byId.get(id)).filter((v): v is ExpandedVideo => Boolean(v));
}

interface YouTubeVideoItem {
  id: string;
  snippet?: {
    title?: string;
    description?: string;
    channelTitle?: string;
    channelId?: string;
    publishedAt?: string;
    liveBroadcastContent?: string;
    thumbnails?: Record<string, { url?: string } | undefined>;
  };
  contentDetails?: { duration?: string };
  status?: { privacyStatus?: string };
  liveStreamingDetails?: { actualEndTime?: string };
}

function toExpandedVideo(item: YouTubeVideoItem): ExpandedVideo {
  const snippet = item.snippet ?? {};
  const thumbnails = snippet.thumbnails ?? {};
  const thumbnail =
    thumbnails.medium?.url ?? thumbnails.high?.url ?? thumbnails.default?.url ?? null;

  const broadcast = snippet.liveBroadcastContent ?? 'none';
  const isLive = broadcast === 'live' || broadcast === 'upcoming';

  const privacy = item.status?.privacyStatus;
  const privacyStatus: ExpandedVideo['privacyStatus'] =
    privacy === 'public' || privacy === 'unlisted' || privacy === 'private' ? privacy : 'unknown';

  return {
    videoId: item.id,
    title: snippet.title ?? '(untitled)',
    description: snippet.description ?? '',
    channel: snippet.channelTitle ?? '',
    channelId: snippet.channelId ?? '',
    durationSeconds: parseIso8601Duration(item.contentDetails?.duration ?? ''),
    publishedAt: snippet.publishedAt ?? null,
    thumbnailUrl: thumbnail,
    privacyStatus,
    url: watchUrl(item.id),
    isLive,
  };
}
