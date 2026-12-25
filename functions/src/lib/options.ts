import { setGlobalOptions } from 'firebase-functions/v2';

/**
 * us-central1 keeps Functions in the same region as Firestore and Storage, so the report
 * write path never pays cross-region egress. App Check is enforced everywhere: it becomes
 * mandatory for AI Logic on 2026-11-02 and there is no reason to exempt the callables.
 */
export const REGION = 'us-central1';

export function applyGlobalOptions(): void {
  setGlobalOptions({
    region: REGION,
    maxInstances: 10,
    memory: '512MiB',
  });
}

/**
 * True only inside the Functions emulator, which sets this itself. Nothing else reads it,
 * and it is never set on deployed instances.
 */
const IS_EMULATOR = process.env.FUNCTIONS_EMULATOR === 'true';

/**
 * Shared callable options. Every callable is allowlist-gated and, in production, App Check
 * enforced.
 *
 * App Check is relaxed in the emulator and nowhere else. There is no App Check provider
 * locally — the emulator reports `{"app":"MISSING"}` for every request — so enforcing it
 * makes every local call fail `UNAUTHENTICATED` before it reaches the handler, including
 * the tests. The allowlist check in `requireAllowlisted` still runs either way, so a local
 * caller is not unauthenticated, only un-attested.
 */
export const CALLABLE_OPTIONS = {
  region: REGION,
  enforceAppCheck: !IS_EMULATOR,
  /**
   * Callables are always cross-origin: the app is served from Hosting and the functions
   * answer on cloudfunctions.net. `cors: false` fails the preflight and every call dies as
   * an opaque `internal` error in the browser, so the deployed origins are named explicitly
   * — an allowlist rather than `true`, since these endpoints spend money.
   */
  cors: IS_EMULATOR
    ? [/^http:\/\/localhost:\d+$/, /^http:\/\/127\.0\.0\.1:\d+$/]
    : ['https://your-project-id.web.app', 'https://your-project-id.firebaseapp.com'],
} as const;
