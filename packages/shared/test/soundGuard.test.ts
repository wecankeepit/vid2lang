import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { renderReport } from '../src/render/report.js';
import { SOUND_NOT_HEARD, SOUND_UNCHECKED, soundVerdict } from '../src/hearing.js';
import type { StoredAnalysisPart } from '../src/types/eyes.js';
import { sampleReport } from './fixtures.js';

/**
 * Whether a report prints a window's claim about sound, driven through `renderReport` rather
 * than through the helper, because the rule is only worth anything if it reaches the page.
 *
 * The claim under test: **a window that could not hear never has its music text printed.**
 * 241 of 302 production reports carry a non-speech sound claim, and the worst of them is an
 * invented absence — "no music or added sound effects" from a seat holding still images.
 */

const CLAIM = 'Upbeat electronic music throughout, with applause at the end.';

function part(fields: Partial<StoredAnalysisPart> = {}): StoredAnalysisPart {
  return {
    startSeconds: 0,
    endSeconds: 3600,
    way: 'file',
    fps: null,
    model: 'gemini-4-neon-high',
    modelSurface: 'antigravity',
    answeredBy: 'cli',
    answeredFree: true,
    whyPaid: null,
    seat: null,
    ...fields,
  } as StoredAnalysisPart;
}

function render(music: string, parts?: StoredAnalysisPart[]): string {
  const base = sampleReport();
  return renderReport({
    ...base,
    analysis: {
      ...base.analysis!,
      style_production: { ...base.analysis!.style_production, music_sound: music },
    },
    ...(parts ? { analysis_parts: parts } : {}),
  });
}

describe('a seat measured hearing the file is printed as given', () => {
  test('antigravity from the file keeps its text and takes no caution', () => {
    const out = render(CLAIM, [part()]);
    assert.ok(out.includes(CLAIM), 'the claim should survive');
    assert.ok(!out.includes(SOUND_UNCHECKED), 'no caution for a measured seat');
    assert.ok(!out.includes(SOUND_NOT_HEARD));
  });

  test('the paid route keeps its text', () => {
    const out = render(CLAIM, [
      part({ modelSurface: null, answeredBy: 'api', whyPaid: 'no seat took this window' }),
    ]);
    assert.ok(out.includes(CLAIM));
    assert.ok(!out.includes(SOUND_UNCHECKED));
  });

  test('a run with no parts at all is the paid URL arm, and keeps its text', () => {
    const out = render(CLAIM);
    assert.ok(out.includes(CLAIM));
    assert.ok(!out.includes(SOUND_NOT_HEARD));
  });
});

describe('a window made without its sound never has its claim printed', () => {
  test('frames, from a seat that is otherwise measured', () => {
    const out = render(CLAIM, [part({ way: 'frames', fps: 0.2 })]);
    assert.ok(!out.includes(CLAIM), 'a stills answer must not describe sound');
    assert.ok(out.includes(SOUND_NOT_HEARD));
  });

  /**
   * Frames are judged before the paid check on purpose: a contact sheet carries no audio
   * whoever paid for it, and reading `whyPaid` first would print a stills answer as fact.
   */
  test('frames that were PAID for are still silent', () => {
    const out = render(CLAIM, [
      part({ way: 'frames', fps: 0.2, answeredBy: 'api', whyPaid: 'content blocked' }),
    ]);
    assert.ok(!out.includes(CLAIM));
    assert.ok(out.includes(SOUND_NOT_HEARD));
  });

  test('chatgpt.com from the file: reads the video, does not hear it', () => {
    const out = render(CLAIM, [
      part({ modelSurface: 'chatgpt.com', model: 'Instant', answeredBy: 'web' }),
    ]);
    assert.ok(!out.includes(CLAIM));
    assert.ok(out.includes(SOUND_NOT_HEARD));
  });

  test('a surface nobody has measured is treated as not hearing', () => {
    const out = render(CLAIM, [part({ modelSurface: 'some.new.seat' })]);
    assert.ok(!out.includes(CLAIM));
  });
});

describe('a seat that publishes hearing but is unmeasured is cautioned, not silenced', () => {
  test('gemini.google.com from the file keeps its text and gains a caution', () => {
    const out = render(CLAIM, [part({ modelSurface: 'gemini.google.com', answeredBy: 'web' })]);
    assert.ok(out.includes(CLAIM), 'published hearing is not nothing');
    assert.ok(out.includes(SOUND_UNCHECKED));
    assert.ok(!out.includes(SOUND_NOT_HEARD));
  });
});

describe('a long video is judged window by window', () => {
  const ranges: StoredAnalysisPart[] = [
    part({ startSeconds: 0, endSeconds: 3600 }),
    part({ startSeconds: 3600, endSeconds: 5300, way: 'frames', fps: 0.2 }),
  ];
  //: The shape `joinRanged` writes: one range-prefixed paragraph per window, in order.
  const merged =
    `**00:00:00–01:00:00.** ${CLAIM}\n\n` +
    '**01:00:00–01:28:20.** A quiet room tone under the speaker.';

  test('the window read from the file keeps its claim', () => {
    assert.ok(render(merged, ranges).includes(CLAIM));
  });

  test('the frames window loses its claim and says why', () => {
    const out = render(merged, ranges);
    assert.ok(!out.includes('A quiet room tone'), 'a frames window must not describe sound');
    assert.ok(out.includes(SOUND_NOT_HEARD));
  });

  test('the replacement keeps the window label, so the reader knows which stretch', () => {
    assert.ok(render(merged, ranges).includes(`**01:00:00–01:28:20.** ${SOUND_NOT_HEARD}`));
  });

  /**
   * Matching is by the range each paragraph carries, not by position: a window whose claim
   * came back empty produces no paragraph, and aligning by index would then put one window's
   * verdict on another window's text.
   */
  test('a window with no claim of its own does not shift the verdicts', () => {
    const oneParagraph = `**01:00:00–01:28:20.** A quiet room tone under the speaker.`;
    const out = render(oneParagraph, ranges);
    assert.ok(!out.includes('A quiet room tone'), 'the frames window is still the frames one');
  });

  test('a paragraph matching no window suppresses the row rather than guessing', () => {
    const out = render(`**09:99:99–10:00:00.** ${CLAIM}`, ranges);
    assert.ok(!out.includes(CLAIM));
  });
});

