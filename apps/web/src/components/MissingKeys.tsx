import { Link } from 'react-router-dom';
import type { LibraryKeyName } from '@vid2lang/shared';
import { useAuth } from '../lib/auth.js';
import { KEY_HELP } from '../lib/keyHelp.js';

/** Which of a visitor's own keys this page still needs. Nothing for the shared library. */
export function MissingKeys({ names }: { names: LibraryKeyName[] }) {
  const { library } = useAuth();
  const missing = library ? names.filter((name) => !library.keys?.[name]) : [];
  if (!missing.length) return null;
  return (
    <div className="missing-keys" role="note">
      <p>
        <strong>
          This page needs your own {missing.map((name) => KEY_HELP[name].label).join(' and ')} key
          {missing.length > 1 ? 's' : ''}.
        </strong>{' '}
        <Link to="/settings">Add {missing.length > 1 ? 'them' : 'it'} under Settings</Link>
      </p>
      <ul>
        {missing.map((name) => (
          <li key={name}>{KEY_HELP[name].needed}</li>
        ))}
      </ul>
    </div>
  );
}
