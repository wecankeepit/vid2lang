import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport } from '../src/render/report.js';
import { RETIRED_ENGINES, retiredEngineReason } from '../src/types/report.js';
import { sampleReport } from './fixtures.js';

/**
 * Twelve Labs is retired, and its worker code is gone — but its reports still have to render.
 *
 * Four reports remain in the bucket across three videos, and eighteen run documents point at
 * them. Retiring the engine stopped new work; it did not take the old reports away, and the
 * compare view still puts one beside a Gemini report, which is what makes the September
 * calibration worth anything.
 *
 * The shape here is taken from a real stored run, `vY3Y6m16J-I` /
 * `CKwzLhRu8DfP4uXj8cgw.json`: engine `twelvelabs`, model `twelvelabs/pegasus-1.5`,
 * `arm_variant: 'file'`, one chunk, no `analysis_parts`, and an analysis carrying exactly the
 * same seven keys a Gemini analysis carries. Its real `music_sound` text is used verbatim,
 * because the point of the test is that a retired engine's own words still come through.
 */
const TWELVELABS_MUSIC_SOUND =
  'Narrative-driven with ambient city sounds and interview audio; ' +
  'no specific music track mentioned.';

function twelvelabsReport() {
  const base = sampleReport();
  return sampleReport({
    front_matter: {
      ...base.front_matter,
      video_id: 'vY3Y6m16J-I',
      engine: 'twelvelabs',
      model: 'twelvelabs/pegasus-1.5',
      arm_variant: 'file',
      run_id: 'CKwzLhRu8DfP4uXj8cgw',
    },
    analysis: {
      ...base.analysis!,
      style_production: {
        ...base.analysis!.style_production,
        music_sound: TWELVELABS_MUSIC_SOUND,
      },
    },
  });
}

describe('a retired engine stays readable after its worker code is removed', () => {
  test('the report renders with every section', () => {
    const md = renderReport(twelvelabsReport());
    for (const heading of [
      '## Summary',
      '## Topics & keywords',
      '## Visual description',
      '## Style & production',
      '## Chapters',
      '## Transcript',
      '## Processing notes',
    ]) {
      assert.ok(md.includes(heading), `missing ${heading}`);
    }
  });

  test('the engine and its model are named, not silently relabelled', () => {
    const md = renderReport(twelvelabsReport());
    assert.ok(md.includes('twelvelabs/pegasus-1.5'), 'the model that answered must be named');
  });

  /**
   * The guard that replaces an unheard sound claim must not fire here. A Twelve Labs run has
   * no `analysis_parts`, so it takes the legacy branch and renders as given — which is correct,
   * because the engine was handed the video file with its audio and was paid for it. If a
   * future change makes the no-parts branch suppress instead, this is the test that says so.
   */
  test("the engine's own sound claim survives the sound guard", () => {
    const md = renderReport(twelvelabsReport());
    assert.ok(
      md.includes(TWELVELABS_MUSIC_SOUND),
      'a paid file-arm run with no parts must render its sound claim as given',
    );
    assert.ok(!md.includes('made without its sound'), 'must not be replaced');
    assert.ok(!md.includes('has not been checked'), 'must not be cautioned');
  });

  test('new Twelve Labs work is still refused, which is what retirement means', () => {
    assert.ok('twelvelabs' in RETIRED_ENGINES);
    assert.equal(
      retiredEngineReason('twelvelabs'),
      'Twelve Labs is retired and no longer runs new analyses.',
    );
    assert.equal(retiredEngineReason('gemini'), null);
  });
});
