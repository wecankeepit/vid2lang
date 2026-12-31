import { useMemo, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  LIBRARY_BATCH_CAP,
  billingEngine,
  estimateJobUsd,
  estimateLibraryUsd,
  jobBatchCap,
  isFreeOnly,
  isPaidKind,
  ReportKind,
  reportKindLabel,
  UPLOAD_ACCEPT,
  UPLOAD_EXTENSIONS,
  type Engine,
  type ReportKind as Kind,
  type LibraryKind,
  type LibraryUpload,
  type UploadItem,
  SELECTABLE_REPORT_KINDS,
} from '@vid2lang/shared';
import {
  createJob,
  expandUrl,
  messageFor,
  type ExpandUrlResponse,
  type ExpandedVideo,
} from '../lib/callables.js';
import { ArchiveSwitch } from '../components/ArchiveSwitch.js';
import { useAuth } from '../lib/auth.js';
import { MissingKeys } from '../components/MissingKeys.js';
import { PromptDisclosure } from '../components/PromptDisclosure.js';
import { formatBytes, prepare, upload, type PendingUpload } from '../lib/uploads.js';
import { formatDate, formatDuration, formatTotalDuration, formatUsd } from '../lib/format.js';

type SortOrder = 'newest' | 'oldest' | 'longest';

/**
 * The kinds a new job may ask for: every kind except a retired one.
 *
 * Derived in `@vid2lang/shared`, not listed here. Retiring an engine should take it off this
 * form by virtue of being retired, not by someone also remembering to edit a literal — and
 * `ReportKind.options` keeps `twelvelabs` on purpose, because old reports are typed by it.
 */
const SELECTABLE_KINDS = SELECTABLE_REPORT_KINDS;

