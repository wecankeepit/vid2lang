import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import { COLLECTIONS, connectionKeyPath, type ConnectionSecretDoc } from '@vid2lang/shared';
import { db } from './firebase.js';
import {
  deleteConnectionSecret,
  openSecret,
  sealSecret,
  storeConnectionSecret,
} from './connectionKeys.js';

/**
 * Connecting a user's own OpenRouter account (docs/MULTI-USER.md §3.2).
 *
 * Two ways in, both ending at the same place: an encrypted key at
 * `users/{uid}/connectionKeys/openrouter` and a readable record at
 * `users/{uid}.connections.openrouter`.
 *
 *  1. **OAuth with PKCE.** `startConnect` makes a verifier and a state, keeps them server-side
 *     (the verifier envelope-encrypted, the state compared in constant time) and returns the
 *     URL to send the user to. The verifier never appears in a URL. `finishConnect` checks the
 *     state, spends the pending record, and trades the code for a key at OpenRouter.
 *  2. **Paste a key**, checked with a free `GET /api/v1/key` before anything is stored.
 *
 * **Nothing here logs, returns or throws a key, a code, a verifier or a state.** Errors say
 * what happened in words. `test/openrouterConnect.test.ts` asserts it on captured logs.
 *
 * What OpenRouter accepts (checked against its documentation, 2026-12-19): `callback_url`,
 * `code_challenge`, `code_challenge_method=S256`, `key_label`, `limit` (USD, at most two
 * decimals), `expiration` (`90-days` among others) and `state`, which is echoed back on the
 * callback. All of them are supported. A regular key cannot revoke itself through the API (key
 * management needs a separate management key), so a disconnect here forgets the key and
 * points the user at the page where they revoke it.
 */

const AUTH_URL = 'https://openrouter.ai/auth';
const API = 'https://openrouter.ai/api/v1';

export const KEY_LABEL = 'vid2lang';
/** Prefilled on the consent page; the user can change either. */
export const DEFAULT_LIMIT_USD = 10;
export const DEFAULT_EXPIRATION = '90-days';

/** OpenRouter's codes last ten minutes; so does our half of the handshake. */
export const PENDING_TTL_MS = 10 * 60 * 1000;

/** Where the callback page lives. Only these origins may be named: the URL is ours to choose. */
const ORIGINS = ['https://your-project-id.web.app', 'https://your-project-id.firebaseapp.com'];
const LOCAL_ORIGIN = /^http:\/\/(localhost|127\.0\.0\.1):\d+$/;
export const CALLBACK_PATH = '/connect/openrouter';

export class ConnectError extends Error {
  constructor(
    readonly code:
      | 'invalid-argument'
      | 'failed-precondition'
      | 'permission-denied'
      | 'unavailable'
      | 'not-found',
    message: string,
  ) {
    super(message);
    this.name = 'ConnectError';
  }
}

function origin(requested: unknown): string {
  const wanted = typeof requested === 'string' ? requested : '';
  if (ORIGINS.includes(wanted)) return wanted;
  if (process.env.FUNCTIONS_EMULATOR === 'true' && LOCAL_ORIGIN.test(wanted)) return wanted;
  return ORIGINS[0]!;
}

const b64url = (bytes: Buffer): string => bytes.toString('base64url');

export function challengeFor(verifier: string): string {
  return b64url(createHash('sha256').update(verifier).digest());
}

export function pendingPath(uid: string): string {
  return `users/${uid}/connectionPending/openrouter`;
}

export function authUrl(args: {
  callbackUrl: string;
  challenge: string;
  state: string;
  limitUsd?: number;
  expiration?: string;
}): string {
  const url = new URL(AUTH_URL);
  url.searchParams.set('callback_url', args.callbackUrl);
  url.searchParams.set('code_challenge', args.challenge);
  url.searchParams.set('code_challenge_method', 'S256');
  url.searchParams.set('key_label', KEY_LABEL);
  url.searchParams.set('limit', String(args.limitUsd ?? DEFAULT_LIMIT_USD));
  url.searchParams.set('expiration', args.expiration ?? DEFAULT_EXPIRATION);
  url.searchParams.set('state', args.state);
  return url.toString();
}

