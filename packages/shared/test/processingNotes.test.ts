import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { renderReport } from '../src/render/report.js';
import { costNote } from '../src/costNote.js';
import { sampleReport } from './fixtures.js';

/**
 * The row of the processing notes that names a price.
 *
 * Driven through `renderReport`, because a helper returning the right pair proves nothing
 * about what a reader sees.
 */

/** `estimateUsd`'s value for the fixture, as `onAnalysisReady` would pass it. */
const FALLBACK = 0.425;

function render(usage: { estimatedCostUsd?: number | null } | null | undefined): string {
  return renderReport({ ...sampleReport(), processing_notes: costNote(usage, FALLBACK) });
}

describe('the cost row comes from the run, not from a fresh estimate', () => {
  test('a run that cost nothing says $0', () => {
    const out = render({ estimatedCostUsd: 0 });
    assert.match(out, /^- Cost: \$0$/m);
    assert.ok(!out.includes('0.425'), 'the estimate must not appear as a price');
    assert.ok(!out.includes('Estimated cost'));
  });

  test('a run that cost something says how much', () => {
    assert.ok(render({ estimatedCostUsd: 0.44 }).includes('- Cost: $0.440'));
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
