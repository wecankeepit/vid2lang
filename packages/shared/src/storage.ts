import type { Engine, ReportKind } from './types/report.js';
import type { Transcript } from './types/transcript.js';
import type { StoredAnalysisResult } from './types/analysis.js';
import type { StoredEyesResult } from './types/eyes.js';
import { latestReportStoragePath, reportStoragePath } from './types/firestore.js';

/**
 * Where a rendered report goes.
 *
 * Two implementations sit behind this: Cloud Storage, and the local filesystem under
 * `~/vid2lang/reports`. The local one exists because the default bucket does not exist until
 * the project is on Blaze — but it is not throwaway scaffolding, because the worker mirrors
 * reports to disk anyway so the corpus stays greppable offline.
 *
 * The layout is identical either way, which is the point: switching is configuration, not a
 * migration.
 */
export interface StorageWriter {
  readonly kind: 'cloud' | 'local';

  /**
   * Write one report and update the `latest` alias for that video and engine. Returns the
   * canonical path, which is what goes on the run and report documents.
   */
  writeReport(input: WriteReportInput): Promise<WrittenReport>;

  /** Any object at any path. What a visitor's own library writes through, under its prefix. */
  writeObject(path: string, body: string, contentType: string): Promise<void>;

  /** Remove everything under a visitor's prefix. Refuses any path outside `libraries/{uid}/`. */
  deleteLibrary(uid: string): Promise<void>;

  /** Read a report back, for the viewer and the compare view. Null if it is not there. */
  readReport(path: string): Promise<string | null>;

  /**
   * Remove a report's rendered files. Missing objects are not an error.
   *
   * Takes the paths rather than deriving them, because the document that holds them is
   * usually being deleted in the same breath and a derived path is a guess about a layout
   * that has already changed once.
   */
  deleteReport(...paths: (string | null | undefined)[]): Promise<number>;

  /**
   * The primary transcript, written by the worker and read by whichever arm renders next.
   * Kept out of Firestore because a long video's segments run past the document size limit,
   * and out of the report because a re-render must not re-transcribe.
   */
  writeTranscript(videoId: string, transcript: Transcript): Promise<string>;
  readTranscript(videoId: string): Promise<Transcript | null>;

  /**
   * The raw analysis an engine returned, kept beside the rendered report.
   *
   * This is what makes the transcript upgrade cheap. When the worker replaces a
   * `gemini_nonverbatim` transcript with real captions, the report has to be produced again
   * — but the analysis has not changed, and re-running the engine to get the same sections
   * back would cost money for nothing.
   */
  writeAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
    analysis: StoredAnalysisResult,
  ): Promise<string>;
  /**
   * Reading returns the tolerant shape: stored analyses predate the shot_types vocabulary
   * and must stay readable. Writing still takes the strict one.
   */
  readAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
  ): Promise<StoredAnalysisResult | null>;

  /**
   * The eyes transcript, written by the worker beside the analysis it was cut against.
   *
   * Its own object rather than a field on the analysis: the two are produced by different
   * models with different lifetimes, and a re-render after a prompt change should be able to
   * replace one without rewriting the other.
   */
  readEyes(videoId: string, kind: ReportKind, runId: string): Promise<StoredEyesResult | null>;

  /**
   * Copy a shot list to another run.
   *
   * A transcript upgrade re-renders the report from the analysis and eyes it already has,
   * under a new run id. The pictures did not change, so re-running the eyes arm would buy
   * the same shots twice — but the new run must still own the file its report was built
   * from, or a reader that looks beside the run finds nothing.
   */
  writeEyes(
    videoId: string,
    kind: ReportKind,
    runId: string,
    eyes: StoredEyesResult,
  ): Promise<string>;
}

export interface WriteReportInput {
  videoId: string;
  /** The engine, or `free`. Widened with the paths, so a free report has a home. */
  engine: ReportKind;
  runId: string;
  markdown: string;
}

export interface WrittenReport {
  /** `reports/{videoId}/{engine}/{runId}.md` */
  path: string;
  /** `reports/{videoId}/{engine}/latest.md` */
  latestPath: string;
  bytes: number;
}

/** The paths a write produces. Shared so the two implementations cannot drift. */
export function reportPaths(videoId: string, engine: ReportKind, runId: string) {
  return {
    path: reportStoragePath(videoId, engine, runId),
    latestPath: latestReportStoragePath(videoId, engine),
  };
}

/** `transcripts/{videoId}.json` — one per video, shared by both arms. */
export function transcriptStoragePath(videoId: string): string {
  return `transcripts/${videoId}.json`;
}

/** `analyses/{videoId}/{engine}/{runId}.json` — the engine's raw output, kept for re-render. */
export function analysisStoragePath(videoId: string, engine: ReportKind, runId: string): string {
  return `analyses/${videoId}/${engine}/${runId}.json`;
}

/**
 * `analyses/{videoId}/{kind}/{runId}.eyes.json` — the shot list, beside the analysis.
 *
 * Suffixed rather than in its own tree so a run's artefacts stay together and a delete of
 * the analysis cannot orphan a shot list that outlives it in another prefix.
 */
export function eyesStoragePath(videoId: string, kind: ReportKind, runId: string): string {
  return `analyses/${videoId}/${kind}/${runId}.eyes.json`;
}
