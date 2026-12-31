import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { HttpsError, type CallableRequest } from 'firebase-functions/v2/https';
import {
  LIBRARIES,
  LIBRARY_CONFIG_PATH,
  LIBRARY_USAGE,
  libraryConfigFrom,
  type LibraryConfig,
} from '@vid2lang/shared';
import { db } from '../lib/firebase.js';

/** Who may use the lane, and how much of it in a day. */

export async function libraryConfig(): Promise<LibraryConfig> {
  return libraryConfigFrom((await db.doc(LIBRARY_CONFIG_PATH).get()).data());
}

/** The signed-in caller. No allowlist: this lane is for the people who are not on it. */
export function callerOf(request: CallableRequest): string {
  const uid = request.auth?.uid;
  if (!uid) throw new HttpsError('unauthenticated', 'Sign in first.');
  return uid;
}

export async function requireOpen(): Promise<LibraryConfig> {
  const config = await libraryConfig();
  if (!config.open) {
    throw new HttpsError('failed-precondition', 'This is not open to new work at the moment.');
  }
  return config;
}

export function libraryRef(uid: string) {
  return db.collection(LIBRARIES).doc(uid);
}

export function utcDay(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10);
}

/**
 * Take `units` out of today's allowance, or refuse before anything is written.
 *
 * The visitor's own key pays Google for the model. What this bounds is the other bill, the
 * Function time spent waiting for the answer, which is the site's.
 */
export async function reserveUnits(
  uid: string,
  units: number,
  config: LibraryConfig,
  now: Date = new Date(),
): Promise<void> {
  const day = utcDay(now);
  const mine = db.collection(LIBRARY_USAGE).doc(`${day}_${uid}`);
  const everyone = db.collection(LIBRARY_USAGE).doc(day);
  await db.runTransaction(async (tx) => {
    const [a, b] = await tx.getAll(mine, everyone);
    const used = Number(a!.get('units') ?? 0);
    const usedByAll = Number(b!.get('units') ?? 0);
    if (used + units > config.unitsPerUserPerDay) {
      throw new HttpsError(
        'resource-exhausted',
        `That is more than one person can start in a day here (${config.unitsPerUserPerDay} ` +
          `pieces of work, ${used} used; a Gemini Agentic report counts one for every five ` +
          'minutes of video). Choose fewer, or come back after midnight UTC.',
      );
    }
    if (usedByAll + units > config.unitsPerDay) {
      throw new HttpsError(
        'resource-exhausted',
        'Everyone together has used what this site can run in a day. It opens again at midnight UTC.',
      );
    }
    const at = Timestamp.fromDate(now);
    tx.set(mine, { units: FieldValue.increment(units), at }, { merge: true });
    tx.set(everyone, { units: FieldValue.increment(units), at }, { merge: true });
  });
}
