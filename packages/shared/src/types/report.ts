import { z } from 'zod';
import { Heatmap } from './heatmap.js';
import { StoredAnalysisResult } from './analysis.js';
import {
  StoredAnalysisPart,
  StoredEyesPartial,
  StoredEyesResult,
  StoredEyesWindow,
} from './eyes.js';
import { Transcript, TranscriptSource } from './transcript.js';

/**
 * Which analysis engine produced a report. Recorded in front matter; nothing downstream
 * branches on it except the compare view.
 *
 * **This is the historical set and it keeps `twelvelabs` for good.** Stored job documents,
 * report front matter, budget caps and spend records are all typed by it, and 103 jobs' worth
 * of them exist. Narrowing this enum would not retire an engine — it would make old reports
 * fail to parse. What new work may use is `SELECTABLE_ENGINES`, below.
 */
export const Engine = z.enum(['gemini', 'twelvelabs']);
export type Engine = z.infer<typeof Engine>;

export const RETIRED_ENGINES: Readonly<Record<string, string>> = Object.freeze({
  twelvelabs: 'Twelve Labs is retired and no longer runs new analyses.',
});

/** What a user or an API caller may ask for today. The UI offers exactly this. */
export const SELECTABLE_ENGINES = Engine.options.filter((engine) => !(engine in RETIRED_ENGINES));



/**
 * Why this engine cannot be asked for, or null if it can.
 *
 * Returns the reason rather than a boolean so every refusal says the same sentence. A caller
 * who asks for a retired engine gets told; **it is never quietly swapped for Gemini**, because
 * a report that silently came from a different engine than the one requested is worse than an
 * error — it is an answer to a question nobody asked, and nothing in the result says so.
 */
export function retiredEngineReason(engine: string): string | null {
  return RETIRED_ENGINES[engine] ?? null;
}

/**
 * What produced a report: an engine, or nothing at all.
 *
 * `free` is a report assembled from what YouTube and yt-dlp already give us — title,
 * description, chapters where they exist, captions, the most-replayed heatmap — with no model
 * involved and nothing billed. It is **not a different document shape**. It is the same
 * report with the model-written sections absent, produced by the same renderer, so there is
 * one artefact of record rather than two that drift.
 *
 * A superset of `Engine` on purpose. Every helper that took an engine now takes this, which
 * is a widening rather than a change: existing callers pass an `Engine` and keep compiling,
 * and only the code that has to *produce* or *branch on* `free` is forced to say so. It also
 * means the report doc id is already keyed by it, so the dedupe key — (video, kind) — needed
 * no change at all: a free report does not satisfy a request for a paid one because they are
 * different documents, not because anything checks.
 *
 * **Declared, never inferred.** A free report and a paid report whose analysis failed must
 * never be told apart by noticing which sections are missing. The kind says which it is, and
 * the renderer prints a different sentence for each.
 */
export const ReportKind = z.enum(['gemini', 'agentic', 'twelvelabs', 'free']);
export type ReportKind = z.infer<typeof ReportKind>;

/**
 * The same, over `ReportKind` — what the new-job form offers and what the OpenAPI document
 * advertises as acceptable `engines`.
 *
 * Both derived here rather than filtered at each use, because the spec is generated from the
 * type precisely so it cannot describe a different surface from the service. Once the service
 * started refusing a retired kind, a spec built from the full `ReportKind.options` advertised a
 * value the service rejects — the mirror of the `free` bug that comment warns about.
 */
export const SELECTABLE_REPORT_KINDS = ReportKind.options.filter(
  (kind) => !(kind in RETIRED_ENGINES),
);

/** Whether this kind of report involves a model, and therefore money. */
export function isPaidKind(kind: ReportKind): kind is Exclude<ReportKind, 'free'> {
  return kind !== 'free';
}

/**
 * Whether this kind has an engine that can be re-run by name.
 *
 * True for the two engines; false for `free` (no engine) and for `agentic`, whose arm is a
 * different pipeline and is not offered by the re-run button.
 */
export function isEngine(kind: ReportKind): kind is Engine {
  return kind === 'gemini' || kind === 'twelvelabs';
}

/**
 * What a kind is called where a person reads it.
 *
 * The enum values are internal — `twelvelabs` is not a word, and `agentic` names a technique
 * rather than what the report contains. One function so the job page, the reports list and
 * the report page cannot drift into three spellings of the same option.
 */
export function reportKindLabel(kind: ReportKind): string {
  switch (kind) {
    case 'gemini':
      return 'Gemini';
    case 'agentic':
      return 'Gemini Agentic';
    case 'twelvelabs':
      return 'Twelve Labs';
    case 'free':
      return 'Free';
  }
}

/**
 * Whether a report that exists answers a request for one.
 *
 * **A partial order, not an equality**, and that is the whole reason it is a function. A paid
 * report is a strict superset of a free one: it has every section the free report has plus
 * the five a model writes. Measured rather than assumed — the same video's two reports were
 * 23,168 and 48,252 characters, and the only heading present in the free one and absent from
 * the paid one was "About this report", which exists solely to explain what is missing and
 * explains nothing once a model has run.
 *
 * So:
 *   - a request for `free` is satisfied by anything current, free or paid;
 *   - a request for `gemini` is satisfied only by a current `gemini` report;
 *   - likewise `twelvelabs`.
 *
 * Stated once because the next kind added has to answer the same question, and answering it
 * in three call sites is how two of them end up disagreeing. An `if (kind === 'free')` in the
 * dedupe would have been that.
 */
