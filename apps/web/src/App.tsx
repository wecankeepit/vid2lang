import { Navigate, Route, Routes } from 'react-router-dom';
import { Gate } from './components/Gate.js';
import { Layout } from './components/Layout.js';
import Search from './routes/Search.js';
import NewJob from './routes/NewJob.js';
import Jobs from './routes/Jobs.js';
import JobDetail from './routes/JobDetail.js';
import Reports from './routes/Reports.js';
import ReportDetail from './routes/ReportDetail.js';
import { WatchSubtitles } from './routes/WatchSubtitles.js';
import Compare from './routes/Compare.js';
import Settings from './routes/Settings.js';
import OwnSettings from './routes/OwnSettings.js';
import { useAuth } from './lib/auth.js';
import ConnectOpenRouter from './routes/ConnectOpenRouter.js';
import SharedReports from './routes/SharedReports.js';
import NotFound from './routes/NotFound.js';

function SettingsForThem() {
  return useAuth().library ? <OwnSettings /> : <Settings />;
}

export function App() {
  return (
    <Routes>
      <Route path="shared/:token" element={<SharedReports />} />
      <Route element={<Gate><Layout /></Gate>}>
        <Route index element={<Navigate to="/jobs/new" replace />} />
        <Route path="search" element={<Search />} />
        <Route path="jobs/new" element={<NewJob />} />
        <Route path="jobs" element={<Jobs />} />
        <Route path="jobs/:jobId" element={<JobDetail />} />
        <Route path="reports" element={<Reports />} />
        <Route path="reports/:videoId/:engine" element={<ReportDetail />} />
        <Route path="reports/:videoId/:engine/watch" element={<WatchSubtitles />} />
        <Route path="settings" element={<SettingsForThem />} />
        <Route path="connect/openrouter" element={<ConnectOpenRouter />} />
        <Route path="compare" element={<Compare />} />
        <Route path="compare/:videoId" element={<Compare />} />
        <Route path="*" element={<NotFound />} />
      </Route>
    </Routes>
  );
}
