import type { Report } from '../types/report.js';
import { COVERAGE_WARNING_THRESHOLD, transcriptSourceLabel } from '../types/transcript.js';
import type { Transcript, TranscriptSegment } from '../types/transcript.js';
import type { StoredAnalysisResult } from '../types/analysis.js';
import type {
  StoredAnalysisPart,
  StoredEyesResult,
  StoredEyesPartial,
  StoredEyesWindow,
} from '../types/eyes.js';
import { SOUND_NOT_HEARD, SOUND_UNCHECKED, soundVerdict } from '../hearing.js';
import { formatTimestamp, parseTimestamp } from '../types/timestamp.js';
import { heatmapIsInformative, heatmapPeaks, sparkline } from '../types/heatmap.js';
import { languageName } from '../language.js';
import { emitFrontMatter, type FrontMatterValue } from './yaml.js';

/**
 * The report renderer. One Markdown file per video per engine, fixed section order, so the
 * compare view and any downstream tool can parse it without knowing which arm ran.
 *
 * Pure and dependency-free on purpose: it runs in a Cloud Function for Arm A and, via the
 * emitted JSON Schema and a Python port, in the worker for Arm B.
 */

/** How often the transcript gets a timestamp marker when chapters do not supply the rhythm. */
const TRANSCRIPT_MARK_INTERVAL_SECONDS = 30;

export interface RenderOptions {
  /** Seconds between transcript timestamp markers. */
  markIntervalSeconds?: number;
}

export function renderReport(report: Report, options: RenderOptions = {}): string {
  const { front_matter: fm, analysis, transcript, processing_notes } = report;

  const frontMatter: Record<string, FrontMatterValue> = {
    video_id: fm.video_id,
    title: fm.title,
    ...(fm.title_translated ? { title_translated: fm.title_translated } : {}),
    report_language: fm.report_language ?? 'en',
    channel: fm.channel,
    channel_id: fm.channel_id,
    published_at: fm.published_at ?? null,
    duration_seconds: fm.duration_seconds,
    url: fm.url,
    language_spoken: spokenLanguage(fm.language_spoken, transcript),
    engine: fm.engine,
    model: fm.model,
    arm_variant: fm.arm_variant,
    transcript_source: fm.transcript_source,
    generated_at: fm.generated_at,
    run_id: fm.run_id,
    vid2lang_version: fm.vid2lang_version,
  };

  /**
   * The sections a model writes, present only when one ran.
   *
   * Stubs were the alternative — six headings each saying "not available" — and they are
   * worse reading and no more honest. The fact that matters is said once, prominently, by
   * `renderNoAnalysis`, and the reader is not left hunting through empty sections to find it.
   *
   * Absence is safe to key on here because it has exactly one cause: `buildAndStoreReport`
   * requires an analysis, so a paid run that failed produces no report at all rather than a
   * report missing its middle. `front_matter.engine` states which kind this is regardless, so
   * nothing downstream has to work it out from what is missing.
   */
  const analysed: string[] = analysis
    ? [
        renderSummary(analysis),
        renderTopics(analysis),
        renderVisual(analysis),
        renderStyle(analysis, report.analysis_parts),
        renderChapters(analysis, fm.url),
      ]
    : [renderNoAnalysis(fm)];

  const parts: string[] = [
    emitFrontMatter(frontMatter),
    '',
    renderTitle(fm),
    '',
    renderSourceDescription(report.source_description, fm.report_language ?? 'en'),
    renderMostReplayed(report, transcript),
    ...analysed,
    //: Before the transcript, so a reader meets "the Seen entries stop here" before reading
    //: them, not after wondering why they thin out.
    report.eyes && report.eyes.shots.length
      ? renderEyesPartial(report.eyes_partial, report.eyes_made_from, report.eyes, fm.duration_seconds)
      : '',
    report.eyes && report.eyes.shots.length
      ? renderMergedTranscript(transcript, report.eyes, analysis, fm.url)
      : renderTranscript(
          transcript,
          fm.url,
          options.markIntervalSeconds ?? TRANSCRIPT_MARK_INTERVAL_SECONDS,
        ),
    // Directly after the Seen entries it explains, so a reader meets the provenance while the
    // descriptions are still in view.
    report.eyes && report.eyes.shots.length ? renderEyesProvenance(report.eyes_made_from) : '',
    renderAnalysisProvenance(report.analysis_parts),
    renderTranslation(transcript, fm.url, options.markIntervalSeconds ?? TRANSCRIPT_MARK_INTERVAL_SECONDS),
    ...(analysis ? [renderEngineTranscript(analysis, fm.engine)] : []),
    renderProcessingNotes(report),
  ];

  return parts.filter(Boolean).join('\n') + '\n';
}

/**
 * The spoken language, or `none` when there is nothing spoken.
 *
 * Gemini answers `nn` on a music-only video — apparently for "none". `nn` is also the ISO
 * code for Norwegian Nynorsk, so the string alone cannot be trusted to mean either thing.
 *
 * The evidence decides instead: only a transcript that recorded *no speech* turns the field
 * into `none`. A video with speech that Gemini labels `nn` keeps `nn`, because there it
 * probably is Nynorsk. Mapping on the string would have quietly relabelled every genuine
 * Nynorsk video as having no dialogue.
 */
function spokenLanguage(
  claimed: string | null | undefined,
  transcript: Transcript,
): string | null {
  if (transcript.source === 'none_no_speech') return 'none';
  const value = (claimed ?? '').trim();
  if (!value) return null;
  return value.toLowerCase() === 'none' ? 'none' : value;
}

