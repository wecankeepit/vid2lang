import { useAuth } from '../lib/auth.js';

/** For somebody who can read the shared archive and also has a library of their own. */
export function ArchiveSwitch() {
  const { archive, profile, showArchive } = useAuth();
  if (!archive) {
    // On the allowlist with no library to work in: say why nothing new can be started.
    return profile && profile.owner !== true && profile.allowlisted === true ? (
      <p className="notice">You can read everything in this archive. Only its owner can add to it.</p>
    ) : null;
  }
  return archive === 'own' ? (
    <p className="notice">
      You are in your own library, where new reports run on your own keys.{' '}
      <button type="button" className="link" onClick={() => showArchive('theirs')}>
        Read the shared archive
      </button>
    </p>
  ) : (
    <p className="notice">
      You are reading the shared archive. Only its owner can add to it.{' '}
      <button type="button" className="link" onClick={() => showArchive('own')}>
        Go to your own library
      </button>
    </p>
  );
}
