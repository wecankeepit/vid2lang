/**
 * Which seats have been measured hearing a video file, and what to do with what they say
 * about sound.
 *
 * A report's "Music & sound" row is the one place an analysis makes a claim it may have had
 * no evidence for. 241 of 302 production reports carry such a claim, and the analysis prompt
 * asks for "the use of music and sound" without ever asking whether the answer could hear.
 * The eyes prompt has always forbidden it ("do not infer anything from sound"); this is the
 * analysis side of the same rule.
 *
 * **The guard keys on how the answer was made, never on a `heard` flag.** A seat's published
 * `hears` list says what the surface claims to accept, not what the model did with it: a
 * `heard: false` answer may have been made with the audio, and a `heard: true` one may not.
 * So the table below records what we measured ourselves, with the evidence and its date.
 */

/** What a seat's sound claims are worth, once it has been given the file itself. */
export type SeatHearing =
  /** Measured, by us, on clips with known content. Its sound claims stand as written. */
  | 'measured'
  /** The surface publishes that it hears, and nobody has checked. Claims carry a caution. */
  | 'published';

/**
 * The table. A surface absent from it is treated as not hearing at all, which is the safe
 * default: an answer that invents "no music" is worse than one that says nothing.
 *
 * - **antigravity — measured 2026-12-17.** Named a solo, the change at 0:10, the drums, bass
 *   and chords, and the silence, on a synthetic music clip; correctly said "no music" on a
 *   crowd clip. It did not mention faint background noise, so the kind, order and pitch of
 *   sound are credited, and counts of short repeated sounds and the absence of faint
 *   background noise are not.
 * - **gemini.google.com — published only.** Publishes that it hears and has never been tested
 *   by us, so its sound claims render with a caution rather than as fact.
 * - **chatgpt.com — absent deliberately.** Proven on 2026-12-16 to read the file rather than
 *   frames, and in the same job it did not hear: its answer described no sound at all.
 */
export const SEAT_HEARING: Readonly<Record<string, SeatHearing>> = {
  antigravity: 'measured',
  'gemini.google.com': 'published',
};

/** What the renderer should do with one part's sound claim. */
export type SoundVerdict =
  /** Print it as written: the paid route, or a seat measured hearing the file. */
  | 'as-given'
  /** Print it, followed by a caution: a seat that publishes hearing but is unmeasured. */
  | 'caution'
  /** Do not print it at all: the answer was made without the sound. */
  | 'silent';

export const SOUND_NOT_HEARD = 'Not described: this part was made without its sound.';
export const SOUND_UNCHECKED =
  'Sound described by a seat whose hearing has not been checked.';

/** The provenance a sound verdict needs. A shape, not a class, so stored parts fit it. */
export interface SoundProvenance {
  way?: string | null;
  whyPaid?: string | null;
  answeredBy?: string | null;
  modelSurface?: string | null;
}

/**
 * **Frames first, before the paid check.** A contact sheet carries no audio whoever paid for
 * it, so a paid frames answer is as deaf as a free one. Reading the paid route first would
 * print a stills answer's "upbeat background music" as fact.
 */
/**
 * The surface, as the table keys it.
 *
 * The gateway does not promise a spelling: the first live frames answer came back with
 * `surface: "Codex"`, capitalised, where every entry in the table is a lowercase host. An
 * unknown surface is silenced, which is safe — but it would silence `"Antigravity"` too, and
 * that is a seat the table means to credit. So the comparison is made on a normal form rather
 * than on whatever arrived.
 */
function normaliseSurface(surface: string): string {
  return surface.trim().toLowerCase();
}

export function soundVerdict(part: SoundProvenance): SoundVerdict {
  if (part.way === 'frames') return 'silent';
  //: The paid route is Gemini's own API on the video file, which does hear. `whyPaid` is the
  //: reason a window was bought; `answeredBy === 'api'` is the same fact from the other side.
  if (part.whyPaid || part.answeredBy === 'api') return 'as-given';
  const hearing = part.modelSurface
    ? SEAT_HEARING[normaliseSurface(part.modelSurface)]
    : undefined;
  if (hearing === 'measured') return 'as-given';
  if (hearing === 'published') return 'caution';
  return 'silent';
}

/**
 * The "Cost" row of a report's processing notes.
 *
 * **Printed from the run's own `usage`, never from a fresh estimate.** The notes used to call
 * `estimateUsd(engine, durationSeconds)` at render time, which on the first free multi-window
 * run told the reader "Estimated cost: $0.425" for a report that cost nothing — the figure was
 * the paid-equivalent of work that never happened.
 *
 * `fallbackUsd` is for runs written before `usage` carried a figure. Those keep the old
 * behaviour and the old label, because an estimate honestly called an estimate is fine; it was
 * only ever the "$0.425 on a free run" case that misled.
 */
export interface CostNote {
  label: string;
  value: string;
}

export function costNote(
  usage: { estimatedCostUsd?: number | null } | null | undefined,
  fallbackUsd: number,
): CostNote[] {
  const spent = usage?.estimatedCostUsd;
  if (spent === null || spent === undefined) {
    return [{ label: 'Estimated cost', value: `$${fallbackUsd.toFixed(3)}` }];
  }
  //: Said in words as well as figures. "$0.000" reads as a rounding artefact or a missing
  //: value; "$0 (subscriptions)" says a seat answered and nobody was billed.
  if (spent <= 0) return [{ label: 'Cost', value: '$0 (subscriptions)' }];
  //: A partly free run says the amount here and "N of M parts on subscriptions" beside it,
  //: which `partsNote` already writes, so the two together give the paid share and its reason.
  return [{ label: 'Cost', value: `$${spent.toFixed(3)}` }];
}