export function satisfies(existing: ReportKind, requested: ReportKind): boolean {
  if (existing === requested) return true;
  // Anything a model produced contains everything a free report would have.
  return requested === 'free' && isPaidKind(existing);
}

/**
 * How the engine received the video. `url` is Arm A (public YouTube URL handed straight to
 * Gemini) and Arm B (media uploaded to Twelve Labs is still the canonical path for that
 * engine); `file` is Arm A-prime, the downloaded file fed to Gemini's Files API, which
 * exists to isolate whether ingestion mode changes the output.
 */
export const ArmVariant = z.enum(['url', 'file']);
export type ArmVariant = z.infer<typeof ArmVariant>;

/**
 * A piece of source text and, when the reader's language differs from its own, a machine
 * translation of it.
 *
 * The original is always kept and always rendered. A translation is an aid to reading, not a
 * replacement for the record: a title someone chose and a description someone wrote are
 * evidence about the video, and a report that silently replaced them with a model's version
 * of them would be a worse document even when the translation is good.
 */
export const TranslatedText = z.object({
  /** Exactly as the platform served it. */
  original: z.string(),
  /** The source language, when it could be determined. */
  language: z.string().nullable().optional(),
  /** Absent when the source is already in the report's language, or could not be told. */
  translated: z.string().nullable().optional(),
  /** Which model produced the translation, for the label that says it is machine-made. */
  model: z.string().nullable().optional(),
});
export type TranslatedText = z.infer<typeof TranslatedText>;

export const ReportFrontMatter = z.object({
  video_id: z.string(),
  title: z.string(),
  /**
   * The title in the reader's language, when the original is in another one.
   *
   * `title` stays the original in every case, so the front matter remains a faithful record
   * of what the platform called the video and nothing downstream loses the ability to find
   * it by its real name.
   */
  title_translated: z.string().nullable().optional(),
  /** The language the report's own prose is written in. */
  report_language: z.string().default('en'),
  channel: z.string(),
  channel_id: z.string(),
  published_at: z.string().nullable().optional(),
  duration_seconds: z.number().int().min(0),
  url: z.string(),
  language_spoken: z.string().nullable().optional(),
  /** The engine, or `free` for a report no model touched. See `ReportKind`. */
  engine: ReportKind,
  /**
   * The model that produced the analysis. Empty for a free report, because there was none —
   * and empty rather than a placeholder like "none", so nothing downstream can print a model
   * name that never ran.
   */
  model: z.string(),
  arm_variant: ArmVariant,
  transcript_source: TranscriptSource,
  generated_at: z.string(),
  run_id: z.string(),
  vid2lang_version: z.string(),
});
export type ReportFrontMatter = z.infer<typeof ReportFrontMatter>;

/** A note the renderer prints under "Processing notes": chunking, warnings, cost. */
export const ProcessingNote = z.object({
  label: z.string(),
  value: z.string(),
});
export type ProcessingNote = z.infer<typeof ProcessingNote>;

/** Everything the renderer needs to produce one `.md` file. */
export const Report = z.object({
  front_matter: ReportFrontMatter,
  /**
   * Absent for a free report, and only for a free report.
   *
   * Optional rather than a second document type, so the renderer that produces both cannot
   * drift. Which sections a reader gets is then a property of the data and not of which code
   * path built it — and `front_matter.engine` says which case this is, so absence never has
   * to be diagnosed by looking at what is missing.
   */
  analysis: StoredAnalysisResult.optional(),
  /**
   * The eyes transcript, present only on an `agentic` report.
   *
   * Optional for the same reason `analysis` is: the renderer chooses what to print from what
   * is here, and every report written before this existed has none. An agentic report is the
   * one kind that carries both — the same analysis the `gemini` report has, plus a continuous
   * shot list — because a reader who asked for what the camera saw should not lose the
   * summary and chapters that say what the video is.
   */
  eyes: StoredEyesResult.optional(),
  /**
   * What each eyes window's description was made from (Step C).
   *
   * Separate from `eyes` because it is provenance, not content: the shots are what the reader
   * reads, and this is how they came to exist. Absent on every report written before the
   * worker recorded it, for which the renderer says nothing rather than guessing.
   */
  eyes_made_from: z.array(StoredEyesWindow).optional(),
  /**
   * Present only when the eyes transcript stops before the end of the video because the
   * monthly spending cap ended it. Absent means the whole video was described.
   */
  eyes_partial: StoredEyesPartial.optional(),
  /** One entry per window, when a long video was analysed window by window on the seats. */
  analysis_parts: z.array(StoredAnalysisPart).optional(),
  transcript: Transcript,
  /**
   * The platform's own description, shown verbatim above the summary.
   *
   * A plain string is still accepted, because every stored report has one and the read path
   * has to keep working; `TranslatedText` is what the current writer produces.
   */
  source_description: z.union([z.string(), TranslatedText]).nullable().optional(),
  /**
   * YouTube's most-replayed graph, when the platform has one.
   *
   * Optional because most videos have no such data — it appears only once a video has enough
   * watch time — and because every report written before this existed has none. Absent and
   * flat are different things and the renderer treats them the same way on purpose: no
   * section, rather than a section saying nothing.
   */
  heatmap: Heatmap.optional().nullable(),
  processing_notes: z.array(ProcessingNote).default([]),
});
export type Report = z.infer<typeof Report>;

export const VID2LANG_VERSION = '0.1.0';
