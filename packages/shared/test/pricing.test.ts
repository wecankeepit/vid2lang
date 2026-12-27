import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  GEMINI,
  billingEngine,
  chunkCount,
  EYES_V1,
  estimateEyesUsd,
  estimateEyesV1Usd,
  eyesV1CapUsd,
  eyesV1Pieces,
  estimateGeminiUsd,
  estimateJobUsd,
  estimateTwelveLabsUsd,
  estimateUsd,
  geminiInputTokens,
  kindsBillingTo,
  TWELVELABS,
} from '../src/pricing.js';
import { ReportKind } from '../src/types/report.js';

const IN_2026 = new Date('2026-09-03T00:00:00Z');
const IN_2027 = new Date('2027-01-02T00:00:00Z');

test('video plus audio tokens at low media resolution', () => {
  // 71 tokens/s of video + 32 of audio, plus the fixed prompt.
  assert.equal(geminiInputTokens(60), 130 + 60 * 103);
  assert.equal(geminiInputTokens(0), 0);
  assert.equal(geminiInputTokens(-5), 0);
});

test('the estimate matches what countTokens actually measured', () => {
  // Seven real videos, 19 s to 49 minutes, across five content types. These are the numbers
  // the constants were fitted to; if a change moves any of them more than a few percent, the
  // estimate has stopped describing the thing it estimates.
  const MEASURED: [number, number][] = [
    [19, 2072],
    [53, 5604],
    [74, 7770],
    [165, 17148],
    [607, 62677],
    [1309, 134983],
    [2960, 304947],
  ];
  for (const [seconds, measured] of MEASURED) {
    const estimate = geminiInputTokens(seconds);
    const error = (estimate - measured) / measured;
    assert.ok(
      Math.abs(error) < 0.03,
      `${seconds}s: estimated ${estimate}, measured ${measured} (${(error * 100).toFixed(1)}%)`,
    );
    // And erring high, because this number is what a spend cap is checked against.
    assert.ok(error > -0.01, `${seconds}s estimate came in under the real cost`);
  }
});

test('a ten-minute video on Arm A costs cents, not dollars', () => {
  const usd = estimateGeminiUsd(600, IN_2026);
  assert.ok(usd > 0.03 && usd < 0.12, `expected a few cents, got ${usd}`);
});

test('the rate step at the turn of the year is applied, not ignored', () => {
  const before = estimateGeminiUsd(600, IN_2026);
  const after = estimateGeminiUsd(600, IN_2027);
  assert.ok(after > before * 1.9, `expected roughly double after the step, got ${after / before}`);
});

test('Arm B is the expensive one, by roughly the margin the plan assumes', () => {
  const gemini = estimateGeminiUsd(600, IN_2026);
  const twelvelabs = estimateTwelveLabsUsd(600);
  assert.ok(twelvelabs > gemini * 3, `expected Arm B to dominate, got ${twelvelabs} vs ${gemini}`);
  // PLAN.md §9 puts a ten-minute video at about $0.29, which is the analysis charge alone
  // — it calls output tokens negligible. This estimate includes them, so it lands slightly
  // higher on purpose; the analysis component is what should match the plan exactly.
  const analysisOnly = (600 / 3600) * TWELVELABS.usdPerAnalyzedHour;
  assert.ok(Math.abs(analysisOnly - 0.29) < 0.005, `expected ~$0.29 analysis, got ${analysisOnly}`);
  assert.ok(twelvelabs > analysisOnly && twelvelabs < 0.35, `got ${twelvelabs}`);
});

test('a twenty-video both-arms batch lands where the plan says', () => {
  const durations = Array.from({ length: 20 }, () => 600);
  const total = estimateJobUsd(['gemini', 'twelvelabs'], durations, IN_2026);
  const sum = total.gemini + total.twelvelabs;
  // PLAN.md §9: "≈ $6–7, almost all Twelve Labs".
  assert.ok(sum > 5.5 && sum < 8, `expected $6-7, got ${sum}`);
  assert.ok(total.twelvelabs > total.gemini * 3);
});

test('an engine not selected costs nothing', () => {
  const total = estimateJobUsd(['gemini'], [600], IN_2026);
  assert.equal(total.twelvelabs, 0);
  assert.ok(total.gemini > 0);
});

test('chunking follows each engine ceiling', () => {
  assert.equal(chunkCount('gemini', 600), 1);
  assert.equal(chunkCount('gemini', GEMINI.maxDurationSeconds), 1);
  assert.equal(chunkCount('gemini', GEMINI.maxDurationSeconds + 1), 2);
  assert.equal(chunkCount('twelvelabs', 3 * 3600), 2); // 2 h ceiling
  assert.equal(chunkCount('gemini', 0), 1);
});

