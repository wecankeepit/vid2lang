import { useEffect, useState } from 'react';
import {
  API_SCOPES,
  API_SCOPE_DESCRIPTIONS,
  maskedApiKey,
  type ApiKeySummary,
  type ApiScope,
} from '@vid2lang/shared';
import {
  connectOpenRouterWithKey,
  createApiKey,
  disconnectOpenRouter,
  listApiKeys,
  messageFor,
  revokeApiKey,
  startOpenRouterConnect,
} from '../lib/callables.js';
import {
  bucketFor,
  bucketSentence,
  parseSpendCap,
  spendLimitView,
  currentRoute,
  openrouterCard,
  showRouteToggle,
} from '../lib/connections.js';
import { setInferenceRoute, setSpendCap } from '../lib/connectionsWrite.js';
import { ArchiveSwitch } from '../components/ArchiveSwitch.js';
import { useAuth } from '../lib/auth.js';
import {
  chooseDriveFolder,
  forgetDriveFolders,
  watchDriveFolders,
  type DriveFolders,
} from '../lib/drive.js';
import { formatDate } from '../lib/format.js';

/**
 * API keys.
 *
 * The one page in this app whose job is to show something exactly once. A key is generated
 * on the server, returned in the response, and never stored anywhere readable again — so if
 * the reader closes this panel without copying it, the only remedy is a new key. The page
 * says so before they create one, not after.
 */
/**
 * Where finished reports are copied in Google Drive.
 *
 * A dropdown rather than a box to paste a folder link into. Drive does not show a folder id
 * anywhere a person would find it, so a text box means asking someone to dig one out of a
 * URL — and a wrong one is not discovered until the first write fails, which on this design
 * is silently, in a log, on a machine nobody is watching.
 *
 * The list comes from the worker, which is the only part of this system holding a Google
 * token. That is also why the empty state names a command: nothing the browser can do will
 * populate this, and saying so is more useful than an empty `<select>`.
 */
function DriveFolder() {
  const { user, profile } = useAuth();
  /**
   * Drive is the owner's, not each account's. The worker holds exactly one person's Google
   * token, so a folder chosen by anyone else could not be written to even if the setting
   * were saved — and a dropdown that appears to work and silently does nothing is the
   * failure class this project spent a day removing. Said rather than hidden: three people
   * are about to see this section, and "why is there no Drive option" is a worse question
   * than "this copies to the owner's Drive".
   */
  const isOwner = profile?.owner === true;
  const [available, setAvailable] = useState<DriveFolders | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const chosenId = profile?.settings?.driveFolderId ?? '';
  const chosenPath = profile?.settings?.driveFolderPath ?? '';

  useEffect(() => {
    if (!user) return;
    // Subscribed rather than fetched once, so running `vid2lang-worker drive folders` fills
    // the dropdown while this page is open instead of after a reload nobody thinks to do.
    return watchDriveFolders(user.uid, setAvailable, (err) => setError(err.message));
  }, [user]);

  async function onChoose(value: string) {
    if (!user) return;
    setSaving(true);
    setError(null);
    try {
      const folder = (available?.folders ?? []).find((f) => f.id === value);
      await chooseDriveFolder(user.uid, folder ?? null);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setSaving(false);
    }
  }

  async function onForget() {
    if (!user) return;
    // Confirmed because the list cannot be rebuilt from the browser: the worker holds the
    // Google token, so getting it back means running a command on the machine that has one.
    const sure = window.confirm(
      'Remove the copy of your Drive folder names from vid2lang? Reports already copied stay ' +
        'where they are. To choose a different folder later, run `vid2lang-worker drive folders` ' +
        'again.',
    );
    if (!sure) return;
    setError(null);
    try {
      await forgetDriveFolders(user.uid);
    } catch (err) {
      setError(messageFor(err));
    }
  }

  if (!isOwner) {
    return (
      <>
        <h2 data-public>Google Drive</h2>
        <p className="muted">
          Reports are copied to the Google Drive of the account that owns this library, not to
          yours. This library is shared, so there is one destination rather than one each —
          and the worker holds one person&rsquo;s Drive credentials, so a folder chosen here
          could not be written to. Everything else on this page is yours.
        </p>
      </>
    );
  }

  return (
    <>
      <h2 data-public>Google Drive</h2>
      <p className="muted">
        Every report&rsquo;s PDF is copied into this folder, laid out by channel like{' '}
        <code>~/vid2lang/reports</code>. Choosing one copies what is already in the archive as
        well as what comes next. Leave it unset and nothing is written to Drive.
      </p>

      {error ? <p className="error">{error}</p> : null}
      {available?.error ? (
        // The worker&rsquo;s own reason, carried here rather than left in a log on a machine
        // nobody is looking at. A locked keyring or a revoked grant needs a person.
        <p className="error">The worker could not read Drive: {available.error}</p>
      ) : null}

      {available === undefined ? (
        <p className="muted">Loading&hellip;</p>
      ) : !available?.folders.length ? (
        <p className="muted">
          No folder list yet. The worker publishes it &mdash; run{' '}
          <code>vid2lang-worker drive folders</code> on the machine that has Drive access.
        </p>
      ) : (
        <div className="key-create">
          <select
            value={chosenId}
            disabled={saving}
            aria-label="Drive folder"
            onChange={(e) => onChoose(e.target.value)}
          >
            <option value="">Do not copy to Drive</option>
            {available.folders.map((folder) => (
              <option key={folder.id} value={folder.id}>
                {folder.path}
              </option>
            ))}
          </select>
          {saving ? <span className="muted small">Saving&hellip;</span> : null}
        </div>
      )}

      {chosenId ? (
        <p className="muted small">
          Copying to <strong>{chosenPath || chosenId}</strong>. The worker does this a few
          times an hour; a report appears shortly after its PDF does.
        </p>
      ) : null}

      {available?.folders.length ? (
        <p className="muted small">
          {/* Said rather than left to be inferred from behaviour. The dropdown is not a live
              view of Drive — it is a copy of your folder names, taken once and kept here
              until it is removed, and it is the only part of this feature that holds
              anything about your Drive beyond the one folder you pick. */}
          The list above is a snapshot of your Drive folder names, read{' '}
          {formatDate(available.refreshedAt ?? '')} and stored in vid2lang. It is deleted once
          you choose a folder.{' '}
          <button type="button" className="link" onClick={onForget}>
            Remove it now
          </button>
        </p>
      ) : null}
    </>
  );
}

