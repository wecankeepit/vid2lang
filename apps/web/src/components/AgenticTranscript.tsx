import { useEffect, useMemo, useRef, useState } from 'react';
import type { StoredEyesResult, Transcript } from '@vid2lang/shared';
import { messageFor, shapeParagraphs } from '../lib/callables.js';
import { save } from '../lib/download.js';
import { renderMarkdown } from '../lib/markdown.js';
import { readAnalysis, readEyes, readTranscript } from '../lib/storage.js';

/**
 * The agentic transcript, with the reader in control of how much of it they see.
 *
 * The default view is not re-derived: it is the stored Markdown, character for character,
 * which is also what the PDF was made from. Every toggle that moves away from that default
 * switches to the structured view, and only then are the eyes file and transcript read and
 * the paragraph shaper called. A report nobody customises costs nothing extra, which is the
 * same rule the rest of this app follows.
 */

type Stream = 'seen' | 'heard';

interface View {
  timestamps: boolean;
  seen: boolean;
  heard: boolean;
}

interface Props {
  videoId: string;
  runId: string;
  title: string;
  durationSeconds: number;
  /** The stored transcript section, including its `## Transcript` heading. */
  transcriptMarkdown: string;
  /** Everything before `## Transcript`, front matter included, for the view export. */
  exportPrefix: string;
  /** Everything from `## Engine transcript` onward, for the view export. */
  exportSuffix: string;
}

interface Entry {
  start: number;
  end: number;
  stream: Stream;
  text: string;
  screen: string[];
}

interface Group {
  start: number;
  end: number;
  title: string | null;
}

const BLOCK_SECONDS = 300;

function readView(): View {
  const params = new URLSearchParams(window.location.search);
  const on = (name: string) => params.get(name) !== '0';
  const seen = on('seen');
  const heard = on('heard');
  // Two streams can both be off only if the URL says so; the interface refuses to produce
  // that state, and a hand-edited URL falls back to the one that still shows something.
  return {
    timestamps: on('ts'),
    seen: seen || !heard,
    heard: heard || !seen,
  };
}

function mmss(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(whole / 60);
  return `${minutes}:${String(whole % 60).padStart(2, '0')}`;
}

function slug(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '').slice(0, 80) || 'report';
}

function chapterGroups(chapters: { start: string; title: string }[], duration: number): Group[] {
  const parsed = chapters
    .map((chapter) => ({ start: parseClock(chapter.start), title: chapter.title }))
    .filter((chapter): chapter is { start: number; title: string } => chapter.start !== null)
    .sort((a, b) => a.start - b.start);

  const source: Group[] =
    parsed.length >= 2
      ? parsed.map((chapter, index) => ({
          start: chapter.start,
          end: parsed[index + 1]?.start ?? Math.max(duration, chapter.start + 1),
          title: chapter.title,
        }))
      : Array.from({ length: Math.max(1, Math.ceil(duration / BLOCK_SECONDS)) }, (_, i) => ({
          start: i * BLOCK_SECONDS,
          end: Math.min(duration, (i + 1) * BLOCK_SECONDS),
          title: null,
        }));

  // The first chapter rarely starts at 0, and material before it is still material.
  if (source[0] && source[0].start > 0) {
    source.unshift({ start: 0, end: source[0].start, title: null });
  }
  return source;
}

function parseClock(value: string): number | null {
  const match = /^(\d+):(\d{1,2})(?::(\d{1,2}))?$/.exec(value.trim());
  if (!match) return null;
  const [, a, b, c] = match;
  if (a === undefined || b === undefined) return null;
  return c === undefined
    ? Number(a) * 60 + Number(b)
    : Number(a) * 3600 + Number(b) * 60 + Number(c);
}

/** Split joined lines at the model's paragraph starts; always yields at least one. */
function paragraphs(texts: string[], starts: number[]): string[] {
  const bounds = [...new Set([0, ...starts])].sort((a, b) => a - b);
  const out: string[] = [];
  for (let i = 0; i < bounds.length; i += 1) {
    const from = bounds[i] ?? 0;
    const to = bounds[i + 1] ?? texts.length;
    const text = texts
      .slice(from, to)
      .join(' ')
      .replace(/\s+/g, ' ')
      .trim();
    if (text) out.push(text);
  }
  return out.length ? out : [texts.join(' ').trim()].filter(Boolean);
}

