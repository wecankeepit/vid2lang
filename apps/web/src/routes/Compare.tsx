import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  agreementOf,
  compareAnalyses,
  formatDrift,
  formatTimestamp,
  type StoredAnalysisResult,
  type Agreement,
  type Engine,
  type SectionComparison,
  type Transcript,
} from '@vid2lang/shared';
import { useReportPair } from '../lib/data.js';
import { readAnalysis, readTranscript } from '../lib/storage.js';
import { messageFor } from '../lib/callables.js';

/**
 * The compare view.
 *
 * Two columns of prose is not a comparison: on a 53-second animation one engine reported
 * "3D animated white peg pieces" and the other "2D animated video", and nobody skimming two
 * paragraphs catches that. So every section carries a marker for how far apart the two are,
 * and the words one engine used that the other never did are pulled out where they can be
 * seen.
 *
 * The markers are word overlap, not comprehension. Low overlap can mean disagreement or just
 * different phrasing, and the page says so — reading the two texts is still the only way to
 * tell which.
 */

const LEFT: Engine = 'gemini';
const RIGHT: Engine = 'twelvelabs';

export default function Compare() {
  const { videoId } = useParams<{ videoId: string }>();
  const { data: pair, loading, error } = useReportPair(videoId);

  const [analyses, setAnalyses] = useState<Partial<Record<Engine, StoredAnalysisResult>>>({});
  const [transcript, setTranscript] = useState<Transcript | null>(null);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [fetching, setFetching] = useState(false);

  useEffect(() => {
    if (!videoId || !pair) return;
    const wanted = ([LEFT, RIGHT] as const).filter((engine) => pair[engine]);
    if (!wanted.length) return;

    let cancelled = false;
    setFetching(true);
    setFetchError(null);

    Promise.all([
      Promise.all(
        wanted.map(async (engine) => [engine, await readAnalysis(videoId, engine, pair[engine]!.runId)] as const),
      ),
      readTranscript(videoId),
    ])
      .then(([loaded, storedTranscript]) => {
        if (cancelled) return;
        setAnalyses(Object.fromEntries(loaded.filter(([, value]) => value)) as Partial<
          Record<Engine, StoredAnalysisResult>
        >);
        setTranscript(storedTranscript);
      })
      .catch((err) => !cancelled && setFetchError(messageFor(err)))
      .finally(() => !cancelled && setFetching(false));

    return () => {
      cancelled = true;
    };
  }, [videoId, pair]);

  const sections = useMemo(() => {
    const left = analyses[LEFT];
    const right = analyses[RIGHT];
    return left && right ? compareAnalyses(left, right) : null;
  }, [analyses]);

  if (!videoId) {
    return (
      <section className="page">
        <h1 data-public data-part="compare">Compare</h1>
        <p className="muted">
          Pick a video from <Link to="/reports">Reports</Link>. Compare needs both engines to
          have reported on it.
        </p>
      </section>
    );
  }

  if (loading) return <section className="page"><p className="muted">Loading…</p></section>;
  if (error) return <section className="page"><p className="error">{error}</p></section>;

  const missing = ([LEFT, RIGHT] as const).filter((engine) => !pair?.[engine]);
  // The reader's language for the heading, matching the Reports list and the report page.
  // The compare view's own content comes from the analyses, which are already written in it.
  const title =
    pair?.[LEFT]?.titleTranslated ??
    pair?.[RIGHT]?.titleTranslated ??
    pair?.[LEFT]?.title ??
    pair?.[RIGHT]?.title ??
    videoId;

  return (
    <section className="page wide">
      <h1 data-part="compare">{title}</h1>
      <div className="summary">
        <a href={`https://www.youtube.com/watch?v=${videoId}`} target="_blank" rel="noreferrer">
          watch
        </a>
        {([LEFT, RIGHT] as const).map((engine) =>
          pair?.[engine] ? (
            <Link key={engine} to={`/reports/${videoId}/${engine}`}>
              {engine} report
            </Link>
          ) : null,
        )}
        {transcript ? (
          <span className="muted">transcript: {transcript.source}</span>
        ) : null}
      </div>

      {missing.length ? (
        <p className="warn">
          Only {missing.length === 2 ? 'neither engine has' : `${missing.join(' and ')} has not`}{' '}
          reported on this video. Run the other arm to compare.
        </p>
      ) : null}
      {fetchError ? <p className="error">{fetchError}</p> : null}
      {fetching ? <p className="muted">Fetching both analyses…</p> : null}

      {sections ? (
        <>
          <p className="muted">
            Markers show how much wording the two engines share, section by section. Low
            overlap can mean they disagree or simply describe the same thing differently —
            the words listed under each column are the ones only that engine used.
          </p>

          <div className="compare">
            <div className="compare-head">
              <span />
              <strong>{LEFT}</strong>
              <strong>{RIGHT}</strong>
            </div>
            {sections.map((section) => (
              <Section key={section.key} section={section} />
            ))}
          </div>

          {transcript ? (
            <TranscriptDiff
              transcript={transcript}
              left={analyses[LEFT]}
              right={analyses[RIGHT]}
            />
          ) : null}
        </>
      ) : null}
    </section>
  );
}

