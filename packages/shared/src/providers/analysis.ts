import type { AnalysisResult } from '../types/analysis.js';
import type { Engine, ArmVariant } from '../types/report.js';

/**
 * The one interface both arms implement. Renderer, storage, and viewer never learn which
 * engine ran — the engine is recorded in front matter and nothing branches on it. This is
 * what keeps a second arm cheap rather than double work.
 */
export interface AnalysisProvider {
  readonly engine: Engine;
  readonly model: string;
  readonly armVariant: ArmVariant;

  /** Longest single pass this engine accepts; anything longer is chunked by the caller. */
  readonly maxDurationSeconds: number;

  analyze(ref: VideoRef, options?: AnalyzeOptions): Promise<AnalysisRun>;

  /** Dollars for a video of this length, shown per arm before a job is submitted. */
  estimateCostUsd(durationSeconds: number): number;
}

/**
 * How the video reaches the engine. Arm A takes the public URL and downloads nothing; Arm B
 * takes a file the local worker fetched with yt-dlp.
 */
export type VideoRef =
  | { kind: 'youtube_url'; url: string; videoId: string }
  | { kind: 'file'; path: string; videoId: string; mimeType: string };

export interface AnalyzeOptions {
  /** Clip window for one chunk of a long video, in seconds from the start of the video. */
  startOffsetSeconds?: number;
  endOffsetSeconds?: number;
  /** Added to every timestamp the engine returns, so chunked output lands on absolute time. */
  chunkOffsetSeconds?: number;
  signal?: AbortSignal;
}

export interface AnalysisRun {
  result: AnalysisResult;
  usage: {
    inputTokens?: number;
    outputTokens?: number;
    analyzedMinutes?: number;
    estimatedCostUsd?: number;
  };
  warnings: string[];
}
