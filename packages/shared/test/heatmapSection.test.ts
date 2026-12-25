import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport, type Heatmap, type Report } from '../src/index.js';

/**
 * The "Most replayed" section, which is the free report's one statement about *reception*.
 *
 * Everything else a free report contains describes what the video is. This describes what
 * viewers did with it, and it is the only such thing obtainable without a model — which is
 * why it is worth the section and why it must not be printed when the data does not support
 * one.
 */

const base: Report = {
  front_matter: {
    video_id: 'v1',
    title: 'A talk',
    channel: 'Demo',
    channel_id: 'c1',
    published_at: '2026-01-01',
    duration_seconds: 1000,
    url: 'https://www.youtube.com/watch?v=v1',
    engine: 'free',
    model: '',
    arm_variant: 'url',
    transcript_source: 'youtube_manual',
    generated_at: '2026-01-01T00:00:00Z',
    run_id: 'r1',
    vid2lang_version: '0.1.0',
  },
  transcript: {
    source: 'youtube_manual',
    segments: [
      { start_seconds: 495, end_seconds: 505, text: 'And this is the part everyone quotes.' },
      { start_seconds: 800, end_seconds: 810, text: 'Something later.' },
    ],
  },
  processing_notes: [],
} as unknown as Report;

function graph(peaks: number[], floor = 0.3): Heatmap {
  return Array.from({ length: 100 }, (_, index) => ({
    startSeconds: index * 10,
    endSeconds: (index + 1) * 10,
    value: peaks.includes(index) ? 1 : floor,
  }));
}

describe('when there is a moment worth reporting', () => {
  const out = renderReport({ ...base, heatmap: graph([50]) });

  test('the section is there', () => {
    assert.match(out, /## Most replayed/);
  });

  test('the peak is timestamped and linked into the video', () => {
    assert.match(out, /08:20/);
    assert.match(out, /youtube\.com\/watch\?v=v1&t=500/);
  });

  test('the transcript line at that moment is beside it', () => {
    // The timestamps alone are three numbers. The pairing is the feature: what is being said
    // at the moment people go back to.
    assert.match(out, /And this is the part everyone quotes\./);
  });

  test('a wide run shows its span beside the peak', () => {
    // So a reader is not misled into thinking a three-minute plateau was one instant, while
    // still being sent to the instant worth jumping to.
    const heatmap = graph([], 0.1);
    for (let i = 40; i <= 50; i += 1) heatmap[i]!.value = 0.7;
    heatmap[45]!.value = 1;
    const out = renderReport({ ...base, heatmap });
    assert.match(out, /t=450s/, 'links to the peak, not the start of the run');
    assert.match(out, /\(within 00:06:40–00:08:30\)/, 'shows the span it sits in');
  });

  test('a narrow peak does not clutter itself with a span', () => {
    assert.doesNotMatch(renderReport({ ...base, heatmap: graph([50]) }), /within /);
  });

  test('the graph is drawn', () => {
    assert.match(out, /[▁▂▃▄▅▆▇█]/u);
  });

  test('it says the numbers do not compare across videos', () => {
    // The peak is always 100% because the data is normalised within the video. A reader
    // comparing 100% in two reports has been misled by us unless we say so here.
    assert.match(out, /not to any other video/);
  });
});

describe('when it would be inventing a finding', () => {
  test('a flat graph gets no section at all', () => {
    // Every graph has a maximum, including one nobody replays in particular.
    assert.doesNotMatch(renderReport({ ...base, heatmap: graph([], 0.4) }), /Most replayed/);
  });

  test('no heatmap gets no section', () => {
    assert.doesNotMatch(renderReport(base), /Most replayed/);
    assert.doesNotMatch(renderReport({ ...base, heatmap: null }), /Most replayed/);
    assert.doesNotMatch(renderReport({ ...base, heatmap: [] }), /Most replayed/);
  });
});

describe('the transcript line', () => {
  test('a peak with nothing said at it still renders, without an empty dash', () => {
    const out = renderReport({ ...base, heatmap: graph([90]) });
    assert.match(out, /## Most replayed/);
    assert.doesNotMatch(out, /\) — *$/m);
  });

  test('a segment overlapping the window counts, not only one starting inside it', () => {
    // A replayed moment usually begins mid-sentence: the line somebody went back for started
    // before the peak. Requiring containment returns nothing for exactly that case.
    const overlapping: Report = {
      ...base,
      transcript: {
        ...base.transcript,
        segments: [{ start_seconds: 480, end_seconds: 520, text: 'Straddles the peak.' }],
      },
      heatmap: graph([50]),
    } as Report;
    assert.match(renderReport(overlapping), /Straddles the peak\./);
  });
});
