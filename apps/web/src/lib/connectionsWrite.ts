import { doc, updateDoc } from 'firebase/firestore';
import { COLLECTIONS, type InferenceRoute } from '@vid2lang/shared';
import { db } from './firebase.js';

/** Save the route toggle. The rules let a user write their own `settings` and nothing else. */
export async function setInferenceRoute(uid: string, route: InferenceRoute): Promise<void> {
  if (!db) throw new Error('Firebase is not configured.');
  await updateDoc(doc(db, COLLECTIONS.users, uid), { 'settings.inferenceRoute': route });
}

/** Save the user's own monthly spend limit, in dollars. The rules bound it to 0–10,000. */
export async function setSpendCap(uid: string, usd: number): Promise<void> {
  if (!db) throw new Error('Firebase is not configured.');
  await updateDoc(doc(db, COLLECTIONS.users, uid), { 'settings.spendCapUsd': usd });
}
