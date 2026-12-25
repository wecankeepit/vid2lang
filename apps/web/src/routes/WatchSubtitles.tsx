import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  ReportKind,
  buildCues,
  canWatchWithSubtitles,
  cueIndexAt,
  linesFor,
  type SubtitleCue,
  type SubtitleMode,
  type Transcript,
} from '@vid2lang/shared';
import { useAuth } from '../lib/auth.js';
import { useReport } from '../lib/data.js';
import { readTranscript } from '../lib/storage.js';
import { loadYouTubeApi, type YouTubePlayer } from '../lib/youtubePlayer.js';

/**
 * Watch an embedded video with the stored translation as subtitles.
 *
 * Built for a tablet, and built on what is already stored: `Transcript.segments` for the
 * times and words, `Transcript.translation.segments` for the English. **Nothing is
 * downloaded and no video is stored** — the player is YouTube's own iframe, which is the
 * whole reason this is cheaper than a copy.
 *
 * The band sits **below** the picture, never over it. YouTube's API terms forbid obscuring
 * the player, and on a tablet a band under the video is easier to read than text burned over
 * it. That is also why YouTube's own fullscreen button is off: it would take the player
 * fullscreen and leave the band behind.
 */

/** How often to ask the player where it is. */
const POLL_MS = 250;

const MODES: { value: SubtitleMode; label: string }[] = [
  { value: 'translated', label: 'English' },
  { value: 'original', label: 'Original' },
  { value: 'both', label: 'Both' },
];

const SIZES = ['small', 'medium', 'large'] as const;
type CaptionSize = (typeof SIZES)[number];

const MODE_KEY = 'vid2lang.subtitles.mode';
const SIZE_KEY = 'vid2lang.subtitles.size';

/** localStorage, with every read and write guarded. A private window throws on access. */
function remembered<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const stored = window.localStorage.getItem(key);
    return allowed.includes(stored as T) ? (stored as T) : fallback;
  } catch {
    return fallback;
  }
}

function remember(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // A per-device convenience is not worth an error path.
  }
}

