import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  GEMINI_AUDIO_ONLY_INSTRUCTION,
  GEMINI_SYSTEM_INSTRUCTION,
  GEMINI_USER_PROMPT,
  TWELVELABS_PROMPT,
  outputLanguageInstruction,
  translationSystemInstruction,
} from '@vid2lang/shared';

/**
 * The panel's only real property: it cannot drift from what is actually sent.
 *
 * Everything else about it is presentation. This asserts the thing that would make it
 * harmful — a prompt retyped into the component, or mirrored into a JSON file for the UI,
 * which would go stale silently and be believed because the page says it is what gets sent.
 */

const here = dirname(fileURLToPath(import.meta.url));
const component = readFileSync(join(here, '..', 'components', 'PromptDisclosure.tsx'), 'utf8');

describe('the panel holds no copies', () => {
  test('no prompt text is written into the component', () => {
    // The regression guard. Someone pasting a prompt in "just to tweak the wording" passes
    // every other test in this file; this one reads the source.
    for (const fragment of [
      'Analyse this video and return JSON',
      'You translate transcript lines into',
      'Do not speculate about what is off-screen',
    ]) {
      assert.ok(!component.includes(fragment), `PromptDisclosure.tsx contains prompt text: ${fragment}`);
    }
  });

  test('every prompt shown is imported from the shared package', () => {
    for (const name of [
      'GEMINI_SYSTEM_INSTRUCTION',
      'GEMINI_USER_PROMPT',
      'GEMINI_AUDIO_ONLY_INSTRUCTION',
      'TWELVELABS_PROMPT',
      'outputLanguageInstruction',
      'translationSystemInstruction',
      'analysisJsonSchema',
    ]) {
      assert.match(component, new RegExp(`\\b${name}\\b`), `${name} is not rendered`);
    }
    assert.match(component, /from '@vid2lang\/shared'/);
  });
});

describe('what the constants actually are', () => {
  test('the Twelve Labs prompt contains the Gemini one verbatim', () => {
    // True by construction now, and it was true by coincidence: Arm B's prompt used to be a
    // separate Python string that happened to match this one byte for byte.
    assert.ok(TWELVELABS_PROMPT.includes(GEMINI_USER_PROMPT));
  });

  test('the language templates resolve, leaving no braces for a reader to decode', () => {
    // The panel answers "what will be sent", so a visible `{language}` would be a different
    // question with a worse answer.
    assert.ok(!outputLanguageInstruction('French').includes('{language}'));
    assert.ok(!translationSystemInstruction('French').includes('{language}'));
    assert.match(translationSystemInstruction('French'), /French/);
  });

  test('none of the prompts is empty', () => {
    // An empty constant would render as a heading with nothing under it, which reads as
    // "nothing is sent" — the most misleading thing this panel could say.
    for (const [name, text] of [
      ['system', GEMINI_SYSTEM_INSTRUCTION],
      ['user', GEMINI_USER_PROMPT],
      ['audioOnly', GEMINI_AUDIO_ONLY_INSTRUCTION],
      ['twelvelabs', TWELVELABS_PROMPT],
    ] as const) {
      assert.ok(text.trim().length > 100, `${name} is suspiciously short`);
    }
  });
});

describe('the free case tells the truth', () => {
  test('it does not claim that nothing is sent to a model', () => {
    /**
     * The brief asked for "no model is called; nothing is sent to one". That is false: every
     * job queues a transcript task, and that task sends the transcript to Gemini to be
     * translated when it is not already in the reader's language. A free job on a Spanish
     * video calls a model.
     *
     * This is the one place the panel must not be wrong, since its whole value is that
     * nothing reaching a model is absent from it.
     */
    assert.ok(!component.includes('nothing is sent to one'));
    assert.match(component, /No model writes this report/);
    assert.match(component, /if\s*\{'\s*'\}|translated/);
  });

  test('the translation section is rendered outside any engine condition', () => {
    // It must appear for a free-only selection too. If it ever moves inside the `gemini` or
    // `paid.length` branch, the free case goes back to being a false statement.
    const translation = component.indexOf('Transcript translation');
    const schema = component.indexOf('prompt-schema');
    assert.ok(translation > 0 && schema > translation, 'translation must precede the schema block');
    const before = component.slice(0, translation);
    const openGemini = (before.match(/\{gemini \? \(/g) ?? []).length;
    const closed = (before.match(/\) : null\}/g) ?? []).length;
    assert.ok(closed >= openGemini, 'the translation block sits inside an engine condition');
  });
});

describe('the page does not contradict the panel', () => {
  const page = readFileSync(join(here, '..', 'routes', 'NewJob.tsx'), 'utf8');

  test('the submit bar does not claim a free job is charged nothing', () => {
    /**
     * The panel says a free job can still send the transcript to Gemini for translation.
     * The submit bar six lines above it used to say "nothing is charged for a free report",
     * and the engine checkbox said "no cost". Two contradicting sentences on one screen,
     * with the true one in the smaller type.
     *
     * For an English video the old wording was right. For anything else it stated the whole
     * of the bill as zero — the Mandarin podcast in CALIBRATION cost $0.098 to translate.
     */
    assert.ok(!page.includes("'nothing is charged for a free report'"));
    assert.ok(!page.includes("'Free (no model, no cost)'"));
  });

  test('what it says instead names the thing that is charged', () => {
    assert.match(page, /non-English transcript is still translated, which is charged/);
  });
});
