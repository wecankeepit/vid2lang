import { createHash } from 'node:crypto';
import { FieldValue } from 'firebase-admin/firestore';
import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { GoogleGenAI } from '@google/genai';
import { requireAllowlisted } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { BLOOMWINNOW_KEY, GEMINI_API_KEY } from '../lib/secrets.js';
import { db } from '../lib/firebase.js';
import { ceilingLog, requestIdFor, textAsksEnabled } from '../lib/bloomwinnow.js';
import { askTextAndWait } from '../lib/inference/router.js';

/**
 * Paragraph breaks for the prose view of an agentic transcript.
 *
 * Only called when a reader has turned timestamps off — the default view is the stored
 * Markdown and costs nothing. The model is asked for *boundaries*, not prose: it returns the
 * indices where a paragraph should start, so the words on the page remain the words the eyes
 * arm wrote and a bad answer can only group them badly, not invent them.
 *
 * Cached by the hash of the exact numbered text and mode. A report is immutable per run, so
 * the second reader of a chapter and the first reader after a reload both pay nothing, and
 * the cache is content-addressed rather than keyed by run id: two videos with the same
 * transcript text share an entry, which is the correct behaviour and also the cheap one.
 */

const MODEL = 'gemini-3.8-flash';
/** Kept as a literal rather than inferred: the Functions package does not depend on zod. */
const SHAPE_SCHEMA = {
  type: 'object',
  properties: { starts: { type: 'array', items: { type: 'integer', minimum: 0 } } },
  required: ['starts'],
} as const;

function prompt(count: number, mode: string, text: string): string {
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
function startsFrom(raw: string, lineCount: number): number[] {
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

/**
 * How long this call may wait on the gateway.
 *
 * Short of the function's own 600 s so the deadline is reached inside the callable rather
 * than by the platform killing it: giving up here lands on the one-paragraph fallback, while
 * being killed gives the reader an error where the transcript should be.
 */
const GATEWAY_DEADLINE_MS = 570_000;

export const shapeParagraphs = onCall<
  { text?: string; mode?: string },
  Promise<{ starts: number[] }>
>(
    // 600 s because bloomwinnow's CLI programs answer in minutes, not seconds. The page shows
  // the unshaped transcript while it waits — exactly what it shows when shaping fails — and
  // the answer is cached by content hash, so the wait happens once per transcript, not once
  // per reader. The client's own callable timeout matches (`apps/web/src/lib/callables.ts`);
  // a shorter one there would abandon a call the function is still paying for.
  { ...CALLABLE_OPTIONS, secrets: [GEMINI_API_KEY, BLOOMWINNOW_KEY], timeoutSeconds: 600 },
  async (request) => {
    await requireAllowlisted(request);

    const text = String(request.data?.text ?? '').trim();
    const mode = request.data?.mode === 'heard' ? 'heard' : 'seen';
    const lines = text
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
    if (!lines.length) throw new HttpsError('invalid-argument', 'text is required');
    // Two or three entries are already a paragraph; a model call would only add latency.
    if (lines.length <= 3) return { starts: [0] };

    const numbered = lines.map((line, index) => `${index}. ${line}`).join('\n');
    const hash = createHash('sha256')
      .update(`${mode}\n${numbered}`)
      .digest('hex')
      .slice(0, 32);
    const ref = db.collection('reportViews').doc(hash);
    const cached = await ref.get();
    const stored = cached.data()?.starts;
    if (Array.isArray(stored) && stored.every((n) => typeof n === 'number')) {
      return { starts: stored as number[] };
    }

    try {
      let raw: string;
      if (await textAsksEnabled()) {
        // `hash` is already sha256(mode + numbered) for the cache, so the requestId that
        // makes a repeat idempotent costs nothing extra: the same view asks once.
        const answer = await askTextAndWait(
          {
            prompt: prompt(lines.length, mode, numbered),
            requestId: requestIdFor('shape', hash),
            urgency: 'interactive',
            outputSchema: SHAPE_SCHEMA as unknown as Record<string, unknown>,
          },
          GATEWAY_DEADLINE_MS,
        );
        if (!answer.answer) {
          // Held, unavailable, or still running. One paragraph beats no transcript, and
          // nothing is cached, so a later reader asks again.
          logger.info('no paragraph shape from bloomwinnow; one paragraph', {
            held: Boolean(answer.held),
            unavailable: Boolean(answer.unavailable),
            pending: Boolean(answer.pending),
            entries: lines.length,
            ...ceilingLog(answer),
          });
          return { starts: [0] };
        }
        if (answer.schemaOk === false) {
          logger.info('bloomwinnow reported a schema mismatch; validating anyway', {
            errors: answer.schemaErrors?.slice(0, 3),
          });
        }
        raw = answer.answer;
      } else {
        const client = new GoogleGenAI({ apiKey: GEMINI_API_KEY.value() });
        const interaction = await client.interactions.create({
          model: MODEL,
          input: [{ type: 'text', text: prompt(lines.length, mode, numbered) }],
          response_format: {
            type: 'text',
            mime_type: 'application/json',
            schema: SHAPE_SCHEMA,
          },
        });
        raw = String(interaction.output_text ?? '');
      }

      const starts = startsFrom(raw, lines.length);

      // A cache write that fails must not fail the view; the answer is already in hand.
      try {
        await ref.set({ starts, mode, createdAt: FieldValue.serverTimestamp() });
      } catch (error) {
        logger.warn('paragraph cache write failed', { error: String(error) });
      }
      return { starts };
    } catch (error) {
      // One paragraph is a worse read than the model would have produced and a better
      // outcome than an error where the transcript should be.
      logger.warn('paragraph shaping failed; falling back to one paragraph', {
        error: String(error),
        entries: lines.length,
        mode,
      });
      return { starts: [0] };
    }
  },
);
