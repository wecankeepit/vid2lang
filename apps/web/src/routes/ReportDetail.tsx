import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  canWatchWithSubtitles,
  hasCurrentPdf,
  hasWatchUrl,
  isPaidKind,
  transcriptSourceLabel,
  type Engine,
} from '@vid2lang/shared';
import { ReportFrontMatter } from '../components/ReportFrontMatter.js';
import { AgenticTranscript } from '../components/AgenticTranscript.js';
import { Thumbnail } from '../components/Thumbnail.js';
import { useAuth } from '../lib/auth.js';
import { useReport } from '../lib/data.js';
import { readReport, readTranscript } from '../lib/storage.js';
import { renderMarkdown, splitFrontMatter } from '../lib/markdown.js';
import { messageFor, rerunEngine } from '../lib/callables.js';
import { downloadReport, downloadReportPdf } from '../lib/download.js';
import { formatUsd } from '../lib/format.js';

/**
 * One rendered report.
 *
 * The Markdown file is the artifact of record — the same bytes that sit in the bucket and get
 * mirrored to disk — so this renders it rather than re-deriving a view from the analysis.
 * What you read here is what you would read in a text editor.
 */
export default function ReportDetail() {
  const { videoId, engine } = useParams<{ videoId: string; engine: Engine }>();
  const { data: report, loading, error } = useReport(videoId, engine);
  const { library, reportLanguage } = useAuth();
  const [watchable, setWatchable] = useState(false);

  /**
   * Read the transcript only to decide whether to offer the watch page.
   *
   * The report page does not otherwise need it, and this is one small object from storage.
   * The alternative — deciding from `report.transcriptSource` — cannot work: the source says
   * where the words came from, not what language they are in or whether a translation of them
   * exists.
   */
  useEffect(() => {
    if (!videoId) return;
    let live = true;
    readTranscript(videoId)
      .then((transcript) => {
        if (live) {
          setWatchable(
            canWatchWithSubtitles(transcript, reportLanguage),
          );
        }
      })
      .catch(() => live && setWatchable(false));
    return () => {
      live = false;
    };
  }, [videoId, reportLanguage]);

  const [markdown, setMarkdown] = useState<string | null>(null);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!report?.storagePath) return;
    let cancelled = false;
    setMarkdown(null);
    setFetchError(null);
    readReport(report.storagePath)
      .then((text) => {
        if (cancelled) return;
        if (text === null) setFetchError(`Nothing stored at ${report.storagePath}.`);
        else setMarkdown(text);
      })
      .catch((err) => !cancelled && setFetchError(messageFor(err)));
    return () => {
      cancelled = true;
    };
  }, [report?.storagePath]);

  if (loading) return <Shell><p className="muted">Loading…</p></Shell>;
  if (error) return <Shell><p className="error">{error}</p></Shell>;
  if (!report) {
    return (
      <Shell>
        <h1>No report</h1>
        <p className="muted">
          Nothing has been reported for {videoId} on {engine} yet.{' '}
          <Link to="/reports">All reports</Link>
        </p>
      </Shell>
    );
  }

  const { frontMatter, body } = markdown
    ? splitFrontMatter(markdown)
    : { frontMatter: {}, body: '' };

  // An agentic report's transcript is the one section whose presentation depends on the
  // reader's toggles. Everything else is still the stored Markdown, and so is this section
  // until a toggle moves — see AgenticTranscript for why the default is not re-derived.
  const agentic = markdown && report.engine === 'agentic' ? splitAgentic(markdown, body) : null;
  const durationSeconds = secondsFrom(frontMatter.duration_seconds ?? frontMatter.duration);

  return (
    <Shell>
      <div className="report-header">
        <a href={frontMatter.url ?? '#'} target="_blank" rel="noreferrer noopener">
          <Thumbnail
            videoId={report.videoId}
            thumbnail={report.thumbnail}
            width={240}
            alt={`Thumbnail for ${report.title}`}
          />
        </a>
        <h1>{report.titleTranslated || report.title}</h1>
        {report.titleTranslated && report.titleTranslated !== report.title ? (
          <div className="muted small">{report.title}</div>
        ) : null}
      </div>
      <div className="summary">
        <span className="pill">{report.engine}</span>
        <span className="muted">{report.model}</span>
        <span className="muted">{report.channel}</span>
        <span className="muted">transcript: {transcriptSourceLabel(report.transcriptSource)}</span>
        {hasWatchUrl(undefined, report.videoId) ? (
          <a
            href={`https://www.youtube.com/watch?v=${report.videoId}`}
            target="_blank"
            rel="noreferrer"
          >
            watch
          </a>
        ) : null}
        {watchable ? (
          /* Only when the transcript is not in the reader's language and a translation
             exists — `canWatchWithSubtitles` answers both halves, and the condition lives in
             `packages/shared` with its tests rather than here. */
          <Link to={`/reports/${report.videoId}/${report.engine}/watch`} data-part="watch">
            watch with subtitles
          </Link>
        ) : null}
        {library ? null : <Link to={`/compare/${report.videoId}`}>compare engines</Link>}
        <span className="spacer" />
        <button
          type="button"
          disabled={!markdown}
          onClick={() => {
            setNotice(null);
            downloadReport(report).catch((err) => setFetchError(messageFor(err)));
          }}
        >
          Download .md
        </button>
        {/* Offered only when there is a current one to offer. A button that is always there
            and sometimes 404s teaches the reader to distrust the one next to it; a button
            that appears when the twin does says plainly that it is still being made. */}
        {hasCurrentPdf(report) ? (
          <button
            type="button"
            onClick={() => {
              setNotice(null);
              downloadReportPdf(report).catch((err) => setFetchError(messageFor(err)));
            }}
          >
            Download .pdf
          </button>
        ) : library ? (
          <button type="button" disabled={!markdown} onClick={() => window.print()}>
            Save as PDF
          </button>
        ) : (
          <span className="muted small" title="The worker renders it from this report's Markdown.">
            .pdf pending
          </span>
        )}
        {/* Re-running is an engine operation. A free report has no engine to re-run, and a
            button that offered to would either fail at the callable or, worse, quietly queue
            a paid analysis nobody asked for. The way to get an analysed report for this video
            is a new job, which is a different act with a different price. */}
        {isPaidKind(report.engine) || library ? (
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setBusy(true);
            setNotice(null);
            setFetchError(null);
            rerunEngine(report.videoId, report.engine)
              .then((result) =>
                setNotice(
                  `Queued a new ${result.engine} run, about ${formatUsd(result.estimatedCostUsd)}. ` +
                    'This report stays where it is until the new one finishes.',
                ),
              )
              .catch((err) => setFetchError(messageFor(err)))
              .finally(() => setBusy(false));
          }}
        >
          {busy ? 'Queueing…' : `Re-run ${report.engine}`}
        </button>
        ) : (
          <Link to="/jobs/new" className="muted small">
            no model ran on this — analyse it
          </Link>
        )}
      </div>

      {notice ? <p className="muted">{notice}</p> : null}

      {fetchError ? <p className="error">{fetchError}</p> : null}
      {!markdown && !fetchError ? (
        <p className="muted">
          Fetching the report from Cloud Storage… <code>{report.storagePath}</code>
        </p>
      ) : null}

      {markdown ? (
        <>
          <ReportFrontMatter values={frontMatter} />
          {/* Sanitized in renderMarkdown: the content is model-written from an arbitrary
              video, so transcript lines and on-screen text are attacker-influenced. */}
          {agentic ? (
            <>
              <article
                className="report"
                dangerouslySetInnerHTML={{ __html: renderMarkdown(agentic.before) }}
              />
              <AgenticTranscript
                key={report.runId}
                videoId={report.videoId}
                runId={report.runId}
                title={report.titleTranslated || report.title}
                durationSeconds={durationSeconds}
                transcriptMarkdown={agentic.transcript}
                exportPrefix={agentic.prefix}
                exportSuffix={agentic.suffix}
              />
              {agentic.after ? (
                <article
                  className="report"
                  dangerouslySetInnerHTML={{ __html: renderMarkdown(agentic.after) }}
                />
              ) : null}
            </>
          ) : (
            <article
              className="report"
              dangerouslySetInnerHTML={{ __html: renderMarkdown(body) }}
            />
          )}
        </>
      ) : null}
    </Shell>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return <section className="page wide">{children}</section>;
}

/** The report around its transcript section, as the reader will see it. */
function splitAgentic(markdown: string, body: string) {
  const start = body.indexOf('\n## Transcript\n');
  if (start === -1) return null;
  const end = body.indexOf('\n## Engine transcript\n', start);
  const after = end === -1 ? '' : body.slice(end + 1);

  // The export prefix includes the front matter, which `body` has already had removed.
  const fullStart = markdown.indexOf('\n## Transcript\n');
  const prefix = fullStart === -1 ? markdown : markdown.slice(0, fullStart + 1);

  return {
    before: body.slice(0, start),
    transcript: body.slice(start + 1, end === -1 ? undefined : end + 1),
    after,
    prefix,
    suffix: after,
  };
}

/** Front matter carries either seconds or a clock; both are worth reading. */
function secondsFrom(value: string | undefined): number {
  if (!value) return 0;
  const clock = /^(\d+):(\d{1,2})(?::(\d{1,2}))?$/.exec(value.trim());
  if (clock) {
    const [, a, b, c] = clock;
    return c === undefined ? Number(a) * 60 + Number(b) : Number(a) * 3600 + Number(b) * 60 + Number(c);
  }
  const number = Number(value);
  return Number.isFinite(number) ? number : 0;
}
