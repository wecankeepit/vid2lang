import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { renderReport } from '../src/render/report.js';
import { costNote } from '../src/hearing.js';
import type { StoredAnalysisPart } from '../src/types/eyes.js';
import { sampleReport } from './fixtures.js';

/**
 * The two rows of the processing notes that name a price and a model.
 *
 * Both were wrong on the first free multi-window report, in the same render: "Estimated cost:
 * $0.425" on a run that cost nothing, and "Model: gemini-3.8-flash" — the paid arm's model —
 * three sections above a provenance block correctly naming antigravity. One report, two
 * models, and the wrong one in the row labelled "Model".
 *
 * Driven through `renderReport`, because a helper returning the right pair proves nothing
 * about what a reader sees.
 */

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

/** `estimateUsd`'s value for the fixture, as `onAnalysisReady` would pass it. */
const FALLBACK = 0.425;

function render(
  usage: { estimatedCostUsd?: number | null } | null | undefined,
  parts?: StoredAnalysisPart[],
): string {
  const base = sampleReport();
  return renderReport({
    ...base,
    processing_notes: [
      ...(parts && parts.length > 1
        ? [{ label: 'On subscriptions', value: `${parts.filter((p) => p.answeredFree).length} of ${parts.length} parts` }]
        : []),
      ...costNote(usage, FALLBACK),
    ],
    ...(parts ? { analysis_parts: parts } : {}),
  });
}

describe('the cost row comes from the run, not from a fresh estimate', () => {
  test('a free single-window run says $0 and names why', () => {
    const out = render({ estimatedCostUsd: 0 }, [part()]);
    assert.ok(out.includes('- Cost: $0 (subscriptions)'));
    assert.ok(!out.includes('0.425'), 'the paid-equivalent must not appear as a price');
    assert.ok(!out.includes('Estimated cost'));
  });

  test('a free multi-window run says $0 too, beside its parts count', () => {
    const out = render({ estimatedCostUsd: 0 }, [
      part(),
      part({ startSeconds: 3600, endSeconds: 5300 }),
    ]);
    assert.ok(out.includes('- Cost: $0 (subscriptions)'));
    assert.ok(out.includes('- On subscriptions: 2 of 2 parts'));
    assert.ok(!out.includes('0.425'));
  });

  test('a partly paid run says the real amount, with the parts count beside it', () => {
    const out = render({ estimatedCostUsd: 0.212 }, [
      part(),
      part({ startSeconds: 3600, endSeconds: 5300, answeredFree: false, whyPaid: 'content blocked', answeredBy: 'api' }),
    ]);
    assert.ok(out.includes('- Cost: $0.212'));
    assert.ok(out.includes('- On subscriptions: 1 of 2 parts'));
    assert.ok(!out.includes('(subscriptions)'), '$0.212 is not a free run');
  });

  test('a fully paid run says what it cost', () => {
    const out = render({ estimatedCostUsd: 0.44 }, [
      part({ modelSurface: null, answeredBy: 'api', answeredFree: false, whyPaid: 'videoSub off', model: 'gemini-3.8-flash' }),
    ]);
    assert.ok(out.includes('- Cost: $0.440'));
  });

  /**
   * Old runs carry no figure. They keep the estimate and keep calling it one — an estimate
   * labelled as an estimate was never the problem.
   */
  test('a run with no usage keeps the estimate, still labelled an estimate', () => {
    const out = render(undefined);
    assert.ok(out.includes('- Estimated cost: $0.425'));
    assert.ok(!out.includes('- Cost:'));
  });

  test('a usage object without the field is treated as absent, not as free', () => {
    assert.ok(render({}).includes('- Estimated cost: $0.425'));
  });
});

describe('the model row names what answered', () => {
  test('one model across every part is named', () => {
    const out = render({ estimatedCostUsd: 0 }, [
      part(),
      part({ startSeconds: 3600, endSeconds: 5300 }),
    ]);
    assert.ok(out.includes('- Model: gemini-4-neon-high'));
    assert.ok(!out.includes('- Model: gemini-3.8-flash'), "the paid arm's model must not appear");
  });

  test('parts answered by different models say so and point at the block', () => {
    const out = render({ estimatedCostUsd: 0.2 }, [
      part(),
      part({ startSeconds: 3600, endSeconds: 5300, model: 'gemini-3.8-flash', answeredBy: 'api' }),
    ]);
    assert.ok(out.includes('- Model: several (see How this report was made)'));
  });

  test('a part with no model recorded is named as such rather than dropped', () => {
    const out = render({ estimatedCostUsd: 0 }, [part({ model: null })]);
    assert.ok(out.includes('- Model: model not recorded'));
  });

  /** With no parts there is nothing better to go on, so the front matter stands. */
  test('a legacy run with no parts falls back to the front matter', () => {
    const out = render(undefined);
    assert.ok(/- Model: \S/.test(out));
    assert.ok(!out.includes('several (see How this report was made)'));
  });
});