/** Begin a connection: returns where to send the user. */
export async function startConnect(uid: string, requestedOrigin?: unknown): Promise<{ url: string }> {
  const verifier = b64url(randomBytes(48));
  const state = b64url(randomBytes(32));
  const sealed = await sealSecret(uid, 'openrouter-pkce', verifier);
  await db.doc(pendingPath(uid)).set({
    state,
    verifier: sealed,
    createdAt: FieldValue.serverTimestamp(),
    expiresAt: Timestamp.fromMillis(Date.now() + PENDING_TTL_MS),
  });
  return {
    url: authUrl({
      callbackUrl: `${origin(requestedOrigin)}${CALLBACK_PATH}`,
      challenge: challengeFor(verifier),
      state,
    }),
  };
}

interface KeyInfo {
  label: string;
  limitUsd: number | null;
  expiresAt: Timestamp | null;
}

/** What OpenRouter says about a key, from the free `GET /key`. Refuses a key that cannot be used here. */
export async function inspectKey(key: string): Promise<KeyInfo> {
  let response: Response;
  try {
    response = await fetch(`${API}/key`, { headers: { Authorization: `Bearer ${key}` } });
  } catch {
    throw new ConnectError('unavailable', 'OpenRouter could not be reached. Try again in a moment.');
  }
  if (response.status === 401 || response.status === 403) {
    throw new ConnectError('invalid-argument', 'OpenRouter does not accept that key.');
  }
  if (!response.ok) {
    throw new ConnectError('unavailable', `OpenRouter answered ${response.status} while checking the key.`);
  }
  const body = (await response.json().catch(() => ({}))) as { data?: Record<string, unknown> };
  const data = body.data ?? {};
  if (data.is_management_key === true || data.is_provisioning_key === true) {
    // A management key can create and delete every other key on the account. It also cannot
    // make completions, so it is of no use here and far too powerful to keep.
    throw new ConnectError(
      'invalid-argument',
      'That is a management key. Make a regular key on OpenRouter and use that one.',
    );
  }
  const limit = data.limit;
  const expires = typeof data.expires_at === 'string' ? Date.parse(data.expires_at) : NaN;
  return {
    label: typeof data.label === 'string' && data.label ? data.label.slice(0, 80) : KEY_LABEL,
    limitUsd: typeof limit === 'number' && Number.isFinite(limit) && limit >= 0 ? limit : null,
    expiresAt: Number.isFinite(expires) ? Timestamp.fromMillis(expires) : null,
  };
}

async function save(uid: string, key: string, info: KeyInfo, source: 'oauth' | 'pasted'): Promise<void> {
  const userRef = db.collection(COLLECTIONS.users).doc(uid);
  // A reconnect keeps the cap the server set for this user.
  const before = (await userRef.get()).data()?.connections?.openrouter as
    | { monthlyCapUsd?: number | null }
    | undefined;
  await storeConnectionSecret(uid, 'openrouter', key);
  try {
    await userRef.update({
      'connections.openrouter': {
        label: info.label,
        limitUsd: info.limitUsd,
        expiresAt: info.expiresAt,
        connectedAt: FieldValue.serverTimestamp(),
        source,
        keyUrl: `https://openrouter.ai/keys/${createHash('sha256').update(key).digest('hex')}`,
        ...(typeof before?.monthlyCapUsd === 'number' ? { monthlyCapUsd: before.monthlyCapUsd } : {}),
      },
    });
  } catch (error) {
    // No secret without the record that says it exists.
    await deleteConnectionSecret(uid, 'openrouter').catch(() => undefined);
    throw error;
  }
  logger.info('openrouter connected', { uid, source });
}

