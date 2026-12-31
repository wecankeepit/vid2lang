import { mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join, resolve, sep } from 'node:path';
import { logger } from 'firebase-functions';
import {
  LIBRARIES,
  analysisStoragePath,
  eyesStoragePath,
  StoredAnalysisResult,
  StoredEyesResult,
  reportPaths,
  transcriptStoragePath,
  Transcript,
  type ReportKind,
  type StorageWriter,
  type WriteReportInput,
  type WrittenReport,
} from '@vid2lang/shared';
import { storage } from './firebase.js';

/**
 * Two writers, one layout.
 *
 * Which one is used is decided by `VID2LANG_STORAGE`, defaulting to local, because the
 * project's default Cloud Storage bucket does not exist until it is on the Blaze plan.
 * Switching later is a configuration change and nothing else — the paths are produced by
 * `reportPaths` in the shared package, so neither implementation can invent its own.
 */

export class CloudStorageWriter implements StorageWriter {
  readonly kind = 'cloud' as const;

  constructor(private readonly bucketName?: string) {}

  private bucket() {
    return this.bucketName ? storage().bucket(this.bucketName) : storage().bucket();
  }

  async writeReport(input: WriteReportInput): Promise<WrittenReport> {
    const { path, latestPath } = reportPaths(input.videoId, input.engine, input.runId);
    const body = Buffer.from(input.markdown, 'utf8');
    const options = { contentType: 'text/markdown; charset=utf-8' };

    const bucket = this.bucket();
    await bucket.file(path).save(body, options);
    // The alias is a copy rather than a pointer: Cloud Storage has no symlinks, and a
    // re-run must leave the previous report readable at its own path.
    await bucket.file(latestPath).save(body, options);

    return { path, latestPath, bytes: body.byteLength };
  }

  async writeObject(path: string, body: string, contentType: string): Promise<void> {
    await this.bucket().file(path).save(Buffer.from(body, 'utf8'), { contentType });
  }

  async deleteLibrary(uid: string): Promise<void> {
    await this.bucket().deleteFiles({ prefix: libraryPrefix(uid) });
  }

  async readReport(path: string): Promise<string | null> {
    const file = this.bucket().file(path);
    const [exists] = await file.exists();
    if (!exists) return null;
    const [contents] = await file.download();
    return contents.toString('utf8');
  }

  async deleteReport(...paths: (string | null | undefined)[]): Promise<number> {
    let removed = 0;
    for (const path of paths) {
      if (!path) continue;
      // `ignoreNotFound` rather than a prior existence check: the PDF may never have been
      // made, and a race with the twin being written should not turn tidying into an error.
      const [response] = await this.bucket()
        .file(path)
        .delete({ ignoreNotFound: true })
        .catch(() => [null] as const);
      if (response !== null) removed += 1;
    }
    return removed;
  }

  async writeTranscript(videoId: string, transcript: Transcript): Promise<string> {
    const path = transcriptStoragePath(videoId);
    await this.bucket()
      .file(path)
      .save(Buffer.from(JSON.stringify(transcript), 'utf8'), { contentType: 'application/json' });
    return path;
  }

  async readTranscript(videoId: string): Promise<Transcript | null> {
    const raw = await this.readReport(transcriptStoragePath(videoId));
    return raw === null ? null : parseTranscript(raw, videoId);
  }

  async writeAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
    analysis: StoredAnalysisResult,
  ): Promise<string> {
    const path = analysisStoragePath(videoId, engine, runId);
    await this.bucket()
      .file(path)
      .save(Buffer.from(JSON.stringify(analysis), 'utf8'), { contentType: 'application/json' });
    return path;
  }

  async writeEyes(
    videoId: string,
    kind: ReportKind,
    runId: string,
    eyes: StoredEyesResult,
  ): Promise<string> {
    const path = eyesStoragePath(videoId, kind, runId);
    await this.bucket()
      .file(path)
      .save(Buffer.from(JSON.stringify(eyes), 'utf8'), { contentType: 'application/json' });
    return path;
  }

  async readAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
  ): Promise<StoredAnalysisResult | null> {
    const raw = await this.readReport(analysisStoragePath(videoId, engine, runId));
    return raw === null ? null : parseAnalysis(raw, videoId);
  }

  async readEyes(
    videoId: string,
    kind: ReportKind,
    runId: string,
  ): Promise<StoredEyesResult | null> {
    const raw = await this.readReport(eyesStoragePath(videoId, kind, runId));
    if (raw === null) return null;
    // Tolerant, like every read of stored data: a shot list written before the schema
    // changed must stay readable rather than making a re-render impossible.
    const parsed = StoredEyesResult.safeParse(JSON.parse(raw));
    return parsed.success ? parsed.data : null;
  }
}

