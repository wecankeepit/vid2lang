import { defineString } from 'firebase-functions/params';

/**
 * Who is allowed in.
 *
 * A parameter rather than a hardcoded constant so the list can change without a code change,
 * and a plain string parameter rather than a secret because an email address is not one — it
 * appears in the plan, and hiding it would only make the deploy interactive for no gain.
 *
 * The default keeps `firebase deploy` non-interactive. Changing who is on the list is a
 * redeploy, which for a single-user archive is the right trade: the list is small, changes
 * approximately never, and an out-of-band edit to a live allowlist is exactly the kind of
 * thing that should leave a commit behind.
 */
export const ALLOWLIST_EMAILS = defineString('ALLOWLIST_EMAILS', {
  default: 'you@example.com',
  description: 'Comma-separated email addresses that may use vid2lang.',
});

/**
 * Is this the address of someone allowed in?
 *
 * An unverified address is never a match. Google sign-in verifies the address it hands over,
 * but other providers do not, and matching on an unverified string would let anyone claim
 * the owner's address and be let in.
 */
export function isAllowlisted(
  email: string | undefined | null,
  emailVerified: boolean | undefined,
  list: string = ALLOWLIST_EMAILS.value(),
): boolean {
  if (!email || !emailVerified) return false;
  const normalized = email.trim().toLowerCase();
  return parseAllowlist(list).includes(normalized);
}

export function parseAllowlist(list: string): string[] {
  return list
    .split(',')
    .map((entry) => entry.trim().toLowerCase())
    .filter(Boolean);
}
