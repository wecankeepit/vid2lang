/** The question behind the prose view's paragraph breaks, and the reading of its answer. */

/** Kept as a literal rather than inferred: the Functions package does not depend on zod. */
export const SHAPE_SCHEMA = {
  type: 'object',
  properties: { starts: { type: 'array', items: { type: 'integer', minimum: 0 } } },
  required: ['starts'],
} as const;

export function prompt(count: number, mode: string, text: string): string {
  const subject =
    mode === 'heard'
      ? 'a transcript of what was said, one line per caption segment'
      : 'a shot-by-shot description of what the camera saw, one line per shot';
  return `You are grouping ${subject} into readable paragraphs.

There are ${count} entries, in time order:

${text}

Return the indices at which a new paragraph begins. The first paragraph always begins at 0. Break where the subject, scene, speaker, or train of thought changes — not merely because time passed. Aim for three to eight entries per paragraph; a short passage may be one paragraph, and a long continuous one several.

Return only JSON: {"starts":[0,4,9]}`;
}

/**
 * The answer's indices, validated.
 *
 * Lifted out so the Gemini path and the bloomwinnow path are checked by the same code.
 * bloomwinnow's own schema check is looser than Gemini's — it covers a subset of JSON Schema
 * and never retries (§15.19 A) — so this is the validation that matters, and it is the same
 * one that already stood behind Gemini's stricter `response_format`.
 */
export function startsFrom(raw: string, lineCount: number): number[] {
  const cleaned = raw
    .trim()
    .replace(/^```(?:json)?\s*/i, '')
    .replace(/\s*```$/, '');
  const parsed = JSON.parse(cleaned) as { starts?: unknown };
  if (!Array.isArray(parsed.starts)) throw new Error('the model did not return indices');
  const indices = parsed.starts.filter(
    (index): index is number => typeof index === 'number' && Number.isInteger(index),
  );
  return [...new Set([0, ...indices])]
    .filter((index) => index >= 0 && index < lineCount)
    .sort((a, b) => a - b);
}