/** The one prefix `deleteLibrary` may empty. A uid with a slash in it would reach another's. */
function libraryPrefix(uid: string): string {
  if (!/^[\w-]{1,128}$/.test(uid)) throw new Error('refusing to delete: not a uid');
  return `${LIBRARIES}/${uid}/`;
}

export class LocalStorageWriter implements StorageWriter {
  readonly kind = 'local' as const;
  readonly root: string;

  constructor(root: string = defaultLocalRoot()) {
    this.root = resolve(root);
  }

  /**
   * Resolve a storage-style path under the local root, refusing anything that would escape
   * it. Paths are built by `reportPaths` from ids we control, so this is belt and braces —
   * but a report path derived from a video id is one string concatenation away from being
   * attacker-influenced, and the check costs nothing.
   */
  private localPath(storagePath: string): string {
    const full = resolve(this.root, storagePath);
    if (full !== this.root && !full.startsWith(this.root + sep)) {
      throw new Error(`refusing to write outside ${this.root}: ${storagePath}`);
    }
    return full;
  }

  async writeReport(input: WriteReportInput): Promise<WrittenReport> {
    const { path, latestPath } = reportPaths(input.videoId, input.engine, input.runId);
    const body = Buffer.from(input.markdown, 'utf8');

    for (const target of [path, latestPath]) {
      const full = this.localPath(target);
      await mkdir(dirname(full), { recursive: true });
      await writeFile(full, body);
    }
    logger.debug('wrote report to disk', { root: this.root, path });

    return { path, latestPath, bytes: body.byteLength };
  }

  async writeObject(path: string, body: string): Promise<void> {
    const full = this.localPath(path);
    await mkdir(dirname(full), { recursive: true });
    await writeFile(full, body, 'utf8');
  }

  async deleteLibrary(uid: string): Promise<void> {
    await rm(this.localPath(libraryPrefix(uid)), { recursive: true, force: true });
  }

  async readReport(path: string): Promise<string | null> {
    try {
      return await readFile(this.localPath(path), 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
      throw error;
    }
  }

  async deleteReport(...paths: (string | null | undefined)[]): Promise<number> {
    let removed = 0;
    for (const path of paths) {
      if (!path) continue;
      try {
        await rm(this.localPath(path));
        removed += 1;
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
      }
    }
    return removed;
  }

  async writeTranscript(videoId: string, transcript: Transcript): Promise<string> {
    const path = transcriptStoragePath(videoId);
    const full = this.localPath(path);
    await mkdir(dirname(full), { recursive: true });
    await writeFile(full, JSON.stringify(transcript, null, 2), 'utf8');
    return path;
  }

  async readTranscript(videoId: string): Promise<Transcript | null> {
    const raw = await this.readReport(transcriptStoragePath(videoId));
    return raw === null ? null : parseTranscript(raw, videoId);
  }

  async writeAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
    analysis: StoredAnalysisResult,
  ): Promise<string> {
    const path = analysisStoragePath(videoId, engine, runId);
    const full = this.localPath(path);
    await mkdir(dirname(full), { recursive: true });
    await writeFile(full, JSON.stringify(analysis, null, 2), 'utf8');
    return path;
  }

  async writeEyes(
    videoId: string,
    kind: ReportKind,
    runId: string,
    eyes: StoredEyesResult,
  ): Promise<string> {
    const path = eyesStoragePath(videoId, kind, runId);
    const full = this.localPath(path);
    await mkdir(dirname(full), { recursive: true });
    await writeFile(full, JSON.stringify(eyes, null, 2), 'utf8');
    return path;
  }

  async readAnalysis(
    videoId: string,
    engine: ReportKind,
    runId: string,
  ): Promise<StoredAnalysisResult | null> {
    const raw = await this.readReport(analysisStoragePath(videoId, engine, runId));
    return raw === null ? null : parseAnalysis(raw, videoId);
  }

  async readEyes(
    videoId: string,
    kind: ReportKind,
    runId: string,
  ): Promise<StoredEyesResult | null> {
    const raw = await this.readReport(eyesStoragePath(videoId, kind, runId));
    if (raw === null) return null;
    // Tolerant, like every read of stored data: a shot list written before the schema
    // changed must stay readable rather than making a re-render impossible.
    const parsed = StoredEyesResult.safeParse(JSON.parse(raw));
    return parsed.success ? parsed.data : null;
  }
}