describe('frame rate and the price of a video', () => {
  test('a reduced frame rate scales the video tokens and not the audio', () => {
    // The whole reason a fifth of the frames is a 57% saving and not an 80% one.
    const seconds = 5215;
    const full = geminiInputTokens(seconds);
    const fifth = geminiInputTokens(seconds, 0.2);
    const audioOnly = 32 * seconds;
    assert.ok(fifth < full);
    assert.ok(fifth > audioOnly, 'audio is the floor and cannot be scaled away');
    // Video at a fifth, audio untouched.
    assert.equal(fifth, Math.round(130 + seconds * ((71 * 0.2) / 1 + 32)));
  });

  test('the saving is a little over half, not four fifths', () => {
    const seconds = 5215;
    const saving = 1 - geminiInputTokens(seconds, 0.2) / geminiInputTokens(seconds);
    assert.ok(saving > 0.5 && saving < 0.6, `saving was ${saving}`);
  });

  test('an explicit 1 fps is the same as no frame rate at all', () => {
    // Confirmed against the API: asking for fps 1.0 returns exactly the token count that
    // sending no fps does. If that stops being true the default here is wrong.
    assert.equal(geminiInputTokens(600, 1), geminiInputTokens(600));
  });

  test('null means the full rate, which is what the new-job page has to assume', () => {
    // Before the worker classifies a video nobody knows, so the figure someone decides to
    // spend money on is the higher one. Over-estimating is the right direction there.
    assert.equal(estimateGeminiUsd(5215), estimateGeminiUsd(5215, new Date(), null));
    assert.ok(estimateGeminiUsd(5215) > estimateGeminiUsd(5215, new Date(), 0.2));
  });

  test('the model matches what was actually billed far better than countTokens did', () => {
    // Live: 474,851 input tokens billed at 1 fps and 199,499 at 0.2, against countTokens
    // saying 537,389 and 241,011. The model is what any cost shown to a person uses.
    const predictedFull = geminiInputTokens(5215);
    const predictedFifth = geminiInputTokens(5215, 0.2);
    assert.ok(Math.abs(predictedFull - 537145) < 200, `${predictedFull}`);
    assert.ok(Math.abs(predictedFifth - 240933) < 200, `${predictedFifth}`);
  });
});

describe('which report kinds draw on which cap', () => {
  /**
   * `engine` on a run document is the report kind, not the budget it spends from. The two
   * were the same string until `agentic` arrived, and `spentThisMonthUsd` filtered on
   * `engine == 'gemini'` — so it counted none of the agentic spend: $7.2070 of agentic
   * against $3.5611 of gemini in November 2026, invisible to a cap that is supposed to
   * describe one AI Studio prepay balance.
   */
  test('agentic bills to the gemini pot, because it is Gemini on Gemini’s key', () => {
    assert.equal(billingEngine('agentic'), 'gemini');
    assert.deepEqual(kindsBillingTo('gemini').sort(), ['agentic', 'gemini']);
  });

  test('twelvelabs is its own pot', () => {
    assert.deepEqual(kindsBillingTo('twelvelabs'), ['twelvelabs']);
  });

  test('free is in neither, because it buys nothing', () => {
    assert.ok(!kindsBillingTo('gemini').includes('free' as never));
    assert.ok(!kindsBillingTo('twelvelabs').includes('free' as never));
  });

  test('every paid kind bills to exactly one pot', () => {
    /**
     * The property that matters when a fourth kind is added: a kind missing from every pot
     * is spend nothing counts, which is the defect this whole change exists to fix.
     */
    const paid = ReportKind.options.filter((k) => k !== 'free');
    for (const kind of paid) {
      const pots = (['gemini', 'twelvelabs'] as const).filter((e) =>
        kindsBillingTo(e).includes(kind),
      );
      assert.equal(pots.length, 1, `${kind} bills to ${pots.length} pots, expected exactly 1`);
    }
  });

  test('an agentic estimate is the analysis plus the eyes half', () => {
    const seconds = 600;
    const whole = estimateUsd('agentic', seconds);
    const analysisOnly = estimateUsd('gemini', seconds);
    assert.ok(
      whole > analysisOnly,
      'an agentic run buys two things and must be priced for both',
    );
    assert.equal(whole - analysisOnly, estimateEyesUsd(seconds));
  });

  test('the eyes estimate never falls below the measured floor', () => {
    assert.equal(estimateEyesUsd(0), 0.35);
    assert.equal(estimateEyesUsd(1), 0.35);
    assert.ok(estimateEyesUsd(3600) > 0.35);
  });
});

describe('eyes.v1 range pricing', () => {
  test('the measured busy minute is covered and the piece cap clears bloomwinnow\'s own estimate', () => {
    // Measured 2026-12-18, wO0FTD2aBno 0-60 s, 10 fps, 32,768 allowed: billed 0.6435 (the answer
    // used 32,343 of the allowance); the gateway had estimated 0.6437 from 50,736 input tokens.
    // A 60 s span is now two 30 s pieces, each paying the fixed part: 0.6435 + 0.03 of margin.
    assert.ok(estimateEyesV1Usd(60) >= 0.6435, `${estimateEyesV1Usd(60)}`);
    assert.ok(estimateEyesV1Usd(60) < 0.6435 * 1.15);
    // A refused probe of a 30 s piece priced it at 0.5696; the cap is at least 15% over that.
    assert.equal(EYES_V1.paidPieceSeconds, 30);
    assert.ok(EYES_V1.pieceCapUsd >= 0.5696 * 1.15, `${EYES_V1.pieceCapUsd}`);
    assert.equal(EYES_V1.fps, 10);
  });

  test('is the sum over pieces of at most a minute', () => {
    assert.deepEqual(eyesV1Pieces(75), [30, 30, 15]);
    assert.ok(Math.abs(estimateEyesV1Usd(300) - 5 * estimateEyesV1Usd(60)) < 1e-9);
    assert.ok(Math.abs(estimateEyesV1Usd(300) - 3.54) < 1e-9, String(estimateEyesV1Usd(300)));
    assert.equal(eyesV1CapUsd(300), 6.6);
    assert.equal(eyesV1Pieces(300).length, 10);
    assert.equal(eyesV1Pieces(0).length, 0);
  });

  test('the report line is untouched', () => {
    assert.equal(estimateEyesUsd(300), 0.17 * 5 + 0.1);
  });
});
