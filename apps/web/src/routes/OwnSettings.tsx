import { useState } from 'react';
import {
  LIBRARY_KEY_NAMES,
  languageName,
  type LibraryDoc,
  type LibraryKeyName,
} from '@vid2lang/shared';
import { ArchiveSwitch } from '../components/ArchiveSwitch.js';
import { useAuth } from '../lib/auth.js';
import { messageFor } from '../lib/callables.js';
import { formatDate } from '../lib/format.js';
import { KEY_HELP } from '../lib/keyHelp.js';
import {
  deleteLibrary,
  removeLibraryKey,
  saveLibraryKey,
  setLibraryLanguage,
} from '../lib/library.js';

const LANGUAGES = [
  'en', 'ar', 'bn', 'de', 'el', 'es', 'fa', 'fr', 'he', 'hi', 'id', 'it', 'ja', 'ko', 'nl', 'pl',
  'pt', 'ru', 'sv', 'sw', 'ta', 'th', 'tr', 'uk', 'ur', 'vi', 'zh',
];

/** Settings for a visitor: their keys, their language, and the way out. */
export default function OwnSettings() {
  const { library, reportLanguage } = useAuth();
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  return (
    <section className="page">
      <h1 data-public data-part="settings">Settings</h1>
      <ArchiveSwitch />

      <h2 data-public data-part="own-keys">Your keys</h2>
      <p>
        vid2lang works with your own accounts at Google and Filmot. What it does for you is billed
        to you by them, and nothing is charged by this site.
      </p>
      {LIBRARY_KEY_NAMES.map((name) => (
        <OwnKey key={name} name={name} saved={library?.keys?.[name]} />
      ))}

      <h2>Where your keys and reports are kept</h2>
      <ul className="plain-words">
        <li>
          Your keys are kept on this site&rsquo;s server at Google Cloud, encrypted, and never in
          your browser. The server opens a key only while it does something you asked for, and never
          shows it again, not even to you: this page sees the last four characters.
        </li>
        <li>Your reports are in a library of your own. No other visitor can open it.</li>
        <li>
          The person who runs this site has the technical means to reach both. If you would rather
          not rely on that, make keys just for vid2lang, set a spending limit on them at Google, and
          delete them there when you are done.
        </li>
        <li>
          A file you drop on New job goes from your browser straight to Google, under your own key.
          It is deleted there once its reports are finished, and Google deletes any file after two
          days.
        </li>
        <li>
          Videos and what you ask about them are sent to Google under your key, so Google&rsquo;s
          terms for your account apply. On a free Gemini key Google may use them to improve its
          products.
        </li>
      </ul>

      <h2>Language of your reports</h2>
      <p className="muted">
        New reports are written in this language, with a translation of what was said beside the
        original words.
      </p>
      <select
        aria-label="Language of your reports"
        value={reportLanguage}
        disabled={saving}
        onChange={(e) => {
          setSaving(true);
          setError(null);
          setLibraryLanguage(e.target.value)
            .catch((err) => setError(messageFor(err)))
            .finally(() => setSaving(false));
        }}
      >
        {[...new Set([...LANGUAGES, reportLanguage])].map((code) => (
          <option key={code} value={code}>
            {languageName(code)}
          </option>
        ))}
      </select>
      {error ? <p className="error">{error}</p> : null}

      <DeleteEverything />
    </section>
  );
}

function OwnKey({
  name,
  saved,
}: {
  name: LibraryKeyName;
  saved: NonNullable<LibraryDoc['keys']>[LibraryKeyName];
}) {
  const help = KEY_HELP[name];
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function run(work: Promise<unknown>) {
    setBusy(true);
    setError(null);
    work
      // Out of the page the moment the server has it.
      .then(() => setValue(''))
      .catch((err) => setError(messageFor(err)))
      .finally(() => setBusy(false));
  }

  return (
    <form
      className="own-key"
      onSubmit={(e) => {
        e.preventDefault();
        if (value.trim()) run(saveLibraryKey(name, value.trim()));
      }}
    >
      <h3>
        {help.label}{' '}
        {saved ? (
          <span className="pill done">
            saved, ends in <span className="mono">{saved.last4}</span>
          </span>
        ) : (
          <span className="pill">not added</span>
        )}
      </h3>
      <p className="muted small">
        {help.needed} {help.cost}{' '}
        <a href={help.url} target="_blank" rel="noreferrer">
          Get one: {help.where}
        </a>
      </p>
      <div className="key-create">
        <input
          type="password"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={saved ? 'Paste a new key to replace it' : `Paste your ${help.label} key`}
          aria-label={`${help.label} key`}
          autoComplete="off"
          spellCheck={false}
        />
        <button type="submit" disabled={busy || !value.trim()}>
          {busy ? 'One moment…' : 'Save'}
        </button>
        {saved ? (
          <button type="button" disabled={busy} onClick={() => run(removeLibraryKey(name))}>
            Remove
          </button>
        ) : null}
      </div>
      {saved?.savedAt ? (
        <p className="muted small">Added {formatDate(saved.savedAt.toDate().toISOString())}</p>
      ) : null}
      {error ? <p className="error" role="alert">{error}</p> : null}
    </form>
  );
}

function DeleteEverything() {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  return (
    <>
      <h2>Delete everything</h2>
      {asking ? (
        <div className="confirm" role="dialog" aria-labelledby="delete-all">
          <h2 id="delete-all">Delete your whole library?</h2>
          <p>
            This removes your keys, all your reports, transcripts and jobs from this site, and stops
            every link you shared. It cannot be undone. Your keys keep working at Google and
            RapidAPI until you delete them there.
          </p>
          <div className="confirm-actions">
            <button type="button" disabled={busy} onClick={() => setAsking(false)}>
              Cancel
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() => {
                setBusy(true);
                setError(null);
                deleteLibrary()
                  .then(() => {
                    setAsking(false);
                    setNotice('Everything of yours has been deleted from this site.');
                  })
                  .catch((err) => setError(messageFor(err)))
                  .finally(() => setBusy(false));
              }}
            >
              {busy ? 'Deleting…' : 'Delete everything'}
            </button>
          </div>
        </div>
      ) : (
        <>
          <p className="muted">Your keys, reports, transcripts, jobs and shared links.</p>
          <button type="button" className="danger" onClick={() => setAsking(true)}>
            Delete everything of mine
          </button>
        </>
      )}
      {notice ? <p role="status">{notice}</p> : null}
      {error ? <p className="error" role="alert">{error}</p> : null}
    </>
  );
}