function Section({ section }: { section: SectionComparison }) {
  const agreement = agreementOf(section);
  return (
    <div className={`compare-row ${agreement}`}>
      <div className="compare-label">
        <strong>{section.label}</strong>
        <AgreementBadge agreement={agreement} />
      </div>

      {section.kind === 'prose' ? (
        <>
          <ProseCell text={section.left} only={section.onlyLeft} />
          <ProseCell text={section.right} only={section.onlyRight} />
        </>
      ) : null}

      {section.kind === 'list' ? (
        <>
          <ListCell shared={section.both} only={section.onlyLeft} />
          <ListCell shared={section.both} only={section.onlyRight} />
        </>
      ) : null}

      {section.kind === 'chapters' ? (
        <div className="compare-chapters">
          {section.aligned.map((pair, index) => (
            <div key={index} className={pair.left && pair.right ? 'paired' : 'unpaired'}>
              <span className="mono">
                {pair.left ? pair.left.start : <span className="muted">—</span>}
              </span>
              <span>{pair.left?.title ?? <span className="muted">nothing here</span>}</span>
              <span className="mono">
                {pair.right ? pair.right.start : <span className="muted">—</span>}
              </span>
              <span>{pair.right?.title ?? <span className="muted">nothing here</span>}</span>
              <span className="muted small">
                {pair.driftSeconds === null
                  ? 'unpaired'
                  : pair.driftSeconds === 0
                    ? 'same'
                    : `${formatDrift(pair.driftSeconds)} apart`}
              </span>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function ProseCell({ text, only }: { text: string; only: string[] }) {
  return (
    <div className="compare-cell">
      {text.trim() ? <p>{text}</p> : <p className="muted">Nothing said.</p>}
      {only.length ? (
        <p className="only">
          <span className="muted small">only here: </span>
          {/* Separated by real whitespace, not only by CSS margins: these get copied out of
              the page and read in plain text, where adjacent inline-blocks run together. */}
          {only.map((word, index) => (
            <span key={word}>
              {index > 0 ? ' ' : ''}
              <span className="term">{word}</span>
            </span>
          ))}
        </p>
      ) : null}
    </div>
  );
}

function ListCell({ shared, only }: { shared: string[]; only: string[] }) {
  return (
    <div className="compare-cell">
      <ul className="terms">
        {shared.map((item) => (
          <li key={`s-${item}`}>{item}</li>
        ))}
        {only.map((item) => (
          <li key={`o-${item}`} className="only-item">
            {item}
          </li>
        ))}
      </ul>
      {!shared.length && !only.length ? <p className="muted">Nothing listed.</p> : null}
    </div>
  );
}

function AgreementBadge({ agreement }: { agreement: Agreement }) {
  const label: Record<Agreement, string> = {
    close: 'close',
    partial: 'partial',
    divergent: 'divergent',
    empty: 'empty',
  };
  return <span className={`pill agreement ${agreement}`}>{label[agreement]}</span>;
}

/**
 * The primary transcript against each engine's own.
 *
 * Not a word-level diff: the interesting question is not which syllables differ but how much
 * each engine's transcription drifts from the captions, and whether it dropped anything. The
 * counts and the first lines answer that in less space than a diff would.
 */
function TranscriptDiff({
  transcript,
  left,
  right,
}: {
  transcript: Transcript;
  left?: StoredAnalysisResult;
  right?: StoredAnalysisResult;
}) {
  const primaryWords = countWords(transcript.segments.map((s) => s.text).join(' '));

  return (
    <section className="transcripts">
      <h2>Transcripts</h2>
      <p className="muted">
        The primary transcript is engine-independent — {transcript.source}
        {transcript.detail ? ` (${transcript.detail})` : ''}. Each engine's own transcription
        is kept beside it so a disagreement is visible without ever defining the primary one.
      </p>
      <table>
        <thead>
          <tr>
            <th>Source</th>
            <th className="numeric">Segments</th>
            <th className="numeric">Words</th>
            <th className="numeric">vs primary</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>
              <strong>primary</strong> <span className="muted">{transcript.source}</span>
            </td>
            <td className="numeric">{transcript.segments.length}</td>
            <td className="numeric">{primaryWords}</td>
            <td className="numeric muted">—</td>
          </tr>
          {([[LEFT, left], [RIGHT, right]] as const).map(([engine, analysis]) => {
            const segments = analysis?.engine_transcript ?? [];
            const words = countWords(segments.map((s) => s.text).join(' '));
            const delta = primaryWords ? Math.round(((words - primaryWords) / primaryWords) * 100) : 0;
            return (
              <tr key={engine}>
                <td>{engine}</td>
                <td className="numeric">{segments.length || <span className="muted">—</span>}</td>
                <td className="numeric">{words || <span className="muted">—</span>}</td>
                <td className={`numeric ${Math.abs(delta) > 20 ? 'warn' : 'muted'}`}>
                  {segments.length ? `${delta > 0 ? '+' : ''}${delta}%` : '—'}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="muted small">
        First primary line at {formatTimestamp(transcript.segments[0]?.start_seconds ?? 0)}.
      </p>
    </section>
  );
}

function countWords(text: string): number {
  return text.trim() ? text.trim().split(/\s+/).length : 0;
}
