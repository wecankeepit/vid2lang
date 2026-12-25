import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  API_KEY_SECRET_BYTES,
  displayPrefixOf,
  formatApiKey,
  isApiScope,
  parseApiKey,
  type ApiKeySummary,
  type ApiScope,
} from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Minting, storing and checking API keys.
 *
 * Hashed with SHA-256 rather than a password hash, and that is a deliberate choice rather
 * than a shortcut. bcrypt and argon2 exist to make guessing *low-entropy* secrets slow —
 * they buy time against a dictionary of things a person might have chosen. This secret is 32
 * bytes from a CSPRNG; there is no dictionary, and no amount of stretching improves on 256
 * bits of entropy. What matters here is that the stored form is not usable and that the
 * comparison does not leak timing, and both of those are handled below.
 */

const KEYS = 'apiKeys';

function hash(secret: string): Buffer {
  return createHash('sha256').update(secret, 'utf8').digest();
}

export interface MintedKey {
  keyId: string;
  /** The only time this exists in readable form anywhere. */
  token: string;
  summary: ApiKeySummary;
}

/**
 * Mint a key.
 *
 * `scopes` is required rather than optional, and deliberately so: a new key with no stated
 * scopes would be minted unscoped, which is the legacy shape, and the next key anybody adds
 * would quietly have full access. Callers that want a key able to do everything say so by
 * passing every scope. Only keys that pre-date this function are `null`.
 */
export async function mintApiKey(
  uid: string,
  name: string,
  scopes: readonly ApiScope[],
): Promise<MintedKey> {
  const keyId = randomBytes(8).toString('hex');
  const secret = randomBytes(API_KEY_SECRET_BYTES).toString('hex');
  const now = Timestamp.now();

  await db
    .collection(COLLECTIONS.users)
    .doc(uid)
    .collection(KEYS)
    .doc(keyId)
    .set({
      keyId,
      name: name.trim().slice(0, 80) || 'Unnamed key',
      // The hash, never the secret. Possession of this record must not be possession of the
      // key — that is the whole reason a key can be revoked rather than rotated everywhere.
      hash: hash(secret).toString('hex'),
      displayPrefix: displayPrefixOf(secret),
      createdAt: now,
      lastUsedAt: null,
      revokedAt: null,
      //: Written even when empty. An absent field is the legacy "unscoped" shape and a new
      //: key must never be born into it.
      scopes: [...scopes],
    });

  return {
    keyId,
    token: formatApiKey(keyId, secret),
    summary: {
      keyId,
      name: name.trim().slice(0, 80) || 'Unnamed key',
      displayPrefix: displayPrefixOf(secret),
      createdAt: now.toDate().toISOString(),
      lastUsedAt: null,
      revokedAt: null,
      scopes: [...scopes],
    },
  };
}

export async function revokeApiKey(uid: string, keyId: string): Promise<boolean> {
  const ref = db.collection(COLLECTIONS.users).doc(uid).collection(KEYS).doc(keyId);
  const snapshot = await ref.get();
  if (!snapshot.exists) return false;
  // Marked, not deleted. Someone looking at a log line six months from now should be able to
  // find out which key made a request and that it was later revoked.
  await ref.update({ revokedAt: Timestamp.now() });
  return true;
}

export async function listApiKeys(uid: string): Promise<ApiKeySummary[]> {
  const snapshot = await db.collection(COLLECTIONS.users).doc(uid).collection(KEYS).get();
  return snapshot.docs
    .map((doc) => {
      const data = doc.data();
      return {
        keyId: data.keyId as string,
        name: (data.name as string) ?? '',
        displayPrefix: (data.displayPrefix as string) ?? '',
        createdAt: (data.createdAt as Timestamp)?.toDate().toISOString() ?? '',
        lastUsedAt: (data.lastUsedAt as Timestamp | null)?.toDate().toISOString() ?? null,
        revokedAt: (data.revokedAt as Timestamp | null)?.toDate().toISOString() ?? null,
        scopes: scopesOf(data),
      };
    })
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
}

export interface VerifiedCaller {
  uid: string;
  keyId: string;
  /** `null` for a key minted before scopes existed. See `scopesOf`. */
  scopes: readonly ApiScope[] | null;
}

/**
 * A key's scopes, read defensively.
 *
 * **A missing field is `null` and an empty array is `[]`, and they mean opposite things.**
 * `null` is a key from before scopes existed and keeps the access it has always had; `[]` is
 * a key deliberately scoped to nothing. `data.scopes ?? []` would collapse the first into the
 * second and lock out every existing caller; `(data.scopes ?? []).length ? ... : null` would
 * collapse the second into the first and hand a deliberately-empty key everything. Both read
 * fine and the project has made the second mistake before, which is why this is a function
 * with a test rather than an expression at the call site.
 *
 * An unrecognised scope string is dropped rather than honoured. A key holding only unknown
 * scopes ends up with `[]` — authenticated and permitted nothing — which is the safe end.
 */
export function scopesOf(data: Record<string, unknown>): readonly ApiScope[] | null {
  const raw = data.scopes;
  if (raw === undefined || raw === null) return null;
  if (!Array.isArray(raw)) return [];
  return raw.filter(isApiScope);
}

/**
 * Who is calling, or null.
 *
 * Null for every kind of failure — malformed, unknown, revoked, wrong secret — and
 * deliberately without saying which. A caller who learns that a key id exists but its secret
 * is wrong has learned something; a caller who learns "no" has not.
 */
export async function verifyApiKey(token: string | null | undefined): Promise<VerifiedCaller | null> {
  const parsed = parseApiKey(token);
  if (!parsed) return null;

  // One document rather than a scan: the key id is a lookup, which is why it is in the token
  // at all. A collection-group query per request would make every call cost a search.
  const found = await db.collectionGroup(KEYS).where('keyId', '==', parsed.keyId).limit(1).get();
  const doc = found.docs[0];
  if (!doc) return null;

  const data = doc.data();
  if (data.revokedAt) return null;

  const stored = Buffer.from(String(data.hash ?? ''), 'hex');
  const offered = hash(parsed.secret);
  // Constant-time: a byte-by-byte comparison that returns early leaks how much of a guess
  // was right, which over enough attempts is a way to find the rest.
  if (stored.length !== offered.length || !timingSafeEqual(stored, offered)) return null;

  // The uid is the parent of the parent: users/{uid}/apiKeys/{keyId}.
  const uid = doc.ref.parent.parent?.id;
  if (!uid) return null;


  // Best effort, and never on the request path's critical section: knowing a key is in use
  // is worth having and is not worth failing a request over.
  doc.ref.update({ lastUsedAt: Timestamp.now() }).catch(() => {});

  return { uid, keyId: parsed.keyId, scopes: scopesOf(data) };
}
