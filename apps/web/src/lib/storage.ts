import { getBytes, ref } from 'firebase/storage';
import {
  StoredAnalysisResult,
  StoredEyesResult,
  Transcript,
  analysisStoragePath,
  eyesStoragePath,
  transcriptStoragePath,
} from '@vid2lang/shared';
import type { ReportKind } from '@vid2lang/shared';
import { storage } from './firebase.js';
import { shelfPath } from './library.js';

/**
 * Reading artifacts out of Cloud Storage.
 *
 * `getBytes` rather than a download URL: the security rules already gate this on the
 * allowlist, and a download URL is a bearer token that would outlive the session and travel
 * anywhere it was pasted.
 */

/**
 * Longest a read may take before the page says so.
 *
 * Belt as well as braces: `maxOperationRetryTime` bounds the SDK's own retrying, but a
 * request that neither resolves nor rejects — a proxy holding the connection open, say —
 * would still hang forever, and "spins with no message" is the failure mode this is here to
 * make impossible. A 265 KB report reads in about a second in production.
 */
const READ_TIMEOUT_MS = 25_000;

async function withTimeout<T>(work: Promise<T>, what: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const expiry = new Promise<never>((_, reject) => {
    timer = setTimeout(
      () =>
        reject(
          new Error(
            `${what} did not arrive within ${READ_TIMEOUT_MS / 1000} seconds. ` +
              'The file is in Cloud Storage but the browser could not read it — usually the ' +
              "bucket's CORS configuration or the Storage rules.",
          ),
        ),
      READ_TIMEOUT_MS,
    );
  });
  try {
    return await Promise.race([work, expiry]);
  } finally {
    clearTimeout(timer!);
  }
}

async function readText(path: string): Promise<string | null> {
  if (!storage) throw new Error('Firebase is not configured.');
  try {
    const bytes = await withTimeout(getBytes(ref(storage, path)), path);
    return new TextDecoder().decode(bytes);
  } catch (error) {
    if ((error as { code?: string }).code === 'storage/object-not-found') return null;
    throw error;
  }
}

export async function readReport(path: string): Promise<string | null> {
  return readText(path);
}

/**
 * An object read as bytes rather than decoded.
 *
 * The PDF twin goes through here instead of `readText`: running a PDF through `TextDecoder`
 * would not fail, it would produce mojibake that zips and downloads and opens as a corrupt
 * document — a failure the reader discovers in their PDF viewer rather than in this app.
 */
export async function readBytes(path: string): Promise<Uint8Array<ArrayBuffer> | null> {
  if (!storage) throw new Error('Firebase is not configured.');
  try {
    // The generic is spelled out because the default `Uint8Array<ArrayBufferLike>` also
    // admits a SharedArrayBuffer, which `Blob` will not take — and the only symptom would
    // be a type error at the call site far away from here.
    return new Uint8Array(await withTimeout(getBytes(ref(storage, path)), path));
  } catch (error) {
    if ((error as { code?: string }).code === 'storage/object-not-found') return null;
    throw error;
  }
}

export async function readAnalysis(
  videoId: string,
  engine: ReportKind,
  runId: string,
): Promise<StoredAnalysisResult | null> {
  const raw = await readText(shelfPath(analysisStoragePath(videoId, engine, runId)));
  if (raw === null) return null;
  // Read with the tolerant schema, like every other reader. The strict one is the contract
  // an engine is prompted against; applying it here made the compare view throw for every
  // pair stored before `shot_types` became a closed vocabulary — which was all of them.
  const parsed = StoredAnalysisResult.safeParse(JSON.parse(raw));
  // A stored analysis this reader genuinely cannot understand is still worth surfacing
  // rather than showing as a blank column.
  if (!parsed.success) throw new Error(`Stored ${engine} analysis no longer matches the schema.`);
  return parsed.data;
}

export async function readTranscript(videoId: string): Promise<Transcript | null> {
  const raw = await readText(shelfPath(transcriptStoragePath(videoId)));
  if (raw === null) return null;
  const parsed = Transcript.safeParse(JSON.parse(raw));
  return parsed.success ? parsed.data : null;
}

/** The eyes transcript, beside the analysis it was cut against. */
export async function readEyes(
  videoId: string,
  kind: ReportKind,
  runId: string,
): Promise<StoredEyesResult | null> {
  const raw = await readText(shelfPath(eyesStoragePath(videoId, kind, runId)));
  if (raw === null) return null;
  const parsed = StoredEyesResult.safeParse(JSON.parse(raw));
  return parsed.success ? parsed.data : null;
}
