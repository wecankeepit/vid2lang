import { initializeApp, type FirebaseApp, type FirebaseOptions } from 'firebase/app';
import {
  initializeAppCheck,
  ReCaptchaEnterpriseProvider,
  type AppCheck,
} from 'firebase/app-check';
import { getAuth, connectAuthEmulator, type Auth } from 'firebase/auth';
import { getFirestore, connectFirestoreEmulator, type Firestore } from 'firebase/firestore';
import { getStorage, connectStorageEmulator, type FirebaseStorage } from 'firebase/storage';
import { getFunctions, connectFunctionsEmulator, type Functions } from 'firebase/functions';

const REGION = 'us-central1';

const env = import.meta.env;

const options: FirebaseOptions = {
  apiKey: env.VITE_FIREBASE_API_KEY,
  authDomain: env.VITE_FIREBASE_AUTH_DOMAIN,
  projectId: env.VITE_FIREBASE_PROJECT_ID,
  storageBucket: env.VITE_FIREBASE_STORAGE_BUCKET,
  messagingSenderId: env.VITE_FIREBASE_MESSAGING_SENDER_ID,
  appId: env.VITE_FIREBASE_APP_ID,
};

const useEmulators = env.VITE_USE_EMULATORS === 'true';

/**
 * No Firebase project exists yet, so the app has to come up without one and say so rather
 * than throw on the first import. Everything below is null until a config is present; the
 * UI reads `configError` and renders a setup notice instead of the sign-in button.
 */
export const configError: string | null = missingConfig();

function missingConfig(): string | null {
  // The emulator suite only needs a project id — it mints its own credentials.
  const required = useEmulators
    ? (['VITE_FIREBASE_PROJECT_ID'] as const)
    : ([
        'VITE_FIREBASE_API_KEY',
        'VITE_FIREBASE_AUTH_DOMAIN',
        'VITE_FIREBASE_PROJECT_ID',
        'VITE_FIREBASE_APP_ID',
      ] as const);
  const missing = required.filter((key) => !env[key]);
  if (!missing.length) return null;
  return `Firebase is not configured. Missing: ${missing.join(', ')}. Copy apps/web/.env.example to .env.local.`;
}

let appInstance: FirebaseApp | null = null;
let appCheckInstance: AppCheck | null = null;

if (!configError) {
  appInstance = initializeApp(options);

  if (env.VITE_APPCHECK_DEBUG_TOKEN) {
    // The debug token is read off `self` by the App Check SDK before it initializes.
    (self as unknown as Record<string, unknown>).FIREBASE_APPCHECK_DEBUG_TOKEN =
      env.VITE_APPCHECK_DEBUG_TOKEN === 'true' ? true : env.VITE_APPCHECK_DEBUG_TOKEN;
  }
  if (env.VITE_RECAPTCHA_SITE_KEY) {
    appCheckInstance = initializeAppCheck(appInstance, {
      provider: new ReCaptchaEnterpriseProvider(env.VITE_RECAPTCHA_SITE_KEY),
      isTokenAutoRefreshEnabled: true,
    });
  }
}

export const app = appInstance;
export const appCheck = appCheckInstance;

export const auth: Auth | null = app ? getAuth(app) : null;
export const db: Firestore | null = app ? getFirestore(app) : null;
export const storage: FirebaseStorage | null = app ? getStorage(app) : null;

/**
 * Fail faster than the SDK's two-minute default.
 *
 * `getBytes` retries internally, and on a failure it cannot recover from — a missing bucket
 * CORS configuration, say — it retries for the full window before rejecting. The page has
 * always handled the rejection; the problem was that for two minutes there was nothing to
 * handle, so a broken read and a slow one looked identical and the page just span. A report
 * is a few hundred kilobytes and reads in about a second; twenty is already pathological.
 */
if (storage) storage.maxOperationRetryTime = 20_000;
export const functions: Functions | null = app ? getFunctions(app, REGION) : null;

if (useEmulators && app) {
  // Reach the emulators on the same hostname the app is served from. They bind 127.0.0.1,
  // which `localhost` resolves to, and matching hosts matters: a redirect sign-in against a
  // different host is a cross-site context, so the browser partitions the storage the auth
  // handler writes its credential into and the round trip silently comes back signed out.
  const host = window.location.hostname || '127.0.0.1';

  // Guarded so Vite's HMR does not re-connect an already-connected emulator and throw.
  const flag = '__vid2lang_emulators_connected__';
  const w = window as unknown as Record<string, unknown>;
  if (!w[flag]) {
    w[flag] = true;
    /**
     * The same offset `scripts/emulators.sh` applies, so a preview follows the suite it is
     * meant to be looking at.
     *
     * Two agents share this machine, and the fix for colliding on one set of ports is a
     * second set. Hard-coding them here would have made that fix a trap: the emulators would
     * move, the browser would keep asking 8080, and the page would render an empty archive
     * that looks exactly like an archive with nothing in it.
     */
    const offset = Number(env.VITE_EMULATOR_PORT_OFFSET ?? 0) || 0;
    if (auth) {
      connectAuthEmulator(auth, `http://${host}:${9099 + offset}`, { disableWarnings: true });
    }
    if (db) connectFirestoreEmulator(db, host, 8080 + offset);
    if (storage) connectStorageEmulator(storage, host, 9199 + offset);
    if (functions) connectFunctionsEmulator(functions, host, 5001 + offset);
  }
}
