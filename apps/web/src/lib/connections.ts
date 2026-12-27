import {
  bucketOf,
  effectiveConnections,
  MAX_USER_SPEND_CAP_USD,
  routeApplies,
  userMonthlyCapUsd,
  type Bucket,
  type InferenceRoute,
  type UserDoc,
} from '@vid2lang/shared';
import { formatUsd } from './format.js';

/**
 * What the Settings page shows about connections, as plain functions of the signed-in user's
 * profile so each decision can be tested without a browser. Nothing here may import
 * `firebase.ts`: it reaches Firebase at import time and the tests could not load it. The one
 * write lives in `connectionsWrite.ts`.
 *
 * The profile is the user document the rules let its owner read: a label, a limit, an expiry.
 * It never holds a key, so nothing here can show one.
 */

type Profile = Pick<UserDoc<{ toMillis(): number }>, 'owner' | 'connections' | 'settings'> | null | undefined;

export function bucketFor(profile: Profile, now: Date = new Date()): Bucket {
  return bucketOf(effectiveConnections(profile ?? null), now);
}

/**
 * The inferenceRoute toggle exists **only in bucket iii**: a person with one of the two has no
 * choice to make, and a toggle that did nothing for them would be a control that lies.
 */
export function showRouteToggle(profile: Profile, now: Date = new Date()): boolean {
  return routeApplies(bucketFor(profile, now));
}

export function currentRoute(profile: Profile): InferenceRoute {
  return profile?.settings?.inferenceRoute === 'openrouter' ? 'openrouter' : 'auto';
}

export interface OpenRouterCard {
  label: string;
  limit: string;
  expires: string;
  cap: string;
  how: string;
  expired: boolean;
}

function millisOf(value: unknown): number | null {
  if (value && typeof value === 'object' && 'toMillis' in value) {
    return (value as { toMillis(): number }).toMillis();
  }
  return null;
}

/** The connected card's lines, or null when OpenRouter is not connected (or has expired). */
export function openrouterCard(profile: Profile, now: Date = new Date()): OpenRouterCard | null {
  const connection = profile?.connections?.openrouter;
  if (!connection) return null;
  const expiresMs = millisOf(connection.expiresAt);
  const expired = expiresMs !== null && expiresMs <= now.getTime();
  return {
    label: connection.label,
    limit: connection.limitUsd == null ? 'no limit set on the key' : `${formatUsd(connection.limitUsd)} on the key`,
    expires:
      expiresMs === null
        ? 'does not expire'
        : `${expired ? 'expired' : 'expires'} ${new Date(expiresMs).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })}`,
    cap: `${formatUsd(userMonthlyCapUsd(profile))} a month`,
    how: connection.source === 'pasted' ? 'pasted key' : 'connected through OpenRouter',
    expired,
  };
}

/** What the page says each bucket means, in a line. */
export function bucketSentence(bucket: Bucket): string {
  switch (bucket) {
    case 'i':
      return 'Your AI runs on your OpenRouter account.';
    case 'ii':
      return 'Your AI runs through bloomwinnow, on whatever you pay for there.';
    case 'iii':
      return 'Your AI runs through bloomwinnow first, with your OpenRouter account as the last paid backup.';
    case 'none':
      return 'Nothing of your own is connected, so your AI runs on the owner\'s setup.';
  }
}

/**
 * The monthly limit control: shown to anyone who pays for their own AI (any bucket but none) and
 * never to the owner, whose spending is the shared pot's and is set elsewhere. It is
 * `settings.spendCapUsd`, a different field from the owner's per-engine `monthlySpendCapUsd`.
 */
export function spendLimitView(profile: Profile, now: Date = new Date()): { show: boolean; capUsd: number } {
  const show = profile?.owner !== true && bucketFor(profile, now) !== 'none';
  return { show, capUsd: userMonthlyCapUsd(profile) };
}

/** What someone typed into the limit box, as dollars, or null when it is not a usable limit. */
export function parseSpendCap(raw: string): number | null {
  const text = raw.trim().replace(/^\$/, '');
  if (!/^\d+(\.\d{1,2})?$/.test(text)) return null;
  const value = Number(text);
  return value >= 0 && value <= MAX_USER_SPEND_CAP_USD ? value : null;
}

/** The callback's parameters, read once. `null` when the page was opened with nothing to finish. */
export function callbackParams(search: string): { code: string; state: string } | { denied: true } | null {
  const params = new URLSearchParams(search);
  const code = params.get('code');
  const state = params.get('state');
  if (code && state) return { code, state };
  // OpenRouter sends the user back without a code when they decline, and without a state too.
  if (params.has('error') || params.has('denied') || search.length > 1) return { denied: true };
  return null;
}
