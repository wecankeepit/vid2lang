import { NavLink, Outlet, useLocation, matchPath } from 'react-router-dom';
import { ShareReports } from './ShareReports.js';
import { useAuth } from '../lib/auth.js';
import { ErrorBoundary } from './ErrorBoundary.js';

const NAV = [
  { to: '/search', label: 'Search' },
  { to: '/jobs/new', label: 'New job' },
  { to: '/jobs', label: 'Jobs' },
  { to: '/reports', label: 'Reports' },
  { to: '/compare', label: 'Compare' },
  { to: '/settings', label: 'Settings' },
] as const;

export function Layout() {
  const { user, signOut } = useAuth();
  const location = useLocation();
  const videoId = (matchPath('/reports/:videoId/:engine', location.pathname)
    ?? matchPath('/compare/:videoId', location.pathname))?.params.videoId;
  return (
    <div className="shell">
      <header>
        <span className="brand">vid2lang</span>
        <nav>
          {NAV.map(({ to, label }) => (
            <NavLink key={to} to={to} end={to === '/jobs'}>
              {label}
            </NavLink>
          ))}
        </nav>
        <span className="spacer" />
        {videoId ? <ShareReports key={videoId} videoId={videoId} /> : null}
        <span className="who">{user?.email}</span>
        <button type="button" onClick={() => void signOut()}>
          Sign out
        </button>
      </header>
      <main>
        {/* Inside the header, not around it. A boundary wrapping the whole shell would catch
            the same throws and leave the reader exactly where the crash did: a message where
            the application used to be, with no way out but the URL bar. Keyed on the path so
            navigating away from a page that failed clears it. */}
        <ErrorBoundary resetKey={location.pathname}>
          <Outlet />
        </ErrorBoundary>
      </main>
    </div>
  );
}