export default function NewJob() {
  const navigate = useNavigate();
  const { user, profile, library, reportLanguage } = useAuth();

  const [url, setUrl] = useState('');
  const [engines, setEngines] = useState<Kind[]>(['gemini']);
  const batchCap = library ? LIBRARY_BATCH_CAP : jobBatchCap(engines, profile?.settings?.batchCap);
  /** A visitor's library only: the person says it is mostly slides, and pays for fewer frames. */
  const [slides, setSlides] = useState(false);
  /**
   * Whether a free job should also transcribe the audio (the request field keeps its old
   * name, `whisper`; it no longer selects a model).
   *
   * Off, and off is the whole point. Captions for a 456-video channel take about eleven
   * minutes; transcribing the audio of the same channel takes hours of subscription-seat
   * time. A free job that silently spent that because the default was on would be the worst
   * possible first use of a feature whose selling point is that no model writes the report.
   *
   * It does not replace the rule that an audio transcript beats an automatic one — that is
   * precedence between transcripts that exist, not a reason to make one exist.
   */
  const [whisper, setWhisper] = useState(false);
  const [preview, setPreview] = useState<ExpandUrlResponse | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [sort, setSort] = useState<SortOrder>('newest');
  const [busy, setBusy] = useState<'preview' | 'submit' | 'uploading' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [files, setFiles] = useState<PendingUpload[]>([]);
  const [dragging, setDragging] = useState(false);

  const warningsByVideo = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const warning of preview?.warnings ?? []) {
      map.set(warning.videoId, [...(map.get(warning.videoId) ?? []), warning.message]);
    }
    return map;
  }, [preview]);

  const sorted = useMemo(() => {
    const videos = [...(preview?.videos ?? [])];
    videos.sort((a, b) => {
      if (sort === 'longest') return b.durationSeconds - a.durationSeconds;
      const at = a.publishedAt ? Date.parse(a.publishedAt) : 0;
      const bt = b.publishedAt ? Date.parse(b.publishedAt) : 0;
      return sort === 'newest' ? bt - at : at - bt;
    });
    return videos;
  }, [preview, sort]);

  const selectedVideos = useMemo(
    () => sorted.filter((v) => selected.has(v.videoId)),
    [sorted, selected],
  );

  /**
   * Which selected videos already have a report, per engine.
   *
   * The preview is where the decision is made, so it is where the price has to be true. A
   * channel of 48 already-analysed videos would otherwise be offered at $2.19 and then
   * correctly cost nothing, because the job skips what is already in the archive — a number
   * describing work that will not happen.
   */
  const analysed = useMemo(() => {
    const byVideo = new Map<string, Kind[]>();
    for (const row of preview?.alreadyAnalysed ?? []) byVideo.set(row.videoId, row.engines);
    return byVideo;
  }, [preview]);

  // Priced client-side from the same shared estimator the Function uses, so the number moves
  // with the selection instead of only at preview time — and over the same (video, engine)
  // pairs the job will actually run, so the two cannot disagree.
  const estimate = useMemo(() => {
    // Every engine starts at zero, including one not selected — `Record<Engine, number>`
    // means every engine, and a consumer reading the unselected arm should get the zero it
    // means rather than `undefined`. A free kind is not in here at all: it has no price, and
    // a zero would be a measurement of a cost that does not exist.
    const total = estimateJobUsd([], []);
    for (const video of selectedVideos) {
      const done = analysed.get(video.videoId) ?? [];
      for (const engine of engines) {
        if (!isPaidKind(engine) || done.includes(engine)) continue;
        total[engine] += estimateJobUsd([engine], [video.durationSeconds])[engine];
      }
    }
    return total;
  }, [engines, selectedVideos, analysed]);

  /** The same for a visitor's library, where every kind runs on their own key, free included. */
  const ownEstimate = useMemo(() => {
    let total = 0;
    for (const video of selectedVideos) {
      const done = analysed.get(video.videoId) ?? [];
      for (const engine of engines) {
        if (done.includes(engine)) continue;
        total += estimateLibraryUsd(engine as LibraryKind, video.durationSeconds, { slides });
      }
    }
    return total;
  }, [engines, selectedVideos, analysed, slides]);

  /** Selected videos with nothing left to do. Worth saying before the button is pressed. */
  const nothingToDo = useMemo(
    () =>
      selectedVideos.filter((video) =>
        engines.every((engine) => (analysed.get(video.videoId) ?? []).includes(engine)),
      ).length,
    [selectedVideos, engines, analysed],
  );

  const overCap = selectedVideos.length > batchCap;

  /**
   * Which engines would run out of money partway through this job, and where.
   *
   * The cap is enforced at dispatch, which is the right place to enforce it and the worst
   * place to first mention it: the job starts, some runs go through, the rest are held, and
   * what a person sees is a progress bar that stopped. Today that never fires — the owner is
   * one person under a $25 cap with most of it unspent — and it fires the week three more
   * people share the pot, when the first person to meet it will be someone who did not build
   * any of this and has no reason to guess that a stalled job means money.
   *
   * Not a block, and the button stays enabled. Held runs are not lost: they resume when the
   * cap is raised or the month turns over, so refusing to submit would be deciding on
   * somebody's behalf that they would rather not start. This puts the number where they can
   * still act on it.
   *
   * An engine whose headroom could not be read is absent from `budget` and is skipped here.
   * Rendering an unreadable budget as "$0.00 left" would send somebody to raise a cap that
   * was never the problem — the same distinction the dispatcher already makes between over
   * budget and budget unreadable.
   */
  const shortfalls = useMemo(() => {
    const budget = preview?.budget;
    if (!budget) return [];
    return engines
      .filter(isPaidKind)
      .map((engine) => ({
        engine,
        cost: estimate[engine],
        left: budget[billingEngine(engine)]?.remainingUsd,
      }))
      .filter(
        (row): row is { engine: Exclude<Kind, 'free'>; cost: number; left: number } =>
          typeof row.cost === 'number' &&
          typeof row.left === 'number' &&
          row.cost > row.left,
      );
  }, [preview, engines, estimate]);

  async function onPreview(event: FormEvent) {
    event.preventDefault();
    setBusy('preview');
    setError(null);
    try {
      const result = await expandUrl(url, engines);
      setPreview(result);
      // Pre-select up to the cap, skipping what cannot be analyzed anyway.
      const analyzable = result.videos.filter((v) => !v.isLive);
      setSelected(new Set(analyzable.slice(0, batchCap).map((v) => v.videoId)));
    } catch (err) {
      setPreview(null);
      setSelected(new Set());
      setError(messageFor(err));
    } finally {
      setBusy(null);
    }
  }

  async function onSubmit() {
    if (!preview || !selectedVideos.length) return;
    setBusy('submit');
    setError(null);
    try {
      const result = await createJob({
        sourceUrl: preview.sourceUrl,
        videoIds: selectedVideos.map((v) => v.videoId),
        engines,
        whisper,
        slides,
      });
      navigate(`/jobs/${result.jobId}`);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(null);
    }
  }

  function addFiles(chosen: FileList | File[] | null) {
    const uid = user?.uid;
    if (!uid || !chosen) return;
    setError(null);
    const prepared = Array.from(chosen).map((file) => prepare(file, uid));
    setFiles((current) => {
      // Keyed on name, size and mtime, so choosing the same file twice does not queue it
      // twice — a real thing to do when someone re-opens the picker to add one more.
      const seen = new Set(current.map((f) => f.key));
      return [...current, ...prepared.filter((f) => !seen.has(f.key))];
    });
  }

  /**
   * Upload every accepted file, then create one job for all of them.
   *
   * In that order deliberately. Creating the job first would leave video documents pointing
   * at bytes that never arrived, and the worker would fail them minutes later for a reason
   * nobody watching the page could act on.
   */
  async function onUpload() {
    const ready = files.filter((f) => f.status === 'ready');
    if (!ready.length) return;
    setBusy('uploading');
    setError(null);

    const uploaded: (UploadItem | LibraryUpload)[] = [];
    for (const pending of ready) {
      setFiles((c) =>
        c.map((f) => (f.key === pending.key ? { ...f, status: 'uploading', progress: 0 } : f)),
      );
      try {
        const { promise } = upload(pending, (fraction) =>
          setFiles((c) =>
            c.map((f) => (f.key === pending.key ? { ...f, progress: fraction } : f)),
          ),
        );
        uploaded.push(await promise);
        setFiles((c) =>
          c.map((f) => (f.key === pending.key ? { ...f, status: 'done', progress: 1 } : f)),
        );
      } catch (err) {
        setFiles((c) =>
          c.map((f) =>
            f.key === pending.key
              ? { ...f, status: 'error', message: messageFor(err) }
              : f,
          ),
        );
      }
    }

    if (!uploaded.length) {
      setError('Nothing uploaded, so no job was created.');
      setBusy(null);
      return;
    }

    try {
      const result = await createJob(
        library
          ? { videoIds: [], uploads: uploaded as LibraryUpload[], engines, slides }
          : { videoIds: [], uploads: uploaded as UploadItem[] },
      );
      navigate(`/jobs/${result.jobId}`);
    } catch (err) {
      // The files are in the bucket but no job exists. Said plainly, because the retention
      // sweep only removes uploads that were processed — these would sit there otherwise.
      setError(
        `${messageFor(err)} The files uploaded, but no job was created for them.`,
      );
    } finally {
      setBusy(null);
    }
  }

  function toggle(videoId: string) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(videoId)) next.delete(videoId);
      else next.add(videoId);
      return next;
    });
  }

  function toggleEngine(engine: Kind) {
    setEngines((current) =>
      current.includes(engine)
        ? current.filter((e) => e !== engine)
        : [...current, engine].sort(),
    );
  }

  /** True when nothing selected costs money, which changes what the submit bar should say. */
  const allFree = engines.length > 0 && engines.every((engine) => !isPaidKind(engine));

  return (
    <section className="page wide">
      <h1 data-public data-part="new-job">New job</h1>
      <ArchiveSwitch />

      <MissingKeys names={['gemini', 'youtube']} />

      <form onSubmit={onPreview} className="url-form">
        <input
          type="text"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="A YouTube video, channel, playlist, or @handle"
          aria-label="YouTube URL"
          spellCheck={false}
        />
        <button type="submit" disabled={!url.trim() || busy !== null}>
          {busy === 'preview' ? 'Loading…' : 'Preview'}
        </button>
      </form>

      <div
        className={dragging ? 'dropzone dragging' : 'dropzone'}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          addFiles(e.dataTransfer.files);
        }}
      >
        <label>
          <input
            type="file"
            multiple
            accept={UPLOAD_ACCEPT}
            disabled={busy !== null}
            onChange={(e) => {
              addFiles(e.target.files);
              // Cleared so choosing the same file again still fires a change event.
              e.target.value = '';
            }}
          />
          <span data-public>…or drop video and audio files here to analyse them from your own disk.</span>
        </label>
        <p className="muted small">
          {UPLOAD_EXTENSIONS.join(', ')} · up to 2 GB each ·{' '}
          {library
            ? 'sent straight to Google under your own key, and deleted there once its reports are done'
            : 'the file is deleted after processing; the report is kept'}
        </p>
      </div>

      {files.length ? (
        <div className="uploads">
          <table className="videos">
            <tbody>
              {files.map((f) => (
                <tr key={f.key}>
                  <td>
                    {f.file.name}
                    <div className="muted small">{formatBytes(f.file.size)}</div>
                  </td>
                  <td className="upload-status">
                    {f.status === 'rejected' || f.status === 'error' ? (
                      <span className="error">{f.message}</span>
                    ) : f.status === 'uploading' ? (
                      <progress value={f.progress ?? 0} max={1} />
                    ) : f.status === 'done' ? (
                      <span className="muted">uploaded</span>
                    ) : (
                      <button
                        type="button"
                        className="link"
                        onClick={() => setFiles((c) => c.filter((x) => x.key !== f.key))}
                      >
                        remove
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <button
            type="button"
            disabled={
              busy !== null || !files.some((f) => f.status === 'ready') || (library !== null && !engines.length)
            }
            onClick={onUpload}
          >
            {busy === 'uploading'
              ? 'Uploading…'
              : `Analyse ${files.filter((f) => f.status === 'ready').length} file(s)`}
          </button>
          <p className="muted small">
            {library
              ? 'Makes the reports ticked below. Google bills your own account by the length of ' +
                'each file, which is not known until Google has read it: an hour costs about ' +
                `${formatUsd(engines.reduce((sum, e) => sum + estimateLibraryUsd(e as LibraryKind, 3600, { slides }), 0))}.`
              : 'Cost is not known until the worker reads each file’s duration.'}
          </p>
        </div>
      ) : null}

      <fieldset className="engines">
        <legend data-public data-part="engines">What to produce</legend>
        {SELECTABLE_KINDS.map((engine) => (
          <label key={engine}>
            <input
              type="checkbox"
              checked={engines.includes(engine)}
              onChange={() => toggleEngine(engine)}
            />
            {library && engine === 'free'
              ? 'Transcript only'
              : `${reportKindLabel(engine)}${engine === 'free' ? ' (no analysis)' : ''}`}
          </label>
        ))}
        {engines.length === 0 ? <span className="warn">Select at least one.</span> : null}
      </fieldset>

      {library ? (
        <fieldset className="engines">
          <legend>The picture</legend>
          <label>
            <input type="checkbox" checked={slides} onChange={() => setSlides((on) => !on)} />
            Mostly slides or still pictures
          </label>
          <span className="muted small">
            Sends Gemini a fifth of the frames, which costs you less. Leave it off for anything
            that moves.
          </span>
        </fieldset>
      ) : null}

      {library && engines.includes('free') ? (
        <p className="muted small">
          A transcript-only report has the title, the description and what was said, with no summary
          or description of the picture. Gemini still listens to the video to write the words down,
          on your key.
        </p>
      ) : null}

      {!library && engines.includes('free') ? (
        <fieldset className="engines">
          <legend data-public>Free reports</legend>
          <p className="muted small">
            A free report has the title, the uploader&rsquo;s description, the transcript and
            the timestamps &mdash; and no summary, topics, visual description, style notes or
            chapters, because no model reads the video. Nothing is charged.
          </p>
          <label>
            <input
              type="checkbox"
              checked={whisper}
              onChange={() => setWhisper((on) => !on)}
            />
            Transcribe the audio instead of using captions
          </label>
          <span className="muted small">
            {whisper
              ? 'A subscription seat transcribes the audio, a few minutes for a half-hour ' +
                'video; a channel of a few hundred videos is measured in hours, not minutes. ' +
                'A capped paid Gemini Flash-Lite call is used only if every seat fails. Use ' +
                'it when the captions are poor or absent.'
              : 'Captions are fetched in seconds. The audio transcript still wins where both ' +
                'exist — this only decides whether it is made at all.'}
          </span>
        </fieldset>
      ) : null}

      {error ? <p className="error">{error}</p> : null}

      {preview ? (
        <>
          <div className="summary">
            <strong>
              {preview.channelTitle ?? preview.sourceType}
              {' · '}
              {preview.videos.length} video{preview.videos.length === 1 ? '' : 's'}
            </strong>
            <span className="muted">{formatTotalDuration(preview.totalDurationSeconds)} in total</span>
            {preview.truncated ? (
              <span className="warn">
                Showing the first {preview.previewLimit}; the source has more.
              </span>
            ) : null}
          </div>

          <div className="toolbar">
            <button
              type="button"
              onClick={() =>
                setSelected(
                  new Set(
                    sorted.filter((v) => !v.isLive).slice(0, batchCap).map((v) => v.videoId),
                  ),
                )
              }
            >
              Select first {batchCap}
            </button>
            <button type="button" onClick={() => setSelected(new Set())}>
              Clear
            </button>
            <label className="sort">
              Sort
              <select value={sort} onChange={(e) => setSort(e.target.value as SortOrder)}>
                <option value="newest">Newest first</option>
                <option value="oldest">Oldest first</option>
                <option value="longest">Longest first</option>
              </select>
            </label>
            <span className="spacer" />
            <span className={overCap ? 'error' : 'muted'}>
              {selectedVideos.length} of {batchCap} selected
            </span>
          </div>

          <table className="videos">
            <thead>
              <tr>
                <th />
                <th>Title</th>
                <th>Length</th>
                <th>Published</th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((video) => (
                <VideoRow
                  key={video.videoId}
                  video={video}
                  checked={selected.has(video.videoId)}
                  onToggle={() => toggle(video.videoId)}
                  warnings={warningsByVideo.get(video.videoId) ?? []}
                />
              ))}
            </tbody>
          </table>

          <div className="submit-bar">
            <div className="estimate">
              {library ? (
                <span>
                  About <strong>{formatUsd(ownEstimate)}</strong>
                </span>
              ) : (
                engines.filter(isPaidKind).map((engine) => (
                  <span key={engine}>
                    {reportKindLabel(engine)}: <strong>{formatUsd(estimate[engine])}</strong>
                  </span>
                ))
              )}
              <span className="muted">
                {nothingToDo ? (
                  <span className="muted small">
                    {nothingToDo} of {selectedVideos.length} already analysed and will be
                    skipped &mdash; re-run from the report to do one again.{' '}
                  </span>
                ) : null}
                {library
                  ? 'billed by Google to your own Gemini key; an estimate, before the job runs'
                  : allFree
                  ? /*
                     * Not "nothing is charged", which is what this said and which is false.
                     * A free report is assembled without a model — and every job queues a
                     * transcript task, which sends the transcript to Gemini to be translated
                     * whenever it is not already in the reader's language. The Mandarin
                     * podcast in CALIBRATION cost $0.098 to translate. For an English video
                     * the old sentence was true; for anything else it was the whole of the
                     * bill, stated as zero.
                     *
                     * The prompt panel directly below now says the same thing about the same
                     * call, which is how this was noticed — the two would have contradicted
                     * each other on one screen.
                     */
                    'no model writes a free report; a non-English transcript is still translated, which is charged'
                  : engines.filter(isPaidKind).every((engine) => estimate[engine] == null)
                    ? 'cost is unknown until the local worker downloads the file'
                    : 'estimated, before the job runs'}
              </span>
            </div>
            <span className="spacer" />
            {shortfalls.map((row) => (
              <span key={row.engine} className="warn small">
                {row.engine}: {formatUsd(row.cost)} estimated and {formatUsd(row.left)} left of
                this month&rsquo;s cap. The job will run until the cap is reached and hold the
                rest — nothing is lost, and held runs resume when you raise the cap in settings
                or the month turns over.
              </span>
            ))}
            {overCap ? (
              <span className="error">
                Over the {batchCap}-video cap. Deselect {selectedVideos.length - batchCap}
                {library || isFreeOnly(engines) ? ' videos.' : ' videos or raise the cap in settings.'}
              </span>
            ) : null}
            <button
              type="button"
              onClick={() => void onSubmit()}
              disabled={!selectedVideos.length || overCap || !engines.length || busy !== null}
            >
              {busy === 'submit' ? 'Creating…' : `Run ${selectedVideos.length} video(s)`}
            </button>
          </div>

          {/* Below the Run button, so it reads as "and this is what pressing it sends"
              rather than as another control to get past. */}
          <PromptDisclosure
            engines={engines}
            reportLanguage={reportLanguage}
            ownLibrary={library !== null}
          />
        </>
      ) : null}
    </section>
  );
}

function VideoRow({
  video,
  checked,
  onToggle,
  warnings,
}: {
  video: ExpandedVideo;
  checked: boolean;
  onToggle: () => void;
  warnings: string[];
}) {
  return (
    <tr className={video.isLive ? 'unavailable' : undefined}>
      <td>
        <input type="checkbox" checked={checked} onChange={onToggle} disabled={video.isLive} />
      </td>
      <td>
        <a href={video.url} target="_blank" rel="noreferrer">
          {video.title}
        </a>
        {warnings.length ? (
          <ul className="warnings">
            {warnings.map((message) => (
              <li key={message}>{message}</li>
            ))}
          </ul>
        ) : null}
      </td>
      {/* Zero is not a duration here, it is the absence of one: a Facebook preview has no
          duration until the worker downloads the file. "00:00" would read as an empty video. */}
      <td className="numeric">
        {video.isLive || !video.durationSeconds ? '—' : formatDuration(video.durationSeconds)}
      </td>
      <td className="muted">{formatDate(video.publishedAt)}</td>
    </tr>
  );
}
