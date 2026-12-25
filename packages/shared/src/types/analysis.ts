import { z } from 'zod';
import { TimestampString } from './timestamp.js';

/**
 * The analysis schema. Both arms are prompted to return JSON matching exactly this shape;
 * the renderer turns it into the Markdown sections "Summary" through "Chapters". Keeping
 * one schema for both engines is what makes the compare view a section-by-section diff
 * rather than a prose diff.
 */

export const Chapter = z.object({
  start: TimestampString.describe('Chapter start, MM:SS, relative to the start of the video'),
  title: z.string().min(1).describe('Short chapter title'),
  gist: z.string().min(1).describe('One line on what happens in this chapter'),
});
export type Chapter = z.infer<typeof Chapter>;

export const VisualDescription = z.object({
  setting: z.string().describe('Where this takes place: location, environment, era'),
  depicted: z
    .string()
    .describe('What is actually shown on screen, in a few sentences'),
  people_objects: z
    .array(z.string())
    .describe('People, characters, and significant objects that appear'),
  on_screen_text: z
    .array(z.string())
    .describe('Text visible on screen: titles, captions, slides, signage, UI'),
});
export type VisualDescription = z.infer<typeof VisualDescription>;

/**
 * Shot types, as a closed vocabulary.
 *
 * Free text here was uncomparable by construction. Across the six calibration pairs this
 * field was `divergent` with `both=0` every single time — not because the engines disagreed
 * about the video, but because they speak different dialects: Gemini writes "Medium
 * close-up" and "Over-the-shoulder", Pegasus writes "Close-ups" and "Medium shots". Set
 * comparison over free text can never score those as agreeing, so the badge carried no
 * information at all.
 *
 * The list is deliberately short and observable. Each term is something you can point at in
 * a frame — framing, angle, camera movement, or what the footage is — rather than an
 * interpretation. Anything that needs a sentence belongs in `editing` or `depicted`, which
 * are still free text.
 */
export const ShotType = z.enum([
  // Framing
  'extreme_close_up',
  'close_up',
  'medium_shot',
  'wide_shot',
  'establishing_shot',
  // Angle and position
  'overhead',
  'high_angle',
  'low_angle',
  'eye_level',
  'over_the_shoulder',
  'point_of_view',
  // Camera movement and rig
  'static',
  'handheld',
  'tracking',
  'pan_or_tilt',
  'zoom',
  'aerial_drone',
  // What the footage is
  'direct_to_camera',
  'interview_setup',
  'screen_capture',
  'slide_or_graphic',
  'animation',
  'archival',
  'split_screen',
  'time_lapse',
  'slow_motion',
  'macro',
]);
export type ShotType = z.infer<typeof ShotType>;

export const StyleProduction = z.object({
  format: z.string().describe('Video format: talking head, documentary, animation, vlog, ...'),
  shot_types: z
    .array(ShotType)
    .describe(
      'Shot types and camera work actually used, chosen only from the listed values. ' +
        'Omit anything you did not see rather than approximating it.',
    ),
  pacing: z.string().describe('How fast it moves and how that changes'),
  editing: z.string().describe('Cutting style, transitions, graphics, effects'),
  tone: z.string().describe('Register and mood'),
  music_sound: z.string().describe('Music, sound design, and how they are used'),
});
export type StyleProduction = z.infer<typeof StyleProduction>;

/**
 * One engine transcript segment. This is the *engine's own* transcription, kept for
 * comparison; the primary transcript comes from captions or the audio route and is defined by
 * `Transcript` in `./transcript.ts`.
 */
export const EngineTranscriptSegment = z.object({
  start: TimestampString,
  text: z.string(),
  speaker: z.string().nullable().optional(),
});
export type EngineTranscriptSegment = z.infer<typeof EngineTranscriptSegment>;

export const AnalysisResult = z.object({
  summary: z.string().describe('Three to six sentences on what this video is and does'),
  topics: z.array(z.string()).describe('Topics and keywords, most central first'),
  visual_description: VisualDescription,
  style_production: StyleProduction,
  chapters: z.array(Chapter).describe('Chapters in order, covering the whole video'),
  language_spoken: z
    .string()
    .nullable()
    .optional()
    .describe('BCP-47 code for the dominant spoken language, e.g. "en"'),
  engine_transcript: z
    .array(EngineTranscriptSegment)
    .nullable()
    .optional()
    .describe("The engine's own transcription, when it produces one"),
});
export type AnalysisResult = z.infer<typeof AnalysisResult>;

/**
 * The same analysis, read back from storage rather than demanded from an engine.
 *
 * Strict on write, tolerant on read, and deliberately so. `shot_types` became a closed
 * vocabulary in 8752e11, which is right for what we ask engines to produce — but the schema
 * is also what parses everything already stored, and every analysis written before that
 * commit has free text there. Deploying the strict schema made all 21 stored analyses
 * unreadable at a stroke: no report could be re-rendered, and a transcript upgrade on any
 * existing video silently did nothing.
 *
 * So reading accepts any string. Old analyses stay readable and keep their original words,
 * which is better than coercing them to a vocabulary that did not exist when they were
 * written — an unmapped value quietly becoming "other" would make two engines that said
 * different things look like they agreed.
 */
export const StoredAnalysisResult = AnalysisResult.extend({
  style_production: StyleProduction.extend({
    shot_types: z.array(z.string()),
  }),
});
export type StoredAnalysisResult = z.infer<typeof StoredAnalysisResult>;

/** What an engine returns for a single chunk of a video too long to analyze in one pass. */
export const AnalysisChunk = z.object({
  chunk_index: z.number().int().min(0),
  chunk_offset_seconds: z.number().min(0),
  chunk_duration_seconds: z.number().min(0),
  result: AnalysisResult,
});
export type AnalysisChunk = z.infer<typeof AnalysisChunk>;

/**
 * The analysis schema as JSON Schema, for handing to an engine as a response format.
 *
 * Derived from the zod schema above rather than written twice, so the contract the model is
 * held to and the contract the renderer validates against cannot drift. The same derivation
 * is what `schema-gen.ts` writes to disk for the Python worker.
 */
export function analysisJsonSchema(): Record<string, unknown> {
  return z.toJSONSchema(AnalysisResult, { target: 'draft-2020-12', io: 'output' }) as Record<
    string,
    unknown
  >;
}
