import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport } from '../src/render/report.js';
import { Report } from '../src/types/report.js';
import { sampleReport } from './fixtures.js';

/**
 * A report whose visual description stops before the video does, because the monthly cap ended
 * the walk through the windows.
 *
 * The two records below are not typed from imagination. They are what the worker's own ledger
 * wrote (`worker/src/vid2lang_worker/eyes_ledger.py`, `EyesLedger.partial_record`) when driven
 * through five 300-second windows and then refused the sixth, once with the cap read and once
 * with the month's spending unreadable. If the worker changes the shape, these are what to
 * regenerate -- a render test over a hand-made record proves only that the renderer agrees
 * with whoever wrote the test.
 */

const CAP_STOP = {
  reason: 'budget_cap',
  detail: '$24.25 spent of a $25.00 monthly cap, and the next window may be admitted at up to $1.90.',
  windowsDone: 5,
  windowsPlanned: 12,
  spentUsd: 24.25,
  capUsd: 25.0,
  wouldAddUsd: 1.9,
};

const UNREADABLE_STOP = {
  reason: 'budget_unreadable',
  detail: "Could not read this month's gemini spend, so the next window was not asked: 'FakeDb' object has no attribute 'collection'",
  windowsDone: 5,
  windowsPlanned: 12,
  spentUsd: 0.0,
  capUsd: 0.0,
  wouldAddUsd: 1.9,
};

/** Five 300 s windows of a one-hour video, as the run documents them. */
const WINDOWS = [0, 300, 600, 900, 1200].map((start) => ({
  start,
  end: start + 300,
  way: 'file',
  answeredBy: 'api',
  answeredFree: false,
  model: 'gemini-4-neon',
}));

function stoppedReport(partial: unknown, windows: unknown = WINDOWS) {
  const base = sampleReport();
  return sampleReport({
    front_matter: { ...base.front_matter, duration_seconds: 3600, engine: 'agentic' },
    eyes: {
      shots: [
        { start: 0, end: 600, visible: 'A stage.', on_screen_text: [] },
        { start: 1200, end: 1493, visible: 'A slide.', on_screen_text: [] },
      ],
    },
    eyes_made_from: windows as never,
    eyes_partial: partial as never,
  });
}

function notice(markdown: string): string {
  const start = markdown.indexOf('\n## Visual description stops early\n');
  assert.ok(start >= 0, 'no "stops early" section in the report');
  const next = markdown.indexOf('\n## ', start + 1);
  return next === -1 ? markdown.slice(start) : markdown.slice(start, next);
}

describe('a report whose visual description was cut short', () => {
  test('says where it stops and that the cap was reached', () => {
    const text = notice(renderReport(stoppedReport(CAP_STOP)));
    assert.match(
      text,
      /Visual description stops at 00:25:00 of 01:00:00: this month's spending cap was reached\./,
    );
  });

  test('a spend that could not be read gets its own sentence, not the cap one', () => {
    const text = notice(renderReport(stoppedReport(UNREADABLE_STOP)));
    assert.match(text, /Visual description stops at 00:25:00 of 01:00:00: /);
    assert.match(text, /could not be checked/);
    assert.doesNotMatch(text, /cap was reached/, 'it must not claim a cap it never read');
  });

  test('a reason this reader has not heard of still says where it stops, and claims nothing', () => {
    const text = notice(renderReport(stoppedReport({ ...CAP_STOP, reason: 'some_future_reason' })));
    assert.match(text, /Visual description stops at 00:25:00 of 01:00:00\./);
    assert.doesNotMatch(text, /cap|spending|checked/);
  });

  test('prints no money, and none of the worker\'s detail text', () => {
    const markdown = renderReport(stoppedReport(CAP_STOP));
    for (const leaked of ['24.25', '25.00', '1.90', 'monthly cap, and the next window']) {
      assert.ok(!markdown.includes(leaked), `the report leaked "${leaked}"`);
    }
  });

  test('is said before the transcript it explains, once', () => {
    const markdown = renderReport(stoppedReport(CAP_STOP));
    assert.equal(markdown.match(/^## Visual description stops early$/gm)?.length, 1);
    assert.ok(
      markdown.indexOf('## Visual description stops early') < markdown.indexOf('\n## Transcript\n'),
      'a reader should meet the stop before the entries that thin out',
    );
  });

  test('takes the stop point from where the last window ended, not where the last shot did', () => {
    // The last shot ends at 1493 s, the last window at 1500 s: the video was described to 25:00.
    assert.match(notice(renderReport(stoppedReport(CAP_STOP))), /00:25:00/);
    assert.doesNotMatch(notice(renderReport(stoppedReport(CAP_STOP))), /00:24:53/);
  });

  test('falls back to the last shot when the run recorded no windows', () => {
    assert.match(notice(renderReport(stoppedReport(CAP_STOP, []))), /stops at 00:24:53 of 01:00:00/);
  });

  test('never names a time past the end of the video', () => {
    const past = [{ ...WINDOWS[4]!, end: 99999 }];
    assert.match(notice(renderReport(stoppedReport(CAP_STOP, past))), /stops at 01:00:00 of 01:00:00/);
  });

  test('is carried by the Report schema, not stripped on the way through it', () => {
    const parsed = Report.parse(stoppedReport(CAP_STOP));
    assert.equal(parsed.eyes_partial?.reason, 'budget_cap');
    assert.equal(parsed.eyes_partial?.windowsDone, 5);
  });
});

describe('a report that was not cut short', () => {
  test('says nothing about it', () => {
    const markdown = renderReport(stoppedReport(undefined));
    assert.doesNotMatch(markdown, /Visual description stops/);
    assert.doesNotMatch(markdown, /stops early/);
  });

  test('the notice is purely additive: take it away and the same report is left', () => {
    //: Compared against the stopped report with its section cut out, because comparing the
    //: unstopped report with itself cannot fail. If anything else moved when the field was
    //: present -- a heading, a count, a line of the transcript -- this would differ.
    const stopped = renderReport(stoppedReport(CAP_STOP));
    const whole = renderReport(stoppedReport(undefined));
    const section = notice(stopped);
    assert.equal(stopped.replace(section, ''), whole);
  });

  test('a report with no eyes at all gets no notice even if the field is somehow present', () => {
    const report = sampleReport({ eyes_partial: CAP_STOP as never });
    assert.doesNotMatch(renderReport(report), /Visual description stops/);
  });
});
