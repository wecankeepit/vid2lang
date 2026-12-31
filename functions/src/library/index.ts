import { HttpsError, onCall } from 'firebase-functions/v2/https';
import { onDocumentCreated } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { LIBRARIES, LIBRARY_KEY_NAMES, LIBRARY_RUNS, LIBRARY_WINDOWS, scrubKeys } from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { classify } from '../lib/gemini.js';
import { CALLABLE_OPTIONS, REGION } from '../lib/options.js';
import { storageWriter } from '../lib/storage.js';
import { callerOf, libraryRef } from './access.js';
import {
  createJobFor,
  deleteReportsFor,
  expandFor,
  rerunFor,
  searchFor,
  shareFor,
  startUploadFor,
  type CreateLibraryJob,
} from './jobs.js';
import { keyNameFrom, removeKey, saveKey } from './keys.js';
import { runLibrary, runWindow } from './run.js';
import { shapeFor } from './shape.js';

/**
 * The product for a person who brings their own keys (docs/OWN-LIBRARY.md).
 *
 * **These functions bind no secret**, so the site's Gemini, YouTube, Filmot and bloomwinnow keys
 * are not in their environment at all: a mistake here can fail, and cannot spend them.
 */

async function setLanguage(uid: string, raw: unknown): Promise<void> {
  const language = typeof raw === 'string' ? raw.trim() : '';
  if (!/^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$/.test(language)) {
    throw new HttpsError('invalid-argument', 'Unknown language.');
  }
  await libraryRef(uid).set({ uid, language }, { merge: true });
}

/** Everything this lane holds about a person: reports, files, share links and keys. */
export async function deleteEverything(uid: string): Promise<void> {
  for (const name of LIBRARY_KEY_NAMES) await removeKey(uid, name);
  const shares = await db.collection('reportShares').where('uid', '==', uid).get();
  await Promise.all(
    shares.docs.filter((d) => d.get('library') === true).map((d) => d.ref.delete()),
  );
  // Documents before files: a run in flight looks for its document before it writes a file.
  await db.recursiveDelete(libraryRef(uid));
  await storageWriter().deleteLibrary(uid);
}

// Whatever a browser sent: every handler checks each field it reads.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Data = Record<string, any> | null | undefined;

export async function handleLibrary(uid: string, sent: Data, origin?: string): Promise<unknown> {
  const data = sent ?? {};
  switch (data.action) {
    case 'saveKey':
      await saveKey(uid, keyNameFrom(data.name), data.key);
      return { ok: true };
    case 'removeKey':
      await removeKey(uid, keyNameFrom(data.name));
      return { ok: true };
    case 'setLanguage':
      await setLanguage(uid, data.language);
      return { ok: true };
    case 'expand':
      return expandFor(uid, data);
    case 'search':
      return searchFor(uid, data);
    case 'startUpload':
      return startUploadFor(uid, data, origin);
    case 'createJob':
      return createJobFor(uid, data as CreateLibraryJob);
    case 'rerun':
      return rerunFor(uid, data);
    case 'shape':
      return shapeFor(uid, data);
    case 'deleteReports':
      return deleteReportsFor(uid, data);
    case 'share':
      return shareFor(uid, data);
    case 'deleteEverything':
      await deleteEverything(uid);
      return { ok: true };
    default:
      throw new HttpsError('invalid-argument', 'Unknown action.');
  }
}

export const library = onCall<Data, Promise<unknown>>(
  { ...CALLABLE_OPTIONS, timeoutSeconds: 120, maxInstances: 3 },
  async (request) => {
    const uid = callerOf(request);
    try {
      return await handleLibrary(uid, request.data, request.rawRequest?.headers.origin);
    } catch (error) {
      if (error instanceof HttpsError) {
        throw new HttpsError(error.code, scrubKeys(error.message, [String(request.data?.key ?? '')]));
      }
      const why = classify(error);
      const message = scrubKeys(why.message, [String(request.data?.key ?? '')]).slice(0, 300);
      logger.error('library call failed', { action: request.data?.action, message });
      throw why.kind === 'transport'
        ? new HttpsError('unavailable', message)
        : new HttpsError('internal', 'Something went wrong here. Try again.');
    }
  },
);

/**
 * A third of a processor: these wait for Google's answer and do little else, and the waiting is
 * what the site pays for. `retry: false` because a second try would bill the visitor's key twice.
 */
const WORK = {
  region: REGION,
  timeoutSeconds: 540,
  memory: '512MiB',
  cpu: 'gcf_gen1',
  concurrency: 1,
  maxInstances: 20,
  retry: false,
} as const;

export const onLibraryRun = onDocumentCreated(
  { ...WORK, document: `${LIBRARIES}/{uid}/${LIBRARY_RUNS}/{runId}` },
  (event) => runLibrary(event.params.uid, event.params.runId),
);

export const onLibraryWindow = onDocumentCreated(
  { ...WORK, document: `${LIBRARIES}/{uid}/${LIBRARY_WINDOWS}/{windowId}` },
  (event) => runWindow(event.params.uid, event.params.windowId),
);
