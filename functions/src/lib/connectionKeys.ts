import { createCipheriv, createDecipheriv, randomBytes } from 'node:crypto';
import { getApp } from 'firebase-admin/app';
import { FieldValue } from 'firebase-admin/firestore';
import {
  CONNECTION_KEY_ALG,
  CONNECTION_KEY_FORMAT,
  CONNECTION_KMS_KEY,
  DATA_KEY_BYTES,
  IV_BYTES,
  TAG_BYTES,
  connectionAad,
  connectionKeyPath,
  type ConnectionName,
  type ConnectionSecretDoc,
  type LibrarySecretName,
} from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Envelope encryption for the secrets users connect (docs/CONNECTION-KEYS.md).
 *
 * **The rules this file keeps:**
 *  - A plain key is never written anywhere: not Firestore, not a log, not an error message,
 *    not a thrown value. Every failure here says *what* failed (`connection key could not be
 *    opened`) and for *whom* (uid and name, which are not secret) and never carries the
 *    secret, the data key, the wrapped key or the ciphertext.
 *  - The data key exists in memory for the length of one call, and is zeroed afterwards.
 *  - The record is bound to its owner and name twice, by the same AAD: KMS refuses to unwrap a
 *    data key under a different AAD, and AES-GCM refuses a ciphertext under a different one.
 *
 * KMS is reached over REST with the Admin SDK's own credential rather than through
 * `@google-cloud/kms`. The Functions upload is already a fragile thing (see docs/DEPLOY.md),
 * and a new dependency for two calls is a new way to break it.
 */

/** A secret's name: a connection, or the short-lived PKCE verifier of one being made. */
export type SecretName = ConnectionName | 'openrouter-pkce' | LibrarySecretName;

export class ConnectionKeyError extends Error {
  constructor(
    message: string,
    readonly uid: string,
    readonly connection: string,
  ) {
    super(message);
    this.name = 'ConnectionKeyError';
  }
}

/** What the envelope needs of KMS. Swappable so a test needs no network. */
export interface Kms {
  /** Encrypt a data key. Returns KMS's ciphertext and the key version that made it. */
  wrap(dataKey: Buffer, aad: Uint8Array): Promise<{ wrapped: Buffer; keyVersion: string }>;
  /** Decrypt what `wrap` returned, under the same AAD. */
  unwrap(wrapped: Buffer, aad: Uint8Array): Promise<Buffer>;
}

async function accessToken(): Promise<string> {
  const credential = getApp().options.credential;
  if (!credential) throw new Error('no credential to call KMS with');
  const { access_token } = await credential.getAccessToken();
  return access_token;
}

/** Cloud KMS over REST. Errors carry the status and KMS's own words, never a payload. */
export function restKms(
  keyName: string = CONNECTION_KMS_KEY,
  token: () => Promise<string> = accessToken,
): Kms {
  async function call(op: 'encrypt' | 'decrypt', body: Record<string, string>) {
    const response = await fetch(`https://cloudkms.googleapis.com/v1/${keyName}:${op}`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${await token()}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(body),
    });
    const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
    if (!response.ok) {
      const error = payload.error as { message?: string; status?: string } | undefined;
      throw new Error(
        `KMS ${op} answered ${response.status} ${error?.status ?? ''}: ${String(error?.message ?? '').slice(0, 200)}`,
      );
    }
    return payload;
  }
  return {
    async wrap(dataKey, aad) {
      const out = await call('encrypt', {
        plaintext: dataKey.toString('base64'),
        additionalAuthenticatedData: Buffer.from(aad).toString('base64'),
      });
      return {
        wrapped: Buffer.from(String(out.ciphertext), 'base64'),
        // KMS reports the full version resource name of the key that encrypted.
        keyVersion: String(out.name ?? keyName),
      };
    },
    async unwrap(wrapped, aad) {
      const out = await call('decrypt', {
        ciphertext: wrapped.toString('base64'),
        additionalAuthenticatedData: Buffer.from(aad).toString('base64'),
      });
      return Buffer.from(String(out.plaintext), 'base64');
    },
  };
}

let kmsOverride: Kms | undefined;

/** Replace KMS. Tests only; pass nothing to restore the real one. */
export function setKmsForTest(kms?: Kms): void {
  kmsOverride = kms;
}

function kms(): Kms {
  return kmsOverride ?? restKms();
}

/** The pieces of an envelope with the randomness injectable, so a test vector is reproducible. */
export interface EnvelopeRandomness {
  dataKey: Buffer;
  iv: Buffer;
}

