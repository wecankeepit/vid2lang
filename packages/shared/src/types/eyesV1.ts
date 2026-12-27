import { z } from 'zod';

/**
 * `eyes.v1`: what the model is asked to return for one range window (step D, `EYES-API.md`).
 *
 * **This is the model's answer, not the API's document.** The model replies in snake_case
 * with times measured from the start of the span it was shown, and the worker converts once
 * (`worker/.../eyes_v1.py`): to absolute seconds, to camelCase, with `time` blocks and
 * `frame` tags added. The API layer reads what the worker stores, never this.
 *
 * **A new schema, not an edit to `./eyes.ts`.** `EyesResult` is what every stored report's
 * `*.eyes.json` was written with, and the report renderer reads it. `eyes.v1` is a separate
 * name in a separate file so nothing that reads a stored report can be broken by a change
 * here.
 *
 * What the schema cannot say, the prompt and the worker's validator say:
 * `cannot_tell` ⇔ `text: null`, and an event inside its shot. Bloomwinnow checks an answer
 * against only `type`, `properties`, `required`, `items` and `enum`, so nothing else here is
 * enforced by the gateway and the worker's own check is the one that matters.
 */

export const EYES_V1_CERTAINTY = ['clear', 'unsure', 'cannot_tell'] as const;
export type EyesV1Certainty = (typeof EYES_V1_CERTAINTY)[number];

/**
 * The one shape for every judgement call. **`cannot_tell` always comes with no text, and only
 * then.** A model that cannot see a mover's feet must say so rather than be graded on a
 * plausible sentence.
 *
 * The model writes the **empty string** for "no text"; the worker stores `null`, which is what
 * the contract says. `text` is a plain string here rather than a nullable one for two reasons
 * that were measured, not guessed: a nullable becomes an `anyOf`, which adds two levels to a
 * schema that bloomwinnow limits to 12 and which this one reached exactly, and the gateway's
 * own checker ignores `anyOf` so it would have checked nothing. The worker enforces the
 * pairing and repairs toward "no claim" when it is broken.
 */
export const Judged = z.object({
  text: z.string().describe('One short phrase; the empty string when certainty is cannot_tell'),
  certainty: z.enum(EYES_V1_CERTAINTY),
});
export type Judged = z.infer<typeof Judged>;

/** The five fields of `camera`, each a closed vocabulary plus null for "cannot tell". */
export const EYES_V1_CAMERA = {
  size: ['extreme_wide', 'wide', 'medium', 'close', 'extreme_close', 'insert'],
  angle: ['eye_level', 'high', 'low', 'overhead', 'dutch'],
  movement: ['static', 'pan', 'tilt', 'zoom', 'track', 'handheld', 'other'],
  transition_in: ['cut', 'dissolve', 'fade', 'wipe', 'none'],
} as const;

export const EyesV1Camera = z.object({
  size: z.enum(EYES_V1_CAMERA.size).nullable(),
  angle: z.enum(EYES_V1_CAMERA.angle).nullable(),
  movement: z.enum(EYES_V1_CAMERA.movement).nullable(),
  transition_in: z.enum(EYES_V1_CAMERA.transition_in).nullable(),
});
export type EyesV1Camera = z.infer<typeof EyesV1Camera>;

/**
 * What one mover does in one shot. **Key order is the delivery order** the contract names
 * (`doing`, `position`, `attention`, `manner`, `travel`, `speaking`): a model writes keys in
 * the order the schema lists them, and if one prompt cannot carry all six well, the later
 * ones are the ones that give.
 */
export const EyesV1ShotMover = z.object({
  id: z.string().describe('A movers[].id'),
  doing: Judged,
  position: Judged,
  attention: Judged,
  manner: Judged,
  travel: Judged,
  speaking: Judged,
});
export type EyesV1ShotMover = z.infer<typeof EyesV1ShotMover>;

export const EyesV1Shot = z.object({
  start: z.number().min(0).describe('Seconds from the start of the span'),
  end: z.number().min(0).describe('Seconds from the start of the span'),
  visible: z.string().min(1).describe('What is on screen, one or two sentences. Never speech.'),
  camera: EyesV1Camera,
  movers: z.array(EyesV1ShotMover),
});
export type EyesV1Shot = z.infer<typeof EyesV1Shot>;

export const EYES_V1_MOVER_KINDS = ['person', 'animal', 'machine', 'object', 'group'] as const;

export const EyesV1Manner = z.object({
  energy: Judged,
  tempo: Judged,
  weight: Judged,
  hesitation: Judged,
  comic_timing: Judged,
});

export const EyesV1Mover = z.object({
  id: z.string().describe('m1, m2, …'),
  kind: z.enum(EYES_V1_MOVER_KINDS),
  group_size: z.string().nullable().describe('For a group only: a rough size in words'),
  label: z.string().min(1),
  look: z.string().min(1),
  first_seen: z.number().min(0).describe('Seconds from the start of the span'),
  manner: EyesV1Manner,
  facing: Judged,
});
export type EyesV1Mover = z.infer<typeof EyesV1Mover>;

/**
 * How a time was got, **as the model states it**. The worker turns this into the contract's
 * `time.basis` and does not trust the model's account of its own method for the two clock
 * cases: a seat reading the file said `frame_count` for every one of 29 timed claims on the
 * first real answer (2026-12-18), so the stated difference between reading a clock and
 * counting frames carried no information. Those two are decided by how the window was made
 * (`way`); only the three that name something checkable are kept from the model.
 */
