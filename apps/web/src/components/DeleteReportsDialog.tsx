import { useState } from 'react';
import type { ReportKind } from '@vid2lang/shared';
import { deleteReports, messageFor } from '../lib/callables.js';
import { deleteSummary } from '../lib/delete-summary.js';
import { inOwnLibrary } from '../lib/library.js';

/**
 * The confirmation, in one place, because the words are the feature.
 *
 * It is asked from two pages now — the reports list and a job's detail — and the thing that
 * must not differ between them is the three statements: what goes, what stays, and that
 * Google Drive is untouched. Two copies of that would drift, and the drift would be a page
 * that quietly promises less than the other one about somebody's own files.
 *
 * Not `window.confirm` for the same reason it never was: a browser dialog renders one line,
 * so two of the three would be dropped or buried in a paragraph nobody reads.
 */

export interface DeletableReport {
  id: string;
  videoId: string;
  engine: ReportKind;
  title: string;
}

export function DeleteReportsDialog({
  reports,
  onCancel,
  onDeleted,
}: {
  reports: DeletableReport[];
  onCancel: () => void;
  /** Called with the summary line and the rows that were acted on, once the call returns. */
  onDeleted: (summary: string, acted: DeletableReport[]) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  return (
    <div className="confirm" role="dialog" aria-modal="true" aria-labelledby="confirm-delete">
      <h2 id="confirm-delete">
        Delete {reports.length} report{reports.length === 1 ? '' : 's'}?
      </h2>
      {/*
        Three statements, not one line of reassurance. Somebody deleting a report wants to
        know what it costs to have been wrong, and the answer is genuinely "nothing" — but
        only because the analysis stays, and that is not guessable from the word delete.
      */}
      {inOwnLibrary() ? (
        <p>
          The report and its analysis are removed from this site, with the transcript when it was
          the video&rsquo;s last report, and a shared link no longer shows it. Making it again is a new run on your own Gemini key.
        </p>
      ) : (
      <ul className="confirm-detail">
        <li>
          <strong>Removed:</strong> the report and its rendered Markdown and PDF.
        </li>
        <li>
          <strong>Kept:</strong> the analysis and the run history — so making the report again
          is a re-render that costs nothing. No model is paid twice.
        </li>
        <li>
          <strong>Not touched:</strong> your Google Drive. Any copies there stay exactly where
          they are.
        </li>
      </ul>
      )}
      <ul className="confirm-list">
        {reports.slice(0, 8).map((report) => (
          <li key={report.id}>
            {report.title} <span className="muted small">{report.engine}</span>
          </li>
        ))}
        {reports.length > 8 ? (
          <li className="muted small">and {reports.length - 8} more</li>
        ) : null}
      </ul>
      {error ? <p className="error">{error}</p> : null}
      <div className="confirm-actions">
        <button type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button
          type="button"
          className="danger"
          disabled={busy}
          onClick={() => {
            setBusy(true);
            setError(null);
            deleteReports(reports.map((r) => ({ videoId: r.videoId, engine: r.engine })))
              .then((result) => onDeleted(deleteSummary(result, inOwnLibrary()), reports))
              // The dialog stays open on failure, with the reason in it. Closing would leave
              // somebody looking at an unchanged list with no idea whether it had worked.
              .catch((err) => setError(messageFor(err)))
              .finally(() => setBusy(false));
          }}
        >
          {busy ? 'Deleting…' : `Delete ${reports.length}`}
        </button>
      </div>
    </div>
  );
}
