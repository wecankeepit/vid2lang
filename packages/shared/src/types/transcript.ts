import { z } from 'zod';

/**
 * The transcript floor: shared, engine-independent, and always the primary transcript in a
 * report. YouTube captions where they exist (manual beats auto), the audio transcribed by a
 * subscription seat where they do not (`bloomwinnow_audio`; before 2026-12-18 it was a local
 * faster-whisper, whose `whisper_*` sources survive on older reports). `gemini_nonverbatim` is the degraded case — a report produced while the worker
 * was offline, carrying the engine's own paraphrase until the worker upgrades it.
 */
export const TranscriptSource = z.enum([
  'youtube_manual',
  'youtube_auto',
  // Every size the `whisperModelSize` setting could select, kept because reports made before
  // 2026-12-18 carry them. Nothing writes one now. Listing only large-v3 made any other setting
  // produce a transcript this schema rejects.
  'whisper_large_v3',
  'whisper_medium',
  'whisper_small',
  'whisper_base',
  'whisper_tiny',
  'gemini_nonverbatim',
  /**
   * The audio was transcribed and no speech was found at all (before 2026-12-18 by the local
   * Whisper with voice-activity detection, now by the audio ask). Not a failure and not a
   * missing transcript: it is a fact about the video, and the commonest cause is a music-only
   * montage. Distinct from a speech source with an empty segment list, which reads as "the
   * transcriber did not work".
   */
  'none_no_speech',
  /**
   * Made by asking bloomwinnow's audio route, one part at a time: a subscription seat, and
   * last only a capped paid call. Which seat or model answered which part is on
   * `Transcript.transcription`, so this name does not have to say it (and does not say
   * `whisper_*`, which it is not). Verbatim speech, like Whisper's.
   */
  'bloomwinnow_audio',
  /**
   * Written down by Gemini listening to the video, in ten-minute windows, on the key of the
   * person who asked. What a visitor's own library gets in place of YouTube's caption track,
   * which YouTube does not serve to a data centre.
   */
  'gemini_transcribed',
]);
export type TranscriptSource = z.infer<typeof TranscriptSource>;

/**
 * How a transcript source reads to a person.
 *
 * `none_no_speech` is the one that needs it: a column showing the raw value tells a reader
 * the name of an enum member, where what they want to know is that the video has no
 * dialogue in it.
 */
export function transcriptSourceLabel(source: TranscriptSource | string | null): string {
  switch (source) {
    case 'none_no_speech':
      return 'no speech';
    case 'youtube_manual':
      return 'captions (manual)';
    case 'youtube_auto':
      return 'captions (automatic)';
    case 'gemini_nonverbatim':
      return "engine's own words";
    case 'bloomwinnow_audio':
      return 'Subscription transcription';
    case 'gemini_transcribed':
      return 'written down by Gemini';
    case null:
    case undefined:
      return '—';
    default:
      return String(source).startsWith('whisper') ? 'Whisper' : String(source);
  }
}

/**
 * Why this transcript's source was chosen.
 *
 * A manual caption track is the best source there is *when it is a transcript of this
 * video's audio*. It is not always: YouTube serves machine translations and uploader-written
 * abridgements through the same field, and taking those as the floor puts words in the
 * report that were never spoken. So a manual track has to pass before it is trusted, and
 * what it was checked against is recorded rather than inferred later from the source name.
 */
/** The checks this project writes today. Authoring reference, not a parsing constraint. */
export const TRANSCRIPT_CHECK_NAMES = [
  'language',
  'coverage',
  'agreement',
  'whisper_agreement',
  // The same comparison against the automatic track, for a `bloomwinnow_audio` transcript.
  'audio_agreement',
  'speech',
  // Added 2026-10-14 with the hint-regression fix, in `worker/.../transcript.py`.
  'segment_lengths',
  // RETIRED 2026-12-18 with the local transcriber: written by no worker now, present on
  // stored reports, so it stays in the list (the field is tolerant on read regardless).
  'window_coverage',
  'dropped_segments',
  // Added 2026-11-11 with the hint removal. The per-window guard for a video with no
  // automatic track. RETIRED 2026-12-18 with the voice detector it needed; stored reports
  // still carry it, and nothing writes it.
  'speech_coverage',
] as const;
export type TranscriptCheckName = (typeof TRANSCRIPT_CHECK_NAMES)[number];

