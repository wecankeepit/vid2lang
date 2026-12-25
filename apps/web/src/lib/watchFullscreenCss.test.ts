import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

/**
 * The fullscreen picture must be given a height, not left to work one out.
 *
 * the owner reported fullscreen on a Samsung tablet as a black screen with the subtitle band
 * and the controls floating at mid-height and no picture anywhere. The player was not
 * unmounted and the iframe was still in the document — measured, `sameIframeNode` was true
 * even while broken. Its *box* was 0x0.
 *
 * Everything inside `.watch-player` is `position: absolute`, so it contributes nothing to a
 * shrink-to-fit measurement. Given `width: auto` and no height from anywhere, the box
 * measured its own absent content, resolved to zero, and `aspect-ratio: 16 / 9` turned a zero
 * height into a zero width. `justify-content: center` on the fullscreen stage then centred
 * the band and controls in the black, which is exactly what the screenshot showed.
 *
 * **What this test can and cannot do.** It cannot lay anything out: there is no browser here,
 * so it cannot catch a 0x0 box directly. What it can do is assert that the rule still names a
 * source for the height, which is the property the fix turns on. The real verification is a
 * headless Chromium driven over CDP that enters true fullscreen and measures the box — that
 * found the bug and confirmed the fix at 800x544, 1024x768, 1280x800 and 1366x768, and it
 * fails the stylesheet as it was. This test is the cheap guard that runs everywhere and stops
 * a later refactor from quietly going back to shrink-to-fit.
 *
 * It reads the stylesheet as text on purpose. The alternative - trusting that nobody edits
 * these four declarations back - is what the bug was.
 */

const css = readFileSync(
  fileURLToPath(new URL('../styles.css', import.meta.url)),
  'utf8',
);

/**
 * The declarations inside a rule whose selector contains `needle`, with comments stripped.
 *
 * `must` picks between rules that share a selector. A plain first-match lookup is wrong here
 * and was wrong when written: `.watch-band` is declared three times — the base rule and once
 * inside each media query — and the media-query copies come first in the file, so the first
 * match is reliably the wrong one. The test that asserts `safe center` failed against a rule
 * that was never supposed to carry it.
 */
function ruleBody(needle: string, must?: RegExp): string {
  const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const bodies: string[] = [];
  let from = 0;
  for (;;) {
    const start = withoutComments.indexOf(needle, from);
    if (start === -1) break;
    const open = withoutComments.indexOf('{', start);
    const close = withoutComments.indexOf('}', open);
    if (open === -1 || close === -1) break;
    bodies.push(withoutComments.slice(open + 1, close));
    from = close;
  }
  assert.notEqual(bodies.length, 0, `no rule matching ${needle} in styles.css`);
  if (!must) {
    assert.equal(
      bodies.length,
      1,
      `${bodies.length} rules match ${needle}; pass \`must\` to say which one is meant`,
    );
    return bodies[0]!;
  }
  const matching = bodies.filter((body) => must.test(body));
  assert.equal(
    matching.length,
    1,
    `expected exactly one ${needle} rule declaring ${must}, found ${matching.length}`,
  );
  return matching[0]!;
}

describe('the fullscreen picture is given a height', () => {
  /**
   * Discriminated on `aspect-ratio` because the selector is also a prefix of the rule for
   * `.watch-stage:fullscreen .watch-player > div`, which carries only `position: absolute`.
   */
  const player = () => ruleBody('.watch-stage:fullscreen .watch-player', /aspect-ratio:/);

  test('it grows into the room the band and controls leave', () => {
    assert.match(
      player(),
      /flex:\s*1\s+1\s+auto/,
      'the fullscreen player must grow to fill the stage; without a flex-grow its height has ' +
        'no source and aspect-ratio derives a zero width from it',
    );
  });

  test('and it can shrink, which is what lets the ratio be honoured', () => {
    assert.match(
      player(),
      /min-height:\s*0\b/,
      'a flex item will not shrink below its min-content height without min-height: 0',
    );
  });

  test('the band yields to the picture rather than crowding it out', () => {
    const band = ruleBody('.watch-stage:fullscreen .watch-band', /flex:/);
    assert.match(band, /min-height:\s*0\b/, 'the fullscreen band must be able to shrink');
    assert.match(
      band,
      /overflow-y:\s*auto/,
      'a long cue must scroll inside the band rather than take the picture’s height',
    );
  });

  test('the ratio is still declared, so the picture is never stretched', () => {
    assert.match(player(), /aspect-ratio:\s*16\s*\/\s*9/);
  });
});

/**
 * The band centres its text only while the text fits.
 *
 * Separate bug, same page, found while capping the band: plain `justify-content: center` puts
 * the start of an overflowing cue above the scroll origin, where no scroll can reach it —
 * 113px of the first sentence gone with `scrollTop` still reporting 0. `safe` falls back to
 * `start` exactly when the content overflows. A minifier that drops the keyword reinstates
 * the bug silently, so this is checked against the source and, at deploy time, against the
 * built file.
 */
describe('the band keeps the start of a long cue reachable', () => {
  test('it centres safely', () => {
    assert.match(
      ruleBody('.watch-band {', /justify-content:/),
      /justify-content:\s*safe\s+center/,
      'plain `center` hides the start of an overflowing cue above the scroll origin',
    );
  });
});