/**
 * The moments viewers go back to, and what is being said at each.
 *
 * The timestamps alone would be close to useless — "6:12, 9:40, 14:02" is three numbers — so
 * every peak carries the transcript line at that second. That pairing is the whole feature:
 * the analysis says what the video contains, this says which thirty seconds of it people
 * replay, and the two are different questions that neither one answers for the other.
 *
 * The section is omitted when the graph has no peak worth reporting, rather than printed
 * with a hedge. A flat graph is a real answer — nobody replays any part of this in
 * particular — and "most replayed: 0:00, value 0.41" is a finding manufactured out of
 * rounding noise. Same rule as everywhere else here: say nothing rather than say something
 * empty.
 *
 * Worth stating where a reader will see it: the numbers are normalised **within this video**,
 * so the peak is always 1.0 and the percentages compare moments of this video to each other
 * and to nothing else. A reader who takes 100% across two reports as "equally replayed" has
 * been misled by us, so the sentence saying otherwise is in the output and not only here.
 */
function renderMostReplayed(report: Report, transcript: Transcript): string {
  const heatmap = report.heatmap ?? null;
  if (!heatmapIsInformative(heatmap)) return '';

  const { url } = report.front_matter;
  const peaks = heatmapPeaks(heatmap!);

  const rows = peaks.map((peak) => {
    /**
     * The link and the quote go to the peak; the span is shown beside it.
     *
     * A merged run can be minutes wide on a video with a long replayed stretch, and sending
     * the reader to the start of that run puts them at a point that is merely above the
     * floor. Quoting there quotes the wrong sentence — found by rendering a real video,
     * where the top moment read 8:24–11:45 and the line beside it came from 8:24.
     */
    const label = formatTimestamp(peak.peakSeconds);
    const span =
      peak.endSeconds - peak.startSeconds > 60
        ? ` (within ${formatTimestamp(peak.startSeconds)}–${formatTimestamp(peak.endSeconds)})`
        : '';
    // A window around the peak rather than the whole run: what is being said *here*.
    const said = spokenAt(transcript, peak.peakSeconds - 5, peak.peakSeconds + 25);
    const share = `${Math.round(peak.value * 100)}%`;
    const head = `- ${stamp(url, peak.peakSeconds, label)} (${share})${span}`;
    return said ? `${head} — ${said}` : head;
  });

  return section(
    'Most replayed',
    [
      '```',
      sparkline(heatmap!),
      '```',
      '',
      ...rows,
      '',
      '_YouTube\'s most-replayed graph. Values are relative to this video\'s own busiest ' +
        'moment, which is always 100%, so they compare parts of this video to each other and ' +
        'not to any other video._',
    ].join('\n'),
  );
}

/**
 * What is said between two seconds, as one line.
 *
 * Segments that *overlap* the window rather than start inside it, because a replayed moment
 * usually begins mid-sentence — the line a viewer went back for started a few seconds before
 * the peak, and requiring containment would return nothing for exactly the interesting case.
 */
function spokenAt(transcript: Transcript, from: number, to: number): string {
  const said = transcript.segments
    .filter((segment) => {
      const start = segment.start_seconds;
      const end = segment.end_seconds ?? start;
      return end >= from && start <= to;
    })
    .map((segment) => segment.text.trim())
    .filter(Boolean)
    .join(' ');

  const collapsed = said.replace(/\s+/g, ' ').trim();
  if (collapsed.length <= 200) return collapsed;
  // Cut at a word so the tail is not a fragment of one.
  const head = collapsed.slice(0, 200);
  const boundary = head.lastIndexOf(' ');
  return `${boundary > 120 ? head.slice(0, boundary) : head}…`;
}

function section(heading: string, body: string): string {
  return `## ${heading}\n\n${body.trimEnd()}\n`;
}

/**
 * A timestamp, linked where there is somewhere for it to go.
 *
 * An uploaded file has no page anywhere. Rendering `[00:04:12]()` or a link to an empty
 * string would give the reader something that looks clickable and does nothing — worse than
 * plain text, because it invites the click. So the whole corpus renders timestamps through
 * here and an upload simply gets bold text.
 */
function stamp(url: string, seconds: number, label: string): string {
  if (!url) return `**${label}**`;
  const target = deepLink(url, seconds);
  return target ? `**[${label}](${target})**` : `**${label}**`;
}

/**
 * The report's H1, and the original title under it when they differ.
 *
 * The translation leads because the reader asked for their language and this is the line
 * they navigate by. The original stays directly beneath rather than only in the front matter:
 * it is what the video is actually called, it is what someone would search for or paste into
 * YouTube, and a document that shows only a model's rendering of a name has quietly replaced
 * a fact with a guess.
 */
function renderTitle(fm: Report['front_matter']): string {
  const translated = (fm.title_translated ?? '').trim();
  if (!translated || translated === fm.title.trim()) return `# ${fm.title}`;
  return `# ${translated}\n\n_Original title: ${fm.title}_`;
}

/**
 * The platform's own description of the video, quoted verbatim.
 *
 * This is the one section whose content is written by a person rather than a model, and it
 * arrives exactly as the platform served it — hashtags, line breaks, two languages, whatever
 * the uploader typed. It is shown because it is often the only statement of what the video
 * was *for*, which no amount of looking at the frames recovers.
 *
 * When the uploader's language is not the reader's, a translated block follows the original,
 * labelled as machine translation. See `blockQuote` for why every line is prefixed.
 */
function renderSourceDescription(
  description: Report['source_description'],
  reportLanguage: string,
): string {
  const value =
    typeof description === 'string' ? { original: description } : (description ?? null);
  const text = (value?.original ?? '').trim();
  if (!text) {
    return section('Source description', '_The platform served no description for this video._');
  }

  const blocks = [blockQuote(text)];
  const translated = (value?.translated ?? '').trim();
  if (translated && translated !== text) {
    // Below the original, never instead of it. The uploader's own words are the evidence;
    // this is a reading aid, and it says so rather than blending in as more source text.
    const name = languageName(reportLanguage);
    blocks.push(
      '',
      `_Machine translation into ${name}${value?.model ? ` by ${value.model}` : ''}. The block ` +
        `above is what the uploader wrote._`,
      '',
      blockQuote(translated),
    );
  }
  return section('Source description', blocks.join('\n'));
}

