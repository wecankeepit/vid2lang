import { getBlob, ref } from 'firebase/storage';
import { youtubeThumbnailUrl, type Thumbnail } from '@vid2lang/shared';
import { storage } from './firebase.js';

/**
 * Getting a thumbnail in front of the reader.
 *
 * Two sources with nothing in common. A YouTube thumbnail is a public URL an `<img>` can
 * load directly. A stored one lives in our bucket behind the allowlist, and an `<img src>`
 * cannot carry an auth header — so it has to be fetched through the Storage SDK and turned
 * into an object URL.
 *
 * Deliberately not a download URL. That is a bearer token which outlives the session and
 * works for anyone it is pasted to, which is the wrong trade for a picture.
 */

/** Object URLs, per session. A list re-renders constantly and each fetch is a round trip. */
const cache = new Map<string, string>();

/** In-flight fetches, so ten rows mounting at once make one request rather than ten. */
const pending = new Map<string, Promise<string | null>>();

export function directThumbnailUrl(thumbnail: Thumbnail | undefined): string | null {
  if (!thumbnail || thumbnail.kind === 'none') return null;
  return thumbnail.kind === 'youtube-cdn' ? thumbnail.url : null;
}

/**
 * The fallback for the handful of old videos with no `mqdefault`.
 *
 * YouTube answers a missing thumbnail with a 120×90 placeholder rather than a 404, so this
 * is wired to the `<img>` error event and to nothing cleverer.
 */
export function fallbackThumbnailUrl(videoId: string): string {
  return youtubeThumbnailUrl(videoId, 'hq');
}

export async function storedThumbnailUrl(path: string): Promise<string | null> {
  const cached = cache.get(path);
  if (cached) return cached;

  const inFlight = pending.get(path);
  if (inFlight) return inFlight;

  const work = (async () => {
    if (!storage) return null;
    try {
      const blob = await getBlob(ref(storage, path));
      const url = URL.createObjectURL(blob);
      cache.set(path, url);
      return url;
    } catch {
      // A missing or unreadable thumbnail is a gap in a list, never an error worth showing.
      return null;
    } finally {
      pending.delete(path);
    }
  })();

  pending.set(path, work);
  return work;
}
