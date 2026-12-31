import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import {
  GoogleAuthProvider,
  getRedirectResult,
  isSignInWithEmailLink,
  sendSignInLinkToEmail,
  signInWithEmailLink,
  onAuthStateChanged,
  signInWithPopup,
  signInWithRedirect,
  signOut as fbSignOut,
  type User,
} from 'firebase/auth';
import { doc, onSnapshot } from 'firebase/firestore';
import {
  COLLECTIONS,
  DEFAULT_REPORT_LANGUAGE,
  LIBRARIES,
  LIBRARY_CONFIG_PATH,
  libraryConfigFrom,
  type LibraryDoc,
  type UserDoc,
} from '@vid2lang/shared';
import { auth, db, configError } from './firebase.js';
import { readShelvesOf } from './library.js';
import { EMAIL_FOR_SIGN_IN, actionCodeSettings, cleanEmail, linkErrorMessage } from './emailLink.js';

/**
 * Auth plus the allowlist gate, in one place. Signing in is not access: the gate is
 * `users/{uid}.allowlisted`, set out of band, and the same flag the security rules read.
 * A signed-in account without it sees nothing of the shared archive.
 *
 * What it does see, once `config/library` is open, is the same product over a library of its own
 * (docs/OWN-LIBRARY.md): `library` is then set, and every read and call goes there.
 */

export type AccessState = 'loading' | 'unconfigured' | 'signed-out' | 'not-allowlisted' | 'ready';

interface AuthContextValue {
  user: User | null;
  profile: UserDoc | null;
  state: AccessState;
  /** Set for a visitor working in their own library with their own keys; null otherwise. */
  library: LibraryDoc | null;
  /** Whether anybody with a Google account may start a library of their own. */
  libraryOpen: boolean;
  /**
   * For somebody who may read the owner's archive and also has a library of their own: which of
   * the two the pages show. Null for everybody else, who has only one.
   */
  archive: 'theirs' | 'own' | null;
  showArchive: (which: 'theirs' | 'own') => void;
  /** The language reports are written in, wherever this account's setting for it lives. */
  reportLanguage: string;
  error: string | null;
  signIn: () => Promise<void>;
  signOut: () => Promise<void>;
  /** Email me a sign-in link. Resolves once it has been asked for, not once it is used. */
  sendLink: (email: string) => Promise<void>;
  /** This page was opened from a sign-in link, in a browser that does not know the address. */
  linkNeedsEmail: boolean;
  /** Finish a link sign-in with the address it was sent to. */
  finishLink: (email: string) => Promise<void>;
}

/** Which archive a reader of both last looked at, in this browser. */
const ARCHIVE_CHOICE = 'vid2lang.archive';

const AuthContext = createContext<AuthContextValue | null>(null);

/** Failures that mean "no popup here", as opposed to a real sign-in problem. */
const POPUP_BLOCKED_CODES = new Set([
  'auth/popup-blocked',
  'auth/operation-not-supported-in-this-environment',
]);

/** The user closed it or clicked twice. Not an error worth a message. */
const POPUP_ABANDONED_CODES = new Set([
  'auth/popup-closed-by-user',
  'auth/cancelled-popup-request',
]);

/**
 * Marks that a redirect sign-in is in flight, so an empty result on the way back can be told
 * apart from an ordinary page load. Without it, a redirect that loses its credential looks
 * exactly like never having tried — which is what made this fail as a silent loop rather than
 * as an error.
 */
