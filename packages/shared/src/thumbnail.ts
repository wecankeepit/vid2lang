import type { Platform } from './types/firestore.js';

/**
 * Where a video's thumbnail comes from.
 *
 * Three sources, in the order they are preferred, because they cost different amounts to
 * fetch and only one of them needs authenticating:
 *
 *  - `stored` — an object in our own bucket at `thumbnails/{videoId}.jpg`. The only option
 *    for a platform whose own thumbnail URLs expire, which Facebook's do. Reading it needs
 *    the signed-in Storage path, because an `<img src>` cannot carry an auth header.
 *  - `youtube-cdn` — the public image at `i.ytimg.com`. No auth, no download, no storage:
 *    the id is enough to build the URL, so it costs nothing to record and nothing to serve.
 *  - `none` — nothing available. The list shows a placeholder rather than a broken image.
 */
export type ThumbnailKind = 'stored' | 'youtube-cdn' | 'none';

export interface Thumbnail {
  kind: ThumbnailKind;
  /**
   * For `youtube-cdn`, an absolute URL usable directly in an `<img>`. For `stored`, the
   * bucket path — *not* a URL, because a download URL is a bearer token that outlives the
   * session, and the browser fetches this through the authenticated Storage SDK instead.
   */
  url: string;
}

/** `thumbnails/{videoId}.jpg` in the bucket, for platforms whose own URLs expire. */
export function thumbnailStoragePath(videoId: string): string {
  return `thumbnails/${videoId}.jpg`;
}

/**
 * YouTube's public thumbnail, at the size the list actually shows.
 *
 * `mqdefault` is 320×180 and exists for every video. `hqdefault` (480×360) is the fallback
 * the UI uses on a 404, which happens for a handful of very old videos.
 */
export function youtubeThumbnailUrl(videoId: string, size: 'mq' | 'hq' = 'mq'): string {
  return `https://i.ytimg.com/vi/${videoId}/${size}default.jpg`;
}

/**
 * What to record on a video document when it is created.
 *
 * Decided once, at write time, so the Reports list does not re-derive it per row — and so
 * the decision is visible in the document rather than implied by a chain of `??` in a
 * component.
 */
export function thumbnailFor(videoId: string, platform: Platform | undefined): Thumbnail {
  if (platform === 'upload') {
    // Nothing exists yet: the worker cuts a frame out of the file and stores it, exactly as
    // it does for Facebook, and until then the list shows its placeholder.
    return { kind: 'none', url: '' };
  }
  if (platform === 'facebook') {
    // Facebook's own thumbnail URLs carry a signature and expire, so the worker downloads
    // one and stores it. Until then there is nothing to show.
    return { kind: 'none', url: '' };
  }
  return { kind: 'youtube-cdn', url: youtubeThumbnailUrl(videoId) };
}