/**
 * Which AI your account runs on (docs/MULTI-USER.md §1, §3.2).
 *
 * Connecting OpenRouter sends the person to OpenRouter to approve a key made for vid2lang with
 * a spending limit and an expiry, and brings them back here. The key is encrypted on the
 * server and is never sent to this page again: what is shown is a label, a limit and a date.
 * Pasting a key is there for those who would rather not use the redirect, and the box is
 * emptied the moment it is sent.
 *
 * The route toggle is shown **only to someone who has both** bloomwinnow and OpenRouter.
 * For anyone else it would be a control that does nothing, and saying so is not an
 * explanation worth a place on the page.
 */
function Connections() {
  const { user, profile } = useAuth();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pasted, setPasted] = useState('');
  const [revokeUrl, setRevokeUrl] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [limitText, setLimitText] = useState('');

  const card = openrouterCard(profile);
  const limit = spendLimitView(profile);
  const bucket = bucketFor(profile);
  const route = currentRoute(profile);

  async function onConnect() {
    setBusy(true);
    setError(null);
    try {
      const { url } = await startOpenRouterConnect();
      window.location.assign(url);
    } catch (err) {
      setError(messageFor(err));
      setBusy(false);
    }
  }

  async function onPaste() {
    const key = pasted.trim();
    setPasted('');
    if (!key) return;
    setBusy(true);
    setError(null);
    try {
      await connectOpenRouterWithKey(key);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(false);
    }
  }

  async function onDisconnect() {
    const sure = window.confirm(
      'Disconnect OpenRouter? vid2lang forgets the key. It stays valid at OpenRouter until you delete it there.',
    );
    if (!sure) return;
    setBusy(true);
    setError(null);
    try {
      const result = await disconnectOpenRouter();
      setRevokeUrl(result.revokeUrl);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(false);
    }
  }

  async function onRoute(next: 'auto' | 'openrouter') {
    if (!user) return;
    setSaving(true);
    setError(null);
    try {
      await setInferenceRoute(user.uid, next);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setSaving(false);
    }
  }

  async function onLimit() {
    if (!user) return;
    const usd = parseSpendCap(limitText);
    if (usd === null) {
      setError('Enter a dollar amount from 0 to 10,000, like 10 or 12.50.');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await setSpendCap(user.uid, usd);
      setLimitText('');
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <h2 data-public data-part="own-keys">AI connections</h2>
      <p className="muted">{bucketSentence(bucket)}</p>
      {error ? <p className="error">{error}</p> : null}

      {card ? (
        <div className="connection-card">
          <p>
            <strong>OpenRouter</strong> &mdash; {card.label}
          </p>
          <p className="muted small">
            {card.how}. Limit: {card.limit}. {card.expires}. vid2lang stops at {card.cap}.
          </p>
          {card.expired ? (
            <p className="error">This key has expired. Connect again to use OpenRouter.</p>
          ) : null}
          <button type="button" onClick={onDisconnect} disabled={busy}>
            Disconnect
          </button>
        </div>
      ) : (
        <div className="connection-card">
          <p>
            <strong>OpenRouter</strong> &mdash; not connected
          </p>
          <button type="button" onClick={onConnect} disabled={busy}>
            {busy ? 'Working…' : 'Connect OpenRouter'}
          </button>
          <div className="key-create">
            <input
              type="password"
              value={pasted}
              onChange={(e) => setPasted(e.target.value)}
              placeholder="or paste an OpenRouter key"
              aria-label="OpenRouter key"
              autoComplete="off"
            />
            <button type="button" onClick={onPaste} disabled={busy || !pasted.trim()}>
              Use this key
            </button>
          </div>
        </div>
      )}

      {revokeUrl ? (
        <p className="muted small">
          Disconnected. To delete the key at OpenRouter as well, open{' '}
          <a href={revokeUrl} target="_blank" rel="noreferrer">
            its page there
          </a>
          .
        </p>
      ) : null}

      <div className="connection-card">
        <p>
          <strong>bloomwinnow</strong> &mdash; the AI plans you already pay for
        </p>
        <p className="muted small">
          In a copy of vid2lang that you run yourself, <a href="https://bloomwinnow.web.app">bloomwinnow</a> can ask the
          plans you are signed in to on a computer of your own, instead of a key that is billed for each use. The
          program for that computer is <a href="https://github.com/wecankeepit/onebrowser">onebrowser</a>. The README says how to turn it on.
        </p>
      </div>

      {limit.show ? (
        <div className="connection-card">
          <p>
            <strong>Monthly limit</strong> &mdash; {limit.capUsd === 0 ? 'nothing may be spent' : `${limit.capUsd.toLocaleString(undefined, { style: 'currency', currency: 'USD' })} a month`}
          </p>
          <p className="muted small">
            vid2lang stops asking the paid route once this month&rsquo;s spend, across everything you pay for, reaches it. It counts from the first of each month (UTC).
          </p>
          <div className="key-create">
            <input
              type="text"
              inputMode="decimal"
              value={limitText}
              onChange={(e) => setLimitText(e.target.value)}
              placeholder="new limit in dollars"
              aria-label="Monthly limit in dollars"
            />
            <button type="button" onClick={onLimit} disabled={saving || !limitText.trim()}>
              Set limit
            </button>
          </div>
        </div>
      ) : null}

      {showRouteToggle(profile) ? (
        <fieldset className="key-scopes">
          <legend>Which answers first?</legend>
          <label>
            <input
              type="radio"
              name="route"
              checked={route === 'auto'}
              disabled={saving}
              onChange={() => onRoute('auto')}
            />{' '}
            bloomwinnow first, OpenRouter only when it cannot
          </label>
          <label>
            <input
              type="radio"
              name="route"
              checked={route === 'openrouter'}
              disabled={saving}
              onChange={() => onRoute('openrouter')}
            />{' '}
            OpenRouter only
          </label>
        </fieldset>
      ) : null}
    </>
  );
}