export function WatchSubtitles() {
  const { videoId = '', engine = '' } = useParams();
  const kind = ReportKind.safeParse(engine);
  const { profile } = useAuth();
  const { data: report, loading, error } = useReport(videoId, kind.success ? kind.data : undefined);

  const [transcript, setTranscript] = useState<Transcript | null>(null);
  const [transcriptError, setTranscriptError] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  const [mode, setMode] = useState<SubtitleMode>(() =>
    remembered(MODE_KEY, ['translated', 'original', 'both'] as const, 'translated'),
  );
  const [size, setSize] = useState<CaptionSize>(() => remembered(SIZE_KEY, SIZES, 'medium'));
  const [activeIndex, setActiveIndex] = useState(-1);
  const [playerError, setPlayerError] = useState<string | null>(null);

  const holderRef = useRef<HTMLDivElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLOListElement | null>(null);
  const playerRef = useRef<YouTubePlayer | null>(null);
  /** When the reader last scrolled the transcript themselves. */
  const scrolledAt = useRef(0);

  const viewerLanguage = profile?.settings?.reportLanguage ?? 'en';

  useEffect(() => {
    let live = true;
    setTranscript(null);
    setTranscriptError(null);
    readTranscript(videoId)
      .then((value) => {
        if (!live) return;
        if (!value) setTranscriptError('No transcript is stored for this video.');
        setTranscript(value);
      })
      .catch(() => live && setTranscriptError('The transcript could not be read.'));
    return () => {
      live = false;
    };
  }, [videoId]);

  const cues = useMemo(() => (transcript ? buildCues(transcript) : []), [transcript]);
  const offered = canWatchWithSubtitles(transcript, viewerLanguage);

  /** Build the player once the API and the container are both there. */
  useEffect(() => {
    if (!offered || !holderRef.current) return;
    let destroyed = false;
    let player: YouTubePlayer | null = null;
    loadYouTubeApi()
      .then((yt) => {
        if (destroyed || !holderRef.current) return;
        player = new yt.Player(holderRef.current, {
          videoId,
          playerVars: {
            enablejsapi: 1,
            playsinline: 1,
            // Ours is the only fullscreen button: YouTube's would take the picture
            // fullscreen and leave the caption band behind it.
            fs: 0,
            rel: 0,
            modestbranding: 1,
          },
          events: {
            onReady: () => !destroyed && setReady(true),
            onError: () =>
              !destroyed && setPlayerError('YouTube would not play this video here.'),
          },
        }) as unknown as YouTubePlayer;
        playerRef.current = player;
      })
      .catch((err: unknown) =>
        !destroyed && setPlayerError(err instanceof Error ? err.message : String(err)),
      );
    return () => {
      destroyed = true;
      playerRef.current = null;
      try {
        player?.destroy();
      } catch {
        // The iframe may already be gone with the route.
      }
    };
  }, [offered, videoId]);

  /** Follow the player. */
  useEffect(() => {
    if (!ready || !cues.length) return;
    const timer = window.setInterval(() => {
      const player = playerRef.current;
      if (!player) return;
      let seconds: number;
      try {
        seconds = player.getCurrentTime();
      } catch {
        return;
      }
      setActiveIndex(cueIndexAt(cues, seconds));
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [ready, cues]);

  /**
   * Keep the current line in view, unless the reader is reading somewhere else.
   *
   * Auto-scroll that fights the reader is worse than none: they scroll back to check a line,
   * and it yanks them away a quarter of a second later.
   */
  useEffect(() => {
    if (activeIndex < 0 || !listRef.current) return;
    if (Date.now() - scrolledAt.current < 4000) return;
    const row = listRef.current.querySelector(`[data-cue="${activeIndex}"]`);
    row?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }, [activeIndex]);

  const seek = useCallback((cue: SubtitleCue) => {
    const player = playerRef.current;
    if (!player) return;
    try {
      player.seekTo(cue.startSeconds, true);
      player.playVideo();
    } catch {
      // A player that will not seek is not worth taking the page down for.
    }
  }, []);

  const toggleFullscreen = useCallback(() => {
    const stage = stageRef.current;
    if (!stage) return;
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined);
      return;
    }
    setPlayerError(null);
    /**
     * `try` **and** `.catch`, because the failure arrives on either channel.
     *
     * `requestFullscreen` is specified to return a rejected promise, and in practice it can
     * also throw synchronously — the preview pane raises `TypeError: Permissions check
     * failed` before any promise exists. A `.catch` alone never sees that one: the exception
     * escapes the click handler and the page does nothing at all, which is exactly what it
     * did until this was measured.
     */
    let request: Promise<void>;
    try {
      request = stage.requestFullscreen();
    } catch (err: unknown) {
      const reason = err instanceof Error ? err.message : String(err);
      setPlayerError(`This browser would not go fullscreen (${reason}).`);
      return;
    }
    void request
      .then(() => {
        /**
         * Landscape where the browser allows it, silence where it does not.
         *
         * Unsupported on desktop Safari and on every iOS browser, where it rejects — that is
         * a missing convenience, not a failure, and the page is already fullscreen by the
         * time it runs.
         */
        const orientation = screen.orientation as
          | (ScreenOrientation & { lock?: (to: string) => Promise<void> })
          | undefined;
        return orientation?.lock?.('landscape');
      })
      .catch((err: unknown) => {
        /**
         * Say so rather than do nothing.
         *
         * A rejected `requestFullscreen` used to be swallowed here, so a browser that refuses
         * — an embedded preview, an iframe without `allow="fullscreen"`, a locked-down policy
         * — produced a button that did nothing at all and gave the reader no idea why. Found
         * when the preview pane refused it with `TypeError: Permissions check failed` and the
         * page stayed exactly as it was.
         */
        if (document.fullscreenElement) return;
        const reason = err instanceof Error ? err.message : String(err);
        setPlayerError(`This browser would not go fullscreen (${reason}).`);
      });
  }, []);

  if (!kind.success) return <p className="error">Unknown engine “{engine}”.</p>;
  if (loading) return <p className="muted">Loading…</p>;
  if (error) return <p className="error">{error}</p>;
  if (!report) return <p className="error">No report for this video.</p>;

  const backToReport = (
    <Link to={`/reports/${videoId}/${engine}`}>← back to the report</Link>
  );

  if (transcriptError) {
    return (
      <section className="watch">
        {backToReport}
        <p className="error">{transcriptError}</p>
      </section>
    );
  }

  if (transcript && !offered) {
    /**
     * Said rather than redirected. Somebody who followed a link here deserves to know which
     * of the two conditions is missing, and both are facts about the video rather than
     * faults.
     */
    const sameLanguage = !transcript.language
      ? false
      : (transcript.language.split(/[-_]/)[0] ?? '').toLowerCase() ===
        viewerLanguage.split(/[-_]/)[0]?.toLowerCase();
    return (
      <section className="watch">
        {backToReport}
        <h1>{report.titleTranslated || report.title}</h1>
        <p className="muted">
          {sameLanguage
            ? `This video is already in ${viewerLanguage}, so there are no subtitles to add.`
            : 'There is no stored translation for this transcript yet, so there is nothing to show as subtitles.'}
          {transcript.translation?.note ? ` ${transcript.translation.note}` : ''}
        </p>
      </section>
    );
  }

  const activeCue = activeIndex >= 0 ? cues[activeIndex] : undefined;
  const lines = activeCue ? linesFor(activeCue, mode) : null;
  const untranslatedCount = cues.filter((cue) => cue.translated === null).length;

  return (
    <section className="watch">
      <div className="watch-head">
        {backToReport}
        <h1>{report.titleTranslated || report.title}</h1>
        <div className="muted small">{report.channel}</div>
      </div>

      <div className="watch-layout">
        <div className="watch-stage" ref={stageRef}>
          <div className="watch-player">
            <div ref={holderRef} />
          </div>

          {/* Below the picture, never over it. */}
          <div className={`watch-band size-${size}`} aria-live="polite">
            {lines ? (
              <>
                <p className={lines.untranslated ? 'band-primary untranslated' : 'band-primary'}>
                  {lines.primary}
                </p>
                {lines.untranslated ? (
                  <p className="band-note">not translated — showing the original</p>
                ) : null}
                {lines.secondary ? <p className="band-secondary">{lines.secondary}</p> : null}
              </>
            ) : (
              <p className="band-primary band-idle">·</p>
            )}
          </div>

          <div className="watch-controls">
            {MODES.map((option) => (
              <button
                key={option.value}
                type="button"
                className={mode === option.value ? 'chip on' : 'chip'}
                aria-pressed={mode === option.value}
                onClick={() => {
                  setMode(option.value);
                  remember(MODE_KEY, option.value);
                }}
              >
                {option.label}
              </button>
            ))}
            <span className="spacer" />
            <button
              type="button"
              className="chip"
              onClick={() => {
                const next = SIZES[(SIZES.indexOf(size) + 1) % SIZES.length]!;
                setSize(next);
                remember(SIZE_KEY, next);
              }}
            >
              text: {size}
            </button>
            <button type="button" className="chip" onClick={toggleFullscreen}>
              fullscreen
            </button>
          </div>
        </div>

        <ol
          className="watch-transcript"
          ref={listRef}
          onScroll={() => {
            scrolledAt.current = Date.now();
          }}
        >
          {cues.map((cue) => {
            const cueLines = linesFor(cue, mode);
            return (
              <li key={cue.index} data-cue={cue.index}>
                <button
                  type="button"
                  className={cue.index === activeIndex ? 'cue on' : 'cue'}
                  onClick={() => seek(cue)}
                >
                  <span className="cue-time">{formatClock(cue.startSeconds)}</span>
                  <span className={cueLines.untranslated ? 'cue-text untranslated' : 'cue-text'}>
                    {cueLines.primary}
                  </span>
                  {cueLines.secondary ? (
                    <span className="cue-text secondary">{cueLines.secondary}</span>
                  ) : null}
                </button>
              </li>
            );
          })}
        </ol>
      </div>

      {playerError ? <p className="error">{playerError}</p> : null}
      {transcript?.translation?.note ? (
        <p className="muted small">{transcript.translation.note}</p>
      ) : null}
      {untranslatedCount ? (
        <p className="muted small">
          {untranslatedCount} of {cues.length} lines have no translation and show the original.
        </p>
      ) : null}
    </section>
  );
}

function formatClock(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  if (minutes < 60) return `${minutes}:${String(rest).padStart(2, '0')}`;
  return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${String(rest).padStart(2, '0')}`;
}