const REDIRECT_PENDING = 'vid2lang.redirect-pending';

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [profile, setProfile] = useState<UserDoc | null>(null);
  const [authResolved, setAuthResolved] = useState(false);
  const [profileResolved, setProfileResolved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [linkNeedsEmail, setLinkNeedsEmail] = useState(false);
  /** Null until read. A read that fails counts as closed. */
  const [libraryOpen, setLibraryOpen] = useState<boolean | null>(null);
  const [libraryDoc, setLibraryDoc] = useState<LibraryDoc | null>(null);
  const [libraryResolved, setLibraryResolved] = useState(false);
  const [showTheirs, setShowTheirs] = useState(() => localStorage.getItem(ARCHIVE_CHOICE) === 'theirs');

  useEffect(() => {
    if (!db) return;
    return onSnapshot(
      doc(db, LIBRARY_CONFIG_PATH),
      (snapshot) => setLibraryOpen(libraryConfigFrom(snapshot.data()).open),
      () => setLibraryOpen(false),
    );
  }, []);

  useEffect(() => {
    setLibraryDoc(null);
    setLibraryResolved(false);
    if (!db || !user) return;
    return onSnapshot(
      doc(db, LIBRARIES, user.uid),
      (snapshot) => {
        setLibraryDoc((snapshot.data() as LibraryDoc | undefined) ?? null);
        setLibraryResolved(true);
      },
      () => setLibraryResolved(true),
    );
  }, [user]);

  // Opened from an emailed link: finish signing in, then take the link out of the address bar.
  useEffect(() => {
    if (!auth || !isSignInWithEmailLink(auth, window.location.href)) return;
    const stored = readStoredEmail();
    if (!stored) {
      // A link opened on another device or browser: the address cannot be assumed.
      setLinkNeedsEmail(true);
      return;
    }
    void completeLink(stored);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function completeLink(email: string): Promise<void> {
    if (!auth) return;
    try {
      await signInWithEmailLink(auth, email, window.location.href);
      clearStoredEmail();
      setLinkNeedsEmail(false);
      window.history.replaceState(null, '', window.location.pathname);
    } catch (err) {
      setError(linkErrorMessage((err as { code?: string }).code, (err as Error).message ?? 'Sign-in failed.'));
    }
  }

  useEffect(() => {
    if (!auth) {
      setAuthResolved(true);
      return;
    }
    return onAuthStateChanged(auth, (next) => {
      setUser(next);
      setAuthResolved(true);
      if (!next) {
        setProfile(null);
        setProfileResolved(true);
      } else {
        setProfileResolved(false);
      }
    });
  }, []);

  useEffect(() => {
    if (!auth) return;
    const pending = readPending();

    getRedirectResult(auth)
      .then((result) => {
        if (!pending) return;
        clearPending();
        if (!result?.user) {
          /**
           * A redirect went out and came back with nobody. The usual cause is that the auth
           * handler is on a different origin from the app, so the browser partitioned the
           * storage it wrote the credential into. Saying so beats returning to the sign-in
           * button as though nothing happened — which is indistinguishable from a loop.
           */
          setError(
            'Sign-in came back without completing. This usually means the browser blocked ' +
              'storage for the sign-in handler. Try allowing pop-ups and signing in again.',
          );
        }
      })
      .catch((err: Error) => {
        clearPending();
        setError(err.message);
      });
  }, []);

  useEffect(() => {
    if (!db || !user) return;
    const ref = doc(db, COLLECTIONS.users, user.uid);
    return onSnapshot(
      ref,
      (snapshot) => {
        setProfile(snapshot.exists() ? (snapshot.data() as UserDoc) : null);
        setProfileResolved(true);
        setError(null);
      },
      (err) => {
        // A permission error here means the rules refused the read, which is itself the
        // answer: this account is not on the allowlist.
        setProfile(null);
        setProfileResolved(true);
        setError(err.message);
      },
    );
  }, [user]);

  /**
   * New work in the archive runs on its owner's keys, so only its owner may start it. Everybody
   * else works in a library of their own; those on the allowlist may still read the archive.
   */
  const reader = profile?.allowlisted === true;
  const isOwner = reader && profile?.owner === true;
  // Somebody who already has a library keeps it, and may empty it, when it closes.
  const mayHaveLibrary = libraryOpen === true || libraryDoc !== null;

  const state: AccessState = configError
    ? 'unconfigured'
    : !authResolved || (user !== null && !profileResolved)
      ? 'loading'
      : !user
        ? 'signed-out'
        : isOwner
          ? 'ready'
          : libraryOpen === null || !libraryResolved
            ? 'loading'
            : reader || mayHaveLibrary
              ? 'ready'
              : 'not-allowlisted';

  const archive = state === 'ready' && reader && mayHaveLibrary ? (showTheirs ? 'theirs' : 'own') : null;
  const visitor =
    state === 'ready' && user && !isOwner && mayHaveLibrary && archive !== 'theirs' ? user.uid : null;
  // During render, so that the first page below already reads from the right place.
  readShelvesOf(visitor);

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      profile,
      state,
      library: visitor ? (libraryDoc ?? { uid: visitor }) : null,
      libraryOpen: libraryOpen === true,
      archive,
      showArchive: (which) => {
        localStorage.setItem(ARCHIVE_CHOICE, which);
        setShowTheirs(which === 'theirs');
        // The two hold different reports, so a page open on one of them has nothing to show.
        window.location.assign('/reports');
      },
      reportLanguage:
        (visitor ? libraryDoc?.language : profile?.settings?.reportLanguage) ||
        DEFAULT_REPORT_LANGUAGE,
      error: error ?? configError,
      signIn: async () => {
        if (!auth) throw new Error(configError ?? 'Firebase is not configured.');
        const provider = new GoogleAuthProvider();
        provider.setCustomParameters({ prompt: 'select_account' });

        setError(null);

        /**
         * Redirect only when it is asked for, never as an automatic fallback.
         *
         * Falling back silently is what turned a blocked pop-up into an apparent infinite
         * loop in production: the app is on your-project-id.web.app and the auth handler is on
         * firebaseapp.com, so the redirect round trip is cross-site, the credential lands in
         * partitioned storage, and the user comes back signed out. Telling them the pop-up
         * was blocked is both true and actionable; redirecting them into a loop is neither.
         */
        if (import.meta.env.VITE_AUTH_FLOW === 'redirect') {
          markPending();
          await signInWithRedirect(auth, provider);
          return;
        }

        try {
          await signInWithPopup(auth, provider);
        } catch (err) {
          const code = (err as { code?: string }).code ?? '';
          if (POPUP_ABANDONED_CODES.has(code)) return;
          const message = POPUP_BLOCKED_CODES.has(code)
            ? 'The sign-in pop-up was blocked. Allow pop-ups for this site and try again.'
            : ((err as Error).message ?? 'Sign-in failed.');
          // Onto the context as well as thrown: the sign-in button renders from state, and a
          // rejected promise nobody reads is how this failed silently the first time.
          setError(message);
          throw new Error(message);
        }
      },
      signOut: async () => {
        if (auth) await fbSignOut(auth);
      },
      sendLink: async (raw: string) => {
        if (!auth) throw new Error(configError ?? 'Firebase is not configured.');
        const email = cleanEmail(raw);
        setError(null);
        if (!email) {
          const message = linkErrorMessage('auth/invalid-email', 'Enter an email address.');
          setError(message);
          throw new Error(message);
        }
        try {
          await sendSignInLinkToEmail(auth, email, actionCodeSettings(window.location.origin));
          storeEmail(email);
        } catch (err) {
          const message = linkErrorMessage((err as { code?: string }).code, (err as Error).message ?? 'Could not send the link.');
          setError(message);
          throw new Error(message);
        }
      },
      linkNeedsEmail,
      finishLink: async (raw: string) => {
        const email = cleanEmail(raw);
        setError(null);
        if (!email) {
          setError(linkErrorMessage('auth/invalid-email', 'Enter an email address.'));
          return;
        }
        await completeLink(email);
      },
    }),
    [user, profile, state, error, linkNeedsEmail, visitor, archive, libraryDoc, libraryOpen],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

function readStoredEmail(): string | null {
  try {
    return localStorage.getItem(EMAIL_FOR_SIGN_IN);
  } catch {
    return null;
  }
}

function storeEmail(email: string): void {
  try {
    localStorage.setItem(EMAIL_FOR_SIGN_IN, email);
  } catch {
    // Without it the link will ask for the address again, which is all that is lost.
  }
}

function clearStoredEmail(): void {
  try {
    localStorage.removeItem(EMAIL_FOR_SIGN_IN);
  } catch {
    // As above.
  }
}

function markPending(): void {
  try {
    sessionStorage.setItem(REDIRECT_PENDING, '1');
  } catch {
    // Private browsing, or storage disabled. The redirect still works; only the diagnosis
    // afterwards is lost, which is not worth failing the sign-in over.
  }
}

function readPending(): boolean {
  try {
    return sessionStorage.getItem(REDIRECT_PENDING) === '1';
  } catch {
    return false;
  }
}

function clearPending(): void {
  try {
    sessionStorage.removeItem(REDIRECT_PENDING);
  } catch {
    // As above.
  }
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error('useAuth must be used inside <AuthProvider>');
  return value;
}
