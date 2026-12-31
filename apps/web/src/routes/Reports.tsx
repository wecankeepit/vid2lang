import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { LIBRARY_KINDS, transcriptSourceLabel, ReportKind, type ReportKind as Kind } from '@vid2lang/shared';
import { Thumbnail } from '../components/Thumbnail.js';
import { useReports, useVideos } from '../lib/data.js';
import { formatDate } from '../lib/format.js';
import { downloadReports, type ZipProgress } from '../lib/download.js';
import { messageFor } from '../lib/callables.js';
import { inOwnLibrary } from '../lib/library.js';
import { DeleteReportsDialog } from '../components/DeleteReportsDialog.js';

/**
 * Thumbnails no smaller than YouTube's own playlist rows. A 96px thumbnail of a conference
 * talk is a grey rectangle; at this size the slide is legible enough to recognise the video.
 */
const THUMBNAIL_WIDTH = 240;

/**
 * What the list can be ordered by.
 *
 * Generated date descending is the default because it is what somebody opening the page
 * expects — and because the alternative defaults all bury the thing that just finished.
 */
type SortKey = 'generated' | 'title' | 'channel' | 'transcript';

/** A Firestore timestamp, a date, or a string, as milliseconds. Reports carry all three
 * shapes depending on which SDK wrote them and when. */
function millis(value: unknown): number {
  const maybe = value as { toMillis?: () => number } | string | undefined;
  if (maybe && typeof (maybe as { toMillis?: () => number }).toMillis === 'function') {
    return (maybe as { toMillis: () => number }).toMillis();
  }
  const parsed = typeof maybe === 'string' ? Date.parse(maybe) : NaN;
  return Number.isNaN(parsed) ? 0 : parsed;
}

/** About four lines beside a 240x135 thumbnail. Cut at a word so the tail is not a fragment. */
const PREVIEW_CHARACTERS = 300;

function preview(summary: string): string {
  const text = summary.trim();
  if (text.length <= PREVIEW_CHARACTERS) return text;
  const cut = text.slice(0, PREVIEW_CHARACTERS);
  const boundary = cut.lastIndexOf(' ');
  return `${boundary > PREVIEW_CHARACTERS * 0.6 ? cut.slice(0, boundary) : cut}…`;
}

/**
 * Every report, newest first, searchable over the summaries.
 *
 * The summary is denormalized onto the report document precisely so this page does not have
 * to fetch a Markdown file per row from Storage to show a list.
 */
