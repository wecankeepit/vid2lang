import type { InferenceLevel } from '@vid2lang/shared';

/**
 * Which OpenRouter model answers a level, per modality.
 *
 * The table is a measured thing: a model belongs here only after a paid check has shown it
 * answers that modality at that level well enough, and what it costs. These rows are stage 0's
 * (docs/MULTI-USER.md §3.3a, 2026-12-19), except the text rows, which are chosen by price and
 * not measured. **The numbers live in `packages/shared/test/fixtures/openrouter-models.json`,
 * which a test compares this table to, and which the worker's Python table is meant to be
 * compared to as well**, so the two cannot drift. A level or modality with no row is `no_model`,
 * raised before the backend reads a key, opens the network or counts a cent.
 *
 * Prices are USD per million tokens, from OpenRouter's model list at the time the row was
 * measured, and are used only to price an ask *before* it is made. What a user is charged is
 * what OpenRouter reports back (`usage.cost`).
 */
export interface OpenRouterModel {
  /** OpenRouter's model id, e.g. `google/gemini-…`. */
  id: string;
  inputUsdPerMTok: number;
  outputUsdPerMTok: number;
  /** Input tokens per second of video, measured. Needed to price a video ask. */
  videoTokensPerSecond?: number;
  /** Audio transcription is priced per second of audio, not per token. */
  audioUsdPerSecond?: number;
  /** Accepts a YouTube link as a video. True only for Google AI Studio's Gemini. */
  youtube?: boolean;
  /** The model answers, but every time is a whole second: an ask for a tight time is told so. */
  timeCoarse?: boolean;
}

export type ModelModality = 'text' | 'video' | 'audio';
export type ModelTable = Partial<Record<InferenceLevel, Partial<Record<ModelModality, OpenRouterModel>>>>;

export const MODEL_TABLE: ModelTable = {
  fast: {
    text: { id: 'google/gemini-3.1-flash-lite', inputUsdPerMTok: 0.25, outputUsdPerMTok: 1.5 },
    // No fast video row, deliberately: see `notInTypescript` in the shared fixture.
  },
  standard: {
    text: { id: 'google/gemini-3.5-flash', inputUsdPerMTok: 1.5, outputUsdPerMTok: 9 },
    video: {
      id: 'google/gemini-3.5-flash',
      inputUsdPerMTok: 1.5,
      outputUsdPerMTok: 9,
      videoTokensPerSecond: 91,
      youtube: true,
    },
    audio: {
      id: 'openai/whisper-1',
      inputUsdPerMTok: 0,
      outputUsdPerMTok: 0,
      audioUsdPerSecond: 0.006 / 60,
      timeCoarse: true,
    },
  },
  best: {
    text: { id: 'google/gemini-4-neon', inputUsdPerMTok: 3, outputUsdPerMTok: 15 },
  },
};

let override: ModelTable | undefined;

/** Replace the table. Tests only; pass nothing to restore the real one. */
export function setModelTableForTest(table?: ModelTable): void {
  override = table;
}

/** What the level and modality map to now, or undefined when the table has no row. */
export function lookupModel(modality: ModelModality, level: InferenceLevel): OpenRouterModel | undefined {
  return (override ?? MODEL_TABLE)[level]?.[modality];
}
