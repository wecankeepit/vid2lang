/**
 * Pure helpers for signing in with an emailed link. Kept away from `firebase.ts` (which reaches
 * Firebase at import time) so they can be tested without it.
 */

/** Where the browser keeps the address a link was sent to, so the same browser can finish it. */
export const EMAIL_FOR_SIGN_IN = 'vid2lang.email-for-sign-in';

/**
 * Said on the email form to everyone. It does not say whether any address is on the list: a form
 * that answers differently for listed and unlisted addresses is a way to find out who is invited.
 */
export const EMAIL_LINK_NOTE =
  'Only invited addresses can sign in. If you were invited, use the address the invitation went to.';

/** What Firebase needs to build the link: it comes back to the app's root, finishing in the page. */
export function actionCodeSettings(origin: string): { url: string; handleCodeInApp: true } {
  return { url: `${origin.replace(/\/+$/, '')}/`, handleCodeInApp: true };
}

/** A plausible address, trimmed. Anything else is refused before an email is requested. */
export function cleanEmail(raw: string): string | null {
  const email = raw.trim();
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) && email.length <= 254 ? email : null;
}

/** What to tell someone when sending or finishing a link fails. */
export function linkErrorMessage(code: string | undefined, fallback: string): string {
  switch (code) {
    case 'auth/invalid-email':
      return 'That does not look like an email address.';
    case 'auth/expired-action-code':
      return 'That sign-in link has expired. Ask for a new one.';
    case 'auth/invalid-action-code':
      return 'That sign-in link is not valid any more. It may already have been used. Ask for a new one.';
    case 'auth/too-many-requests':
      return 'Too many attempts. Wait a few minutes and try again.';
    case 'auth/operation-not-allowed':
      return 'Signing in by email link is not turned on yet.';
    case 'auth/unauthorized-continue-uri':
      return 'This site is not an authorised sign-in domain yet.';
    case 'auth/internal-error':
    case 'auth/admin-restricted-operation':
    case 'auth/blocking-function-error-response':
      // Neutral on purpose: it must not say whether an address is on the list.
      return 'This address cannot sign in here. Only invited addresses can sign in.';
    default:
      return fallback;
  }
}