/**
 * Validate on the way in. A transcript on disk was written by the Python worker, so it is
 * the one artifact here that crosses a language boundary — the schema is the only thing
 * holding the two sides together, so it gets checked rather than trusted.
 */
function parseTranscript(raw: string, videoId: string): Transcript | null {
  const parsed = Transcript.safeParse(JSON.parse(raw));
  if (!parsed.success) {
    logger.error('stored transcript does not match the schema', {
      videoId,
      issues: parsed.error.issues.slice(0, 5),
    });
    lastParseFailure.set(videoId, describeIssues(parsed.error.issues));
    return null;
  }
  lastParseFailure.delete(videoId);
  return parsed.data;
}

/**
 * Why the last parse of a video's transcript failed, so a caller can store the reason.
 *
 * A side channel, and a deliberate one: `readTranscript` returns `Transcript | null` at four
 * call sites and widening all of them to carry an error would be a larger change than the
 * problem. What made the 2026-10-14 outage invisible was not the shape of this function — it
 * was that **the only record was a log line**. Nineteen ERRORs went into Cloud Logging and
 * nobody saw one, because nothing a person opens had changed.
 *
 * Keyed by video and cleared on a successful parse, so a stale reason cannot outlive the
 * fault it describes.
 */
const lastParseFailure = new Map<string, string>();

/** The reason, if the last read of this video's transcript failed to parse. */
export function transcriptParseFailure(videoId: string): string | null {
  return lastParseFailure.get(videoId) ?? null;
}

function describeIssues(issues: { path: (string | number | symbol)[]; message: string }[]): string {
  // The path is the useful half: `validation.checks.1.name` names the field, which is what
  // turns "does not match the schema" into something actionable.
  return issues
    .slice(0, 3)
    .map((issue) => `${issue.path.map(String).join('.') || '(root)'}: ${issue.message}`)
    .join('; ')
    .slice(0, 500);
}

/**
 * `~/vid2lang/storage` rather than `~/vid2lang/reports`: paths already begin with `reports/`
 * because they are bucket paths, and rooting them in a directory of the same name produces
 * `~/vid2lang/reports/reports/...`. `~/vid2lang/reports` is also spoken for — that is where
 * the worker keeps its human-browsable mirror, laid out by channel rather than by id.
 */
function defaultLocalRoot(): string {
  return process.env.VID2LANG_REPORT_ROOT ?? join(homedir(), 'vid2lang', 'storage');
}

/**
 * The default Storage bucket. New projects get `<project>.firebasestorage.app`; the admin
 * SDK still guesses the older `<project>.appspot.com` in some paths, so it is named rather
 * than inferred.
 */
const DEFAULT_BUCKET = 'your-project-id.firebasestorage.app';

/**
 * The writer this deployment uses.
 *
 * Deployed, it is the bucket; under the emulator, the local filesystem. Deriving that from
 * `FUNCTIONS_EMULATOR` rather than requiring an environment variable is deliberate: a
 * deployed function that quietly fell back to local storage would write every report to a
 * container filesystem that is discarded when the instance scales down, and nothing would
 * look wrong until someone went looking for a report. `VID2LANG_STORAGE` overrides in either
 * direction for anyone who wants the other one.
 */
export function storageWriter(): StorageWriter {
  const override = process.env.VID2LANG_STORAGE;
  const useCloud = override ? override === 'cloud' : process.env.FUNCTIONS_EMULATOR !== 'true';
  return useCloud
    ? new CloudStorageWriter(process.env.VID2LANG_BUCKET ?? DEFAULT_BUCKET)
    : new LocalStorageWriter();
}

/** Same reasoning as `parseTranscript`: stored JSON is checked, not trusted. */
function parseAnalysis(raw: string, videoId: string): StoredAnalysisResult | null {
  // Read with the tolerant schema, not the strict one. See StoredAnalysisResult: the strict
  // shot_types vocabulary is what we ask engines for, and applying it on the way back in
  // would make every analysis written before it existed unreadable.
  const parsed = StoredAnalysisResult.safeParse(JSON.parse(raw));
  if (!parsed.success) {
    logger.error('stored analysis does not match the schema', {
      videoId,
      issues: parsed.error.issues.slice(0, 5),
    });
    return null;
  }
  return parsed.data;
}
