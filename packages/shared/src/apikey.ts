/**
 * Per-user API keys, for the programmatic surface.
 *
 * The browser authenticates with Firebase Auth and App Check. Neither works for a script: an
 * App Check token comes from a real app in a real browser, which is exactly the control that
 * keeps a leaked ID token from draining the budget. A key is the server-to-server
 * counterpart — it names a user, so the allowlist, the spend caps and the batch caps all
 * apply unchanged, and nothing about what a caller may do depends on how they authenticated.
 *
 * A key is shown once, at creation, and stored only as a hash. That is not a formality: the
 * whole point of a revocable credential is that possession of the record is not possession
 * of the key.
 */

/** Distinctive enough to be greppable in a log or a config file, and to be searched for. */
export const API_KEY_PREFIX = 'v2l';

/** Bytes of randomness in the secret half. 256 bits, which is not the weak link here. */
export const API_KEY_SECRET_BYTES = 32;

/**
 * A key looks like `v2l_<keyId>_<secret>`.
 *
 * Three parts because they do three jobs. The prefix makes it recognisable — to a person
 * reading a config, and to a secret scanner. The key id is a *lookup*, so verification reads
 * one document rather than every key the user has. The secret is the part that is checked,
 * and the only part that is not stored.
 */
export interface ParsedApiKey {
  keyId: string;
  secret: string;
}

export function formatApiKey(keyId: string, secret: string): string {
  return `${API_KEY_PREFIX}_${keyId}_${secret}`;
}

export function parseApiKey(token: string | null | undefined): ParsedApiKey | null {
  const value = (token ?? '').trim();
  if (!value) return null;
  const parts = value.split('_');
  // Exactly three: a key id and a secret are both hex, so no part can contain a separator.
  if (parts.length !== 3) return null;
  const [prefix, keyId, secret] = parts;
  if (prefix !== API_KEY_PREFIX) return null;
  if (!keyId || !secret) return null;
  if (!/^[0-9a-f]+$/.test(keyId) || !/^[0-9a-f]+$/.test(secret)) return null;
  return { keyId, secret };
}

/**
 * What is shown in a list of keys.
 *
 * Enough to tell one key from another and to decide which to revoke, and nothing that helps
 * anyone use one. `displayPrefix` is the first few characters of the secret — the same thing
 * a person sees at the top of their terminal history, so they can match a key here to a key
 * they have.
 */
export interface ApiKeySummary {
  keyId: string;
  name: string;
  displayPrefix: string;
  createdAt: string;
  lastUsedAt: string | null;
  revokedAt: string | null;
  /**
   * What this key may do, or `null` for a key minted before scopes existed.
   *
   * **`null` and `[]` are not the same thing, and the difference is the whole migration.**
   * `null` means "never scoped", and such a key keeps the access it has always had, because
   * narrowing a key somebody is already using is a breaking change made silently. `[]` means
   * "scoped to nothing" — a key that can authenticate and do nothing at all. Treating an
   * empty array as "unrestricted" is the mistake that would hand every migrated key full
   * access while the code reads as though it had locked them down.
   */
  scopes: readonly ApiScope[] | null;
}

/**
 * What a key may do, named by the thing rather than by the route.
 *
 * Routes change; what a caller was trusted with does not. `captions:read` stays meaningful
 * if the caption route moves or gains a sibling, where `GET /videos/{id}/captions` would
 * have to be edited in two places and would quietly widen when the sibling shipped.
 *
 * Read and write are separate for captions because V-tour needs exactly one of them to be
 * narrow: it submits caption work and reads it back, and that is all it has ever done.
 */
export const API_SCOPES = [
  'jobs:write',
  'reports:read',
  'captions:read',
  'captions:write',
  'eyes:read',
  'eyes:write',
] as const;

export type ApiScope = (typeof API_SCOPES)[number];

/** One line each, for a key-management screen and for the published spec. */
export const API_SCOPE_DESCRIPTIONS: Readonly<Record<ApiScope, string>> = Object.freeze({
  'jobs:write': 'Create analysis jobs and start uploads. This spends money.',
  'reports:read': 'Read jobs, videos, reports and search.',
  'captions:read': 'Read captions for a video.',
  'captions:write': 'Submit captions for a video.',
  'eyes:read': 'Read a visual-description (eyes) request and its result.',
  'eyes:write':
    'Start a visual-description (eyes) request for a video range or a whole video. This can spend money, only when the request says allowPaid.',
});

export function isApiScope(value: unknown): value is ApiScope {
  return typeof value === 'string' && (API_SCOPES as readonly string[]).includes(value);
}

/**
 * Whether a caller holding `held` may use something requiring `needed`.
 *
 * `null` is the unscoped legacy key and may do anything. Everything else must name the scope:
 * there is no implicit widening, and in particular no "a write scope implies the matching
 * read" — that reads as common sense and would have given V-tour's submit-only key the
 * ability to read every caption on the service.
 */
export function allowsScope(held: readonly ApiScope[] | null, needed: ApiScope): boolean {
  if (held === null) return true;
  return held.includes(needed);
}

/** How much of the secret is safe to show. Enough to recognise, far too little to guess. */
export const API_KEY_DISPLAY_CHARS = 6;

export function displayPrefixOf(secret: string): string {
  return secret.slice(0, API_KEY_DISPLAY_CHARS);
}

/** How a key reads in a list: `v2l_…a1b2c3`, distinguishable without being usable. */
export function maskedApiKey(summary: Pick<ApiKeySummary, 'displayPrefix'>): string {
  return `${API_KEY_PREFIX}_…${summary.displayPrefix}`;
}

/**
 * Requests per minute, per key.
 *
 * Generous for a person driving a CLI and a hard stop for a loop that has got away from
 * someone. Deliberately not a spend limit — the monthly cap is already that, and is checked
 * where money is actually spent rather than where requests arrive.
 */
export const API_RATE_LIMIT_PER_MINUTE = 60;

/** The version prefix every route sits under, so a second version can exist beside it. */
export const API_BASE_PATH = '/api/v1';