/**
 * Every line prefixed, including blank ones.
 *
 * Not formatting — the defence. An unquoted description containing `## Summary` would inject
 * a second section heading into a document whose section order the compare view and every
 * downstream parser rely on, and one containing `---` would look like the end of the front
 * matter. Inside a block quote both are inert. DOMPurify in the browser handles script
 * injection but would not notice a forged heading.
 */
function blockQuote(text: string): string {
  return text
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((line) => (line.trim() ? `> ${line}` : '>'))
    .join('\n');
}

/**
 * What a report without a model contains, said plainly and once.
 *
 * The one thing a reader must not have to deduce. A document whose summary, topics, visual
 * description, style and chapters are simply not there looks, to anyone who has seen the
 * other kind, like a report that went wrong — so it says which it is, what it does have, and
 * what would change if a model were run. The kind is in the front matter too; this is for the
 * person rather than the parser.
 */
function renderNoAnalysis(fm: Report['front_matter']): string {
  return section(
    'About this report',
    [
      'No model has read this video. This report is assembled from what the platform ' +
        'already publishes — the title, the description, the captions, and the ' +
        'most-replayed data where YouTube has it — so it cost nothing to produce and ' +
        'nothing in it is generated text.',
      '',
      'That means there is no summary, no topic list, no description of what is on screen, ' +
        'no note on style or production, and no chapters beyond any the uploader wrote ' +
        'themselves. The transcript below is real: it is the captions, or the audio ' +
        'transcribed by a subscription seat if that was asked for.',
      '',
      `Running an engine over it produces those sections and costs money. This document ` +
        `stays as it is; the analysed one is stored beside it under its own name.`,
    ].join('\n'),
  );
}

function renderSummary(analysis: StoredAnalysisResult): string {
  return section('Summary', analysis.summary.trim() || '_No summary returned._');
}

function renderTopics(analysis: StoredAnalysisResult): string {
  const body = analysis.topics.length
    ? analysis.topics.map((t) => `- ${t}`).join('\n')
    : '_No topics returned._';
  return section('Topics & keywords', body);
}

function renderVisual(analysis: StoredAnalysisResult): string {
  const v = analysis.visual_description;
  const lines = [
    `**Setting.** ${v.setting}`,
    '',
    v.depicted,
  ];
  if (v.people_objects.length) {
    lines.push('', '**People & objects**', ...v.people_objects.map((p) => `- ${p}`));
  }
  if (v.on_screen_text.length) {
    lines.push('', '**On-screen text**', ...v.on_screen_text.map((t) => `- ${t}`));
  }
  return section('Visual description', lines.join('\n'));
}

/**
 * The "Music & sound" row, with a claim removed or cautioned when the answer could not hear.
 *
 * **Why the renderer and not the merge.** A guard at merge time would only reach runs analysed
 * after it shipped; reports are re-rendered (the transcript trigger does it on every upgrade),
 * so applying it here fixes the back catalogue on its next render too.
 *
 * For a long video the merged row is one range-prefixed paragraph per window, in order, from
 * `joinRanged` — so each part's own claim is still separable and each gets its own verdict.
 */
function guardMusicSound(text: string, parts: StoredAnalysisPart[] | undefined): string {
  if (!text.trim()) return text;
  //: **A legacy run: no per-part provenance, so render as given.**
  //:
  //: Not "the paid URL arm". That reading is false for `mgM1`, an antigravity run written
  //: before `analysisParts` existed, and it was right about that run only by luck — because
  //: antigravity happens to be in the hearing table, the branch and the table agreed. About
  //: 300 stored reports are in this state (240 paid, plus the seat-answered ones that predate
  //: parts), and suppressing their row would wipe a claim from reports whose route does hear.
  //:
  //: Rendering as given is also what the data supports: no analysis has ever been made from
  //: frames, so there is no legacy report whose row this branch wrongly keeps.
  if (!parts || parts.length === 0) return text;

  const verdicts = parts.map((part) => soundVerdict(part));
  if (verdicts.every((v) => v === 'as-given')) return text;

  if (parts.length === 1) {
    if (verdicts[0] === 'silent') return SOUND_NOT_HEARD;
    return `${text}\n\n_${SOUND_UNCHECKED}_`;
  }

  //: Match each paragraph to its window by the range `joinRanged` wrote, rather than by
  //: position: a window whose claim came back empty produces no paragraph at all, and
  //: aligning by index would then put one window's verdict on another window's text.
  const paragraphs = text.split('\n\n');
  const labelFor = (part: StoredAnalysisPart) =>
    `**${formatTimestamp(part.startSeconds ?? 0)}–${formatTimestamp(part.endSeconds ?? 0)}.**`;
  const matched = paragraphs.map((paragraph) => {
    const index = parts.findIndex((part) => paragraph.startsWith(labelFor(part)));
    return { paragraph, index };
  });

  if (matched.some((m) => m.index < 0)) {
    //: A paragraph that belongs to no window means the shape changed under us. Suppress the
    //: whole row rather than guess: an invented absence is the failure this guard exists for,
    //: and printing a deaf window's text because the parse slipped would be exactly that.
    return verdicts.includes('silent')
      ? SOUND_NOT_HEARD
      : `${text}\n\n_${SOUND_UNCHECKED}_`;
  }

  return matched
    .map(({ paragraph, index }) => {
      const verdict = verdicts[index]!;
      if (verdict === 'as-given') return paragraph;
      const label = labelFor(parts[index]!);
      if (verdict === 'silent') return `${label} ${SOUND_NOT_HEARD}`;
      return `${paragraph}\n\n_${SOUND_UNCHECKED}_`;
    })
    .join('\n\n');
}

