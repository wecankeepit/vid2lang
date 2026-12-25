import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { requireAllowlisted } from '../lib/auth.js';
import {
  ConnectError,
  connectWithKey,
  disconnect,
  finishConnect,
  startConnect,
} from '../lib/openrouterConnect.js';
import { ConnectionKeyError } from '../lib/connectionKeys.js';

/**
 * Connecting and disconnecting a user's OpenRouter account.
 *
 * Callables, never part of the HTTPS API: the credentials that pay for inference are managed
 * from the signed-in app and nowhere a key can reach. Allowlisted users only, like every other
 * callable. Nothing here returns the key; the page sees a label and nothing else.
 */

function rethrow(error: unknown): never {
  if (error instanceof ConnectError) throw new HttpsError(error.code, error.message);
  if (error instanceof ConnectionKeyError) {
    // Our own storage failing is not the caller's doing and its detail is not theirs to read.
    throw new HttpsError('internal', 'The key could not be stored safely. Nothing was saved.');
  }
  throw error;
}

export const startOpenRouterConnect = onCall<{ origin?: string }, Promise<{ url: string }>>(
  CALLABLE_OPTIONS,
  async (request) => {
    const uid = await requireAllowlisted(request);
    try {
      return await startConnect(uid, request.data?.origin);
    } catch (error) {
      return rethrow(error);
    }
  },
);

export const finishOpenRouterConnect = onCall<
  { code?: string; state?: string },
  Promise<{ label: string }>
>(CALLABLE_OPTIONS, async (request) => {
  const uid = await requireAllowlisted(request);
  try {
    return await finishConnect(uid, request.data?.code, request.data?.state);
  } catch (error) {
    return rethrow(error);
  }
});

export const connectOpenRouterWithKey = onCall<{ key?: string }, Promise<{ label: string }>>(
  CALLABLE_OPTIONS,
  async (request) => {
    const uid = await requireAllowlisted(request);
    try {
      return await connectWithKey(uid, request.data?.key);
    } catch (error) {
      return rethrow(error);
    }
  },
);

export const disconnectOpenRouter = onCall<void, Promise<{ revokeUrl: string | null }>>(
  CALLABLE_OPTIONS,
  async (request) => {
    const uid = await requireAllowlisted(request);
    try {
      return await disconnect(uid);
    } catch (error) {
      return rethrow(error);
    }
  },
);
