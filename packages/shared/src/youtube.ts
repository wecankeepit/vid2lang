/**
 * YouTube URL parsing.
 *
 * Lives in the shared package because both `expandUrl` in a Cloud Function and the worker
 * need to agree on what a pasted string refers to, and because the interesting cases —
 * a watch URL that also carries a playlist, a handle that looks like a path segment — are
 * exactly the ones where two independent parsers would drift apart.
 */

export type YouTubeRef =
  | { kind: 'video'; videoId: string; playlistId?: string; startSeconds?: number }
  | { kind: 'playlist'; playlistId: string }
  | { kind: 'channel'; channelId: string }
  | { kind: 'handle'; handle: string }
  | { kind: 'user'; username: string }
  | { kind: 'custom'; name: string };

/** 11 characters of URL-safe base64. */
const VIDEO_ID = /^[A-Za-z0-9_-]{11}$/;
/** Channel ids always start UC and run 24 characters. */
const CHANNEL_ID = /^UC[A-Za-z0-9_-]{22}$/;
/** PL, UU, LL, FL, RD, OL… followed by the body. `WL` and `LL` are private to an account. */
const PLAYLIST_ID = /^(PL|UU|LL|FL|RD|OL|TL|SP|EC)[A-Za-z0-9_-]{10,}$|^[A-Za-z0-9_-]{13,}$/;

const HOSTS = new Set([
  'youtube.com',
  'www.youtube.com',
  'm.youtube.com',
  'music.youtube.com',
  'youtube-nocookie.com',
  'www.youtube-nocookie.com',
  'youtu.be',
  'www.youtu.be',
]);

/** Path prefixes that carry a video id in the next segment. */
const VIDEO_PATHS = new Set(['shorts', 'embed', 'live', 'v', 'e']);

/**
 * Parse a pasted string into what it refers to, or null if it is not a YouTube reference.
 *
 * Accepts a bare video id, a bare handle (`@veritasium`), and URLs with or without a
 * scheme, because all three are things a person actually pastes.
 */
export function parseYouTubeUrl(input: string): YouTubeRef | null {
  const trimmed = input.trim();
  if (!trimmed) return null;

  // Bare identifiers, before any URL parsing: someone pasting an id is not pasting a URL.
  if (VIDEO_ID.test(trimmed) && !trimmed.includes('.')) return { kind: 'video', videoId: trimmed };
  if (CHANNEL_ID.test(trimmed)) return { kind: 'channel', channelId: trimmed };
  if (trimmed.startsWith('@') && !trimmed.includes('/')) {
    const handle = normalizeHandle(trimmed);
    return handle ? { kind: 'handle', handle } : null;
  }

  const url = toUrl(trimmed);
  if (!url) return null;
  if (!HOSTS.has(url.hostname.toLowerCase())) return null;

  const segments = url.pathname.split('/').filter(Boolean);
  const params = url.searchParams;

  // youtu.be/<id>
  if (url.hostname.toLowerCase().endsWith('youtu.be')) {
    const id = segments[0];
    if (id && VIDEO_ID.test(id)) return video(id, params);
    return null;
  }

  const [first, second] = segments;

  if (first === 'watch') {
    const id = params.get('v');
    if (id && VIDEO_ID.test(id)) return video(id, params);
    // A watch URL with no `v` but a `list` is how YouTube links a playlist's first item.
    const list = params.get('list');
    if (list && PLAYLIST_ID.test(list)) return { kind: 'playlist', playlistId: list };
    return null;
  }

  if (first === 'playlist') {
    const list = params.get('list');
    return list && PLAYLIST_ID.test(list) ? { kind: 'playlist', playlistId: list } : null;
  }

  if (first && VIDEO_PATHS.has(first)) {
    return second && VIDEO_ID.test(second) ? video(second, params) : null;
  }

  if (first === 'channel') {
    return second && CHANNEL_ID.test(second) ? { kind: 'channel', channelId: second } : null;
  }

  if (first === 'user') {
    return second ? { kind: 'user', username: second } : null;
  }

  if (first === 'c') {
    return second ? { kind: 'custom', name: second } : null;
  }

  // youtube.com/@handle, optionally followed by /videos, /streams, /playlists…
  if (first?.startsWith('@')) {
    const handle = normalizeHandle(first);
    return handle ? { kind: 'handle', handle } : null;
  }

  return null;
}

function video(videoId: string, params: URLSearchParams): YouTubeRef {
  const ref: YouTubeRef = { kind: 'video', videoId };
  const list = params.get('list');
  if (list && PLAYLIST_ID.test(list)) ref.playlistId = list;
  const start = parseStartParam(params.get('t') ?? params.get('start'));
  if (start !== null) ref.startSeconds = start;
  return ref;
}

/** `t=90`, `t=90s`, `t=1m30s`, `t=1h2m3s`. */
export function parseStartParam(value: string | null): number | null {
  if (!value) return null;
  if (/^\d+$/.test(value)) return Number(value);
  const match = /^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$/.exec(value);
  if (!match || !match.slice(1).some(Boolean)) return null;
  const [, h, m, s] = match;
  return Number(h ?? 0) * 3600 + Number(m ?? 0) * 60 + Number(s ?? 0);
}

function normalizeHandle(raw: string): string | null {
  const handle = raw.replace(/^@/, '').trim();
  return /^[A-Za-z0-9._-]{3,30}$/.test(handle) ? handle : null;
}

function toUrl(input: string): URL | null {
  const candidate = /^[a-z][a-z0-9+.-]*:\/\//i.test(input) ? input : `https://${input}`;
  try {
    return new URL(candidate);
  } catch {
    return null;
  }
}

/** `PT1H2M3S` -> seconds. YouTube returns durations in this ISO 8601 form. */
export function parseIso8601Duration(value: string): number {
  const match = /^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$/.exec(value);
  if (!match) return 0;
  const [, d, h, m, s] = match;
  return (
    Number(d ?? 0) * 86400 + Number(h ?? 0) * 3600 + Number(m ?? 0) * 60 + Math.round(Number(s ?? 0))
  );
}

/** The canonical watch URL for a video id. */
export function watchUrl(videoId: string): string {
  return `https://www.youtube.com/watch?v=${videoId}`;
}
