import { useEffect, useRef, useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { finishOpenRouterConnect, messageFor } from '../lib/callables.js';
import { callbackParams } from '../lib/connections.js';

/**
 * Where OpenRouter sends the person back to after they approve (or decline) on its page.
 *
 * The one-time `code` in the address is exchanged on the server together with a secret the
 * browser never held, so it is worth nothing to anyone reading the address bar or the history
 * afterwards. It is single-use, so the exchange is guarded to run once however many times
 * React runs this effect, and the address is replaced as soon as it has been read.
 */
export default function ConnectOpenRouter() {
  const location = useLocation();
  const navigate = useNavigate();
  const [message, setMessage] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const params = callbackParams(location.search);
    // Out of the address bar and the history before anything else happens.
    window.history.replaceState(null, '', location.pathname);
    if (!params) {
      navigate('/settings', { replace: true });
      return;
    }
    if ('denied' in params) {
      setFailed(true);
      setMessage('OpenRouter was not connected: the request was declined or did not come back complete.');
      return;
    }
    setMessage('Connecting your OpenRouter account…');
    finishOpenRouterConnect(params.code, params.state).then(
      () => navigate('/settings', { replace: true }),
      (err) => {
        setFailed(true);
        setMessage(messageFor(err));
      },
    );
  }, [location, navigate]);

  return (
    <section className="page">
      <h1>Connect OpenRouter</h1>
      <p className={failed ? 'error' : 'muted'}>{message ?? 'One moment…'}</p>
      {failed ? <Link to="/settings">Back to settings</Link> : null}
    </section>
  );
}
