import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type CaptionHit, type ChannelHit, type SearchPage } from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { FILMOT_RAPIDAPI_KEY } from '../lib/secrets.js';
import { db } from '../lib/firebase.js';
import { FilmotRapidApi, type FilmotQuota } from '../lib/filmot.js';

/**
 * Caption search.
 *
 * A callable rather than a browser fetch so the key stays in Secret Manager, and so the plan's
 * remaining allowance is recorded server-side after every call — 1,000 requests a month is
 * few enough that the number belongs in front of the person spending them.
 *
 * The active adapter is chosen by which secret exists. Today that is the official RapidAPI
 * one; the interface is there so the local caption index can take over if access lapses.
 */

export type FilmotSearchRequest =
  | { kind: 'subtitles'; query: string; page?: number; language?: string; channelId?: string }
  | { kind: 'channels'; query: string };

export type FilmotSearchResponse =
  | { kind: 'subtitles'; provider: string; page: SearchPage<CaptionHit>; quota: FilmotQuota | null }
  | { kind: 'channels'; provider: string; page: SearchPage<ChannelHit>; quota: FilmotQuota | null };


/**
 * The caption search, callable-independent.
 *
 * Shared with the HTTPS API so the quota accounting happens once, in one place: Filmot's
 * allowance is a thousand requests a month, and two code paths recording it separately is
 * how a quota gets spent twice and counted once.
 */
export async function searchSubtitlesForCaller(
  uid: string,
  data: FilmotSearchRequest,
): Promise<FilmotSearchResponse> {
    if (!data?.kind) throw new HttpsError('invalid-argument', 'kind is required');
    const query = data.query?.trim();
    if (!query) throw new HttpsError('invalid-argument', 'query is required');

    const key = FILMOT_RAPIDAPI_KEY.value();
    if (!key) {
      throw new HttpsError(
        'failed-precondition',
        'No Filmot adapter is configured: FILMOT_RAPIDAPI_KEY is unset.',
      );
    }

    const provider = new FilmotRapidApi(key);

    try {
      if (data.kind === 'channels') {
        const page = await provider.searchChannels(query);
        await recordQuota(uid, provider.lastQuota);
        return { kind: 'channels', provider: provider.id, page, quota: provider.lastQuota };
      }

      const page = await provider.searchSubtitles(query, {
        page: data.page,
        language: data.language,
        channelId: data.channelId,
      });
      await recordQuota(uid, provider.lastQuota);
      logger.info('filmotSearch', {
        kind: data.kind,
        results: page.results.length,
        page: page.page,
        requestsRemaining: provider.lastQuota?.requestsRemaining ?? null,
      });
      return { kind: 'subtitles', provider: provider.id, page, quota: provider.lastQuota };
    } catch (error) {
      // A failed call still consumed a request, so the ledger is written either way.
      await recordQuota(uid, provider.lastQuota);
      throw error;
    }
}

export const filmotSearch = onCall<FilmotSearchRequest, Promise<FilmotSearchResponse>>(
  { ...CALLABLE_OPTIONS, secrets: [FILMOT_RAPIDAPI_KEY], timeoutSeconds: 60 },
  async (request) => {
    const uid = await requireOwnerAccount(request);
    return searchSubtitlesForCaller(uid, request.data);
  },
);

/**
 * The ledger, read from the service rather than counted locally. A local counter would drift
 * the moment anything else used the key — filmot-cli on the same machine, say.
 */
async function recordQuota(uid: string, quota: FilmotQuota | null): Promise<void> {
  if (!quota) return;
  await db.collection(COLLECTIONS.users).doc(uid).set({ filmotQuota: quota }, { merge: true });
}
