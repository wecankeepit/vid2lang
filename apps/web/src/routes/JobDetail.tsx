import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  contentBlockExplanation,
  estimateJobUsd,
  hasWatchUrl,
  isEngine,
  isPaidKind,
  transcriptSourceLabel,
  type ReportKind,
  type RunDoc,
} from '@vid2lang/shared';
import { inOwnLibrary } from '../lib/library.js';
import { useJob, useJobRuns, useReportsFor, useVideos } from '../lib/data.js';
import {
  messageFor,
  queueFilePath,
  rerunEngine,
  startWebReask,
  webReaskStatus,
  type WebReaskStatus,
} from '../lib/callables.js';
import { formatDuration, formatUsd } from '../lib/format.js';
import { Progress, StatusPill } from './Jobs.js';
import { DeleteReportsDialog, type DeletableReport } from '../components/DeleteReportsDialog.js';
import { totalEstimate } from '../lib/jobs.js';

/**
 * The job monitor: per video, per engine, live. Everything here is driven by Firestore
 * snapshots, which is the whole point of the queue design — the worker is on the Mac and
 * this page works from anywhere.
 */
export default function JobDetail() {
  const { jobId } = useParams();
  const { data: job, loading, error } = useJob(jobId);
  const { data: runs } = useJobRuns(jobId);
  const { data: videos } = useVideos(job?.videoIds);
  /**
   * What this job actually produced, live.
   *
   * Live rather than derived from run stages, and the difference is the point: a run says a
   * report was made, a report says one is there. After a deletion those are different
   * answers, and the button below must offer what exists rather than what once did.
   */
  const { data: reports } = useReportsFor(job?.videoIds);
  const [confirming, setConfirming] = useState<DeletableReport[] | null>(null);
  const [deleteNotice, setDeleteNotice] = useState<string | null>(null);

  /**
   * Every report this job produced, as the dialog wants them.
   *
   * The case this exists for is a batch that went wrong: twenty videos analysed against the
   * wrong prompt, and removing them one row at a time from the reports list means finding
   * twenty rows among a hundred and forty. The job already knows which twenty.
   */
  /** Which reports exist right now, by document id, for the per-row link below. */
  const existing = useMemo(
    () => new Set((reports ?? []).map((report) => report.id)),
    [reports],
  );

  const deletable = useMemo<DeletableReport[]>(
    () =>
      (reports ?? []).map((report) => ({
        id: report.id,
        videoId: report.videoId,
        engine: report.engine,
        title: report.titleTranslated || report.title,
      })),
    [reports],
  );

  const runsByVideo = useMemo(() => {
    // Keyed by kind: a job can now request `free`, whose run is real but has no engine.
    const map = new Map<string, Partial<Record<ReportKind, RunDoc>>>();
    for (const run of runs ?? []) {
      const existing = map.get(run.videoId) ?? {};
      const previous = existing[run.engine];
      // Keep the newest run per engine; a re-run adds a document rather than replacing one.
      if (!previous || startedAtMillis(run) >= startedAtMillis(previous)) {
        existing[run.engine] = run;
      }
      map.set(run.videoId, existing);
    }
    return map;
  }, [runs]);

  if (loading) return <section className="page"><p className="muted">Loading…</p></section>;
  if (error) return <section className="page"><p className="error">{error}</p></section>;
  if (!job) {
    return (
      <section className="page">
        <h1>Job not found</h1>
        <p><Link to="/jobs">Back to jobs</Link></p>
      </section>
    );
  }

  return (
    <section className="page wide">
      <h1>
        Job <span className="muted mono">{job.id}</span>
      </h1>

      <div className="summary">
        <StatusPill status={job.status} />
        {/^https?:/.test(job.sourceUrl) ? (
          <a href={job.sourceUrl} target="_blank" rel="noreferrer">
            {job.sourceUrl}
          </a>
        ) : (
          <span>{job.sourceUrl}</span>
        )}
        <span className="muted">{job.engines.join(' + ')}</span>
        <Progress counts={job.counts} />
        <span className="muted">{formatUsd(totalEstimate(job))} estimated</span>
        <span className="spacer" />
        {/* Every report this job produced, not a selection. Picking rows is what the reports
            list is for; what this page knows that the list does not is which reports came
            from this job. */}
        <button
          type="button"
          className="danger"
          disabled={!deletable.length}
          onClick={() => {
            setDeleteNotice(null);
            setConfirming(deletable);
          }}
        >
          {deletable.length
            ? `Delete this job's ${deletable.length} report${deletable.length === 1 ? '' : 's'}`
            : 'No reports to delete'}
        </button>
      </div>

      {deleteNotice ? <p className="muted">{deleteNotice}</p> : null}

      {confirming ? (
        <DeleteReportsDialog
          reports={confirming}
          onCancel={() => setConfirming(null)}
          onDeleted={(summary) => {
            setDeleteNotice(summary);
            setConfirming(null);
            // Nothing to clear: `deletable` is derived from a live subscription, so the rows
            // leave on their own when Firestore says they have.
          }}
        />
      ) : null}

      {job.error ? <p className="error">{job.error}</p> : null}

      <table className="videos">
        <thead>
          <tr>
            <th>Video</th>
            <th>Length</th>
            <th>Transcript</th>
            {job.engines.map((engine) => (
              <th key={engine}>{engine}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {(job.videoIds ?? []).map((videoId) => {
            const video = videos?.[videoId];
            const engineRuns = runsByVideo.get(videoId) ?? {};
            return (
              <tr key={videoId}>
                <td>
                  {hasWatchUrl(undefined, videoId) ? (
                    <a
                      href={`https://www.youtube.com/watch?v=${videoId}`}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {video?.title ?? videoId}
                    </a>
                  ) : (
                    (video?.title ?? videoId)
                  )}
                  {video?.channel ? <div className="muted">{video.channel}</div> : null}
                </td>
                <td className="numeric">
                  {video ? formatDuration(video.durationSeconds) : '—'}
                </td>
                <td>
                  <span className={`pill ${video?.transcriptStatus ?? 'none'}`}>
                    {video?.transcriptStatus ?? 'none'}
                  </span>
                  {video?.transcriptSource ? (
                    <div className="muted">{transcriptSourceLabel(video.transcriptSource)}</div>
                  ) : null}
                </td>
                {job.engines.map((engine) => (
                  <td key={engine}>
                    <RunCell
                      run={engineRuns[engine]}
                      videoId={videoId}
                      engine={engine}
                      hasReport={existing.has(`${videoId}_${engine}`)}
                      durationSeconds={video?.durationSeconds ?? 0}
                    />
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}

function RunCell({
  run,
  videoId,
  engine,
  hasReport,
  durationSeconds,
}: {
  run: RunDoc | undefined;
  videoId: string;
  engine: ReportKind;
  /** Only to price the escalation offer, so a cost is never shown as a guess. */
  durationSeconds: number;
  /**
   * Whether the report is there *now*, rather than whether the run once produced one.
   *
   * A `done` run used to be enough to draw the link, and it stopped being enough the moment
   * reports could be deleted: the run stays `done` — that is the point, it is what makes a
   * re-render free — so the link would survive its target and hand somebody a dead page from
   * a row that looks finished. Watched it happen in the browser immediately after deleting a
   * job's three reports, which is the only way it would have been found.
   */
  hasReport: boolean;
}) {
  if (!run) return <span className="muted">—</span>;
  if (inOwnLibrary()) {
    return <OwnRunCell run={run} videoId={videoId} engine={engine} hasReport={hasReport} />;
  }
  return (
    <div className="run">
      <span className={`pill ${run.stage}`}>
        {run.stage === 'paused'
          ? run.budget?.unreadable
            ? 'paused: budget unreadable'
            : 'paused: over budget'
          : run.stage}
      </span>
      {run.chunkCount > 1 ? <span className="muted"> ×{run.chunkCount}</span> : null}
      {/* A paused run is not a failure and must not read like one: it cost nothing, and it
          resumes on its own when the cap is raised or the month turns over. */}
      {run.stage === 'paused' && run.budget ? (
        run.budget.unreadable ? (
          // The numbers are meaningless here — nothing could be read — so they are not shown.
          <div className="muted small">
            This month's spend could not be read, so the run is held rather than risked.
            {run.error ? ` ${run.error}` : ''}
          </div>
        ) : (
          <div className="muted small">
            ${run.budget.spentUsd.toFixed(2)} of ${run.budget.capUsd.toFixed(2)} this month;
            this run ≈ ${run.budget.wouldAddUsd.toFixed(2)}. Raise the cap in settings or wait
            for the month to turn over.
          </div>
        )
      ) : null}
      {/* Waiting on the worker is not a failure either. Gemini would not fetch the video —
          private, unlisted, region-locked, age-gated — but the same model will analyse it
          from a file, and the machine running the worker can get the bytes the cloud
          cannot. */}
      {run.stage === 'needs_file' ? (
        run.fileTaskId ? (
          <div className="muted small">
            Waiting for local worker: file path. Gemini could not fetch this video, so it will
            be downloaded and analysed locally. Start the worker with{' '}
            <code>uv run vid2lang-worker</code> in <code>worker/</code>.
          </div>
        ) : (
          <div className="muted small">
            Gemini could not fetch this video. It can still be analysed from a downloaded
            file by the local worker.{' '}
            <button
              type="button"
              className="link"
              onClick={() => void queueFile(videoId, run.runId)}
            >
              queue the file path
            </button>
          </div>
        )
      ) : null}
      {/* A declined video is not a failure of ours and must not read like one. The report
          exists — assembled from the transcript, with no visual analysis — and the only
          thing missing is the part Gemini would not do. Blue, specific, and naming the
          filter, because "failed" sent somebody looking for a bug three times. */}
      {/* Gated on the failure kind, not on `contentBlock` existing. A retry that *succeeds*
          leaves the block record on the run as history — `claimRun` clears `failureKind` and
          so does the success path, but neither clears `contentBlock` — so keying off its
          presence would print "Gemini declined this video" underneath a finished report. */}
      {run.failureKind === 'content_blocked' && run.contentBlock ? (
        <div className="muted small">
          {contentBlockExplanation(run.contentBlock.reason)}{' '}
          {/* Says what is actually there. The fallback needs a finished transcript, so a
              video blocked before its transcript lands has no report to offer, and promising one
              sends the reader looking for a page that does not exist. */}
          {!run.contentBlock.reportRendered
            ? `There is no transcript-only report either: ${
                run.contentBlock.fallbackDetail ?? 'the fallback could not run'
              }.`
            : run.stage === 'deferred'
              ? 'The transcript-only report is ready now, and one retry is scheduled; if it succeeds the full report replaces it on its own.'
              : 'The one retry was declined too, so the transcript-only report is the final one.'}{' '}
          {'Nothing was charged — Gemini does not bill a refused request.'}
        </div>
      ) : null}
      {run.error && run.stage !== 'paused' && run.stage !== 'needs_file' &&
      run.failureKind !== 'content_blocked' ? (
        <div className="error small">{run.error}</div>
      ) : null}
      {run.stage === 'done' || run.stage === 'failed' ? (
        <div className="run-actions">
          {run.stage === 'done' ? (
            hasReport ? (
              <Link to={`/reports/${videoId}/${engine}`}>report</Link>
            ) : (
              // Said rather than left blank. An empty cell beside a `done` pill reads as a
              // fault; this one is a choice somebody made, and the next line tells them what
              // it costs to undo — nothing, because the analysis is still there.
              <span className="muted small">report deleted — re-run to make it again, free</span>
            )
          ) : null}
          {/* A run that failed after the file path had already been tried is the end of the
              road: Gemini would not fetch it and neither could yt-dlp, so there is no other
              path to offer and a retry button would be a lie. */}
          {run.failureKind === 'unsupported_media' && run.armVariant === 'file' ? (
            <span className="muted small">
              this video is not retrievable by any path
            </span>
          ) : run.failureKind === 'content_blocked' ? (
            /* Two offers, and neither happens on its own. Running Gemini again spends money
               on the same request that was refused twice, and switching engines spends money
               on a guess — so both carry their price and both wait for a person. Automatic
               engine-switching was considered and rejected: it would turn a $0 outcome into
               a charge without anybody choosing it. */
            <ContentBlockActions
              videoId={videoId}
              runId={run.runId}
              durationSeconds={durationSeconds}
            />
          ) : isEngine(engine) ? (
            <button type="button" className="link" onClick={() => void rerun(videoId, engine)}>
              run again
            </button>
          ) : engine === 'free' ? (
            /* `rerunEngine` queues an engine, and a free report has none. Offering it here
               would either fail at the callable or quietly start a paid analysis from a row
               whose whole point is that it was free. A free report is re-rendered by its
               transcript changing, which is not something to ask for from a button. */
            <span className="muted small">no model to re-run</span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** The server refuses a second run before this long, so the page does not offer one either. */
const STUCK_AFTER_MS = 20 * 60 * 1000;

/** A run in a visitor's library: one way to make a report, and one way to try again. */
function OwnRunCell({
  run,
  videoId,
  engine,
  hasReport,
}: {
  run: RunDoc;
  videoId: string;
  engine: ReportKind;
  hasReport: boolean;
}) {
  const [now] = useState(() => Date.now());
  const over = run.stage === 'done' || run.stage === 'failed';
  const stuck = !over && now - startedAtMillis(run) > STUCK_AFTER_MS;
  return (
    <div className="run">
      <span className={`pill ${run.stage}`}>{run.stage}</span>
      {run.error ? <div className="error small">{run.error}</div> : null}
      {stuck ? <div className="muted small">This stopped without finishing.</div> : null}
      <div className="run-actions">
        {hasReport ? <Link to={`/reports/${videoId}/${engine}`}>report</Link> : null}
        {over || stuck ? (
          <button type="button" className="link" onClick={() => void rerun(videoId, engine)}>
            run again
          </button>
        ) : null}
      </div>
    </div>
  );
}

/**
 * What to offer when Gemini has refused a video's content twice.
 *
 * Both actions cost money and neither is automatic. Switching engines is a *guess* — Twelve
 * Labs has its own filters and may refuse the same video — so the price is beside the button
 * rather than behind it, and the choice is the owner's per video. The alternative considered
 * was falling through to Twelve Labs automatically on a block, which would turn an outcome
 * that currently costs $0 into a charge nobody asked for.
 */
function ContentBlockActions({
  videoId,
  runId,
  durationSeconds,
}: {
  videoId: string;
  runId: string;
  durationSeconds: number;
}) {
  const gemini = estimateJobUsd(['gemini'], [durationSeconds]).gemini;
  const [seat, setSeat] = useState<WebReaskStatus | null>(null);
  const [queued, setQueued] = useState(false);

  /**
   * Asked once, when the block is drawn.
   *
   * The button cannot be *drawn* from the run document: whether a seat is reachable depends
   * on the owner's switch, which no client can read (no Firestore rule exposes `config`).
   * Without this the reader would press a button and only then be told subscriptions are
   * off, which is the outcome the disabled state exists to prevent.
   */
  useEffect(() => {
    let live = true;
    void webReaskStatus(videoId, runId)
      .then((status) => {
        if (live) setSeat(status);
      })
      //: A failed status read must not render an enabled button. Left null, which draws
      //: nothing at all, rather than guessing that the route is open.
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [videoId, runId]);

  return (
    <div className="block-actions">
      {/* The Twelve Labs button was here, and it was this page's whole answer to a content
          block: a different vendor with different filters. It went when Twelve Labs was
          retired on 2026-12-16. Asking Gemini again is now the only action this page offers,
          and it is a weaker one — the same request that was already declined twice. */}
      {/* The free option, above the paid one on purpose: a seat costs nothing and the paid
          retry is the same request that was already refused twice. Drawn only once the status
          call has answered, so the disabled state always has a real reason to show. */}
      {queued ? (
        <span className="muted small">
          A subscription seat has been asked. The report will replace the transcript-only one
          on its own if the seat answers.
        </span>
      ) : seat ? (
        <>
          <button
            type="button"
            className="link"
            disabled={!seat.available}
            //: Disabled and visible rather than hidden, so the reason is readable. A hidden
            //: button reads as "this cannot be done" when the truth is "not just now".
            title={seat.why ?? undefined}
            onClick={() => {
              void startSeatReask(videoId, runId).then((ok) => setQueued(ok));
            }}
          >
            ask a subscription seat instead (free)
          </button>
          {seat.why ? <div className="muted small">{seat.why}</div> : null}
        </>
      ) : null}
      <button type="button" className="link" onClick={() => void rerun(videoId, 'gemini')}>
        ask Gemini again anyway (≈${gemini.toFixed(2)})
      </button>
      <div className="muted small">
        Asking Gemini again sends the same request that was declined twice, so it will probably
        be declined again. Prohibited-content and recitation blocks are not configurable, on the
        Developer API or on Vertex.
      </div>
    </div>
  );
}

/**
 * Queue the one seat re-ask, reporting whether it actually got queued.
 *
 * Returns a boolean rather than swallowing the outcome, because the caller swaps the button
 * for "a seat has been asked" and must not say that when the call was refused -- the switch
 * can go off between the status read and the press, and the once-only guard can fire.
 */
async function startSeatReask(videoId: string, runId: string): Promise<boolean> {
  try {
    await startWebReask(videoId, runId);
    return true;
  } catch (error) {
    window.alert(messageFor(error));
    return false;
  }
}

async function queueFile(videoId: string, runId: string): Promise<void> {
  try {
    await queueFilePath(videoId, runId);
  } catch (error) {
    window.alert(messageFor(error));
  }
}

async function rerun(videoId: string, engine: ReportKind): Promise<void> {
  try {
    await rerunEngine(videoId, engine);
  } catch (error) {
    // The monitor is live, so a queued run appears on its own; only a refusal needs saying.
    window.alert(messageFor(error));
  }
}

function startedAtMillis(run: RunDoc): number {
  const value = run.startedAt as unknown;
  if (value && typeof value === 'object' && 'toMillis' in value) {
    return (value as { toMillis(): number }).toMillis();
  }
  return 0;
}
