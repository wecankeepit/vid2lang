import { z } from 'zod';

/**
 * How much a video moves, and what that makes it.
 *
 * Measured by the worker with ffmpeg over range requests — a Cloud Function cannot run
 * ffmpeg, which is why this arrives on the video document rather than being worked out at
 * analysis time. The numbers and the thresholds are in docs/CALIBRATION.md; the summary is
 * that one measure was not enough, because a slide deck with a webcam inset does not move at
 * any instant and is a completely different picture a minute later.
 */

export const MotionClass = z.enum([
  /** One picture for the whole runtime. Audio and a single frame lose nothing. */
  'still',
  /**
   * A deck, a screen recording, an audiobook with chapter captions: frozen at any instant,
   * different a minute later. The picture carries information and one frame would lose it,
   * but it changes slowly enough that a fifth of the frames still catches every change.
   */
  'slides',
  /** Everything else. Analysed exactly as before. */
  'video',
]);
export type MotionClass = z.infer<typeof MotionClass>;

export const MotionMeasure = z.object({
  /** Median difference between frames half a second apart, in grey levels out of 255. */
  motion: z.number(),
  /** 90th percentile of the same, which is what the class boundary is drawn on. */
  motionP90: z.number(),
  /** Median difference between frames minutes apart: is this the same picture. */
  drift: z.number(),
  driftMax: z.number(),
  samples: z.number().int(),
  windows: z.number().int(),
  durationSeconds: z.number(),
  class: MotionClass,
});
export type MotionMeasure = z.infer<typeof MotionMeasure>;

export const MotionStatus = z.enum(['pending', 'ready', 'skipped', 'failed']);
export type MotionStatus = z.infer<typeof MotionStatus>;

/**
 * Frames per second to ask Gemini for when the picture barely changes.
 *
 * 0.2 is one frame every five seconds. A slide holds for tens of seconds at least and a
 * chapter caption for many minutes, so nothing that changes is missed; measured on an
 * 87-minute talk it takes 537,223 input tokens to 241,011.
 *
 * The saving is 55%, not the 80% a fifth of the frames suggests, because audio is 32 tokens
 * a second and does not scale with frame rate — on that talk it is 31% of the bill that no
 * frame-rate change can touch.
 */
export const REDUCED_FPS = 0.2;

/**
 * Below this, do not measure at all.
 *
 * Classifying costs a worker task and 15–45 seconds of range requests, and it delays the
 * analysis by that much. The saving it can produce is proportional to length — about 57
 * video tokens a second, or $0.0000426 — so on a two-minute clip the whole exercise is worth
 * half a cent and on a 90-minute talk it is worth twenty-two. Ten minutes is where it starts
 * being worth the wait rather than where it starts being measurable.
 */
export const MOTION_MIN_DURATION_SECONDS = 600;

/**
 * What the analysis should ask for, given what the worker measured.
 *
 * `still` takes the same reduced rate as `slides` rather than a path of its own. Audio-only
 * through the Files API would be better for a still — but only just, and the arithmetic is
 * the reason: at 0.2 fps a still already costs about 14 video tokens a second against 32 for
 * its audio, so dropping the frames entirely saves roughly another 30%, not the 69% it saves
 * against the full frame rate. That is a download, an audio extraction, a frame extraction
 * and an upload, for a class the corpus has one of. Deferred until a podcast-catalogue batch
 * shows stills are common enough to earn it.
 *
 * **(2026-12-05) That download-and-extract cost is no longer the reason.** The Interactions
 * API takes `content_layers: ["frames" | "audio" | "transcript"]` as a request parameter,
 * billed per layer, so audio-only needs no pipeline — just a field. The arithmetic still
 * defers it: about 30% against 0.2 fps, roughly two cents on the one still in this corpus.
 * Keep deferring on the two cents, not on a pipeline nobody has to build. Blocked regardless
 * until `content_layers` reaches the SDK types — absent from `@google/genai` 2.21, where
 * `fps` is present. The owner's backlog; see HANDOFF §5.
 */
export function fpsFor(motionClass: MotionClass | null | undefined): number | null {
  return motionClass === 'slides' || motionClass === 'still' ? REDUCED_FPS : null;
}
