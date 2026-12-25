import { beforeUserCreated, beforeUserSignedIn } from 'firebase-functions/v2/identity';
import { HttpsError } from 'firebase-functions/v2/https';
import { getAuth } from 'firebase-admin/auth';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  DEFAULT_MONTHLY_CAP_USD,
  DEFAULT_REPORT_LANGUAGE,
  DEFAULT_UPLOAD_RETENTION_DAYS,
  DEFAULT_WHISPER_CONCURRENCY,
  DEFAULT_WHISPER_MAX_MINUTES,
  type UserDoc,
} from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { ALLOWLIST_EMAILS, isAllowlisted } from '../lib/allowlist.js';
import { db } from '../lib/firebase.js';
import { DEFAULT_BATCH_CAP } from '../callable/createJob.js';
import { decideSignIn, providerKind } from '../lib/signInPolicy.js';

/** Whether a different account already holds this address. An address nobody holds is simply not found. */
export async function otherAccountHolds(email: string | undefined, uid: string): Promise<boolean> {
  if (!email) return false;
  try {
    const existing = await getAuth().getUserByEmail(email);
    return existing.uid !== uid;
  } catch (error) {
    if ((error as { code?: string }).code === 'auth/user-not-found') return false;
    // Anything else means we could not tell. Treating that as "no" would let a split through
    // on an outage, and treating it as "yes" would lock people out on one; the first is the
    // lesser harm for an allowlisted library, and it is logged.
    logger.warn('could not check for an existing account with this address');
    return false;
  }
}

/**
 * The allowlist bootstrap.
 *
 * `users/{uid}.allowlisted` is the gate every security rule reads, so it has to exist before
 * anyone can do anything — and creating it by hand in the console is exactly the kind of
 * step that gets forgotten and then debugged for an hour.
 *
 * **Google sign-in is not refused for anyone.** Signing in is not access: an account without
 * the flag can read nothing, and the app already renders a plain "not on the allowlist" screen
 * that says so. Denying a Google sign-in at the identity layer would replace that with an
 * opaque Firebase error, which is a worse thing to hand someone who mistyped their address.
 *
 * **Any other way in is refused when the address is not allowed in** (an emailed link, or the
 * password provider that switching on email link also switches on), and a second account for
 * an address another uid already holds is refused for every provider. The reasons and the
 * table are in `lib/signInPolicy.ts` and docs/EMAIL-LINK-SIGNIN.md.
 *
 * Note: blocking functions require Firebase Auth with Identity Platform. It is a free,
 * one-click upgrade in the console, but a project that has not had it will refuse to deploy
 * these two.
 */

const defaultSettings: UserDoc['settings'] = {
  batchCap: DEFAULT_BATCH_CAP,
  defaultEngines: ['gemini'],
  whisperModelSize: 'large-v3',
  whisperMaxMinutes: DEFAULT_WHISPER_MAX_MINUTES,
  autoFilePath: true,
  whisperConcurrency: DEFAULT_WHISPER_CONCURRENCY,
  reportLanguage: DEFAULT_REPORT_LANGUAGE,
  uploadRetentionDays: DEFAULT_UPLOAD_RETENTION_DAYS,
  monthlySpendCapUsd: { ...DEFAULT_MONTHLY_CAP_USD },
};

const OPTIONS = { region: REGION } as const;

/** The two things the create handler reads from an event, so a test can state them directly. */
export type CreateEvent = Pick<Parameters<Parameters<typeof beforeUserCreated>[1]>[0], 'data' | 'credential' | 'additionalUserInfo'>;

