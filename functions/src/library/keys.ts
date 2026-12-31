import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { HttpsError } from 'firebase-functions/v2/https';
import {
  LIBRARY_KEY_NAMES,
  librarySecretName,
  scrubKeys,
  type LibraryKeyName,
} from '@vid2lang/shared';
import {
  deleteConnectionSecret,
  readConnectionSecret,
  storeConnectionSecret,
} from '../lib/connectionKeys.js';
import { libraryRef } from './access.js';

/**
 * A visitor's own keys: sealed under Cloud KMS, opened only while doing what they asked.
 *
 * Nothing returns a key to a browser, its owner's included. What their page shows is the last
 * four characters, which is enough to tell two keys apart.
 */

const LABEL: Record<LibraryKeyName, string> = {
  gemini: 'Gemini',
  youtube: 'YouTube',
  filmot: 'Filmot',
};

export function keyNameFrom(value: unknown): LibraryKeyName {
  if (!LIBRARY_KEY_NAMES.includes(value as LibraryKeyName)) {
    throw new HttpsError('invalid-argument', 'Unknown key.');
  }
  return value as LibraryKeyName;
}

/** Ask the service whether it accepts the key, with the cheapest question it has. */
async function check(name: LibraryKeyName, key: string): Promise<void> {
  // Filmot has no free question: every call is one of the person's own requests. The first
  // search says whether it works.
  if (name === 'filmot') return;
  let response: Response;
  try {
    response =
      name === 'gemini'
        ? await fetch('https://generativelanguage.googleapis.com/v1beta/models?pageSize=1', {
            headers: { 'x-goog-api-key': key },
          })
        : await fetch(
            'https://www.googleapis.com/youtube/v3/videos?part=id&id=dQw4w9WgXcQ',
            { headers: { 'x-goog-api-key': key } },
          );
  } catch {
    throw new HttpsError('unavailable', 'Google could not be reached to check the key. Try again.');
  }
  if (response.ok || response.status === 429) return;
  const body = (await response.json().catch(() => null)) as { error?: { message?: string } } | null;
  const why = scrubKeys(body?.error?.message ?? `answer ${response.status}`, [key]).slice(0, 300);
  throw new HttpsError('invalid-argument', `Google did not accept this ${LABEL[name]} key: ${why}`);
}

export async function saveKey(uid: string, name: LibraryKeyName, raw: unknown): Promise<void> {
  const key = typeof raw === 'string' ? raw.trim() : '';
  if (!/^[\x21-\x7e]{20,300}$/.test(key)) {
    throw new HttpsError('invalid-argument', `That does not look like a ${LABEL[name]} key.`);
  }
  await check(name, key);
  await storeConnectionSecret(uid, librarySecretName(name), key);
  await libraryRef(uid).set(
    { uid, keys: { [name]: { last4: key.slice(-4), savedAt: Timestamp.now() } } },
    { merge: true },
  );
}

export async function removeKey(uid: string, name: LibraryKeyName): Promise<void> {
  await deleteConnectionSecret(uid, librarySecretName(name));
  await libraryRef(uid).set({ uid, keys: { [name]: FieldValue.delete() } }, { merge: true });
}

/** The key, or a refusal that says which one is missing and where to put it. */
export async function requireKey(uid: string, name: LibraryKeyName): Promise<string> {
  const key = await readConnectionSecret(uid, librarySecretName(name));
  if (!key) {
    throw new HttpsError(
      'failed-precondition',
      `This needs your own ${LABEL[name]} key. Add it under Settings.`,
    );
  }
  return key;
}
