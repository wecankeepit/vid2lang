import { useMemo, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { SELECTABLE_ENGINES, type Engine } from '@vid2lang/shared';
import {
  createJob,
  messageFor,
  searchChannels,
  searchSubtitles,
  type CaptionHit,
  type ChannelHit,
  type FilmotQuota,
} from '../lib/callables.js';
import { MissingKeys } from '../components/MissingKeys.js';
import { formatDate, formatDuration } from '../lib/format.js';

/**
 * Caption search.
 *
 * The unit here is a moment, not a video: every result is one hit, with the line that
 * matched and a link that opens YouTube at the second it was said. The same video appearing
 * three times is the point, not a bug.
 */

const LANGUAGES = [
  { code: '', label: 'Any language' },
  { code: 'en', label: 'English' },
  { code: 'es', label: 'Spanish' },
  { code: 'fr', label: 'French' },
  { code: 'de', label: 'German' },
  { code: 'pt', label: 'Portuguese' },
  { code: 'nl', label: 'Dutch' },
  { code: 'ja', label: 'Japanese' },
];

export default function Search() {
  const navigate = useNavigate();

  const [query, setQuery] = useState('');
  const [language, setLanguage] = useState('');
  const [channelQuery, setChannelQuery] = useState('');
  const [channel, setChannel] = useState<ChannelHit | null>(null);
  const [channelOptions, setChannelOptions] = useState<ChannelHit[] | null>(null);

  const [hits, setHits] = useState<CaptionHit[] | null>(null);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(false);
  const [quota, setQuota] = useState<FilmotQuota | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [engines, setEngines] = useState<Engine[]>(['gemini']);
  const [busy, setBusy] = useState<'search' | 'channels' | 'submit' | null>(null);
  const [error, setError] = useState<string | null>(null);

  // A video selected twice from two hits is still one video in the job.
  const selectedVideos = useMemo(() => [...selected], [selected]);

  async function runSearch(event: FormEvent | null, nextPage = 1) {
    event?.preventDefault();
    if (!query.trim()) return;
    setBusy('search');
    setError(null);
    try {
      const response = await searchSubtitles(query.trim(), {
        page: nextPage,
        language: language || undefined,
        channelId: channel?.channelId,
      });
      setHits(response.page.results);
      setPage(response.page.page);
      setHasMore(response.page.hasMore);
      setQuota(response.quota);
    } catch (err) {
      setHits(null);
      setError(messageFor(err));
    } finally {
      setBusy(null);
    }
  }

  async function findChannels() {
    if (!channelQuery.trim()) return;
    setBusy('channels');
    setError(null);
    try {
      const response = await searchChannels(channelQuery.trim());
      setChannelOptions(response.page.results);
      setQuota(response.quota);
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(null);
    }
  }

  async function onSubmit() {
    if (!selectedVideos.length) return;
    setBusy('submit');
    setError(null);
    try {
      const result = await createJob({
        searchQuery: query.trim(),
        videoIds: selectedVideos,
        engines,
      });
      navigate(`/jobs/${result.jobId}`);
    } catch (err) {
      setError(messageFor(err));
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

  return (
    <section className="page wide">
      <h1 data-public data-part="search">Search</h1>
      <p className="muted">
        Full text of what was said. Phrases in double quotes; <code>AND</code>, <code>OR</code>,{' '}
        <code>NEAR/5</code> between terms.
      </p>

      <MissingKeys names={['filmot']} />

      <form onSubmit={(e) => void runSearch(e)} className="url-form">
        <input
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={'"children\'s suffrage"  ·  bees NEAR/5 pollination'}
          aria-label="Caption search"
          spellCheck={false}
        />
        <label className="sort">
          <select
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
            aria-label="Language"
          >
            {LANGUAGES.map((option) => (
              <option key={option.code} value={option.code}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <button type="submit" disabled={!query.trim() || busy !== null}>
          {busy === 'search' ? 'Searching…' : 'Search'}
        </button>
      </form>

      <div className="toolbar">
        <input
          type="text"
          value={channelQuery}
          onChange={(e) => setChannelQuery(e.target.value)}
          placeholder="Limit to a channel…"
          aria-label="Channel filter"
          className="channel-input"
        />
        <button type="button" onClick={() => void findChannels()} disabled={busy !== null}>
          {busy === 'channels' ? 'Finding…' : 'Find channel'}
        </button>
        {channel ? (
          <span className="pill done">
            {channel.name}{' '}
            <button type="button" className="link" onClick={() => setChannel(null)}>
              clear
            </button>
          </span>
        ) : null}
        <span className="spacer" />
        <Quota quota={quota} />
      </div>

      {channelOptions?.length ? (
        <ul className="channel-options">
          {channelOptions.slice(0, 8).map((option) => (
            <li key={option.channelId}>
              <button
                type="button"
                className="link"
                onClick={() => {
                  setChannel(option);
                  setChannelOptions(null);
                }}
              >
                {option.name ?? option.channelId}
              </button>
              {option.subscriberCount ? (
                <span className="muted"> · {compact(option.subscriberCount)} subscribers</span>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}

      {error ? <p className="error">{error}</p> : null}

      {hits ? (
        hits.length ? (
          <>
            <table className="videos">
              <thead>
                <tr>
                  <th />
                  <th>Said</th>
                  <th>Video</th>
                  <th>At</th>
                </tr>
              </thead>
              <tbody>
                {hits.map((hit, index) => (
                  <tr key={`${hit.videoId}-${hit.startSeconds ?? index}`}>
                    <td>
                      <input
                        type="checkbox"
                        checked={selected.has(hit.videoId)}
                        onChange={() => toggle(hit.videoId)}
                        aria-label={`Add ${hit.title ?? hit.videoId} to a job`}
                      />
                    </td>
                    <td>{hit.snippet ?? <span className="muted">—</span>}</td>
                    <td>
                      <a
                        href={`https://www.youtube.com/watch?v=${hit.videoId}`}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {hit.title ?? hit.videoId}
                      </a>
                      <div className="muted">
                        {hit.channel}
                        {hit.publishedAt ? ` · ${formatDate(hit.publishedAt)}` : ''}
                        {hit.durationSeconds ? ` · ${formatDuration(hit.durationSeconds)}` : ''}
                      </div>
                    </td>
                    <td className="numeric">
                      {hit.startSeconds === null ? (
                        <span className="muted">—</span>
                      ) : (
                        <a
                          href={`https://www.youtube.com/watch?v=${hit.videoId}&t=${Math.floor(hit.startSeconds)}s`}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {formatDuration(hit.startSeconds)}
                        </a>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>

            <div className="toolbar">
              <button
                type="button"
                onClick={() => void runSearch(null, page - 1)}
                disabled={page <= 1 || busy !== null}
              >
                Previous
              </button>
              <span className="muted">Page {page}</span>
              <button
                type="button"
                onClick={() => void runSearch(null, page + 1)}
                disabled={!hasMore || busy !== null}
              >
                Next
              </button>
            </div>

            <div className="submit-bar">
              <span className="muted">
                {selectedVideos.length} video{selectedVideos.length === 1 ? '' : 's'} selected
              </span>
              <span className="spacer" />
              <fieldset className="engines inline">
                {/* `SELECTABLE_ENGINES`, not a literal: a retired engine must disappear from
                    the form by being retired, not by someone remembering to edit this list. */}
                {SELECTABLE_ENGINES.map((engine) => (
                  <label key={engine}>
                    <input
                      type="checkbox"
                      checked={engines.includes(engine)}
                      onChange={() =>
                        setEngines((current) =>
                          current.includes(engine)
                            ? current.filter((e) => e !== engine)
                            : [...current, engine].sort(),
                        )
                      }
                    />
                    {engine}
                  </label>
                ))}
              </fieldset>
              <button
                type="button"
                onClick={() => void onSubmit()}
                disabled={!selectedVideos.length || !engines.length || busy !== null}
              >
                {busy === 'submit' ? 'Creating…' : `Report on ${selectedVideos.length}`}
              </button>
            </div>
          </>
        ) : (
          <p className="muted">Nothing said that, in the corpus Filmot has indexed.</p>
        )
      ) : null}
    </section>
  );
}

/**
 * The plan allows a thousand requests a month, which is few enough that the number belongs
 * in front of the person spending them rather than in a dashboard somewhere.
 */
function Quota({ quota }: { quota: FilmotQuota | null }) {
  if (!quota?.requestsRemaining) return null;
  const low = quota.requestsLimit ? quota.requestsRemaining / quota.requestsLimit < 0.1 : false;
  return (
    <span className={low ? 'warn' : 'muted'}>
      {quota.requestsRemaining.toLocaleString()} of{' '}
      {(quota.requestsLimit ?? 0).toLocaleString()} Filmot requests left this month
    </span>
  );
}

function compact(value: number): string {
  return new Intl.NumberFormat(undefined, { notation: 'compact' }).format(value);
}