export const TranscriptCheck = z.object({
  /**
   * A plain string on the way in, and that is the fix for a real outage rather than a
   * loosening for its own sake.
   *
   * This was `z.enum([...])` with five names. The worker added three more on 2026-10-14 —
   * `segment_lengths`, `window_coverage`, `dropped_segments` — and **every transcript written
   * after that failed to parse**: `parseTranscript` returned null, `onTranscriptReady` got no
   * transcript, and the re-render was skipped in silence. Eighteen of nineteen reports were
   * left rendered from the interim automatic track instead of the repaired Whisper
   * transcript, with nothing erroring anywhere a person would look.
   *
   * The project's own rule already covered this — strict on write, tolerant on read, because
   * **a schema is also what parses what is already written** — and an enum on a field the
   * worker authors is strict on read. A new check name is additive information; it must never
   * be able to take a transcript down. `TRANSCRIPT_CHECK_NAMES` above is the authoring list
   * for anyone switching on the value.
   */
  name: z.string(),
  passed: z.boolean(),
  detail: z.string(),
});
export type TranscriptCheck = z.infer<typeof TranscriptCheck>;

/**
 * A segment the hallucination filter removed.
 *
 * Recorded on the transcript because the filter destroys the evidence of its own cost: a
 * stored transcript cannot contain what was taken out of it, so the only record was a log
 * line. The clock branch deleted 89 real words from `bxv4IkobUPI` at 0.00-0.04 s and nothing
 * a reader could reach said so.
 */
export const DroppedSegment = z.object({
  text: z.string(),
  startSeconds: z.number(),
  endSeconds: z.number(),
  words: z.number(),
  /** `confidence`, `clock`, `loop` or `duplicate` — which test removed it. */
  reason: z.string(),
});
export type DroppedSegment = z.infer<typeof DroppedSegment>;

/** A 30-second window re-decoded without the vocabulary hint, with the numbers behind it. */
export const RepairedWindow = z.object({
  startSeconds: z.number(),
  endSeconds: z.number(),
  autoWords: z.number(),
  hintedWords: z.number(),
  repairedWords: z.number(),
  accepted: z.boolean(),
});
export type RepairedWindow = z.infer<typeof RepairedWindow>;

/**
 * Whole-window segment census, on every Whisper transcript.
 *
 * The cheapest detector for the 2026-09-16 hint regression: free, needs no automatic track,
 * and written even when it finds nothing — a detector only present when it fires cannot be
 * used to say a transcript is clean, which is the position this project was in for 19 of them.
 *
 * `count` is the instrument. `wordsPerSecond` is context and deliberately not a threshold:
 * all seven long segments in the pre-regression corpus fall under 1.5 w/s and none is a
 * paraphrase, while post-regression collapsed windows run as high as 4.57.
 */
export const LongSegments = z.object({
  count: z.number(),
  longestSeconds: z.number(),
  wordsPerSecond: z.array(z.number()).default([]),
});
export type LongSegments = z.infer<typeof LongSegments>;

/**
 * A window where a voice detector heard speech and the transcript holds almost none.
 *
 * `speechSeconds` rather than a word count on the other side, because this guard exists for
 * videos with **no** automatic track to count words from — which is exactly the case where a
 * collapsed window cannot be recovered afterwards.
 */
export const UncoveredWindow = z.object({
  startSeconds: z.number(),
  endSeconds: z.number(),
  speechSeconds: z.number(),
  words: z.number(),
});
export type UncoveredWindow = z.infer<typeof UncoveredWindow>;

/**
 * What a voice detector heard, against what the transcript actually holds.
 *
 * Written on every Whisper transcript, clean or not, for the same reason the segment census
 * is: a detector that only appears when it fires cannot be used to say "this one is clean".
 */
export const SpeechCoverage = z.object({
  speechSeconds: z.number(),
  coveredWindows: z.number(),
  totalWindows: z.number(),
  uncoveredWindows: z.array(UncoveredWindow).default([]),
});
export type SpeechCoverage = z.infer<typeof SpeechCoverage>;

export const TranscriptValidation = z.object({
  /** Whether the manual track passed every check that applied to it. */
  manualAccepted: z.boolean(),
  checks: z.array(TranscriptCheck).default([]),
  /** Set when a fallback was skipped or overridden, e.g. the audio-transcription length ceiling. */
  note: z.string().nullable().optional(),
  /**
   * All three added 2026-10-14 and all three **optional**, which is the whole requirement:
   * 52 transcripts are already stored without them and a required field would make every
   * one unreadable — the failure this project has had once already, when tightening
   * `shot_types` to an enum made 21 stored analyses unparseable with nothing erroring
   * anywhere visible. Verified by reading all 52 back after the change.
   */
  droppedSegments: z.array(DroppedSegment).optional(),
  /** Exact count; `droppedSegments` is a sample when a transcript dropped very many. */
  droppedSegmentCount: z.number().optional(),
  repairedWindows: z.array(RepairedWindow).optional(),
  longSegments: LongSegments.optional(),
  /**
   * Added 2026-11-11, optional for the same reason every field above it is: every transcript
   * written before this date lacks it, and a required field would make all of them
   * unreadable. That is not a hypothetical here — it is the outage this file already caused
   * once, by tightening `TranscriptCheck.name` to an enum.
   */
  speechCoverage: SpeechCoverage.optional(),
});
export type TranscriptValidation = z.infer<typeof TranscriptValidation>;

