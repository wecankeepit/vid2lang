import { Timestamp } from 'firebase-admin/firestore';
import { API_RATE_LIMIT_PER_MINUTE } from '@vid2lang/shared';
import { db } from '../lib/firebase.js';
import { ApiError } from './errors.js';

/**
 * Requests per minute, per key.
 *
 * A fixed window in a Firestore document rather than anything cleverer. The alternatives —
 * a sliding log, a token bucket in memory — are either more writes per request or wrong the
 * moment a second Function instance exists, and instances here scale to whatever the
 * platform decides. A fixed window is slightly generous at a boundary (up to two windows'
 * worth across one minute) and that is an acceptable trade for a limit whose job is stopping
 * a runaway loop rather than metering a paid tier.
 *
 * The spend cap is elsewhere and unaffected: this bounds requests, and money is checked
 * where money is spent.
 */

const WINDOW_MS = 60_000;

export async function enforceRateLimit(keyId: string): Promise<void> {
  const window = Math.floor(Date.now() / WINDOW_MS);
  const ref = db.collection('apiRateLimits').doc(`${keyId}_${window}`);

  const count = await db.runTransaction(async (tx) => {
    const snapshot = await tx.get(ref);
    const current = (snapshot.data()?.count as number | undefined) ?? 0;
    const next = current + 1;
    tx.set(ref, {
      count: next,
      keyId,
      window,
      // Written so a TTL policy or a sweep can clear these; without it the collection grows
      // by one document per key per minute forever.
      expiresAt: Timestamp.fromMillis((window + 2) * WINDOW_MS),
    });
    return next;
  });

  if (count > API_RATE_LIMIT_PER_MINUTE) {
    const retryAfter = Math.ceil(((window + 1) * WINDOW_MS - Date.now()) / 1000);
    throw new ApiError(
      'rate_limited',
      `More than ${API_RATE_LIMIT_PER_MINUTE} requests in a minute on this key.`,
      { retryAfterSeconds: Math.max(1, retryAfter) },
    );
  }
}