export default function Reports() {
  const { data: list, loading, error } = useReports();
  const reports = list?.reports;
  const total = list?.total ?? null;
  const [term, setTerm] = useState('');
  /**
   * Which kinds of report the list shows, free included and on by default.
   *
   * It held `Engine[]` and the checkboxes offered two values, so a free report would have
   * been filtered out by a control that had no way to let it back in — the list would have
   * been short and correct-looking, which is the silent-truncation shape this page has
   * already been bitten by once.
   */
  const [kinds, setKinds] = useState<Kind[]>([...ReportKind.options]);
  const [zipping, setZipping] = useState<ZipProgress | null>(null);
  const [zipError, setZipError] = useState<string | null>(null);
  /**
   * What the finished zip did not contain.
   *
   * Said out loud because it was not before: the resolved progress carried a `failed` list
   * that nothing rendered, so a report the archive could not fetch left a zip one file short
   * and the page reported success. A download that quietly omits things is worse than one
   * that fails.
   */
  const [zipNotice, setZipNotice] = useState<string | null>(null);
  const [sort, setSort] = useState<SortKey>('generated');
  /** Report ids ticked for a bulk action. Empty means "whatever is filtered", as before. */
  const [picked, setPicked] = useState<Set<string>>(new Set());
  /**
   * Delete is behind a confirmation, and the confirmation is the feature.
   *
   * Not `window.confirm`: what has to be said here is three sentences about what survives —
   * the analysis, the runs, and the copy in Drive — and a browser dialog that renders one
   * line of text would either lose two of them or bury all three in a paragraph nobody
   * reads. `null` means the dialog is closed.
   */
  const [confirming, setConfirming] = useState<typeof filtered | null>(null);
  const [deleteNotice, setDeleteNotice] = useState<string | null>(null);

  const filtered = useMemo(() => {
    const needle = term.trim().toLowerCase();
    return (reports ?? []).filter((report) => {
      if (!kinds.includes(report.engine)) return false;
      if (!needle) return true;
      // Both titles are searchable. Someone may recall the English rendering they read or
      // the original they saw on YouTube, and only matching one of them makes the other
      // feel broken.
      const haystack = `${report.title} ${report.titleTranslated ?? ''} ${report.channel} ${report.summary}`;
      return haystack.toLowerCase().includes(needle);
    });
  }, [reports, term, kinds]);

  /**
   * The filtered list in the chosen order, with a video's reports kept together.
   *
   * Grouping survives the supersession rule, for a narrower reason than it was added for.
   *
   * It was added because a video could have an analysed report and a free one. That case is
   * gone — a paid report now removes the free one, because it contains everything the free
   * one had. But a video can still carry *two paid* reports, one per engine, and six videos
   * in the archive do: that is what the compare view exists for. Two rows twelve apart still
   * read as two videos rather than two views of one, so the sort orders videos and a video's
   * rows follow immediately.
   */
  const ordered = useMemo(() => {
    const byVideo = new Map<string, typeof filtered>();
    for (const report of filtered) {
      byVideo.set(report.videoId, [...(byVideo.get(report.videoId) ?? []), report]);
    }
    const rank = (rows: typeof filtered) => {
      const first = rows[0]!;
      switch (sort) {
        case 'title':
          return (first.titleTranslated || first.title || '').toLowerCase();
        case 'channel':
          return (first.channel || '').toLowerCase();
        case 'transcript':
          return first.transcriptSource || '';
        default:
          // Newest first, so the comparison is inverted below rather than here.
          return millis(first.generatedAt);
      }
    };
    const groups = [...byVideo.values()].sort((a, b) => {
      const left = rank(a);
      const right = rank(b);
      if (sort === 'generated') return Number(right) - Number(left);
      return String(left).localeCompare(String(right));
    });
    // Within a video, a stable order by kind so two engines do not swap places between
    // renders. Free is last where one still exists — during the window before a paid render
    // supersedes it, and for any that predate the rule.
    return groups.flatMap((rows) =>
      [...rows].sort((a, b) => (a.engine === 'free' ? 1 : 0) - (b.engine === 'free' ? 1 : 0)),
    );
  }, [filtered, sort]);

  /** What a bulk action applies to: the ticked rows, or everything filtered if none are. */
  const target = useMemo(
    () => (picked.size ? ordered.filter((r) => picked.has(r.id)) : ordered),
    [ordered, picked],
  );

  /**
   * What delete applies to: the ticked rows, and *only* those.
   *
   * Deliberately not `target`. The zip button's "nothing ticked means everything filtered"
   * is a good default for a download and a terrible one for a deletion — the same click that
   * saves forty reports would remove forty, and the difference between the two would be a
   * habit. Delete requires an explicit tick, so it is disabled until somebody has said which.
   */
  const deletable = useMemo(() => ordered.filter((r) => picked.has(r.id)), [ordered, picked]);

  /**
   * The video documents behind reports that have no thumbnail of their own.
   *
   * The list renders from report documents, and a report written before its video had a
   * thumbnail carries none — which is how every row on the deployed build came to show the
   * placeholder while every video document had one. The backfill fixed the reports that
   * existed; this makes the page survive the next one that does not, rather than depending
   * on a migration having been run.
   *
   * Keyed off the unfiltered list on purpose: deriving it from the search results would
   * resubscribe on every keystroke.
   */
  const needThumbnail = useMemo(
    () => [...new Set((reports ?? []).filter((r) => !r.thumbnail).map((r) => r.videoId))],
    [reports],
  );
  const { data: videos } = useVideos(needThumbnail);

  /** Videos with both engines, so the compare link only appears where there is a pair. */
  const paired = useMemo(() => {
    const seen = new Map<string, Set<Kind>>();
    for (const report of reports ?? []) {
      const set = seen.get(report.videoId) ?? new Set<Kind>();
      set.add(report.engine);
      seen.set(report.videoId, set);
    }
    return new Set([...seen].filter(([, set]) => set.size > 1).map(([videoId]) => videoId));
  }, [reports]);

  if (loading) {
    return (
      <section className="page">
        <h1 data-public data-part="reports">Reports</h1>
        <p className="muted">Loading…</p>
      </section>
    );
  }
  if (error) {
    return (
      <section className="page">
        <h1 data-public data-part="reports">Reports</h1>
        <p className="error">{error}</p>
      </section>
    );
  }

  return (
    <section className="page wide">
      <h1 data-public data-part="reports">Reports</h1>

      <div className="toolbar">
        <input
          type="text"
          value={term}
          onChange={(e) => setTerm(e.target.value)}
          placeholder="Search titles, channels, and summaries…"
          aria-label="Search reports"
          className="channel-input"
        />
        <fieldset className="engines inline">
          {(inOwnLibrary() ? LIBRARY_KINDS : ReportKind.options).map((kind) => (
            <label key={kind}>
              <input
                type="checkbox"
                checked={kinds.includes(kind)}
                onChange={() =>
                  setKinds((current) =>
                    current.includes(kind)
                      ? current.filter((k) => k !== kind)
                      : [...current, kind].sort(),
                  )
                }
              />
              {kind}
            </label>
          ))}
        </fieldset>
        <label className="muted small">
          sort{' '}
          <select value={sort} onChange={(e) => setSort(e.target.value as SortKey)}>
            <option value="generated">newest</option>
            <option value="title">title</option>
            <option value="channel">channel</option>
            <option value="transcript">transcript source</option>
          </select>
        </label>
        <span className="spacer" />
        {/* The count says what exists, not what was loaded. It used to read "N of N" over
            the loaded set — true about what it had, silent about what it did not, and
            indistinguishable from a complete list. */}
        <span className="muted">
          {picked.size ? `${picked.size} selected · ` : ''}
          {filtered.length} of {reports?.length ?? 0}
          {total !== null && total > (reports?.length ?? 0)
            ? ` loaded, ${total} in the archive`
            : ''}
        </span>
        {/* Whatever is on screen is what gets zipped: filter to an engine, a channel, or a
            search term first, and the download follows. One control, no separate notion of a
            selection to keep in step with the filters. */}
        <button
          type="button"
          disabled={!target.length || zipping !== null}
          onClick={() => {
            setZipError(null);
            setZipNotice(null);
            setZipping({ done: 0, total: target.length, failed: [], missingPdf: [] });
            downloadReports(target, zipName(term, kinds), setZipping)
              .then((result) => setZipNotice(zipSummary(result)))
              .catch((err) => setZipError(messageFor(err)))
              .finally(() => setZipping(null));
          }}
        >
          {zipping
            ? `Zipping ${zipping.done}/${zipping.total}…`
            : `Download ${target.length} as zip`}
        </button>
        {/* Ticked rows only, never "everything on screen". See `deletable`. */}
        <button
          type="button"
          className="danger"
          disabled={!deletable.length}
          onClick={() => {
            setDeleteNotice(null);
            setConfirming(deletable);
          }}
        >
          {deletable.length ? `Delete ${deletable.length}` : 'Delete'}
        </button>
      </div>

      {zipError ? <p className="error">{zipError}</p> : null}
      {zipNotice ? <p className="muted">{zipNotice}</p> : null}
      {deleteNotice ? <p className="muted">{deleteNotice}</p> : null}

      {confirming ? (
        <DeleteReportsDialog
          reports={confirming.map((report) => ({
            id: report.id,
            videoId: report.videoId,
            engine: report.engine,
            title: report.titleTranslated || report.title,
          }))}
          onCancel={() => setConfirming(null)}
          onDeleted={(summary, acted) => {
            setDeleteNotice(summary);
            setConfirming(null);
            // Only the rows that were acted on. Clearing the whole selection would also drop
            // ticks made while the call was in flight.
            setPicked((current) => {
              const next = new Set(current);
              for (const row of acted) next.delete(row.id);
              return next;
            });
          }}
        />
      ) : null}

      {!reports?.length ? (
        <p className="muted">
          No reports yet. <Link to="/jobs/new">Run a job</Link> or{' '}
          <Link to="/search">search captions</Link>.
        </p>
      ) : !filtered.length ? (
        <p className="muted">Nothing matches that.</p>
      ) : (
        <table className="videos">
          <thead>
            <tr>
              <th>
                {/* Selects what is on screen, not what is in the archive. Ticking a box that
                    silently included rows past the load limit would be the ceiling bug with
                    a destructive action attached. */}
                <input
                  type="checkbox"
                  aria-label="Select all shown"
                  checked={ordered.length > 0 && picked.size === ordered.length}
                  onChange={() =>
                    setPicked((current) =>
                      current.size === ordered.length
                        ? new Set()
                        : new Set(ordered.map((r) => r.id)),
                    )
                  }
                />
              </th>
              <th className="thumb-col" aria-label="Thumbnail" />
              <th>Report</th>
              <th>Engine</th>
              <th>Transcript</th>
              <th>Generated</th>
            </tr>
          </thead>
          <tbody>
            {ordered.map((report) => (
              <tr key={report.id} className={picked.has(report.id) ? 'picked' : undefined}>
                <td>
                  <input
                    type="checkbox"
                    aria-label={`Select ${report.title}`}
                    checked={picked.has(report.id)}
                    onChange={() =>
                      setPicked((current) => {
                        const next = new Set(current);
                        if (next.has(report.id)) next.delete(report.id);
                        else next.add(report.id);
                        return next;
                      })
                    }
                  />
                </td>
                <td className="thumb-col">
                  <Link to={`/reports/${report.videoId}/${report.engine}`}>
                    <Thumbnail
                      videoId={report.videoId}
                      thumbnail={report.thumbnail ?? videos?.[report.videoId]?.thumbnail}
                      width={THUMBNAIL_WIDTH}
                      alt=""
                    />
                  </Link>
                </td>
                <td>
                  <Link className="report-title" to={`/reports/${report.videoId}/${report.engine}`}>
                    {report.titleTranslated || report.title}
                  </Link>
                  {report.titleTranslated && report.titleTranslated !== report.title ? (
                    // The original under the translation, quietly. It is what the video is
                    // called, and a row that shows only a machine's rendering of a name
                    // gives the reader nothing to paste into YouTube.
                    <div className="muted small" lang={report.reportLanguage ? undefined : 'und'}>
                      {report.title}
                    </div>
                  ) : null}
                  <div className="muted">{report.channel}</div>
                  <div className="muted small report-preview">
                    {/* Labelled, because a free report's preview is the uploader's own
                        description — often marketing copy — sitting where a model's summary
                        sits on every other row. The pill says which kind this is; this says
                        which kind the text is, which is the thing a reader is actually
                        judging. */}
                    {report.engine === 'free' ? (
                      <span className="muted">uploader’s description: </span>
                    ) : null}
                    {preview(report.summary)}
                  </div>
                  {!inOwnLibrary() && paired.has(report.videoId) ? (
                    <Link className="small" to={`/compare/${report.videoId}`}>
                      compare engines
                    </Link>
                  ) : null}
                </td>
                <td>
                  <span className="pill">{report.engine}</span>
                </td>
                <td className="muted small">{transcriptSourceLabel(report.transcriptSource)}</td>
                <td className="muted">{formatDate(timestampToIso(report.generatedAt))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

/**
 * What the zip actually contained, in a sentence.
 *
 * Silent when everything came through — a line saying "48 of 48, nothing missing" under a
 * download that worked is noise, and noise is what people learn to skip past on the day it
 * finally says something.
 */
function zipSummary(result: ZipProgress): string | null {
  const parts: string[] = [];
  if (result.failed.length) {
    parts.push(
      `${result.failed.length} file(s) could not be fetched: ${result.failed.slice(0, 3).join(', ')}` +
        (result.failed.length > 3 ? ` and ${result.failed.length - 3} more` : ''),
    );
  }
  if (result.missingPdf.length) {
    parts.push(
      inOwnLibrary()
        ? 'The zip holds Markdown files. For a PDF, open a report and choose Save as PDF.'
        : `${result.missingPdf.length} report(s) have no PDF twin yet, so the zip has their ` +
            'Markdown only. The worker makes the PDF shortly after each report.',
    );
  }
  return parts.length ? parts.join(' ') : null;
}

/** Name the zip after what is in it, so a folder of them stays legible. */
function zipName(term: string, kinds: Kind[]): string {
  const parts = ['vid2lang-reports'];
  if (term.trim()) parts.push(term.trim());
  if (kinds.length === 1) parts.push(kinds[0]!);
  return parts.join('-');
}

function timestampToIso(value: unknown): string | null {
  if (value && typeof value === 'object' && 'toDate' in value) {
    return (value as { toDate(): Date }).toDate().toISOString();
  }
  return typeof value === 'string' ? value : null;
}