function renderStyle(
  analysis: StoredAnalysisResult,
  parts?: StoredAnalysisPart[],
): string {
  const s = analysis.style_production;
  const rows: [string, string][] = [
    ['Format', s.format],
    ['Shot types', s.shot_types.join(', ')],
    ['Pacing', s.pacing],
    ['Editing', s.editing],
    ['Tone', s.tone],
    ['Music & sound', guardMusicSound(s.music_sound, parts)],
  ];
  const body = rows
    .filter(([, value]) => value && value.trim())
    .map(([label, value]) => `**${label}.** ${value}`)
    .join('\n\n');
  return section('Style & production', body || '_No style detail returned._');
}

function renderChapters(analysis: StoredAnalysisResult, url: string): string {
  if (!analysis.chapters.length) return section('Chapters', '_No chapters returned._');
  const body = analysis.chapters
    .map((c) => {
      const seconds = safeParse(c.start);
      const stampText = seconds === null ? c.start : formatTimestamp(seconds);
      const link =
        seconds === null || !url ? stampText : `[${stampText}](${deepLink(url, seconds)})`;
      return `- ${link} — **${c.title}** — ${c.gist}`;
    })
    .join('\n');
  return section('Chapters', body);
}

/**
 * The primary transcript: captions or the audio transcribed, never the engine's own. Paragraphed, with a
 * timestamp marker at least every `markInterval` seconds so a reader can find their place
 * in the video from any point in the text.
 */
function renderTranscript(transcript: Transcript, url: string, markInterval: number): string {
  if (transcript.source === 'none_no_speech') {
    // "No transcript available yet" is wrong twice over here: nothing is pending, and there
    // is nothing to wait for. The audio was transcribed and no speech was found, and that is
    // a finding about the video rather than a gap in the report.
    const detail = transcript.detail ? ` ${transcript.detail}` : '';
    return section(
      'Transcript',
      `_No speech detected. The audio was transcribed and no speech was found in this ` +
        `video; the soundtrack carries no dialogue._${detail ? `\n\n_${detail.trim()}_` : ''}`,
    );
  }
  if (!transcript.segments.length) {
    return section('Transcript', '_No transcript available yet._');
  }

  const paragraphs: string[] = [];
  let buffer: TranscriptSegment[] = [];
  let markAt = transcript.segments[0]!.start_seconds;

  const flush = () => {
    if (!buffer.length) return;
    const start = buffer[0]!.start_seconds;
    const text = buffer
      .map((s) => s.text.trim())
      .filter(Boolean)
      .join(' ')
      .replace(/\s+/g, ' ');
    if (text) paragraphs.push(`${stamp(url, start, formatTimestamp(start))} ${text}`);
    buffer = [];
  };

  for (const segment of transcript.segments) {
    if (segment.start_seconds >= markAt + markInterval && buffer.length) {
      flush();
      markAt = segment.start_seconds;
    }
    buffer.push(segment);
  }
  flush();

  const source = `_Source: ${transcript.source}${transcript.detail ? ` (${transcript.detail})` : ''}._`;
  const note = renderCompleteness(transcript.alignment, url);
  return section(
    'Transcript',
    [source, ...(note ? ['', note] : []), '', ...paragraphs].join('\n\n'),
  );
}

/**
 * What the report says about whether the transcript is all of what was said.
 *
 * **Silence is the default, and it is not a claim.** When coverage is measured and sits above
 * the threshold this returns nothing at all — not "complete", not "verified", not a
 * percentage. The report then says nothing about completeness, which is the honest position:
 * coverage under-reports on noisy audio (one measured part accounted for 6 of 10 removed
 * words), so the absence of a warning is not evidence of anything.
 *
 * Four rules, and each one is a thing this could get wrong:
 *
 * 1. **The percentage is never shown.** The floor moves with how noisy the audio is, so a
 *    complete transcript can read 88% and an incomplete one 83%. A number printed next to the
 *    word "coverage" invites a reader to compare two videos by it, which it cannot support.
 * 2. **A warning only below `COVERAGE_WARNING_THRESHOLD`**, which sits under every floor
 *    measured.
 * 3. **No warning reads as nothing**, per above.
 * 4. **A warning is a position and a rough count**, never a fraction: a reader can go to 3:12
 *    and see for themselves, which is the only check that settles it.
 *
 * `null` coverage is its own case and says completeness was not checked — never 0%, and never
 * silence, because silence here would be indistinguishable from a transcript that passed.
 */
function renderCompleteness(
  alignment: Transcript['alignment'],
  url: string,
): string | null {
  if (!alignment) return null;
  if (alignment.why) {
    return `_Completeness was not checked: ${alignment.why}._`;
  }
  if (!alignment.parts.length) return null;

  const unchecked = alignment.parts.filter(
    (part) => part.coverage === null || part.coverage === undefined || !part.timed,
  );
  const short = alignment.parts.filter(
    (part) =>
      part.timed &&
      typeof part.coverage === 'number' &&
      part.coverage < COVERAGE_WARNING_THRESHOLD,
  );

  const lines: string[] = [];

  for (const part of short) {
    const run = part.longestMissingRun ?? 0;
    //: The position is within the part; the video time needs the part's own offset. Without
    //: this a reader sent to 1:28 of a part that starts at 10:00 looks at the wrong minute.
    const at =
      typeof part.longestMissingAt === 'number'
        ? part.longestMissingAt + (part.offsetSeconds ?? 0)
        : null;
    if (run > 0 && at !== null) {
      lines.push(
        `_Some speech is missing from this transcript: about ${run} ` +
          `${run === 1 ? 'word' : 'words'} around ${stamp(url, at, formatTimestamp(at))} ` +
          `are not in it._`,
      );
    } else {
      lines.push('_Some speech is missing from this transcript._');
    }
  }

  if (unchecked.length) {
    //: Said once however many parts it covers. A reader does not need the part numbering, and
    //: naming each one would bury the sentence that matters.
    const why = unchecked.map((part) => part.coverageWhy).find(Boolean);
    const scope =
      unchecked.length === alignment.parts.length ? 'this transcript' : 'part of this transcript';
    lines.push(
      `_Completeness was not checked for ${scope}${why ? `: ${why}` : ''}._`,
    );
  }

  return lines.length ? lines.join('\n\n') : null;
}