export async function handleUserCreated(
  event: CreateEvent,
  {
    holds = otherAccountHolds,
    list,
  }: {
    holds?: (email: string | undefined, uid: string) => Promise<boolean>;
    /** The allowlist, stated by a test; production reads the deployed parameter. */
    list?: string;
  } = {},
): Promise<void> {
  const user = event.data;
  if (!user) return;

  const decision = decideSignIn({
    kind: providerKind(event),
    email: user.email,
    emailVerified: user.emailVerified,
    flagged: false,
    otherAccountWithEmail: await holds(user.email, user.uid),
    creating: true,
  }, list);
  if (!decision.allow) {
    logger.info('sign-up refused', { code: decision.code, kind: providerKind(event) });
    throw new HttpsError(decision.code, decision.message);
  }

  const allowed = list === undefined ? isAllowlisted(user.email, user.emailVerified) : isAllowlisted(user.email, user.emailVerified, list);
  await db
    .collection(COLLECTIONS.users)
    .doc(user.uid)
    .set(
      {
        uid: user.uid,
        email: user.email ?? '',
        displayName: user.displayName ?? null,
        allowlisted: allowed,
        ...(allowed ? { grantedBy: 'allowlist parameter', grantedAt: Timestamp.now() } : {}),
        settings: defaultSettings,
        createdAt: Timestamp.now(),
        lastSeenAt: Timestamp.now(),
      },
      { merge: true },
    );

  logger.info('user profile created', { uid: user.uid, allowlisted: allowed });
}

export const onUserCreated = beforeUserCreated(OPTIONS, async (event) => {
  await handleUserCreated(event);
});

/**
 * Grant access on sign-in, and never take it away.
 *
 * This used to reconcile the flag in both directions from `ALLOWLIST_EMAILS`, which made the
 * environment variable the only real source: a flag written straight to Firestore worked
 * until that person next signed in and was then quietly reverted. It would have passed a test
 * and failed a day later, with no error and nothing in the app but "not on the list".
 *
 * **The asymmetry below is deliberate and is not a missing `else`.** Two sources can grant —
 * the parameter, and a flag already on the document — and neither can revoke. That is what
 * makes granting in Firestore a real mechanism, which matters because the alternative was
 * putting other people's email addresses into a repository that has a remote. Their addresses
 * reach Firestore anyway when their accounts are created; the difference is that a document
 * can be deleted and a commit cannot.
 *
 * Revoking is therefore an explicit act: clear the flag, and do not sign in as them
 * afterwards expecting the parameter to have changed anything.
 */
export const onUserSignedIn = beforeUserSignedIn(OPTIONS, async (event) => {
  const user = event.data;
  if (!user) return;

  const ref = db.collection(COLLECTIONS.users).doc(user.uid);
  const existing = (await ref.get()).data() as UserDoc | undefined;

  const byParameter = isAllowlisted(user.email, user.emailVerified);
  const byFlag = existing?.allowlisted === true;
  const allowed = byParameter || byFlag;

  // An email link is refused outright for anyone not allowed in; Google is not (see signInPolicy).
  const decision = decideSignIn({
    kind: providerKind(event),
    email: user.email,
    emailVerified: user.emailVerified,
    flagged: byFlag,
    otherAccountWithEmail: false,
    creating: false,
  });
  if (!decision.allow) {
    logger.info('sign-in refused', { uid: user.uid, code: decision.code });
    throw new HttpsError(decision.code, decision.message);
  }

  if (existing?.allowlisted === allowed) {
    await ref.update({ lastSeenAt: Timestamp.now() });
    return;
  }

  await ref.set(
    {
      uid: user.uid,
      email: user.email ?? '',
      displayName: user.displayName ?? null,
      allowlisted: allowed,
      settings: existing?.settings ?? defaultSettings,
      createdAt: existing?.createdAt ?? Timestamp.now(),
      lastSeenAt: Timestamp.now(),
      ...(allowed && !existing?.grantedAt
        ? { grantedBy: 'allowlist parameter', grantedAt: Timestamp.now() }
        : {}),
    },
    { merge: true },
  );

  /**
   * The reason, not the list.
   *
   * This line used to log `ALLOWLIST_EMAILS.value()` — the whole allowlist, on every
   * reconciliation, from a line whose subject is one account. With one address that was the
   * owner logging his own; with four it is three other people's addresses sitting in Cloud
   * Logging for the log's retention rather than the question's.
   *
   * What the list was actually for was answering "why was this person not let in", and after
   * the grant-only change the source answers that better than the list ever could: there are
   * now two ways in and the list only ever described one of them. `size` is here so you can
   * tell a deployed parameter you did not expect from one that simply does not match.
   */
  logger.info('allowlist flag granted at sign-in', {
    uid: user.uid,
    was: existing?.allowlisted ?? null,
    now: allowed,
    source: byParameter ? 'parameter' : byFlag ? 'existing flag' : 'neither',
    listSize: ALLOWLIST_EMAILS.value().split(',').filter(Boolean).length,
  });
  return;
});
