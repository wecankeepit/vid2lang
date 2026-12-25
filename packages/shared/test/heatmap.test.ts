import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { heatmapIsInformative, heatmapPeaks, sparkline, type Heatmap } from '../src/index.js';

/**
 * YouTube's most-replayed graph, and the two ways it lies if you let it.
 *
 * It is normalised within the video, so the peak is always exactly 1.0 — measured against a
 * 19-second video and an 1,120-second one, both returning 100 buckets with a maximum of 1.
 * That means a flat video and a video with one famous moment produce graphs with the same
 * maximum, and anything that rescales or compares across videos is confidently wrong.
 */

/** `count` buckets over `duration` seconds, with `peaks` forced to 1 and the rest at `floor`. */
function graph(count: number, duration: number, peaks: number[], floor = 0.3): Heatmap {
  const width = duration / count;
  return Array.from({ length: count }, (_, index) => ({
    startSeconds: index * width,
    endSeconds: (index + 1) * width,
    value: peaks.includes(index) ? 1 : floor,
  }));
}

describe('peaks', () => {
  test('the highest moment is reported with its timestamps', () => {
    const peaks = heatmapPeaks(graph(100, 1000, [50]));
    assert.equal(peaks.length, 1);
    assert.equal(peaks[0]!.startSeconds, 500);
    assert.equal(peaks[0]!.value, 1);
  });

  test('adjacent buckets are one moment, not three findings', () => {
    // A replayed half-minute of a long video spans several buckets. Reported separately they
    // read as three discoveries at 8:20, 8:30 and 8:40, and they are one.
    const peaks = heatmapPeaks(graph(100, 1000, [50, 51, 52]));
    assert.equal(peaks.length, 1);
    assert.equal(peaks[0]!.startSeconds, 500);
    assert.equal(peaks[0]!.endSeconds, 530);
  });

  test('separate moments stay separate', () => {
    const peaks = heatmapPeaks(graph(100, 1000, [10, 60]));
    assert.equal(peaks.length, 2);
  });

  test('a run is ranked by its peak, not its average', () => {
    // Otherwise a long mild stretch outranks a short intense one, which is backwards: the
    // thing being looked for is the moment, and a moment is its high point.
    const heatmap = graph(100, 1000, [], 0.1);
    for (const i of [10, 11, 12, 13, 14]) heatmap[i]!.value = 0.65;
    heatmap[60]!.value = 1;
    const peaks = heatmapPeaks(heatmap);
    assert.equal(peaks[0]!.startSeconds, 600);
  });

  test('a flat graph has no peaks, because it has no moments', () => {
    // Every graph has a maximum, including one nobody replays anywhere in particular.
    // Reporting that maximum as "the most replayed moment" is inventing a finding out of
    // rounding noise.
    assert.deepEqual(heatmapPeaks(graph(100, 1000, [], 0.4)), []);
    assert.equal(heatmapIsInformative(graph(100, 1000, [], 0.4)), false);
  });

  test('no data at all is not a peak either', () => {
    assert.deepEqual(heatmapPeaks([]), []);
    assert.equal(heatmapIsInformative([]), false);
    assert.equal(heatmapIsInformative(undefined), false);
    assert.equal(heatmapIsInformative(null), false);
  });

  test('the peak inside a merged run is reported, not its first bucket', () => {
    /**
     * Found by rendering a real video rather than by reasoning. 3Blue1Brown's most-replayed
     * stretch merged into one run 8:24–11:45 wide, and linking to its start sent the reader
     * to a point that was merely above the floor while the actual peak was two minutes
     * later — with the quoted transcript line taken from the wrong place to match.
     */
    const heatmap = graph(100, 1000, [], 0.1);
    for (const i of [40, 41, 42, 43, 44]) heatmap[i]!.value = 0.7;
    heatmap[43]!.value = 1;
    const [peak] = heatmapPeaks(heatmap);
    assert.equal(peak!.startSeconds, 400, 'the run still starts where it starts');
    assert.equal(peak!.endSeconds, 450);
    assert.equal(peak!.peakSeconds, 430, 'the moment to jump to is the highest bucket');
  });

  test('a single-bucket peak has its peak at its start', () => {
    const [peak] = heatmapPeaks(graph(100, 1000, [50]));
    assert.equal(peak!.peakSeconds, peak!.startSeconds);
  });

  test('the limit is respected and the strongest survive it', () => {
    const peaks = heatmapPeaks(graph(100, 1000, [10, 30, 50, 70, 90]), 2);
    assert.equal(peaks.length, 2);
  });
});

describe('the sparkline', () => {
  test('is as wide as asked and no wider', () => {
    assert.equal([...sparkline(graph(100, 1000, [50]), 50)].length, 50);
    assert.equal([...sparkline(graph(100, 1000, [50]), 20)].length, 20);
  });

  test('never claims more columns than there are buckets', () => {
    assert.equal([...sparkline(graph(8, 100, [4]), 50)].length, 8);
  });

  test('a spike survives downsampling', () => {
    // Averaging rather than sampling, because taking every fourth bucket would drop exactly
    // the narrow spikes that are the point — a replayed moment is one or two buckets wide.
    const line = sparkline(graph(100, 1000, [50]), 25);
    assert.ok(line.includes('▃') || line.includes('▄'), `spike vanished: ${line}`);
  });

  test('a flat graph draws flat rather than dramatic', () => {
    // The data is already normalised so the peak is 1. Rescaling against the maximum found
    // would turn a video nobody replays into a graph of its own rounding noise.
    const line = sparkline(graph(100, 1000, [], 0.3), 20);
    assert.equal(new Set(line).size, 1, `should be one level: ${line}`);
  });

  test('no data draws nothing rather than an empty box', () => {
    assert.equal(sparkline([]), '');
  });

  test('the busiest column is the fullest block', () => {
    const line = sparkline(graph(4, 40, [3]), 4);
    assert.equal(line[3], '█');
  });
});