describe('a searched answer says so in its provenance line', () => {
  test('the note appears when the seat searched', () => {
    const out = render(CLAIM, [
      part({ seat: { searched: true, surface: 'chatgpt.com' } }),
      part({ startSeconds: 3600, endSeconds: 5300 }),
    ]);
    assert.ok(out.includes('and searched the web while answering'));
  });

  test('and not when it did not, nor when the seat is unrecorded', () => {
    const quiet = render(CLAIM, [
      part({ seat: { searched: false, surface: 'antigravity' } }),
      part({ startSeconds: 3600, endSeconds: 5300 }),
    ]);
    assert.ok(!quiet.includes('searched the web'));
    const absent = render(CLAIM, [
      part(),
      part({ startSeconds: 3600, endSeconds: 5300 }),
    ]);
    assert.ok(!absent.includes('searched the web'));
  });
});

describe('the verdict itself', () => {
  test('every shape maps to the rule the owner set', () => {
    assert.equal(soundVerdict({ way: 'file', modelSurface: 'antigravity' }), 'as-given');
    assert.equal(soundVerdict({ way: 'file', whyPaid: 'bought' }), 'as-given');
    assert.equal(soundVerdict({ way: 'file', answeredBy: 'api' }), 'as-given');
    assert.equal(soundVerdict({ way: 'frames', modelSurface: 'antigravity' }), 'silent');
    assert.equal(soundVerdict({ way: 'file', modelSurface: 'chatgpt.com' }), 'silent');
    assert.equal(
      soundVerdict({ way: 'file', modelSurface: 'gemini.google.com' }),
      'caution',
    );
  });
});

describe('a legacy run, written before per-part provenance existed', () => {
  /**
   * About 300 stored reports carry no `analysisParts` at all. On their next re-render the row
   * must survive: 240 came from the paid route, which hears, and suppressing it would delete a
   * claim that was never in doubt.
   */
  test('a paid run with no parts keeps its row', () => {
    const out = render(CLAIM);
    assert.ok(out.includes(CLAIM));
    assert.ok(!out.includes(SOUND_NOT_HEARD));
    assert.ok(!out.includes(SOUND_UNCHECKED));
  });

  /**
   * `mgM1`'s shape: antigravity answered it free, from the file, and it predates parts. The
   * old comment called this branch "the paid URL arm", which was false for exactly this run —
   * right only because antigravity is in the hearing table too.
   */
  test("mgM1's shape — a free antigravity run with no parts — keeps its row", () => {
    const base = sampleReport();
    const out = renderReport({
      ...base,
      analysis: {
        ...base.analysis!,
        style_production: {
          ...base.analysis!.style_production,
          music_sound:
            'No music or added sound effects; raw on-location camera sound over ambient zoo crowd chatter.',
        },
      },
    });
    assert.ok(out.includes('No music or added sound effects'));
    assert.ok(!out.includes(SOUND_NOT_HEARD));
  });

  /** An empty parts array is the same case as no parts, not a run with zero windows. */
  test('an empty parts array behaves as a legacy run', () => {
    assert.ok(render(CLAIM, []).includes(CLAIM));
  });
});

describe('the surface is matched on a normal form, not on whatever arrived', () => {
  /**
   * The gateway does not promise a spelling. The first live frames answer came back with
   * `surface: "Codex"`, capitalised, where every table entry is a lowercase host. Silencing an
   * unknown surface is safe, but it would silence a capitalised `antigravity` too — a seat the
   * table means to credit.
   */
  test('a capitalised known surface is still credited', () => {
    assert.equal(soundVerdict({ way: 'file', modelSurface: 'Antigravity' }), 'as-given');
  });

  test('surrounding whitespace does not hide a known surface', () => {
    assert.equal(soundVerdict({ way: 'file', modelSurface: ' antigravity ' }), 'as-given');
    assert.equal(
      soundVerdict({ way: 'file', modelSurface: 'Gemini.Google.com' }),
      'caution',
    );
  });

  test('an unknown surface stays silent whatever its spelling', () => {
    assert.equal(soundVerdict({ way: 'file', modelSurface: 'Codex' }), 'silent');
    assert.equal(soundVerdict({ way: 'file', modelSurface: 'CODEX' }), 'silent');
  });

  test('a capitalised known surface renders its row, through the renderer', () => {
    const out = render(CLAIM, [part({ modelSurface: 'Antigravity' })]);
    assert.ok(out.includes(CLAIM));
    assert.ok(!out.includes(SOUND_NOT_HEARD));
  });

  test("and Codex's real shape still loses its row, through the renderer", () => {
    const out = render(CLAIM, [part({ modelSurface: 'Codex', model: null })]);
    assert.ok(!out.includes(CLAIM));
    assert.ok(out.includes(SOUND_NOT_HEARD));
  });
});
