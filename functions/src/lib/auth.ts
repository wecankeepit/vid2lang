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
