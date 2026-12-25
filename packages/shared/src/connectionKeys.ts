import type { TimeLike } from './router.js';

/**
 * How a connection's secret is stored: envelope encryption under Cloud KMS
 * (docs/CONNECTION-KEYS.md is the same text with a test vector). **The database never holds a
 * plain key.** The TypeScript writer and reader are `functions/src/lib/connectionKeys.ts`; the
 * Python reader in the worker must match this exactly.
 *
 * - A random 32-byte data key per secret, used once. A random 12-byte IV.
 * - The secret is encrypted with AES-256-GCM under the data key, with `connectionAad(uid, name)`
 *   as additional authenticated data. `ciphertext` is the encrypted bytes followed by the
 *   16-byte GCM tag (what Python's `AESGCM.decrypt` and WebCrypto take).
 * - The data key is encrypted by Cloud KMS (`CONNECTION_KMS_KEY`, `:encrypt`) with the same
 *   bytes as `additionalAuthenticatedData`. `wrappedKey` is KMS's ciphertext.
 * - All binary fields are standard base64 (with padding).
 *
 * The AAD binds a record to its owner and name: a stored document moved to another user's
 * `connectionKeys/openrouter`, or from one connection to another, fails to decrypt at both
 * layers.
 */

export const CONNECTION_KMS_KEY =
  'projects/vid2lang/locations/us-central1/keyRings/vid2lang-connections/cryptoKeys/openrouter-keys';

/** Bumped only by a format change. A reader refuses a version it does not know. */
export const CONNECTION_KEY_FORMAT = 1;

export const CONNECTION_KEY_ALG = 'AES-256-GCM';
export const DATA_KEY_BYTES = 32;
export const IV_BYTES = 12;
export const TAG_BYTES = 16;

/** What `users/{uid}/connectionKeys/{name}` holds. Server-only; the rules close it to clients. */
export interface ConnectionSecretDoc<T = TimeLike> {
  v: typeof CONNECTION_KEY_FORMAT;
  alg: typeof CONNECTION_KEY_ALG;
  /** KMS ciphertext of the data key, base64. */
  wrappedKey: string;
  /** 12 bytes, base64. */
  iv: string;
  /** AES-GCM ciphertext followed by the 16-byte tag, base64. */
  ciphertext: string;
  /** The KMS key version that wrapped the data key, as KMS reported it. */
  kmsKeyVersion: string;
  createdAt: T;
}

/** The additional authenticated data for one connection's secret, as bytes. */
export function connectionAad(uid: string, name: string): Uint8Array {
  return new TextEncoder().encode(`vid2lang/connection/${uid}/${name}`);
}
