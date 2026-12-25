import { useEffect, useState } from 'react';
import type { Thumbnail as ThumbnailValue } from '@vid2lang/shared';
import { directThumbnailUrl, fallbackThumbnailUrl, storedThumbnailUrl } from '../lib/thumbnails.js';

/**
 * One video's thumbnail, whatever its source.
 *
 * Letterboxed rather than cropped, because a Facebook reel is 1080×1920 and cropping every
 * vertical video to a landscape box cuts the middle out of the only frame the reader gets.
 * `object-fit: contain` on a fixed box gives the list a straight left edge without lying
 * about the shape of the video.
 */

export function Thumbnail({
  videoId,
  thumbnail,
  width,
  alt,
}: {
  videoId: string;
  thumbnail: ThumbnailValue | undefined;
  width: number;
  alt: string;
}) {
  const direct = directThumbnailUrl(thumbnail);
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  const storedPath = thumbnail?.kind === 'stored' ? thumbnail.url : null;

  useEffect(() => {
    if (!storedPath) return;
    let cancelled = false;
    void storedThumbnailUrl(storedPath).then((url) => {
      if (!cancelled) setObjectUrl(url);
    });
    return () => {
      cancelled = true;
    };
  }, [storedPath]);

  const src = direct ?? objectUrl;
  // 16:9 is the box, not the image: a portrait video is letterboxed inside it.
  const box = { width, height: Math.round((width * 9) / 16) };

  if (!src || failed) {
    return (
      <div className="thumb thumb-empty" style={box} aria-hidden="true">
        <span>▶</span>
      </div>
    );
  }

  return (
    <img
      className="thumb"
      style={box}
      src={src}
      alt={alt}
      loading="lazy"
      decoding="async"
      onError={(event) => {
        // A YouTube video with no mqdefault gets one retry at hqdefault, then the
        // placeholder. Guarded on the current src so the retry cannot loop.
        const image = event.currentTarget;
        const fallback = fallbackThumbnailUrl(videoId);
        if (thumbnail?.kind === 'youtube-cdn' && image.src !== fallback) {
          image.src = fallback;
        } else {
          setFailed(true);
        }
      }}
    />
  );
}