/** The callback: trade a code for a key and connect it. */
export async function finishConnect(
  uid: string,
  code: unknown,
  state: unknown,
): Promise<{ label: string }> {
  if (typeof code !== 'string' || !code || code.length > 512 || typeof state !== 'string' || !state) {
    throw new ConnectError('invalid-argument', 'The OpenRouter callback was missing its code or state.');
  }
  const ref = db.doc(pendingPath(uid));
  const pending = (await ref.get()).data() as
    | { state?: string; verifier?: ConnectionSecretDoc; expiresAt?: Timestamp }
    | undefined;
  // One try per handshake, whatever happens next: a code or state that fails does not get a
  // second go against the same pending record.
  await ref.delete();
  if (!pending?.state || !pending.verifier || !pending.expiresAt) {
    throw new ConnectError('failed-precondition', 'No connection to OpenRouter was started. Start again.');
  }
  const expected = Buffer.from(pending.state);
  const given = Buffer.from(state);
  if (expected.length !== given.length || !timingSafeEqual(expected, given)) {
    throw new ConnectError('permission-denied', 'That OpenRouter callback does not belong to this sign-in. Start again.');
  }
  if (pending.expiresAt.toMillis() < Date.now()) {
    throw new ConnectError('failed-precondition', 'The OpenRouter handshake took too long. Start again.');
  }
  const verifier = await openSecret(uid, 'openrouter-pkce', pending.verifier);

  let response: Response;
  try {
    response = await fetch(`${API}/auth/keys`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code, code_verifier: verifier, code_challenge_method: 'S256' }),
    });
  } catch {
    throw new ConnectError('unavailable', 'OpenRouter could not be reached. Start again in a moment.');
  }
  if (!response.ok) {
    throw new ConnectError(
      response.status === 403 || response.status === 400 ? 'failed-precondition' : 'unavailable',
      response.status === 403
        ? 'OpenRouter refused the code: it was used, expired or did not match. Start again.'
        : `OpenRouter answered ${response.status} when the code was exchanged.`,
    );
  }
  const exchanged = (await response.json().catch(() => ({}))) as { key?: unknown };
  const key = typeof exchanged.key === 'string' ? exchanged.key : '';
  if (!key) throw new ConnectError('unavailable', 'OpenRouter did not return a key.');

  const info = await inspectKey(key);
  await save(uid, key, info, 'oauth');
  return { label: info.label };
}

/** The pasted-key route. The key is checked with OpenRouter before it is stored. */
export async function connectWithKey(uid: string, pasted: unknown): Promise<{ label: string }> {
  const key = typeof pasted === 'string' ? pasted.trim() : '';
  if (!/^sk-or-[A-Za-z0-9_-]{16,200}$/.test(key)) {
    // Not echoed: what was pasted may be most of a real key.
    throw new ConnectError('invalid-argument', 'That does not look like an OpenRouter key (they start with sk-or-).');
  }
  const info = await inspectKey(key);
  await save(uid, key, info, 'pasted');
  return { label: info.label };
}

/**
 * Forget the connection: the encrypted key, any handshake in flight, and the readable record.
 *
 * OpenRouter's API cannot revoke a regular key with that same key, so the key is not revoked
 * there. The user is given the page that does it.
 */
export async function disconnect(uid: string): Promise<{ revokeUrl: string | null }> {
  const userRef = db.collection(COLLECTIONS.users).doc(uid);
  const connection = (await userRef.get()).data()?.connections?.openrouter as
    | { keyUrl?: string | null }
    | undefined;
  await deleteConnectionSecret(uid, 'openrouter');
  await db.doc(pendingPath(uid)).delete();
  await userRef.update({ 'connections.openrouter': FieldValue.delete() });
  logger.info('openrouter disconnected', { uid });
  return { revokeUrl: connection?.keyUrl ?? null };
}

export { connectionKeyPath };
