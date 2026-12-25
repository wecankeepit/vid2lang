/**
 * The YouTube IFrame Player API, loaded once per page.
 *
 * A module-level promise rather than a hook, because the API loads itself by appending a
 * script that calls a **global** `onYouTubeIframeAPIReady`. Two components each installing
 * that global would have the second overwrite the first, and the first would wait forever.
 */

interface YT {
  Player: new (element: HTMLElement, options: unknown) => YouTubePlayer;
  PlayerState: { PLAYING: number; PAUSED: number; ENDED: number; BUFFERING: number };
}

export interface YouTubePlayer {
  getCurrentTime(): number;
  getPlayerState(): number;
  seekTo(seconds: number, allowSeekAhead: boolean): void;
  playVideo(): void;
  pauseVideo(): void;
  destroy(): void;
}

declare global {
  interface Window {
    YT?: YT;
    onYouTubeIframeAPIReady?: () => void;
  }
}

const SCRIPT_SRC = 'https://www.youtube.com/iframe_api';
let loading: Promise<YT> | null = null;

export function loadYouTubeApi(): Promise<YT> {
  if (window.YT?.Player) return Promise.resolve(window.YT);
  if (loading) return loading;
  loading = new Promise<YT>((resolve, reject) => {
    // Chained rather than replaced: the API calls whatever is on the global when it is ready,
    // and something else on the page may already have installed one.
    const previous = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = () => {
      previous?.();
      if (window.YT?.Player) resolve(window.YT);
      else reject(new Error('the YouTube player API loaded without a Player'));
    };
    if (!document.querySelector(`script[src="${SCRIPT_SRC}"]`)) {
      const script = document.createElement('script');
      script.src = SCRIPT_SRC;
      script.async = true;
      script.onerror = () => reject(new Error('the YouTube player API could not be loaded'));
      document.head.append(script);
    }
  });
  return loading;
}

/** Reset for tests; the promise is module state and would otherwise leak between them. */
export function resetYouTubeApiForTests(): void {
  loading = null;
}
