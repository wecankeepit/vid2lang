import { COLLECTIONS, type UserDoc, type UserSettings } from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Who "the owner" is, now that there is more than one account.
 *
 * Eight settings in this codebase are operational rather than personal: the monthly spend
 * cap, the Whisper concurrency of one particular Mac, how long uploaded media is kept in one
 * particular bucket, which Google Drive folder reports are copied into. Every one of them
 * used to be read as `users.limit(1)` — correct while exactly one account existed, and an
 * arbitrary choice the moment a second one did. Whose cap is enforced would then depend on
 * Firestore's ordering, and would change without anything having been edited.
 *
 * The flag lives on the document rather than in configuration so that moving it is data
 * rather than a deploy, and the security rules make that safe: a user may update only
 * `settings`, `displayName` and `lastSeenAt` on their own document, so nobody can grant
 * themselves ownership.
 *
 * **This refuses rather than picking when the answer is not exactly one.** A fallback to the
 * first match would be the same defect wearing a new field name — and the whole point is
 * that an ambiguous answer here is silently wrong rather than visibly broken. Failing is
 * safe in both directions: the spend cap is already built to hold a run when the budget
 * cannot be read (`budget.unreadable`, distinct from over budget), and the Drive sync parks
 * with a reason on the report.
 */

export class OwnerError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'OwnerError';
  }
}

export interface Owner {
  uid: string;
  user: UserDoc;
}

/**
 * The one account flagged `owner: true`.
 *
 * Deliberately without `limit(1)`: the limit is what would hide a second owner, and a second
 * owner is the thing worth knowing about. Four documents is not a query worth optimising.
 */
export async function owner(): Promise<Owner> {
  const snapshot = await db.collection(COLLECTIONS.users).where('owner', '==', true).get();

  if (snapshot.empty) {
    throw new OwnerError(
      'No user document carries `owner: true`. Operational settings — the spend cap, ' +
        'retention, the Drive folder — have no account to read them from. Set the flag on ' +
        "the account that owns this deployment; it cannot be set from the app, by design.",
    );
  }
  if (snapshot.size > 1) {
    throw new OwnerError(
      `${snapshot.size} user documents carry \`owner: true\` (${snapshot.docs
        .map((d) => d.id)
        .join(', ')}). Refusing to choose between them: whose spend cap is enforced and ` +
        'whose Drive is written to must not depend on query order.',
    );
  }

  const document = snapshot.docs[0]!;
  return { uid: document.id, user: document.data() as UserDoc };
}

/**
 * The owner's settings, or `undefined` when they cannot be determined.
 *
 * For the callers that already treat a missing setting as "use the default" and would rather
 * carry on than stop — `autoFilePath` queues the task either way, retention falls back to
 * seven days. The ones where guessing would be unsafe call `owner()` and let it throw.
 */
export async function ownerSettings(): Promise<UserSettings | undefined> {
  try {
    return (await owner()).user.settings;
  } catch {
    return undefined;
  }
}