/**
 * The eyes and the ears, interleaved on one clock.
 *
 * The two streams are cut at different boundaries — a shot ends when the picture changes, a
 * line ends when the speech does — so forcing them into shared rows would either repeat the
 * longer entry or split the shorter one mid-sentence. They are listed in time order instead,
 * each carrying its own span, grouped by chapter so the reader can find their place the way
 * they would in the video.
 *
 * That grouping is the part worth keeping. A flat list of six hundred entries is accurate and
 * unreadable; a chapter heading every few minutes is the same data with a way in. Chapters
 * come from the analysis, which an agentic report always has; a report without them falls
 * back to five-minute blocks rather than no structure at all.
 *
 * `on_screen_text` rides on the Seen entry rather than becoming a third stream: it is
 * evidence about the picture, and splitting it out would put a slide's words several lines
 * from the slide.
 */
function renderMergedTranscript(
  transcript: Transcript,
  eyes: StoredEyesResult,
  analysis: StoredAnalysisResult | undefined,
  url: string,
): string {
  interface Entry {
    start: number;
    end: number;
    seen: boolean;
    text: string;
    screen: string[];
  }

  const entries: Entry[] = [];
  for (const shot of eyes.shots) {
    const text = shot.visible.trim();
    if (!text) continue;
    entries.push({
      start: shot.start,
      end: shot.end,
      seen: true,
      text,
      screen: shot.on_screen_text ?? [],
    });
  }
  transcript.segments.forEach((segment, index) => {
    const text = segment.text.trim();
    if (!text) return;
    // `end_seconds` is optional in the schema, and caption tracks often omit it. The next
    // line's start is the ceiling, but it is not the estimate: a line followed by a
    // fifty-second pause would otherwise claim to have been spoken for fifty seconds. Words
    // at a conversational 2.5 a second, clamped, is the better guess.
    const next = transcript.segments[index + 1];
    const nextStart = next ? next.start_seconds : null;
    const ceiling =
      nextStart !== null && nextStart > segment.start_seconds
        ? nextStart
        : segment.start_seconds + 12;
    const spoken = Math.min(12, Math.max(2, text.split(/\s+/).length / 2.5));
    const end = segment.end_seconds ?? Math.min(ceiling, segment.start_seconds + spoken);
    entries.push({
      start: segment.start_seconds,
      end,
      seen: false,
      text,
      screen: [],
    });
  });
  entries.sort((a, b) => a.start - b.start || Number(b.seen) - Number(a.seen));

  if (!entries.length) {
    return section('Transcript', '_No transcript or visual timeline available._');
  }

  const chapters = (analysis?.chapters ?? [])
    .map((chapter) => ({ start: safeParse(chapter.start) ?? 0, title: chapter.title.trim() }))
    .filter((chapter) => chapter.title.length > 0)
    .sort((a, b) => a.start - b.start);

  const groups: { start: number; end: number; title: string | null }[] = [];
  if (chapters.length >= 2) {
    chapters.forEach((chapter, index) => {
      const next = chapters[index + 1];
      groups.push({
        start: chapter.start,
        end: next ? next.start : Number.POSITIVE_INFINITY,
        title: chapter.title,
      });
    });
    const first = chapters[0];
    if (first && first.start > 0.5) {
      groups.unshift({ start: 0, end: first.start, title: null });
    }
  } else {
    const last = entries[entries.length - 1];
    const total = last ? Math.max(last.end, last.start) : 0;
    for (let start = 0; start < total; start += 300) {
      groups.push({ start, end: start + 300, title: null });
    }
  }

  const blocks: string[] = [];
  for (const group of groups) {
    const inside = entries.filter((entry) => entry.start >= group.start && entry.start < group.end);
    if (!inside.length) continue;
    const heading = group.title
      ? `### ${formatTimestamp(group.start)} · ${group.title}`
      : `### ${formatTimestamp(group.start)}–${formatTimestamp(
          Number.isFinite(group.end) ? group.end : group.start,
        )}`;
    const lines = inside.map((entry) => {
      const span = `${formatTimestamp(entry.start)}–${formatTimestamp(entry.end)}`;
      const target = deepLink(url, entry.start);
      const when = target ? `[${span}](${target})` : span;
      const label = entry.seen ? 'Seen' : 'Heard';
      const screen = entry.screen
        .map((value) => value.trim())
        .filter(Boolean)
        .join(' · ');
      const suffix = screen ? ` _On screen: ${screen}_` : '';
      return `- **${when} · ${label}** — ${entry.text}${suffix}`;
    });
    blocks.push([heading, '', ...lines].join('\n'));
  }

  const heard = entries.length - eyes.shots.length;
  const source =
    transcript.source === 'none_no_speech'
      ? '_No speech detected in this video; every entry below is what the camera saw._'
      : `_Transcript source: ${transcript.source}. Visual timeline: ${eyes.shots.length} shots beside ${heard} transcript lines._`;

  const intro =
    '_What you see and what you hear, on one clock. A shot ends when the picture changes and a ' +
    'line ends when the speech does, so the two are listed together in time order rather than ' +
    'forced into shared rows._';

  return section('Transcript', [source, intro, ...blocks].join('\n\n'));
}

/**
 * The English translation, for a transcript that is not in English.
 *
 * Absent entirely rather than empty when there is nothing to translate: an English video
 * does not need a section telling it so, and a heading followed by "not applicable" in every
 * report would train the reader to skip the one place the words actually appear.
 *
 * Paragraphed on the same rhythm and with the same deep links as the primary transcript, so
 * the two can be read side by side and a timestamp found in one is findable in the other.
 * The translated lines are placed by the index each carries, not by their position in the
 * list — a missing index leaves its paragraph out rather than pulling the next line up onto
 * the wrong timestamp.
 */
