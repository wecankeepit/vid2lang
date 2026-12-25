import { doc, updateDoc } from 'firebase/firestore';
import { COLLECTIONS } from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Save the user's own monthly spend limit, in dollars. The rules let a user write their own
 * `settings` and bound this to 0–10,000.
 */
export async function setSpendCap(uid: string, usd: number): Promise<void> {
  if (!db) throw new Error('Firebase is not configured.');
  await updateDoc(doc(db, COLLECTIONS.users, uid), { 'settings.spendCapUsd': usd });
}
