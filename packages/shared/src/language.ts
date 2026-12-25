/**
 * The reader's language, and deciding when something has to be translated into it.
 *
 * One place, because the same judgement is made at five surfaces — the analysis prompt, the
 * title, the source description, the transcript, and the backfill — and five copies of
 * "is this the same language" is five chances to disagree. `isEnglish` already existed for
 * the transcript and is now a special case of `sameLanguage`.
 */

/** The default, and what every report before this setting existed was written in. */
export const DEFAULT_REPORT_LANGUAGE = 'en';

/**
 * The primary subtag, lowercased: `zh-Hans` → `zh`, `en-orig` → `en`, `EN_GB` → `en`.
 *
 * Compared at the primary subtag because that is the granularity the sources agree on.
 * Whisper answers `en`; caption tracks answer `en-US`, `en-GB` and `en-orig`; Gemini answers
 * whatever it likes. Distinguishing `en-GB` from `en-US` would translate a video into the
 * language it is already in.
 */
export function primaryLanguage(tag: string | null | undefined): string {
  return (tag ?? '').trim().toLowerCase().replace(/_/g, '-').split('-')[0] ?? '';
}

/** A few codes that mean the same language under different names. */
const ALIASES: Record<string, string> = {
  eng: 'en',
  fra: 'fr',
  fre: 'fr',
  spa: 'es',
  deu: 'de',
  ger: 'de',
  zho: 'zh',
  chi: 'zh',
  cmn: 'zh',
  jpn: 'ja',
  por: 'pt',
  rus: 'ru',
};

function normalise(tag: string | null | undefined): string {
  const primary = primaryLanguage(tag);
  return ALIASES[primary] ?? primary;
}

/**
 * Whether two language tags name the same language.
 *
 * An unknown tag on either side is **not** the same as anything. That is deliberate and it
 * is the conservative direction here in only one sense: it means "translate", and translating
 * text that was already in the target language costs a fraction of a cent and produces a
 * near-identical string, while failing to translate leaves the reader with a report they
 * cannot read. The reverse default would hide the problem.
 */
export function sameLanguage(a: string | null | undefined, b: string | null | undefined): boolean {
  const left = normalise(a);
  const right = normalise(b);
  return left !== '' && right !== '' && left === right;
}

/** Whether text in `source` needs translating for a reader who asked for `target`. */
export function needsTranslation(
  source: string | null | undefined,
  target: string = DEFAULT_REPORT_LANGUAGE,
): boolean {
  // An unknown source language means no evidence, and translating on no evidence puts a
  // second set of words in the report for no reason. The transcript path has always refused
  // to guess here and the rest now agrees with it.
  if (!primaryLanguage(source)) return false;
  return !sameLanguage(source, target);
}

/**
 * A language's name in English, for headings and labels.
 *
 * `Intl.DisplayNames` knows every tag and is available in both runtimes this ships to, so
 * the list below is not a language table — it is only the fallback for an environment
 * without it, and for a tag it cannot name.
 */
export function languageName(tag: string, inLocale: string = 'en'): string {
  const primary = primaryLanguage(tag);
  if (!primary) return tag;
  try {
    const names = new Intl.DisplayNames([inLocale], { type: 'language' });
    return names.of(primary) ?? tag;
  } catch {
    return tag;
  }
}