function renderTranslation(transcript: Transcript, url: string, markInterval: number): string {
  const translation = transcript.translation;
  if (!translation) return '';
  const byIndex = new Map(translation.segments.map((s) => [s.index, s.text]));

  const heading = `Transcript (${languageName(translation.language)} translation)`;
  const provenance =
    `_Machine translation by ${translation.model}. Not checked by a person, and not a ` +
    `substitute for the transcript above: where the two disagree, the transcript is the ` +
    `record of what was said._`;

  if (!byIndex.size) {
    const why = translation.note ? `\n\n_${translation.note}_` : '';
    return section(heading, `${provenance}\n\n_No translation was produced._${why}`);
  }

  // Same segments, same paragraph boundaries, translated text — so a paragraph in one
  // section covers the same span of video as the paragraph beside it.
  const paragraphs: string[] = [];
  let buffer: { index: number; segment: TranscriptSegment }[] = [];
  let markAt = transcript.segments[0]?.start_seconds ?? 0;

  const flush = () => {
    if (!buffer.length) return;
    const start = buffer[0]!.segment.start_seconds;
    const text = buffer
      .map((b) => (byIndex.get(b.index) ?? '').trim())
      .filter(Boolean)
      .join(' ')
      .replace(/\s+/g, ' ');
    if (text) {
      paragraphs.push(`${stamp(url, start, formatTimestamp(start))} ${text}`);
    }
    buffer = [];
  };

  transcript.segments.forEach((segment, index) => {
    if (segment.start_seconds >= markAt + markInterval && buffer.length) {
      flush();
      markAt = segment.start_seconds;
    }
    buffer.push({ index, segment });
  });
  flush();

  const missing = transcript.segments.length - byIndex.size;
  const gap =
    missing > 0
      ? [
          `_${missing} of ${transcript.segments.length} segments were not translated and are ` +
            `omitted here rather than shifted onto a neighbour's timestamp._`,
        ]
      : [];
  const note = translation.note ? [`_${translation.note}_`] : [];

  return section(heading, [provenance, ...gap, ...note, ...paragraphs].join('\n\n'));
}

/**
 * The engine's own transcription, collapsed by default. Kept so disagreements with the
 * primary transcript stay visible without ever defining it.
 */
function renderEngineTranscript(analysis: StoredAnalysisResult, engine: string): string {
  const segments = analysis.engine_transcript;
  if (!segments || !segments.length) {
    return section('Engine transcript', `_${engine} returned no transcript of its own._`);
  }
  const body = segments
    .map((s) => {
      const seconds = safeParse(s.start);
      const stamp = seconds === null ? s.start : formatTimestamp(seconds);
      const who = s.speaker ? `**${s.speaker}:** ` : '';
      return `**${stamp}** ${who}${s.text.trim()}`;
    })
    .join('\n\n');
  return section(
    'Engine transcript',
    `<details>\n<summary>${engine}'s own transcription (${segments.length} segments)</summary>\n\n${body}\n\n</details>`,
  );
}

/**
 * The model named in the processing notes: **what answered, not what the paid arm would have
 * used.**
 *
 * `front_matter.model` is the paid arm's model. On a seat-answered run it named
 * `gemini-3.8-flash` three sections above a provenance block that correctly said antigravity —
 * one report, two models, and the wrong one in the row labelled "Model".
 */
function modelRow(report: Report): string {
  const parts = report.analysis_parts ?? [];
  if (parts.length === 0) return report.front_matter.model;
  const models = [...new Set(parts.map((p) => p.model ?? 'model not recorded'))];
  return models.length === 1 ? models[0]! : 'several (see How this report was made)';
}

/**
 * The words after "Transcript source:". Every source but one prints its stored name, as it
 * always has. `bloomwinnow_audio` prints "Subscription transcription" and then who answered
 * and what it cost, because the bare name says nothing about either: a reader of the report
 * should know whether a seat or the paid call wrote the words, and what that came to.
 */
export function transcriptSourceText(report: Pick<Report, 'front_matter' | 'transcript'>): string {
  const source = report.front_matter.transcript_source;
  if (source !== 'bloomwinnow_audio') return source;
  const label = transcriptSourceLabel(source);
  const made = report.transcript.transcription;
  if (!made) return report.transcript.detail ? `${label} (${report.transcript.detail})` : label;
  const who = new Map<string, number>();
  for (const part of made.parts) {
    const paid = part.answeredBy === 'api';
    const name = paid
      ? `paid call${part.model ? ` (${part.model})` : ''}`
      : (part.seat ?? part.answeredBy ?? 'a seat');
    who.set(name, (who.get(name) ?? 0) + 1);
  }
  const answered = [...who].map(([name, n]) => `${name}${n > 1 ? ` x${n}` : ''}`).join(', ');
  const parts = made.parts.length;
  const untimed = made.untimedParts.length;
  return (
    `${label} (${parts} part${parts === 1 ? '' : 's'}${answered ? `: ${answered}` : ''}` +
    `${untimed ? `; ${untimed} without usable times` : ''}; cost $${made.costUsd.toFixed(4)})`
  );
}

function renderProcessingNotes(report: Report): string {
  // The renderer's own row above says where the words came from. A free report also carried a
  // stored note of the same name holding the raw enum, so the section said it twice, the
  // second time as `bloomwinnow_audio` beneath a row that had just explained it.
  const notes = (report.processing_notes ?? []).filter(
    (n) => n.label.trim().toLowerCase() !== 'transcript source',
  );
  const rows = [
    `- Arm: ${report.front_matter.engine} (${report.front_matter.arm_variant})`,
    `- Model: ${modelRow(report)}`,
    `- Transcript source: ${transcriptSourceText(report)}`,
    ...renderValidation(report.transcript.validation),
    ...notes.map((n) => `- ${n.label}: ${n.value}`),
  ];
  return section('Processing notes', rows.join('\n'));
}

