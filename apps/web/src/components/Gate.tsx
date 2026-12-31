import { useState, type ReactNode } from 'react';
import { useAuth } from '../lib/auth.js';
import { EMAIL_LINK_NOTE } from '../lib/emailLink.js';

/**
 * Everything past this component assumes somebody with a library to read: the shared one, or one
 * of their own. The four states before that
 * are rendered here rather than scattered through the pages.
 */
export function Gate({ children }: { children: ReactNode }) {
  const { state, error, user, signIn, signOut, sendLink, linkNeedsEmail, finishLink, libraryOpen } =
    useAuth();
  const [email, setEmail] = useState('');
  const [sent, setSent] = useState(false);

  if (state === 'loading') {
    return <Panel title="Loading…" />;
  }

  if (state === 'unconfigured') {
    return (
      <Panel title="Not configured yet">
        <p>{error}</p>
        <p>
          No Firebase project exists yet. Until it does, start the emulator suite with{' '}
          <code>pnpm emulators</code> and set <code>VITE_USE_EMULATORS=true</code>.
        </p>
      </Panel>
    );
  }

  if (state === 'signed-out') {
    return (
      <Panel title="vid2lang" open>
        <p data-part="sign-in">Turn YouTube video into compact, portable language.</p>
        {libraryOpen ? (
          <>
            <p>
              Sign in with any Google account; no invitation is needed. You then have a private
              library of your own, and vid2lang works with your own Gemini key, so Google bills you
              for what you use and this site charges nothing. A YouTube key and a Filmot key add
              looking up channels and searching what was said in videos.
            </p>
            <p className="muted small">
              Google tells this site your name, your e-mail address and your picture. Your keys are
              kept encrypted on its server, and you can delete everything at any time.
            </p>
          </>
        ) : null}
        {/*
          A failed sign-in has to say so here. Returning to this button with no message is
          what made a blocked pop-up look like an infinite loop in production: the user
          clicks, something happens, and they are back where they started with nothing to
          read.
        */}
        {error ? <p className="error">{error}</p> : null}
        <button type="button" onClick={() => void signIn().catch(() => undefined)}>
          Sign in with Google
        </button>
        {/*
          Email link, for an address on the allowlist. Never a password. The same person signs
          in as the same user either way: Firebase links the two by address.
        */}
        <p className="muted small">
          {libraryOpen ? 'or, if you were invited to the shared library, ' : 'or '}get a sign-in link
          by email
        </p>
        {libraryOpen ? null : <p className="muted small">{EMAIL_LINK_NOTE}</p>}
        {linkNeedsEmail ? (
          <p className="muted small">
            Confirm the address this link was sent to, to finish signing in.
          </p>
        ) : null}
        {sent ? (
          <p>Check your inbox for the link, and open it in this browser.</p>
        ) : (
          <div className="key-create">
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              aria-label="Email address"
              autoComplete="email"
            />
            <button
              type="button"
              disabled={!email.trim()}
              onClick={() =>
                void (linkNeedsEmail ? finishLink(email) : sendLink(email).then(() => setSent(true))).catch(
                  () => undefined,
                )
              }
            >
              {linkNeedsEmail ? 'Finish signing in' : 'Email me a link'}
            </button>
          </div>
        )}
      </Panel>
    );
  }

  if (state === 'not-allowlisted') {
    return (
      <Panel title="Not open to this account">
        <p>
          Signed in as <strong>{user?.email}</strong>, but this account has not been invited, so it
          can read nothing here.
        </p>
        {error ? <p className="muted">{error}</p> : null}
        <button type="button" onClick={() => void signOut()}>
          Sign out
        </button>
      </Panel>
    );
  }

  return <>{children}</>;
}

/** `open`: nothing in it is a person's own, so the prompt box may tell a model what it says. */
function Panel({ title, open, children }: { title: string; open?: boolean; children?: ReactNode }) {
  return (
    <main className="panel" data-public={open || undefined}>
      <h1>{title}</h1>
      {children}
    </main>
  );
}
