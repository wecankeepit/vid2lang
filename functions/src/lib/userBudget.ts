import { FieldValue } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  checkBudget,
  monthKey,
  spendPath,
  userMonthlyCapUsd,
  type BudgetVerdict,
  type SpendDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';


/** The month's spend for one user, summed from their ledger. */
export async function userSpentThisMonthUsd(uid: string, now: Date = new Date()): Promise<number> {
  const snapshot = await db
    .collection(COLLECTIONS.users)
    .doc(uid)
    .collection('spend')
    .where('month', '==', monthKey(now))
    .get();
  let total = 0;
  for (const document of snapshot.docs) {
    const cost = (document.data() as { costUsd?: unknown }).costUsd;
    if (typeof cost === 'number' && Number.isFinite(cost) && cost > 0) total += cost;
  }
  return total;
}

/** This user's cap: the one they set, else their connection's, else ten (`userMonthlyCapUsd`). */
export async function userCapUsd(uid: string): Promise<number> {
  const snapshot = await db.collection(COLLECTIONS.users).doc(uid).get();
  return userMonthlyCapUsd(snapshot.data());
}

/**
 * May this user's next paid ask proceed? Fails closed, like `budgetVerdict`: a ledger that
 * cannot be read is not evidence of room.
 */
export async function userBudgetVerdict(
  uid: string,
  wouldAddUsd: number,
  { now = new Date() }: { now?: Date } = {},
): Promise<BudgetVerdict & { unknown?: boolean }> {
  let spent: number;
  let cap: number;
  try {
    [spent, cap] = await Promise.all([userSpentThisMonthUsd(uid, now), userCapUsd(uid)]);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logger.error('could not evaluate a user budget', { uid, message });
    return {
      allowed: false,
      spentUsd: 0,
      capUsd: 0,
      wouldAddUsd,
      remainingUsd: 0,
      unknown: true,
      reason: `Could not read this month's OpenRouter spend, so the ask is held rather than risked: ${message.slice(0, 200)}`,
    };
  }
  const verdict = checkBudget(spent, cap, wouldAddUsd);
  if (!verdict.allowed) {
    logger.warn('an OpenRouter ask held back by the user cap', {
      uid,
      spentUsd: verdict.spentUsd,
      capUsd: verdict.capUsd,
      wouldAddUsd,
    });
  }
  return verdict;
}

/**
 * Record one paid ask. `create()`, so the same request id cannot be counted twice: a retry
 * that finds the document already there is told so rather than adding a second charge.
 * Returns whether this call wrote it.
 */
export async function recordUserSpend(
  uid: string,
  spend: Omit<SpendDoc<unknown>, 'at' | 'month' | 'backend'> & { at?: Date; backend?: SpendDoc['backend'] },
): Promise<boolean> {
  const ref = db.doc(spendPath(uid, spend.requestId));
  try {
    await ref.create({
      ...spend,
      backend: spend.backend ?? 'openrouter',
      month: monthKey(spend.at ?? new Date()),
      at: spend.at ?? FieldValue.serverTimestamp(),
    });
    return true;
  } catch (error) {
    if ((error as { code?: number }).code === 6) return false; // ALREADY_EXISTS
    throw error;
  }
}
