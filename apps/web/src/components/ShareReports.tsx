import { useEffect, useRef, useState } from 'react';
import { manageReportShare } from '../lib/sharing.js';
import { messageFor } from '../lib/callables.js';

export function ShareReports({ videoId }: { videoId: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [token, setToken] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState('');
  const url = token ? `${window.location.origin}/shared/${token}` : '';
  useEffect(() => {
    let cancelled = false;
    manageReportShare(videoId, 'get')
      .then((result) => { if (!cancelled) setToken(result.token); })
      .catch((error) => { if (!cancelled) setNotice(messageFor(error)); })
      .finally(() => { if (!cancelled) setBusy(false); });
    return () => { cancelled = true; };
  }, [videoId]);
  async function update(action: 'create' | 'revoke') {
    setBusy(true);
    setNotice('');
    try {
      const result = await manageReportShare(videoId, action);
      setToken(result.token);
      if (action === 'revoke') setNotice('Sharing stopped. The old link no longer works.');
    } catch (error) { setNotice(messageFor(error)); }
    finally { setBusy(false); }
  }
  return <>
    <button type="button" data-public data-part="sharing" onClick={() => dialog.current?.showModal()}>Share</button>
    <dialog ref={dialog} className="share-dialog" aria-labelledby="share-title">
      <h2 id="share-title">Share this video’s reports</h2>
      <p>Anyone with the link can read this video’s existing reports without signing in. Updates to those reports appear here too.</p>
      {url ? <>
        <label htmlFor="share-url">Read-only link</label>
        <input id="share-url" value={url} readOnly onFocus={(event) => event.target.select()} />
        <div className="summary">
          <button type="button" disabled={busy} onClick={async () => {
            try { await navigator.clipboard.writeText(url); setNotice('Link copied.'); }
            catch { setNotice('Select and copy the link above.'); }
          }}>Copy link</button>
          <button type="button" disabled={busy} onClick={() => void update('revoke')}>Stop sharing</button>
        </div>
      </> : <button type="button" disabled={busy} onClick={() => void update('create')}>
        {busy ? 'Loading…' : 'Create share link'}
      </button>}
      <p role="status">{notice}</p>
      <button type="button" onClick={() => dialog.current?.close()}>Close</button>
    </dialog>
  </>;
}
