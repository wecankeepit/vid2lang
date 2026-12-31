import { HttpsError, type CallableRequest } from 'firebase-functions/v2/https';
import { COLLECTIONS, type UserDoc } from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * The allowlist gate, server side. Security rules enforce the same check on direct
 * Firestore access; this is for callables, which bypass rules entirely because they run
 * with admin credentials.
 */
export async function requireAllowlisted(request: CallableRequest): Promise<string> {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError('unauthenticated', 'Sign in first.');

  const snapshot = await db.collection(COLLECTIONS.users).doc(uid).get();
  const user = snapshot.data() as UserDoc | undefined;
  if (!user?.allowlisted) {
    throw new HttpsError('permission-denied', 'This account is not on the allowlist.');
  }
  return uid;
}

/** Whether the account is the one this deployment belongs to. Nobody can set this on themselves. */
export async function isOwnerAccount(uid: string): Promise<boolean> {
  const snapshot = await db.collection(COLLECTIONS.users).doc(uid).get();
  const user = snapshot.data() as UserDoc | undefined;
  return user?.allowlisted === true && user.owner === true;
}

export const OWNER_ONLY_MESSAGE =
  'You can read this archive, but new work in it runs on its owner\'s keys, so only they can ' +
  'start it. Make reports in a library of your own, with your own keys.';

/**
 * For every call that starts work in the shared archive.
 *
 * That work is answered by the owner's bloomwinnow and Google keys whoever asks: a Function has
 * no other key to use. Nobody else may reach them, so being on the
 * allowlist lets a person read here and no more. Everyone's own work, theirs included,
 * goes through `library/` on their own keys.
 */
export async function requireOwnerAccount(request: CallableRequest): Promise<string> {
  const uid = await requireAllowlisted(request);
  if (!(await isOwnerAccount(uid))) throw new HttpsError('permission-denied', OWNER_ONLY_MESSAGE);
  return uid;
}
