/**
 * Facebook video URL parsing.
 *
 * Its own module rather than a branch inside `youtube.ts`, because the two platforms share
 * nothing but the shape of the problem: Facebook has no equivalent of a channel or a
 * playlist here, no Data API this project can call, and no caption tracks at all. Keeping
 * them apart is also what makes "YouTube behaviour is byte-for-byte unchanged" a claim
 * anyone can check by looking at the diff.
 *
 * What Facebook does have is several URL shapes for the same thing, and a lookalike-host
 * problem identical to YouTube's — `facebook.com.evil.example` must not parse.
 */

export interface FacebookRef {
  kind: 'video';
  videoId: string;
  /** The page a `/{page}/videos/{id}` URL names, when the URL carries one. */
  page?: string;
}

/** Facebook video ids are numeric and long; the shortest legitimate ones are ~10 digits. */
const VIDEO_ID = /^\d{8,}$/;

const HOSTS = new Set([
  'facebook.com',
  'www.facebook.com',
  'm.facebook.com',
  'web.facebook.com',
  'fb.watch',
  'www.fb.watch',
]);

/**
 * Path segments that never name a page.
 *
 * `/watch/videos/123` would otherwise read "page `watch`", and a page called `reel` would
 * make `/reel/123` ambiguous. Listing the reserved words is what keeps the page name
 * trustworthy enough to use as a directory name in the mirror.
 */
const RESERVED = new Set(['watch', 'reel', 'video', 'videos', 'story.php', 'photo.php']);

function toUrl(input: string): URL | null {
  try {
    return new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(input) ? input : `https://${input}`);
  } catch {
    return null;
  }
}

/**
 * Parse a pasted string into a Facebook video reference, or null if it is not one.
 *
 * Accepts the three shapes a person actually pastes:
 *   - `facebook.com/reel/1441426137789601`
 *   - `facebook.com/watch/?v=1441426137789601`
 *   - `facebook.com/ValgrAI/videos/1441426137789601`
 */
export function parseFacebookUrl(input: string): FacebookRef | null {
  const trimmed = input.trim();
  if (!trimmed) return null;

  const url = toUrl(trimmed);
  // Exact host match, never a suffix test: `facebook.com.evil.example` ends with the string
  // and is not Facebook.
  if (!url || !HOSTS.has(url.hostname.toLowerCase())) return null;

  const segments = url.pathname.split('/').filter(Boolean);

  // /watch/?v=<id> and /watch?v=<id>
  if (segments[0] === 'watch' || segments.length === 0) {
    const id = url.searchParams.get('v');
    return id && VIDEO_ID.test(id) ? { kind: 'video', videoId: id } : null;
  }

  // /reel/<id>, /video/<id>, /videos/<id>
  if (RESERVED.has(segments[0]!) && segments[1] && VIDEO_ID.test(segments[1])) {
    return { kind: 'video', videoId: segments[1] };
  }

  // /<page>/videos/<id>, and /<page>/videos/<slug>/<id> which Facebook also serves
  if (segments.length >= 3 && segments[1] === 'videos' && !RESERVED.has(segments[0]!)) {
    const id = segments.slice(2).find((segment) => VIDEO_ID.test(segment));
    if (id) return { kind: 'video', videoId: id, page: segments[0] };
  }

  return null;
}

/** The canonical URL to hand yt-dlp for a reference we parsed. */
export function facebookUrl(videoId: string): string {
  return `https://www.facebook.com/reel/${videoId}`;
}

/** Whether a pasted string is a Facebook reference at all, without committing to the parse. */
export function isFacebookUrl(input: string): boolean {
  return parseFacebookUrl(input) !== null;
}
