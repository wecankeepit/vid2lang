import { GoogleGenAI } from '@google/genai';
import { createHash } from 'node:crypto';
import { ceilingLog, requestIdFor, textAsksEnabled } from './bloomwinnow.js';
import { askTextAndWait } from './inference/router.js';
import { logger } from 'firebase-functions';
import { Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  DEFAULT_REPORT_LANGUAGE,
  languageName,
  needsTranslation,
  primaryLanguage,
  type TranslatedField,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Titles and descriptions in the reader's language.
 *
 * Separate from the transcript translator in the worker, and deliberately so: that one
 * translates thousands of timestamped segments and has to keep them aligned, this one
 * translates two short strings and has to be cheap enough to be unremarkable. Sharing an
 * implementation would drag the alignment machinery into a path that translates a sentence.
 *
 * Everything here is cached on the video document. A title is a dozen tokens, but a report
 * re-renders every time its transcript improves, and paying for the same sentence on every
 * render is how a fraction of a cent turns into a habit.
 */

const MODEL = 'gemini-3.8-flash';

/** Long enough for any title and for a Facebook post body, short enough to stay a cheap call. */
const MAX_CHARACTERS = 4000;

const DETECT_INSTRUCTION =
  'Identify the language of the text. Reply with only its BCP-47 primary subtag, ' +
  'lowercase — for example en, zh, fr. If the text carries no language (a bare name, ' +
  'a number, an emoji), reply with und.';

const SYSTEM =
  'You translate short pieces of text from video metadata. Return only the translation, ' +
  'with no preamble, no quotation marks around it, and no notes. Preserve names, brands, ' +
  'handles, hashtags and URLs exactly as they appear. Keep the register and the line breaks ' +
  'of the original. If the text is already in the target language, return it unchanged.';

/**
 * How long these two calls may wait on the gateway.
 *
 * They run inside a run (`runArm.ts:304`), under a 540-second function, and four of them
 * happen in a row before the analysis starts. bloomwinnow's CLI programs may take minutes
 * each, so the budget here is deliberately small: a slow ask gives up and the caller renders
 * the original, which is what it already does for every other "no".
 */
const GATEWAY_DEADLINE_MS = 45_000;

/**
 * The whole metadata step's share of a run. Four calls at most, and it runs *after* the
 * analysis, so this can only delay the render — never the thing the run exists to produce.
 */
const METADATA_BUDGET_MS = 120_000;

/** A stable id for one piece of metadata work: the same text and target ask once. */
function idFor(kind: string, text: string, target?: string): string {
  const digest = createHash('sha256').update(text).digest('hex').slice(0, 32);
  return target ? requestIdFor(kind, digest, target) : requestIdFor(kind, digest);
}

export interface TextTranslation {
  text: string;
  model: string;
}

/**
 * Translate one string, or return null when there is nothing to do.
 *
 * Null covers every "no" — no text, no known source language, already the target language,
 * too long, or the call failed — because every one of them means the same thing to the
 * caller: render the original on its own.
 */
/**
 * What goes in a translation's `model` when bloomwinnow answered.
 *
 * Qualified rather than bare. A seat label is not a model id and can read exactly like one:
 * bloomwinnow's own check ask came back seated on Antigravity, labelled "Gemini 4 Neon".
 * Written unqualified, that is indistinguishable in Firestore — and in the report, which
 * carries this field through — from a real Gemini run, against work Google was never paid
 * for. The prefix is the point; the seat after it is whatever the gateway reported.
 */
export function gatewayModelLabel(seat: string | undefined): string {
  const trimmed = (seat ?? '').trim();
  return trimmed ? `bloomwinnow:${trimmed}` : 'bloomwinnow';
}

export async function translateText(
  apiKey: string,
  text: string | null | undefined,
  sourceLanguage: string | null | undefined,
  targetLanguage: string,
): Promise<TextTranslation | null> {
  const source = (text ?? '').trim();
  if (!source) return null;
  if (!needsTranslation(sourceLanguage, targetLanguage)) return null;
  if (source.length > MAX_CHARACTERS) {
    logger.info('text too long to translate', { characters: source.length });
    return null;
  }

  /**
   * Phase 16: the same ask through bloomwinnow when the switch is on.
   *
   * **There is no fallback to Gemini when the gateway says no.** §15.18 has no
   * `system_instruction`, so the instruction joins the prompt; and a 503 means the owner's
   * plans are out, which is not a reason to start paying Google directly. bloomwinnow
   * refuses to fall from a subscription to a paid call silently, and so does this. Every
   * "no" here is the existing `null`, and the caller renders the original.
   */
  if (await textAsksEnabled()) {
    try {
      const answer = await askTextAndWait(
        {
          prompt: `${SYSTEM}\n\nTranslate into ${languageName(targetLanguage)}:\n\n${source}`,
          requestId: idFor('tt', source, targetLanguage),
          urgency: 'interactive',
        },
        GATEWAY_DEADLINE_MS,
      );
      const out = (answer.answer ?? '').trim();
      if (!out) {
        logger.info('no translation from bloomwinnow', {
          held: Boolean(answer.held),
          unavailable: Boolean(answer.unavailable),
          pending: Boolean(answer.pending),
          ...ceilingLog(answer),
        });
        return null;
      }
      return { text: out, model: gatewayModelLabel(answer.model) };
    } catch (error) {
      logger.warn('bloomwinnow could not translate text', {
        message: String(error).slice(0, 300),
      });
      return null;
    }
  }

  try {
    const client = new GoogleGenAI({ apiKey });
    const response = await client.interactions.create({
      model: MODEL,
      system_instruction: SYSTEM,
      input: [
        {
          type: 'text',
          text: `Translate into ${languageName(targetLanguage)}:\n\n${source}`,
        },
      ],
    });
    const out = (response.output_text ?? '').trim();
    if (!out) return null;
    return { text: out, model: MODEL };
  } catch (error) {
    // A missing translation is a report in two languages. A thrown error here would be a
    // report that does not exist, which is much worse for the same money.
    logger.warn('could not translate text', { message: String(error).slice(0, 300) });
    return null;
  }
}

/**
 * Detect the language of a video's title and description, and translate them if needed.
 *
 * Writes what it learns onto the video document and returns it, so the caller can render
 * immediately without a second read. Idempotent: anything already cached for this language
 * is left alone and costs nothing.
 */
export async function ensureVideoTranslations(
  apiKey: string,
  videoId: string,
  video: VideoDoc<Timestamp>,
  targetLanguage: string = DEFAULT_REPORT_LANGUAGE,
  budgetMs: number = METADATA_BUDGET_MS,
): Promise<Partial<VideoDoc<Timestamp>>> {
  const key = primaryLanguage(targetLanguage);
  const update: Record<string, unknown> = {};
  /**
   * A budget across all four calls, not per call.
   *
   * On Gemini these take a second or two and the budget never binds. Through bloomwinnow they
   * may take minutes each, and this runs inside a 540-second function that has already spent
   * most of itself on the analysis — so the step gives up rather than leaving the run stuck at
   * `rendering` with nothing rendered. **Giving up is cheap**: every result here is cached on
   * the video document and a missing one simply fills in on the next render.
   */
  const until = Date.now() + budgetMs;
  const timeLeft = (): boolean => {
    if (Date.now() < until) return true;
    logger.info('metadata translation budget spent; the rest fills in on the next render', {
      videoId,
    });
    return false;
  };

  // The spoken language is not the metadata language — a Japanese channel may title in
  // English — so they are detected separately and both are cheap.
  const titleLanguage =
    video.titleLanguage ?? (timeLeft() ? await detectLanguage(apiKey, video.title) : null);
  if (titleLanguage && titleLanguage !== video.titleLanguage) {
    update.titleLanguage = titleLanguage;
  }
  const descriptionLanguage =
    video.descriptionLanguage ??
    (timeLeft() ? await detectLanguage(apiKey, video.description ?? '') : null);
  if (descriptionLanguage && descriptionLanguage !== video.descriptionLanguage) {
    update.descriptionLanguage = descriptionLanguage;
  }

  if (!video.titleTranslations?.[key] && timeLeft()) {
    const translated = await translateText(apiKey, video.title, titleLanguage, targetLanguage);
    if (translated) {
      update[`titleTranslations.${key}`] = field(translated);
    }
  }
  if (!video.descriptionTranslations?.[key] && timeLeft()) {
    const translated = await translateText(
      apiKey,
      video.description,
      descriptionLanguage,
      targetLanguage,
    );
    if (translated) {
      update[`descriptionTranslations.${key}`] = field(translated);
    }
  }

  if (Object.keys(update).length) {
    await db.collection(COLLECTIONS.videos).doc(videoId).update(update);
    logger.info('video translations updated', { videoId, fields: Object.keys(update) });
  }

  // Merged back into the caller's copy so it can render without re-reading.
  return merged(video, update, key);
}

function field(translation: TextTranslation): TranslatedField {
  return { text: translation.text, model: translation.model, translatedAt: Timestamp.now() };
}

function merged(
  video: VideoDoc<Timestamp>,
  update: Record<string, unknown>,
  key: string,
): Partial<VideoDoc<Timestamp>> {
  const out: Partial<VideoDoc<Timestamp>> = {};
  if (update.titleLanguage) out.titleLanguage = update.titleLanguage as string;
  if (update.descriptionLanguage) out.descriptionLanguage = update.descriptionLanguage as string;
  const title = update[`titleTranslations.${key}`] as TranslatedField | undefined;
  const description = update[`descriptionTranslations.${key}`] as TranslatedField | undefined;
  if (title) out.titleTranslations = { ...video.titleTranslations, [key]: title };
  if (description) {
    out.descriptionTranslations = { ...video.descriptionTranslations, [key]: description };
  }
  return out;
}

/**
 * What language a short string is in, as a BCP-47 primary subtag.
 *
 * Asked of the model rather than guessed from the script, because script is not language:
 * Chinese and Japanese share characters, and a Latin-script title could be any of thirty
 * languages. `und` — the ISO code for undetermined — is the honest answer for a title that
 * is a brand name and a number, and it means "leave it alone" downstream.
 */
async function detectLanguage(apiKey: string, text: string): Promise<string | null> {
  const source = (text ?? '').trim().slice(0, 1000);
  if (!source) return null;

  if (await textAsksEnabled()) {
    try {
      const answer = await askTextAndWait(
        {
          prompt: `${DETECT_INSTRUCTION}\n\nText:\n\n${source}`,
          requestId: idFor('dl', source),
          urgency: 'interactive',
        },
        GATEWAY_DEADLINE_MS,
      );
      if (answer.ceiling) logger.info('no language detection from bloomwinnow', ceilingLog(answer));
      const code = primaryLanguage((answer.answer ?? '').trim());
      if (!code || code === 'und') return null;
      return code;
    } catch (error) {
      logger.warn('bloomwinnow could not detect language', {
        message: String(error).slice(0, 200),
      });
      return null;
    }
  }

  try {
    const client = new GoogleGenAI({ apiKey });
    const response = await client.interactions.create({
      model: MODEL,
      system_instruction: DETECT_INSTRUCTION,
      input: [{ type: 'text', text: source }],
    });
    const code = primaryLanguage((response.output_text ?? '').trim());
    if (!code || code === 'und') return null;
    return code;
  } catch (error) {
    logger.warn('could not detect language', { message: String(error).slice(0, 200) });
    return null;
  }
}