/**
 * What the manual caption track was checked against, and what the checks said.
 *
 * Written out in full rather than reduced to a verdict: "youtube_manual" and "whisper_large_v3"
 * both look authoritative in a front matter field, and the only way to know which one the
 * reader is holding — and why — is to say so here.
 */
function renderValidation(validation: Transcript['validation']): string[] {
  if (!validation) return [];
  /**
   * "Rejected" implies there was something to reject. On a video with no manual track at
   * all, the checks that judge one never run, and saying they rejected it is wrong in the
   * one line most readers will read. The owner's report said exactly that.
   */
  // Only the checks that judge a *manual track* decide this verdict. `whisper_agreement`
  // and `speech` are findings about the audio, and counting them made a video with no manual
  // captions report "manual captions rejected" — the same error this line was added to fix,
  // reappearing the moment a new check was added.
  const MANUAL_CHECKS = new Set(['language', 'coverage', 'agreement']);
  const judged = (validation.checks ?? []).some((c) => MANUAL_CHECKS.has(c.name));
  const verdict = validation.manualAccepted
    ? 'manual captions accepted'
    : judged
      ? 'manual captions rejected'
      : 'no manual captions to check';
  const rows = [`- Transcript validation: ${verdict}`];
  for (const check of validation.checks ?? []) {
    // "FAIL" is right for a caption track that failed a test and wrong for a finding about
    // the audio: a silent video has not failed anything by being silent.
    const verdict =
      check.name === 'speech'
        ? check.passed
          ? 'speech present'
          : 'no speech'
        : check.passed
          ? 'pass'
          : 'FAIL';
    rows.push(`  - ${check.name}: ${verdict} — ${check.detail}`);
  }
  if (validation.note) rows.push(`  - note: ${validation.note}`);
  return rows;
}

/** A YouTube URL that opens at a given second. */
/**
 * A link that opens the video at a given second — where the platform supports it.
 *
 * YouTube honours `t=`; Facebook does not, and appending it would produce a link that
 * silently ignores the part the reader clicked for. So for anything else the link still
 * goes to the video and simply does not claim to go to a moment in it. The timestamp text
 * beside it is unaffected.
 */
const TIMESTAMPED_HOSTS = /(^|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com)$/i;

export function deepLink(url: string, seconds: number): string {
  let host: string;
  try {
    host = new URL(url).hostname;
  } catch {
    return url;
  }
  if (!TIMESTAMPED_HOSTS.test(host)) return url;

  const whole = Math.max(0, Math.floor(seconds));
  const separator = url.includes('?') ? '&' : '?';
  return `${url}${separator}t=${whole}s`;
}

function safeParse(value: string): number | null {
  try {
    return parseTimestamp(value);
  } catch {
    return null;
  }
}

/**
 * How every stretch of the Seen entries was described, and by what.
 *
 * One line per eyes window rather than per chapter, because the windows are what was actually
 * asked: a run can be answered by a subscription seat for the first windows and by the paid
 * call for the rest, and chapters cross-cut them.
 *
 * **What this deliberately never says:**
 *
 * - *"made without audio"*, or anything else built on `heard`. That field is bloomwinnow's
 *   published capability, not what was sent, and the two have been confused once already. What
 *   can be stated is what we sent, which is the transcript clause.
 * - *a shot count, or any comparison resting on one.* bloomwinnow reports counts are not stable
 *   across asks, and two asks of the same seat and the same way gave 18 shots against 8 on
 *   2026-12-16. A count measures nothing here, so a thin-looking stretch must not be made to
 *   look like a worse seat.
 * - *that the frames way is worse at reading on-screen text, or at following the video.* On the
 *   one controlled comparison the frames answer caught an opening title card that the file
 *   answer missed — the reverse of the earlier Chaplin run. Only fast motion is reliably worse,
 *   so only fast motion is warned about.
 *
 * The frames warning names the two failures actually observed rather than a vague "less
 * accurate": at 1 fps a movement that reverses was described as something appearing and
 * something else vanishing, and four countable hops were compressed to "several jumps play out
 * in sequence".
 */
export function renderEyesProvenance(windows: readonly StoredEyesWindow[] | undefined): string {
  if (!windows || !windows.length) return '';

  const rows = windows.map((window) => {
    const span = `${formatTimestamp(window.start)}–${formatTimestamp(window.end)}`;
    return `- **${span}** — ${describeEyesWindow(window)}`;
  });

  return section('How these descriptions were made', rows.join('\n'));
}

/**
 * Said when the visual description ends before the video does.
 *
 * Nothing at all when the run was not cut short: a notice on every report would teach readers
 * to skip it. The stop point is where the last described window **ended**, from the windows
 * the run recorded, falling back to the last shot's end for a run that recorded none -- never
 * from `windowsDone`, which counts windows and says nothing about seconds.
 *
 * **The cause is worded, the money is not.** The two known reasons get their own sentence,
 * because "the cap was reached" and "the spend could not be read" ask different things of the
 * reader (wait for next month; tell someone). An unrecognised reason says only where the
 * description stops. The dollar figures stay on the run document.
 */
export function renderEyesPartial(
  partial: StoredEyesPartial | undefined,
  windows: readonly StoredEyesWindow[] | undefined,
  eyes: { shots: readonly { end: number }[] },
  durationSeconds: number,
): string {
  if (!partial) return '';

  const lastWindowEnd = windows?.length ? Math.max(...windows.map((w) => w.end)) : 0;
  const lastShotEnd = eyes.shots.length ? Math.max(...eyes.shots.map((s) => s.end)) : 0;
  const stoppedAt = Math.min(lastWindowEnd || lastShotEnd, durationSeconds);
  const where = `Visual description stops at ${formatTimestamp(stoppedAt)} of ${formatTimestamp(durationSeconds)}`;

  const why =
    partial.reason === 'budget_cap'
      ? ": this month's spending cap was reached."
      : partial.reason === 'budget_unreadable'
        ? ": this month's spending could not be checked, so the rest was not described."
        : '.';

  return section(
    'Visual description stops early',
    `${where}${why} The transcript below carries on past that point without Seen entries.`,
  );
}

