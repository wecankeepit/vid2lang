import { isAllowlisted } from './allowlist.js';

/**
 * Who may be let in, by how they arrived (docs/MULTI-USER.md §3.6).
 *
 * Two ways in exist: Google, and an emailed sign-in link. **They are held to different
 * standards, on purpose.**
 *
 * Google sign-in has never refused anyone. It creates a profile that grants nothing
 * (`allowlisted: false`), and the app tells that person plainly that they are not on the
 * list. That stays exactly as it is.
 *
 * An email link is different in kind. There is no consent screen and no account the person
 * already had: anyone who can read an inbox can mint an account for it. So the blocking
 * functions **refuse** a link sign-in for any address that is not allowed in, rather than
 * creating a profile for it. An address is allowed in by the `ALLOWLIST_EMAILS` parameter
 * (verified) or by a flag already on its user document, the same two sources Google uses.
 *
 * **One person, one account.** Google and an email link can both name the same address, and
 * left alone the two would be two uids, two libraries and two ledgers for one human. The
 * project setting "Link accounts that use the same email" makes Firebase Auth sign both in
 * as the same user, and that is the setting this is meant to run with. This is the backstop
 * for when it is not: a *new* account whose address already belongs to another is refused with
 * a message to use the way they signed in before, whichever provider it is. Linking is the
 * design; the refusal is what stops a split if the setting is ever wrong.
 */

/** Google's own provider ids, as Identity Platform reports them. */
const GOOGLE = 'google.com';

export type ProviderKind = 'google' | 'other';

/** What kind of sign-in this is. Anything that is not clearly Google is held to the stricter rule. */
export function providerKind(event: {
  credential?: { providerId?: string } | null;
  additionalUserInfo?: { providerId?: string } | null;
}): ProviderKind {
  const id = event.credential?.providerId ?? event.additionalUserInfo?.providerId;
  return id === GOOGLE ? 'google' : 'other';
}

export interface SignInFacts {
  kind: ProviderKind;
  email: string | null | undefined;
  emailVerified: boolean | undefined;
  /** The `allowlisted` flag already on this user's document, if they have one. */
  flagged: boolean;
  /** Another account (a different uid) that already holds this address, if any. */
  otherAccountWithEmail: boolean;
  /** Creating the account now (`beforeUserCreated`), as opposed to signing in to an existing one. */
  creating: boolean;
}

export type SignInDecision =
  | { allow: true }
  | { allow: false; code: 'permission-denied' | 'already-exists'; message: string };

export const NOT_ON_THE_LIST =
  'This address is not on the allowlist. Ask the owner of this library to add it.';
export const ONE_ACCOUNT =
  'This address already has an account. Sign in the way you did before; one address is one account.';

export function decideSignIn(facts: SignInFacts, list?: string): SignInDecision {
  // A second account for an address that already has one is a split, whoever is asking.
  if (facts.creating && facts.otherAccountWithEmail) {
    return { allow: false, code: 'already-exists', message: ONE_ACCOUNT };
  }
  if (facts.kind === 'google') return { allow: true };

  const byParameter = list === undefined
    ? isAllowlisted(facts.email, facts.emailVerified)
    : isAllowlisted(facts.email, facts.emailVerified, list);
  if (byParameter || facts.flagged) return { allow: true };
  return { allow: false, code: 'permission-denied', message: NOT_ON_THE_LIST };
}
