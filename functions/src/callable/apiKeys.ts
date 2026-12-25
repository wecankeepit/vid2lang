import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { API_SCOPES, isApiScope, type ApiKeySummary, type ApiScope } from '@vid2lang/shared';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { requireAllowlisted } from '../lib/auth.js';
import { listApiKeys, mintApiKey, revokeApiKey } from '../lib/apiKeys.js';

/**
 * Creating, listing and revoking API keys.
 *
 * Callables rather than part of the HTTPS API, on purpose: managing the credentials that
 * authenticate the API should not itself be authenticated by one. A key that could mint
 * another key would turn a single leak into a permanent one, and revoking the leaked key
 * would not help.
 *
 * These keep App Check, like every other callable. Creating a credential is exactly the
 * operation you want a browser attestation on.
 */

export const createApiKey = onCall<
  { name?: string; scopes?: string[] },
  Promise<{ token: string; key: ApiKeySummary }>
>(CALLABLE_OPTIONS, async (request) => {
  const uid = await requireAllowlisted(request);
  const name = (request.data?.name ?? '').trim();
  if (name.length > 80) {
    throw new HttpsError('invalid-argument', 'That name is too long.');
  }

  /**
   * **Omitted scopes mean every scope, and that is a considered choice rather than a
   * convenience.** The alternative — treating "unspecified" as "nothing" — would hand anyone
   * using the current UI a key that authenticates and does nothing, with no error to explain
   * it. The UI is updated in the same change to send scopes explicitly, so the default is for
   * older callers, and it mints a *scoped* key holding everything rather than an unscoped one:
   * the record then says what the key may do, and narrowing it later is an edit rather than a
   * migration.
   *
   * An unknown scope is refused, not dropped. Silently discarding it would mint a key narrower
   * than asked for, and the caller would find out when a request they expected to work did
   * not.
   */
  const requested = request.data?.scopes;
  let scopes: readonly ApiScope[];
  if (requested === undefined) {
    scopes = API_SCOPES;
  } else if (!Array.isArray(requested)) {
    throw new HttpsError('invalid-argument', 'Scopes must be a list.');
  } else {
    const unknown = requested.filter((scope) => !isApiScope(scope));
    if (unknown.length > 0) {
      throw new HttpsError(
        'invalid-argument',
        `Not a scope: ${unknown.join(', ')}. Valid scopes are ${API_SCOPES.join(', ')}.`,
      );
    }
    scopes = requested.filter(isApiScope);
  }

  const minted = await mintApiKey(uid, name || 'Unnamed key', scopes);
  // The token is in this response and nowhere else, ever again.
  return { token: minted.token, key: minted.summary };
});

export const listApiKeysCallable = onCall<void, Promise<{ keys: ApiKeySummary[] }>>(
  CALLABLE_OPTIONS,
  async (request) => {
    const uid = await requireAllowlisted(request);
    // Returned from here rather than read directly, because a Firestore read grants whole
    // documents and these documents contain hashes.
    return { keys: await listApiKeys(uid) };
  },
);

export const revokeApiKeyCallable = onCall<{ keyId?: string }, Promise<{ revoked: boolean }>>(
  CALLABLE_OPTIONS,
  async (request) => {
    const uid = await requireAllowlisted(request);
    const keyId = (request.data?.keyId ?? '').trim();
    if (!keyId) throw new HttpsError('invalid-argument', 'keyId is required.');
    return { revoked: await revokeApiKey(uid, keyId) };
  },
);