/**
 * Default ceiling for `UserSettings.whisperMaxMinutes` (the key keeps its old name): the
 * longest video whose audio is transcribed. Two hours: long enough that nothing in the
 * calibration set comes close, short enough that a stray multi-hour upload cannot park the
 * worker's queue, or spend a subscription seat for an afternoon. Mirrored in `worker/src/vid2lang_worker/transcript.py`.
 */
export const DEFAULT_WHISPER_MAX_MINUTES = 120;

/**
 * Default for `UserSettings.whisperConcurrency` (the key keeps its old name): how many tasks
 * the worker runs at once. See that field for the measurement.
 * Mirrored in `worker/src/vid2lang_worker/daemon.py`.
 */
export const DEFAULT_WHISPER_CONCURRENCY = 2;

export const TranscriptSegment = z.object({
  start_seconds: z.number().min(0),
  end_seconds: z.number().min(0).nullable().optional(),
  text: z.string(),
  speaker: z.string().nullable().optional(),
});
export type TranscriptSegment = z.infer<typeof TranscriptSegment>;

/**
 * An English rendering of a transcript that is not in English.
 *
 * Machine translation, and labelled as such wherever it is shown. It exists because a report
 * about a Mandarin podcast whose every analysis section is in English and whose transcript is
 * in Chinese is half-readable to the person who asked for it, and the half that is missing is
 * the half with the actual words in it.
 *
 * Segments carry their index into `Transcript.segments` rather than relying on position.
 * The translator asks a model for one item per segment, and a model that drops one would,
 * under positional alignment, shift every later line onto the wrong timestamp — a corruption
 * that looks entirely plausible and would be believed. An explicit index turns that same
 * failure into a visible gap.
 */
export const TranscriptTranslation = z.object({
  /** Always English today. A field rather than an assumption, so a second target is additive. */
  language: z.string(),
  model: z.string(),
  generated_at: z.string(),
  segments: z.array(
    z.object({
      index: z.number().int().min(0),
      text: z.string(),
    }),
  ),
  /** Why it is partial or absent, when it is. Rendered with the section. */
  note: z.string().nullable().optional(),
});
export type TranscriptTranslation = z.infer<typeof TranscriptTranslation>;

/**
 * Language codes that mean English, for deciding whether a translation is wanted at all.
 *
 * Compared on the primary subtag only: Whisper answers `en`, caption tracks answer `en-US`,
 * `en-GB`, and `en-orig`, and all of them are the language this archive is written in.
 */
export function isEnglish(language: string | null | undefined): boolean {
  const primary = (language ?? '').trim().toLowerCase().split(/[-_]/)[0];
  return primary === 'en' || primary === 'eng';
}

/**
 * Coverage below which the report says something to a reader.
 *
 * **82%, and it is a floor-crossing signal, not a percentage.** Coverage compares the
 * transcript against the aligner model's own greedy decode of the audio, so the model's error
 * rate is the noise floor — and that floor moves with the audio. Measured on four English
 * parts (25 s to 7.9 min), a **complete** transcript scores 87.8% to 95.5%, while a transcript
 * with 10–14% of its words removed scores 79.5% to 83.5%.
 *
 * 85% was considered: it catches all four measured drops, sitting 2.8 points under the lowest
 * floor. It was rejected because 2.8 points is too thin on the side that lies. The 87.8% came
 * from one clip with a music bed, and noisier audio will floor lower; a threshold above a real
 * floor warns about a transcript that is fine, and that is the only outcome here that
 * misinforms anybody. A missed warning leaves the report silent, which is not the same as
 * wrong.
 *
 * So 82% clears every measured floor by at least 5.8 points, at the cost of missing a 10% drop
 * on a long part. **Move it down, never up**, if a complete transcript is ever seen below it.
 * See `docs/ALIGNER.md`.
 */
export const COVERAGE_WARNING_THRESHOLD = 0.82;