/**
 * Encrypt a secret for `uid`'s connection `name`. Returns the document to store, minus its
 * timestamp.
 */
export async function sealSecret(
  uid: string,
  name: SecretName,
  secret: string,
  backend: Kms = kms(),
  random: EnvelopeRandomness = {
    dataKey: randomBytes(DATA_KEY_BYTES),
    iv: randomBytes(IV_BYTES),
  },
): Promise<Omit<ConnectionSecretDoc, 'createdAt'>> {
  const { dataKey, iv } = random;
  try {
    if (dataKey.length !== DATA_KEY_BYTES || iv.length !== IV_BYTES) {
      throw new Error('bad key or iv length');
    }
    const aad = connectionAad(uid, name);
    const cipher = createCipheriv('aes-256-gcm', dataKey, iv);
    cipher.setAAD(Buffer.from(aad));
    const ciphertext = Buffer.concat([cipher.update(secret, 'utf8'), cipher.final(), cipher.getAuthTag()]);
    const { wrapped, keyVersion } = await backend.wrap(dataKey, aad);
    return {
      v: CONNECTION_KEY_FORMAT,
      alg: CONNECTION_KEY_ALG,
      wrappedKey: wrapped.toString('base64'),
      iv: iv.toString('base64'),
      ciphertext: ciphertext.toString('base64'),
      kmsKeyVersion: keyVersion,
    };
  } catch (error) {
    // The message of a KMS failure is KMS's, and holds no secret; anything else is reported
    // by kind alone.
    const detail = error instanceof Error && /^KMS /.test(error.message) ? `: ${error.message}` : '';
    throw new ConnectionKeyError(`connection key could not be sealed${detail}`, uid, name);
  } finally {
    dataKey.fill(0);
  }
}

/** Decrypt a stored envelope for `uid`'s connection `name`. */
export async function openSecret(
  uid: string,
  name: SecretName,
  doc: Pick<ConnectionSecretDoc, 'v' | 'alg' | 'wrappedKey' | 'iv' | 'ciphertext'>,
  backend: Kms = kms(),
): Promise<string> {
  let dataKey: Buffer | undefined;
  try {
    if (doc.v !== CONNECTION_KEY_FORMAT || doc.alg !== CONNECTION_KEY_ALG) {
      throw new Error('unknown envelope format');
    }
    const aad = connectionAad(uid, name);
    dataKey = await backend.unwrap(Buffer.from(doc.wrappedKey, 'base64'), aad);
    const iv = Buffer.from(doc.iv, 'base64');
    const sealed = Buffer.from(doc.ciphertext, 'base64');
    if (dataKey.length !== DATA_KEY_BYTES || iv.length !== IV_BYTES || sealed.length <= TAG_BYTES) {
      throw new Error('malformed envelope');
    }
    const decipher = createDecipheriv('aes-256-gcm', dataKey, iv);
    decipher.setAAD(Buffer.from(aad));
    decipher.setAuthTag(sealed.subarray(sealed.length - TAG_BYTES));
    return Buffer.concat([
      decipher.update(sealed.subarray(0, sealed.length - TAG_BYTES)),
      decipher.final(),
    ]).toString('utf8');
  } catch (error) {
    const detail = error instanceof Error && /^KMS /.test(error.message) ? `: ${error.message}` : '';
    throw new ConnectionKeyError(`connection key could not be opened${detail}`, uid, name);
  } finally {
    dataKey?.fill(0);
  }
}

/** Seal and store. Overwrites any earlier secret for the connection. */
export async function storeConnectionSecret(
  uid: string,
  name: ConnectionName | LibrarySecretName,
  secret: string,
): Promise<void> {
  const sealed = await sealSecret(uid, name, secret);
  await db.doc(connectionKeyPath(uid, name)).set({ ...sealed, createdAt: FieldValue.serverTimestamp() });
}

/** Read and open. Null when nothing is stored. */
export async function readConnectionSecret(
  uid: string,
  name: ConnectionName | LibrarySecretName,
): Promise<string | null> {
  const snapshot = await db.doc(connectionKeyPath(uid, name)).get();
  if (!snapshot.exists) return null;
  return openSecret(uid, name, snapshot.data() as ConnectionSecretDoc);
}

export async function deleteConnectionSecret(
  uid: string,
  name: ConnectionName | LibrarySecretName,
): Promise<void> {
  await db.doc(connectionKeyPath(uid, name)).delete();
}