export default function Settings() {
  const [keys, setKeys] = useState<ApiKeySummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [name, setName] = useState('');
  /**
   * What a new key may do. **Starts as nothing, deliberately.**
   *
   * Pre-ticking everything would make the narrow key the one that takes extra work, and the
   * whole point of scopes is that the narrow key is the easy one. The button says what is
   * missing rather than sitting there disabled with no explanation.
   */
  const [scopes, setScopes] = useState<readonly ApiScope[]>([]);
  const [busy, setBusy] = useState(false);
  /** The one and only time this value exists in the browser. */
  const [minted, setMinted] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    listApiKeys()
      .then((result) => setKeys(result.keys))
      .catch((err) => setError(messageFor(err)));
  }, []);

  async function onCreate() {
    setBusy(true);
    setError(null);
    try {
      const result = await createApiKey(name.trim(), scopes);
      setMinted(result.token);
      setCopied(false);
      setName('');
      setScopes([]);
      setKeys((current) => [result.key, ...(current ?? [])]);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(false);
    }
  }

  async function onRevoke(key: ApiKeySummary) {
    // Confirmed because it cannot be undone and because anything using this key stops
    // working the moment it happens — including, quite possibly, something the reader
    // forgot they set up.
    const sure = window.confirm(
      `Revoke "${key.name}"? Anything still using it will start failing immediately.`,
    );
    if (!sure) return;
    setError(null);
    try {
      await revokeApiKey(key.keyId);
      setKeys((current) =>
        (current ?? []).map((k) =>
          k.keyId === key.keyId ? { ...k, revokedAt: new Date().toISOString() } : k,
        ),
      );
    } catch (err) {
      setError(messageFor(err));
    }
  }

  return (
    <section className="page">
      <h1 data-public data-part="settings">Settings</h1>
      <ArchiveSwitch />

      <Connections />

      <DriveFolder />

      <h2 data-public>API keys</h2>
      <p className="muted">
        For scripts, the <code>vid2lang</code> CLI and the MCP server. A key acts as you: the
        allowlist, the monthly spend caps and the batch cap all apply exactly as they do here.
      </p>

      {error ? <p className="error">{error}</p> : null}

      <div className="key-create">
        <input
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="What is this key for? e.g. laptop CLI"
          aria-label="Key name"
          maxLength={80}
        />
        <button type="button" onClick={onCreate} disabled={busy || scopes.length === 0}>
          {busy ? 'Creating…' : 'Create key'}
        </button>
      </div>

      <fieldset className="key-scopes">
        <legend>What may this key do?</legend>
        {API_SCOPES.map((scope) => (
          <label key={scope}>
            <input
              type="checkbox"
              checked={scopes.includes(scope)}
              onChange={(e) =>
                setScopes((current) =>
                  e.target.checked
                    ? [...current, scope]
                    : current.filter((held) => held !== scope),
                )
              }
            />
            <code>{scope}</code> <span className="muted">{API_SCOPE_DESCRIPTIONS[scope]}</span>
          </label>
        ))}
        {scopes.length === 0 ? (
          <p className="muted small">Choose at least one before creating the key.</p>
        ) : null}
      </fieldset>

      {minted ? (
        <div className="minted-key">
          <p>
            <strong>Copy this now.</strong> It is not stored and cannot be shown again — if you
            lose it, revoke it and make another.
          </p>
          <code className="mono">{minted}</code>
          <div>
            <button
              type="button"
              onClick={() => {
                navigator.clipboard?.writeText(minted).then(
                  () => setCopied(true),
                  () => setCopied(false),
                );
              }}
            >
              {copied ? 'Copied' : 'Copy'}
            </button>
            <button type="button" className="link" onClick={() => setMinted(null)}>
              Done
            </button>
          </div>
        </div>
      ) : null}

      {keys === null ? (
        <p className="muted">Loading…</p>
      ) : !keys.length ? (
        <p className="muted">No keys yet.</p>
      ) : (
        <table className="videos">
          <thead>
            <tr>
              <th>Name</th>
              <th>Key</th>
              <th>Can do</th>
              <th>Created</th>
              <th>Last used</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {keys.map((key) => (
              <tr key={key.keyId} className={key.revokedAt ? 'muted' : undefined}>
                <td>{key.name}</td>
                <td className="mono">{maskedApiKey(key)}</td>
                <td className="small">
                  {/* `null` is a key from before scopes existed. It still works and still has
                      full access, and saying so is the point — it is the list of keys someone
                      needs to look at, not a detail to hide behind a dash. */}
                  {key.scopes === null ? (
                    <span className="muted">everything (unscoped)</span>
                  ) : key.scopes.length === 0 ? (
                    <span className="muted">nothing</span>
                  ) : (
                    <code>{key.scopes.join(', ')}</code>
                  )}
                </td>
                <td className="muted small">{formatDate(key.createdAt)}</td>
                <td className="muted small">
                  {/* Worth showing: it is how you tell a key that is in use from one
                      somebody made and forgot, which is the one you actually want to revoke. */}
                  {key.lastUsedAt ? formatDate(key.lastUsedAt) : 'never'}
                </td>
                <td>
                  {key.revokedAt ? (
                    <span className="muted small">revoked</span>
                  ) : (
                    <button type="button" className="link" onClick={() => onRevoke(key)}>
                      revoke
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