/** One part of the audio, as the forced aligner reported it. */
export const TranscriptAlignmentPart = z.object({
  partId: z.string(),
  /**
   * The words this part was given really were spoken, at these times. **Never read as
   * complete** — a transcript missing 13% of its words is still `timed: true`, because every
   * word it kept was really said. Completeness is `coverage`, separately.
   */
  timed: z.boolean(),
  /** Where this part starts in the video, for turning a within-part time into a video time. */
  offsetSeconds: z.number().nullable().optional(),
  /**
   * Share of the decoded speech the transcript accounts for. `null` means it was not measured
   * — **not zero, and not complete.**
   */
  coverage: z.number().nullable().optional(),
  /** Why coverage is null, e.g. "no aligner for cy". Shown to a reader when present. */
  coverageWhy: z.string().nullable().optional(),
  /** The longest run of consecutive unaccounted-for words, and where in the part it starts. */
  longestMissingRun: z.number().nullable().optional(),
  longestMissingAt: z.number().nullable().optional(),
});
export type TranscriptAlignmentPart = z.infer<typeof TranscriptAlignmentPart>;

export const TranscriptAlignment = z.object({
  parts: z.array(TranscriptAlignmentPart).default([]),
  /** Set when the aligner did not run at all, e.g. "aligner unavailable". */
  why: z.string().nullable().optional(),
});
export type TranscriptAlignment = z.infer<typeof TranscriptAlignment>;

/**
 * One part of a `bloomwinnow_audio` transcript, as the audio ask answered it. A part is at most
 * 15 minutes; neighbours overlap, and `Transcript.transcription.seams` says how each overlap
 * was joined.
 */
export const TranscriptionPart = z.object({
  index: z.number(),
  start: z.number(),
  end: z.number(),
  /** `cli` or `web` for a subscription seat, `api` for the paid call. */
  answeredBy: z.string().nullable().optional(),
  /** The seat's name, e.g. `Antigravity`. */
  seat: z.string().nullable().optional(),
  model: z.string().nullable().optional(),
  mode: z.string().nullable().optional(),
  /** False: the seat gave no usable times, so one segment spans the whole part. */
  timed: z.boolean(),
  schemaOk: z.boolean().nullable().optional(),
  repaired: z.boolean().optional(),
  segments: z.number().optional(),
  words: z.number().optional(),
  /** Zero for a seat; the billed amount for the paid call. */
  costUsd: z.number(),
  jobId: z.string().nullable().optional(),
  requestId: z.string().nullable().optional(),
  wallSeconds: z.number().optional(),
  passedOver: z
    .array(
      z.object({
        site: z.string().nullable().optional(),
        channel: z.string().nullable().optional(),
        why: z.string().nullable().optional(),
      }),
    )
    .optional(),
  paidLeg: z.string().nullable().optional(),
  measuredBudgetUsd: z.number().nullable().optional(),
});
export type TranscriptionPart = z.infer<typeof TranscriptionPart>;

/** How a `bloomwinnow_audio` transcript was made. Absent for every other source. */
export const Transcription = z.object({
  via: z.string(),
  parts: z.array(TranscriptionPart).default([]),
  /** How each overlap between two parts was joined: by matched words, by time, or not at all. */
  seams: z
    .array(
      z.object({
        method: z.enum(['text', 'time', 'none']),
        between: z.array(z.number()).optional(),
        matchedWords: z.number().optional(),
        droppedWordsLeft: z.number().optional(),
        droppedWordsRight: z.number().optional(),
      }),
    )
    .default([]),
  costUsd: z.number(),
  paid: z.boolean(),
  untimedParts: z.array(z.number()).default([]),
  droppedByFilter: z.number().optional(),
});
export type Transcription = z.infer<typeof Transcription>;

export const Transcript = z.object({
  source: TranscriptSource,
  language: z.string().nullable().optional(),
  /** Caption track id or, on a report made before 2026-12-18, the Whisper model, for reproducibility. */
  detail: z.string().nullable().optional(),
  validation: TranscriptValidation.nullable().optional(),
  /** Present only when the transcript is not in English and the translation succeeded. */
  translation: TranscriptTranslation.nullable().optional(),
  segments: z.array(TranscriptSegment),
  /** What the forced aligner established about these times, and about completeness. */
  alignment: TranscriptAlignment.nullable().optional(),
  /** How the transcript was made part by part; present only for `bloomwinnow_audio`. */
  transcription: Transcription.nullable().optional(),
});
export type Transcript = z.infer<typeof Transcript>;