export const EYES_V1_TIME_BASES = ['clock', 'shot_boundary', 'transcript_line', 'order_only'] as const;
export type EyesV1TimeBasis = (typeof EYES_V1_TIME_BASES)[number];

export const EyesV1Event = z.object({
  id: z.string().describe('e1, e2, …'),
  shot: z.number().int().min(0).describe('Index into shots, from 0'),
  mover: z.string().nullable().describe('A movers[].id, or null'),
  what: z.string().min(1),
  start: z.number().min(0).describe('Seconds from the start of the span'),
  end: z.number().min(0).nullable().describe('Seconds, or null for a point event'),
  time_basis: z.enum(EYES_V1_TIME_BASES),
});
export type EyesV1Event = z.infer<typeof EyesV1Event>;

export const EyesV1Text = z.object({
  text: z.string().min(1).describe('Exactly as it appears, in its original script'),
  start: z.number().min(0).describe('Seconds from the start of the span'),
  end: z.number().min(0),
  time_basis: z.enum(EYES_V1_TIME_BASES),
});
export type EyesV1Text = z.infer<typeof EyesV1Text>;

/** `eyes.v1`: one range window, picture only. Sound is a separate ask: `EyesV1Sound`. */
export const EyesV1Result = z.object({
  shots: z.array(EyesV1Shot),
  movers: z.array(EyesV1Mover),
  events: z.array(EyesV1Event),
  on_screen_text: z.array(EyesV1Text),
});
export type EyesV1Result = z.infer<typeof EyesV1Result>;

/**
 * `eyes.v1.beat`: the same document at beat grain.
 *
 * A separate name for the same shape, so a stored result says which prompt made it and the
 * gateway's `outputSchema` is the one the prompt describes. Entries may be shorter than a
 * shot; the difference is in the prompt, not the fields.
 */
export const EyesV1BeatResult = EyesV1Result;

export const EYES_V1_SOUND_KINDS = ['effect', 'instrument', 'voice_nonspeech', 'other'] as const;

/**
 * Sound, asked **separately** and only of a route that can be credited with it.
 *
 * Its own schema and its own ask rather than a variant of the one above, for the reason in
 * `hearing.ts`: the picture's prompt says "do not infer anything from sound", and that line
 * has to stand for every answer made without the audio. A second ask on a route whose hearing
 * was measured keeps the two claims separable, and lets the worker drop one without the other.
 *
 * **No counts of short repeated sounds, and no absence of faint noise** — the prompt
 * forbids both and nothing here repairs a violation.
 */
export const EyesV1SoundEvent = z.object({
  start: z.number().min(0).describe('Seconds from the start of the span'),
  end: z.number().min(0).nullable(),
  kind: z.enum(EYES_V1_SOUND_KINDS),
  words: z.string().min(1).describe('What the sound is, in words. Never a count.'),
  time_basis: z.enum(EYES_V1_TIME_BASES),
});

export const EyesV1Music = z.object({
  start: z.number().min(0),
  end: z.number().min(0),
  playing: z.boolean(),
  words: z.string().min(1).describe('Instruments and character'),
});

export const EyesV1Sound = z.object({
  events: z.array(EyesV1SoundEvent),
  music: z.array(EyesV1Music),
});
export type EyesV1Sound = z.infer<typeof EyesV1Sound>;

/**
 * `eyes.v1.overview`: one ask over a whole video (W10, W14).
 *
 * **Part boundaries are orientation, not measurement**: one ask over a whole file drifts
 * (+3.4% on a 300 s static window), so the API prints `precisionSeconds: null` for them.
 * `heard` is absent from the model's answer on purpose: the speech comes from vid2lang's own
 * transcript, and music and sounds come only from a credited route, asked for in its own
 * block.
 */
export const EyesV1OverviewPart = z.object({
  start: z.number().min(0),
  end: z.number().min(0),
  title: z.string().min(1),
  summary: z.string().min(1),
});

export const EyesV1OverviewTurn = z.object({
  at: z.number().min(0),
  what: z.string().min(1),
});

export const EyesV1CastMember = z.object({
  label: z.string().min(1),
  look: z.string().min(1),
  kind: z.enum(EYES_V1_MOVER_KINDS),
  role: z.string().min(1).describe('One sentence: what they do in the story'),
  first_seen: z.number().min(0),
});

export const EyesV1Overview = z.object({
  arc: z.string().min(1),
  parts: z.array(EyesV1OverviewPart),
  turns: z.array(EyesV1OverviewTurn),
  ending: z.string().min(1),
  cast: z.array(EyesV1CastMember),
});
export type EyesV1Overview = z.infer<typeof EyesV1Overview>;

/** The contract's version of this document. Raised only by a breaking change. */
export const EYES_V1_SCHEMA_VERSION = 1;

/** The names the schemas are emitted under, and the worker loads them by. */
export const EYES_V1_SCHEMA_NAMES = {
  range: 'eyes-v1',
  sound: 'eyes-v1-sound',
  overview: 'eyes-v1-overview',
} as const;

export function eyesV1JsonSchema(): Record<string, unknown> {
  return z.toJSONSchema(EyesV1Result, { target: 'draft-2020-12', io: 'output' }) as Record<
    string,
    unknown
  >;
}