export function AgenticTranscript({
  videoId,
  runId,
  title,
  durationSeconds,
  transcriptMarkdown,
  exportPrefix,
  exportSuffix,
}: Props) {
  const [view, setView] = useState<View>(readView);
  const defaultView = view.timestamps && view.seen && view.heard;

  const [eyes, setEyes] = useState<StoredEyesResult | null>(null);
  const [transcript, setTranscript] = useState<Transcript | null>(null);
  const [chapters, setChapters] = useState<{ start: string; title: string }[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [breaks, setBreaks] = useState<Record<string, number[]>>({});
  const [shaping, setShaping] = useState<Record<string, boolean>>({});
  const requested = useRef(new Set<string>());
  const started = useRef(false);

  // The URL carries the view so a link opens the way its sender saw it.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const put = (name: string, value: boolean) => {
      if (value) params.delete(name);
      else params.set(name, '0');
    };
    put('ts', view.timestamps);
    put('seen', view.seen);
    put('heard', view.heard);
    const query = params.toString();
    window.history.replaceState(null, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
  }, [view]);

  // Read the timeline only once the default has been left; the default needs none of it.
  //
  // No cleanup and no `loading` in the dependencies: `setLoading(true)` re-renders, and an
  // effect that both owns the request and re-runs on its own loading flag tears itself down
  // on the first render after starting. That is exactly the bug this comment replaces —
  // the page sat at "Reading the timeline…" forever, because the cancellation ran before
  // the response could arrive and the flag it left behind was never cleared.
  useEffect(() => {
    if (defaultView || started.current) return;
    started.current = true;
    setLoading(true);
    setError(null);
    Promise.all([
      readEyes(videoId, 'agentic', runId),
      readTranscript(videoId),
      readAnalysis(videoId, 'agentic', runId),
    ])
      .then(([eyesResult, transcriptResult, analysis]) => {
        setEyes(eyesResult);
        setTranscript(transcriptResult);
        setChapters(analysis?.chapters ?? []);
        setLoaded(true);
      })
      .catch((err) => setError(messageFor(err)))
      .finally(() => setLoading(false));
  }, [defaultView, videoId, runId]);

  const entries = useMemo<Entry[]>(() => {
    const out: Entry[] = [];
    if (view.seen && eyes) {
      for (const shot of eyes.shots) {
        out.push({
          start: shot.start,
          end: shot.end,
          stream: 'seen',
          text: shot.visible,
          screen: shot.on_screen_text ?? [],
        });
      }
    }
    if (view.heard && transcript) {
      for (const segment of transcript.segments) {
        out.push({
          start: segment.start_seconds,
          end: segment.end_seconds ?? segment.start_seconds + 2,
          stream: 'heard',
          text: segment.text,
          screen: [],
        });
      }
    }
    return out.sort((a, b) => a.start - b.start || (a.stream === 'heard' ? -1 : 1));
  }, [eyes, transcript, view.seen, view.heard]);

  const groups = useMemo(() => {
    // Front matter is the first answer; a report without a duration still needs blocks, so
    // the last timestamp in the timeline is the fallback. Zero would make one empty group.
    const span =
      durationSeconds > 0
        ? durationSeconds
        : Math.max(entries.reduce((max, entry) => Math.max(max, entry.end), 0), 1);
    return chapterGroups(chapters, span);
  }, [chapters, durationSeconds, entries]);

  // Ask for paragraph boundaries only in prose mode, and only once per group and stream.
  useEffect(() => {
    if (view.timestamps || !loaded) return;
    const streams: Stream[] = [view.seen ? 'seen' : null, view.heard ? 'heard' : null].filter(
      (stream): stream is Stream => stream !== null,
    );
    for (const group of groups) {
      for (const stream of streams) {
        const key = `${group.start}:${stream}`;
        if (requested.current.has(key)) continue;
        const texts = entries
          .filter((entry) => entry.stream === stream && entry.start >= group.start && entry.start < group.end)
          .map((entry) => entry.text);
        if (!texts.length) continue;
        requested.current.add(key);
        if (texts.length <= 3) {
          setBreaks((current) => ({ ...current, [key]: [0] }));
          continue;
        }
        setShaping((current) => ({ ...current, [key]: true }));
        shapeParagraphs(texts.join('\n'), stream)
          .then((starts) => setBreaks((current) => ({ ...current, [key]: starts })))
          .catch(() => setBreaks((current) => ({ ...current, [key]: [0] })))
          .finally(() => setShaping((current) => ({ ...current, [key]: false })));
      }
    }
  }, [view.timestamps, view.seen, view.heard, loaded, groups, entries]);

  const set = (next: Partial<View>) => setView((current) => ({ ...current, ...next }));

  const description = [
    view.timestamps ? 'with timestamps' : 'without timestamps',
    view.seen && view.heard ? 'scenes and speech' : view.seen ? 'scenes only' : 'speech only',
  ].join(', ');

  /** The view as a document — what is on screen at the moment the button is pressed. */
  function viewMarkdown(): string {
    const lines = ['## Transcript', '', `_Agentic transcript, ${description}._`, ''];
    if (view.timestamps) {
      for (const entry of entries) {
        const screen = entry.screen.length ? ` _On screen: ${entry.screen.join(' · ')}_` : '';
        lines.push(
          `- **[${mmss(entry.start)}–${mmss(entry.end)}] · ${entry.stream === 'seen' ? 'Seen' : 'Heard'}** — ${entry.text}${screen}`,
        );
      }
      return lines.join('\n');
    }
    for (const group of groups) {
      const inGroup = entries.filter((entry) => entry.start >= group.start && entry.start < group.end);
      if (!inGroup.length) continue;
      lines.push(`### ${mmss(group.start)} · ${group.title ?? 'No chapter'}`);
      for (const stream of ['seen', 'heard'] as Stream[]) {
        if (stream === 'seen' && !view.seen) continue;
        if (stream === 'heard' && !view.heard) continue;
        const texts = inGroup.filter((entry) => entry.stream === stream).map((entry) => entry.text);
        if (!texts.length) continue;
        const key = `${group.start}:${stream}`;
        if (view.seen && view.heard) lines.push(`**${stream === 'seen' ? 'Seen' : 'Heard'}**`);
        for (const paragraph of paragraphs(texts, breaks[key] ?? [0])) lines.push(paragraph, '');
      }
    }
    return lines.join('\n');
  }

  function downloadView() {
    const markdown = `${exportPrefix}${viewMarkdown()}\n\n${exportSuffix}`.trimEnd() + '\n';
    save(`${slug(title)}-${slug(description)}.md`, markdown, 'text/markdown;charset=utf-8');
  }

  return (
    <section className="agentic-transcript">
      <div className="transcript-controls">
        <h2 data-public>Transcript</h2>
        <label>
          <input
            type="checkbox"
            checked={view.timestamps}
            onChange={(event) => set({ timestamps: event.target.checked })}
          />{' '}
          timestamps
        </label>
        <label>
          <input
            type="checkbox"
            checked={view.seen}
            disabled={view.seen && !view.heard}
            onChange={(event) => set({ seen: event.target.checked })}
          />{' '}
          seen
        </label>
        <label>
          <input
            type="checkbox"
            checked={view.heard}
            disabled={view.heard && !view.seen}
            onChange={(event) => set({ heard: event.target.checked })}
          />{' '}
          speech
        </label>
        {defaultView ? null : (
          <>
            <span className="spacer" />
            <button type="button" onClick={downloadView} disabled={loading || !loaded}>
              Download this view .md
            </button>
            <button type="button" onClick={() => window.print()}>
              Print / Save as PDF
            </button>
          </>
        )}
      </div>

      {defaultView ? (
        <div
          className="report"
          // The stored section, sanitized by renderMarkdown like the rest of the report.
          dangerouslySetInnerHTML={{
            __html: renderMarkdown(transcriptMarkdown.replace(/^## Transcript\s*\n/, '')),
          }}
        />
      ) : loading ? (
        <p className="muted">Reading the timeline…</p>
      ) : error ? (
        <p className="error">{error}</p>
      ) : !entries.length ? (
        <p className="muted">Nothing stored for this view.</p>
      ) : view.timestamps ? (
        <ul className="transcript-entries">
          {entries.map((entry, index) => (
            <li key={index}>
              <span className="mono small muted">
                {mmss(entry.start)}–{mmss(entry.end)}
              </span>{' '}
              <strong>{entry.stream === 'seen' ? 'Seen' : 'Heard'}</strong> — {entry.text}
              {entry.screen.length ? (
                <em className="muted"> On screen: {entry.screen.join(' · ')}</em>
              ) : null}
            </li>
          ))}
        </ul>
      ) : (
        groups.map((group) => {
          const inGroup = entries.filter(
            (entry) => entry.start >= group.start && entry.start < group.end,
          );
          if (!inGroup.length) return null;
          return (
            <div key={group.start}>
              <h3>
                {mmss(group.start)} · {group.title ?? 'No chapter'}
              </h3>
              {(['seen', 'heard'] as Stream[]).map((stream) => {
                if (stream === 'seen' && !view.seen) return null;
                if (stream === 'heard' && !view.heard) return null;
                const texts = inGroup
                  .filter((entry) => entry.stream === stream)
                  .map((entry) => entry.text);
                if (!texts.length) return null;
                const key = `${group.start}:${stream}`;
                const shaped = breaks[key];
                return (
                  <div key={stream}>
                    {view.seen && view.heard ? (
                      <div className="muted small">{stream === 'seen' ? 'Seen' : 'Heard'}</div>
                    ) : null}
                    {(shaped ? paragraphs(texts, shaped) : [texts.join(' ')]).map((text, index) => (
                      <p key={index}>{text}</p>
                    ))}
                    {shaping[key] ? <span className="muted small">shaping…</span> : null}
                  </div>
                );
              })}
            </div>
          );
        })
      )}

      {!defaultView && !loading && !error && view.seen && !eyes ? (
        <p className="muted small">
          This report's run has no shot list stored beside it; showing speech only.
        </p>
      ) : null}
    </section>
  );
}
