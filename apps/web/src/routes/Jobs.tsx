import { Link } from 'react-router-dom';
import { jobCounts, type Engine, type JobDoc } from '@vid2lang/shared';
import { useJobs } from '../lib/data.js';
import { totalEstimate } from '../lib/jobs.js';
import { formatUsd } from '../lib/format.js';

export default function Jobs() {
  const { data: jobs, loading, error } = useJobs();

  if (loading) return <section className="page"><h1 data-public data-part="jobs">Jobs</h1><p className="muted">Loading…</p></section>;
  if (error) return <section className="page"><h1 data-public data-part="jobs">Jobs</h1><p className="error">{error}</p></section>;

  return (
    <section className="page wide">
      <h1 data-public data-part="jobs">Jobs</h1>
      {!jobs?.length ? (
        <p className="muted">
          No jobs yet. <Link to="/jobs/new">Start one</Link>.
        </p>
      ) : (
        <table className="jobs">
          <thead>
            <tr>
              <th>Source</th>
              <th>Engines</th>
              <th>Videos</th>
              <th>Progress</th>
              <th>Estimate</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {jobs.map((job) => (
              <tr key={job.id}>
                <td>
                  <Link to={`/jobs/${job.id}`}>{sourceLabel(job)}</Link>
                </td>
                <td className="muted">{job.engines.join(', ')}</td>
                <td className="numeric">{job.videoIds?.length ?? 0}</td>
                <td>
                  <Progress counts={job.counts} />
                </td>
                <td className="numeric">{formatUsd(totalEstimate(job))}</td>
                <td>
                  <StatusPill status={job.status} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

export function Progress({ counts }: { counts: JobDoc['counts'] | undefined }) {
  // Same shape as `estimatedCostUsd` and the same reasoning: the type says this is always
  // here and the documents do not have to agree. Every job in production happens to carry
  // `counts` today, which is luck rather than a guarantee — and the failure would be
  // identical, because a throw during render takes the application down, not the row.
  if (!counts) return <span className="muted small">unknown</span>;
  // `jobCounts` rather than reading the fields: a job written before `paused` existed has no
  // such key, and `undefined` in the total makes every width `NaN%` — which CSS drops, so the
  // bar renders empty and correct-looking.
  const filled = jobCounts({ counts });
  const total = filled.queued + filled.running + filled.done + filled.failed + filled.paused;
  if (!total) return <span className="muted">—</span>;
  return (
    <span
      className="progress"
      title={
        `${filled.done} done, ${filled.running} running, ${filled.queued} queued, ` +
        `${filled.paused} held by the monthly cap, ${filled.failed} failed`
      }
    >
      <span className="bar">
        <span className="done" style={{ width: `${(filled.done / total) * 100}%` }} />
        <span className="running" style={{ width: `${(filled.running / total) * 100}%` }} />
        <span className="paused" style={{ width: `${(filled.paused / total) * 100}%` }} />
        <span className="failed" style={{ width: `${(filled.failed / total) * 100}%` }} />
      </span>
      <span className="muted">
        {filled.done}/{total}
        {/* Said in the row, not only in a tooltip. A held job is the case where the number
            on its own is most misleading — it stops moving, and every other explanation a
            reader reaches for is a fault. */}
        {filled.paused ? ` · ${filled.paused} held by the cap` : ''}
        {filled.failed ? ` · ${filled.failed} failed` : ''}
      </span>
    </span>
  );
}

export function StatusPill({ status }: { status: string }) {
  return <span className={`pill ${status}`}>{status}</span>;
}

function sourceLabel(job: JobDoc): string {
  try {
    const url = new URL(job.sourceUrl);
    return `${job.sourceType}: ${url.pathname}${url.search}`.slice(0, 70);
  } catch {
    return `${job.sourceType}: ${job.sourceUrl}`.slice(0, 70);
  }
}