/**
 * One window's sentence. Exported for the tests that drive each shape through it.
 *
 * Built clause by clause so a missing field drops its clause instead of rendering a blank or a
 * guess: an unrecorded model becomes "(model not recorded)" and never an empty pair of
 * brackets, and an unrecorded transcript count says nothing at all.
 */
/**
 * What a contact-sheet answer cannot be trusted to have got right.
 *
 * One constant for both provenance blocks. The pictures route and the analysis route reach
 * this from different directions — eyes describes shots, a seat-chunked analysis describes a
 * whole stretch — but the limitation is the same one, and two copies of a caution are two
 * copies that drift.
 */
const FRAMES_CAUTION =
  ' Movement that starts and finishes between two images may be described wrongly — a ' +
  'movement that reverses may be read as something appearing or disappearing, and a fast ' +
  'sequence may be summarised rather than counted.';

export function describeEyesWindow(window: StoredEyesWindow): string {
  const paid = window.answeredBy === 'api';

  const by = paid
    ? `by Gemini (${window.model ?? 'model not recorded'}) on the paid route`
    : `by ${window.modelSurface ?? 'an unrecorded surface'} (${window.model ?? 'model not recorded'})`;

  const frames = window.way === 'frames';
  const made =
    frames && window.fps
      ? `Described from still images, one every ${formatInterval(window.fps)}, ${by}`
      : frames
        ? `Described from still images ${by}`
        : `Described from the video itself ${by}`;

  // Three stored answers, two rendered outcomes. `null` is "none was sent at all" (the paid
  // route) and an absent field is "not recorded" — both say nothing here, because neither
  // supports a claim about a transcript. Only `0`, an empty transcript that really was sent,
  // earns a clause. That collapse is deliberate: it means the renderer never has to tell a
  // stored null from a missing key, which is the one distinction storage makes awkward.
  const lines = window.transcriptLines;
  const sent =
    lines === null || lines === undefined
      ? ''
      : lines > 0
        ? `, with the ${lines} transcript ${lines === 1 ? 'line' : 'lines'} covering this stretch`
        : ', with no words for this stretch';

  const caution = frames ? FRAMES_CAUTION : '';

  return `${made}${sent}${searchedSuffix(window.seat)}.${caution}`;
}

/** `1` fps is "one second"; `0.2` is "five seconds". Stills a second, said as the gap. */
function formatInterval(fps: number): string {
  const seconds = 1 / fps;
  if (!Number.isFinite(seconds) || seconds <= 0) return 'unrecorded interval';
  const rounded = Math.round(seconds * 10) / 10;
  return rounded === 1 ? 'second' : `${rounded} seconds`;
}

/**
 * How a long video's report was made, window by window.
 *
 * Only for a run that was actually walked in windows: a single-ask report has one provenance
 * and the processing notes already carry it. **The frames caution appears on the windows that
 * were answered from still images and on no others** — a long video routinely gets both ways,
 * and a caution printed over the whole report would discredit the windows that were read from
 * the video itself.
 */
export function renderAnalysisProvenance(
  parts: readonly StoredAnalysisPart[] | undefined,
): string {
  if (!parts || parts.length < 2) return '';

  const rows = parts.map((part) => {
    const span = `${formatTimestamp(part.startSeconds ?? 0)}–${formatTimestamp(part.endSeconds ?? 0)}`;
    return `- **${span}** — ${describeAnalysisWindow(part)}`;
  });

  return section('How this report was made', rows.join('\n'));
}

/**
 * A seat that ran a web search while answering.
 *
 * Marked because a searched answer may carry material that was never in the video. On the one
 * job where this was traced claim by claim (chatgpt.com, 2026-12-16) nothing outside the
 * frames and the transcript appeared — but that was checked by hand, and the reader of a
 * report cannot check it, so the line says the search happened and makes no claim either way.
 *
 * Deliberately not a caution: the search is a fact about how the answer was made, like the
 * seat and the model beside it, not a finding about the content.
 */
const SEARCHED_NOTE = ', and searched the web while answering';

function searchedSuffix(seat: { searched?: boolean | null } | null | undefined): string {
  return seat?.searched === true ? SEARCHED_NOTE : '';
}

/** One window's sentence. Exported for the tests that drive each shape through it. */
export function describeAnalysisWindow(part: StoredAnalysisPart): string {
  //: `whyPaid` is the record of our own decision to pay; `answeredBy === 'api'` is what the
  //: gateway said. Either one means this window was not free, and a window that says nothing
  //: about payment is not claimed as free.
  const paid = Boolean(part.whyPaid) || part.answeredBy === 'api';

  const by = paid
    ? `by Gemini (${part.model ?? 'model not recorded'}) on the paid route`
    : `by ${part.modelSurface ?? 'an unrecorded surface'} (${part.model ?? 'model not recorded'})`;

  const frames = part.way === 'frames';
  const made =
    frames && part.fps
      ? `Analysed from still images, one every ${formatInterval(part.fps)}, ${by}`
      : frames
        ? `Analysed from still images ${by}`
        : `Analysed from the video itself ${by}`;

  //: Said plainly, because "2 of 3 parts" in the notes does not tell a reader *which* part was
  //: bought, and the paid windows are the ones whose cost someone may want to account for.
  const why = part.whyPaid ? ` No subscription seat took this window: ${part.whyPaid}.` : '';

  return `${made}${searchedSuffix(part.seat)}.${why}${frames ? FRAMES_CAUTION : ''}`;
}
