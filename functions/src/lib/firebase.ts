import { getApps, initializeApp } from 'firebase-admin/app';
import { getFirestore } from 'firebase-admin/firestore';
import { getStorage, type Storage } from 'firebase-admin/storage';

/**
 * A test process may not hold a handle to the real project.
 *
 * `initializeApp()` with no arguments resolves the ambient project, which on this machine is
 * the live `vid2lang` — so importing this module from a test run outside the emulator hands
 * that test production Firestore and production Storage. That is not hypothetical: on
 * 2026-12-15 at 15:15:25Z, `npx tsx --test test/bloomwinnow.test.ts` run directly rather than
 * through `npm test` created `bloomwinnowAsks/2026-12-15` in production and incremented it
 * eight times, four hours before the key it was counting asks against existed. The counter
 * was harmless. The same import gives a test the reports, the runs and the allowlist.
 *
 * The signal is `NODE_TEST_CONTEXT`, which `node --test` sets in every test child process and
 * nothing else sets — not a deployed function, not a script, not the emulator itself. The
 * check is therefore "a test, without an emulator", not "not production": a guard that tried
 * to recognise production would have to be right about what production looks like, and would
 * fail open on the day it was wrong.
 *
 * `npm test` goes through `scripts/emulators.sh emulators:exec`, which sets
 * `FIRESTORE_EMULATOR_HOST` for the command it runs, so the supported path is unaffected.
 * There is deliberately no override: a test that genuinely wants the real project wants
 * something else.
 */
if (process.env.NODE_TEST_CONTEXT && !process.env.FIRESTORE_EMULATOR_HOST) {
  throw new Error(
    'refusing to hand a test process the real project: firebase.ts was imported with ' +
      'NODE_TEST_CONTEXT set and no FIRESTORE_EMULATOR_HOST. Run the suite with `npm test` ' +
      '(which goes through scripts/emulators.sh), not `tsx --test` directly.',
  );
}

/** One app per container; Functions reuses warm instances across invocations. */
if (!getApps().length) initializeApp();

export const db = getFirestore();

/**
 * Storage is resolved on demand rather than at module scope. The default bucket does not
 * exist until the project is on the Blaze plan, and `getStorage()` throws when it cannot
 * resolve one — at import time that kills every function in the codebase, including the
 * ones that never touch a file.
 */
let storageInstance: Storage | null = null;
export function storage(): Storage {
  storageInstance ??= getStorage();
  return storageInstance;
}
