import { createHash } from 'node:crypto';
import { GoogleGenAI } from '@google/genai';
import { Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import { HttpsError } from 'firebase-functions/v2/https';
import { scrubKeys } from '@vid2lang/shared';
import { MODEL } from '../lib/gemini.js';
import { SHAPE_SCHEMA, prompt, startsFrom } from '../lib/paragraphs.js';
import { libraryRef, requireOpen } from './access.js';
import { requireKey } from './keys.js';

/** Paragraph breaks for the prose view, on the visitor's key and remembered in their library. */
export async function shapeFor(
  uid: string,
  data: { text?: unknown; mode?: unknown },
): Promise<{ starts: number[] }> {
  await requireOpen();
  const mode = data.mode === 'heard' ? 'heard' : 'seen';
  const text = typeof data.text === 'string' ? data.text : '';
  if (text.length > 200_000) throw new HttpsError('invalid-argument', 'Too much text at once.');
  const lines = text.split('\n').map((line) => line.trim()).filter(Boolean);
  if (!lines.length) throw new HttpsError('invalid-argument', 'text is required');
  if (lines.length <= 3) return { starts: [0] };

  const numbered = lines.map((line, index) => `${index}. ${line}`).join('\n');
  const hash = createHash('sha256').update(`${mode}\n${numbered}`).digest('hex').slice(0, 32);
  const ref = libraryRef(uid).collection('views').doc(hash);
  const stored = (await ref.get()).get('starts') as number[] | undefined;
  if (stored) return { starts: stored };

  const key = await requireKey(uid, 'gemini');
  try {
    const answer = await new GoogleGenAI({ apiKey: key }).interactions.create({
      model: MODEL,
      input: [{ type: 'text', text: prompt(lines.length, mode, numbered) }],
      response_format: { type: 'text', mime_type: 'application/json', schema: SHAPE_SCHEMA },
    });
    const starts = startsFrom(String(answer.output_text ?? ''), lines.length);
    await ref.set({ starts, mode, createdAt: Timestamp.now() });
    return { starts };
  } catch (error) {
    // One paragraph is a worse read, and a better one than an error in place of the words.
    logger.warn('library shaping failed', { message: scrubKeys(String(error), [key]).slice(0, 300) });
    return { starts: [0] };
  }
}
