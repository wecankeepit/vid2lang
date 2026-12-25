import { z } from 'zod';

/**
 * YouTube's "most replayed" graph, as yt-dlp reports it.
 *
 * One hundred buckets spanning the video, each with a value between 0 and 1. Measured rather
 * than assumed: probed against a 19-second video and an 1,120-second one, and both came back
 * with exactly 100 buckets and a maximum of exactly 1.0.
 *
 * **That maximum is the thing to understand about this data.** The values are normalised
 * *within* the video, so the peak is 1.0 whether the video has a thousand views or ten
 * million. It says which moments of this video are replayed relative to its own average; it
 * says nothing about how much the video is replayed compared to any other. Anything that
 * compares these numbers across videos is comparing two different scales and will be
 * confidently wrong.
 *
 * Why it belongs in a report at all: for a free report it is one of the few things about
 * *reception* that can be had without a model. The analysis says what the video contains;
 * this says which thirty seconds of it people go back to, which is a different question and
 * not derivable from the other one.
 */
export const HeatmapBucket = z.object({
  startSeconds: z.number().min(0),
  endSeconds: z.number().min(0),
  /** Normalised within this video: the busiest bucket is always 1. */
  value: z.number().min(0).max(1),
});
export type HeatmapBucket = z.infer<typeof HeatmapBucket>;

export const Heatmap = z.array(HeatmapBucket);
export type Heatmap = z.infer<typeof Heatmap>;

/** The characters a sparkline is drawn with, lowest to highest. */
const BLOCKS = ['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█'] as const;

/**
 * The whole graph as one line of block characters.
 *
 * A Markdown report cannot draw a chart, and a hundred numbers in a table is not a shape
 * anybody reads. A sparkline is the shape, it survives copy-paste, and it renders in the PDF
 * because these are ordinary Unicode blocks rather than an image that would need a font we
 * do not ship.
 *
 * Downsampled by averaging rather than by sampling. Taking every fourth bucket would drop
 * exactly the narrow spikes that are the interesting part — a single replayed moment is one
 * or two buckets wide, and sampling would show it or not depending on where it happened to
 * land.
 */
export function sparkline(heatmap: Heatmap, width = 50): string {
  if (!heatmap.length) return '';
  const columns = Math.min(width, heatmap.length);
  const perColumn = heatmap.length / columns;

  const out: string[] = [];
  for (let column = 0; column < columns; column += 1) {
    const from = Math.floor(column * perColumn);
    const to = Math.max(from + 1, Math.floor((column + 1) * perColumn));
    const slice = heatmap.slice(from, to);
    const mean = slice.reduce((sum, bucket) => sum + bucket.value, 0) / slice.length;
    // Scaled against 1 rather than against the maximum found: the data is already normalised
    // so that the peak is 1, and rescaling it again would turn a flat video — one nobody
    // replays in particular — into a dramatic graph of its own rounding noise.
    const index = Math.min(BLOCKS.length - 1, Math.floor(mean * BLOCKS.length));
    out.push(BLOCKS[index]!);
  }
  return out.join('');
}

export interface HeatmapPeak {
  startSeconds: number;
  endSeconds: number;
  /**
   * Where the highest bucket in this run begins — the second to actually jump to.
   *
   * Not the same as `startSeconds`, and the difference matters more than it looks. Merging
   * adjacent buckets is what turns three rows at 6:12, 6:23 and 6:34 into one moment, but on
   * a video with a long replayed stretch it can produce a run three minutes wide. Linking to
   * the *start* of that run then sends the reader to a point that is merely above the floor,
   * and quoting the transcript there quotes the wrong sentence — which is how this was
   * caught: rendered against a real video, the top moment read 8:24–11:45 and the line
   * beside it came from 8:24 while the peak was two minutes later.
   */
  peakSeconds: number;
  value: number;
}

/**
 * The moments people go back to: the highest buckets, merged where they are adjacent.
 *
 * Merging is what makes this a list of *moments* rather than a list of buckets. A replayed
 * thirty seconds of a twenty-minute video spans two or three buckets, and reporting them
 * separately would produce three near-identical rows at 6:12, 6:23 and 6:34 — which reads as
 * three findings and is one.
 *
 * `minimum` exists because every video has a maximum, including a video nobody replays
 * anywhere in particular. Without a floor this would confidently report "the most replayed
 * moment" of a flat graph, which is noise given a heading. 0.6 of the peak is the default:
 * comfortably above the ~0.35 an unremarkable stretch sits at in the samples measured.
 */
export function heatmapPeaks(heatmap: Heatmap, limit = 3, minimum = 0.6): HeatmapPeak[] {
  if (!heatmap.length) return [];

  const strong = heatmap
    .map((bucket, index) => ({ bucket, index }))
    .filter(({ bucket }) => bucket.value >= minimum)
    .sort((a, b) => a.index - b.index);
  if (!strong.length) return [];

  const runs: { from: number; to: number }[] = [];
  for (const { index } of strong) {
    const last = runs[runs.length - 1];
    if (last && index === last.to + 1) last.to = index;
    else runs.push({ from: index, to: index });
  }

  return runs
    .map((run) => {
      const slice = heatmap.slice(run.from, run.to + 1);
      // The peak of the run, not its average: the run is defined by its high point, and
      // averaging would rank a long mild stretch above a short intense one.
      const highest = slice.reduce((best, bucket) =>
        bucket.value > best.value ? bucket : best,
      );
      return {
        startSeconds: slice[0]!.startSeconds,
        endSeconds: slice[slice.length - 1]!.endSeconds,
        peakSeconds: highest.startSeconds,
        value: highest.value,
      };
    })
    .sort((a, b) => b.value - a.value)
    .slice(0, limit);
}

/**
 * Whether this graph says anything worth printing.
 *
 * A video with no replayed moment in particular has a heatmap — a fairly flat one — and
 * printing "most replayed: 0:00" for it would be inventing a finding out of rounding. The
 * section is omitted entirely in that case, which is the same rule the rest of this renderer
 * follows: say nothing rather than say something empty.
 */
export function heatmapIsInformative(heatmap: Heatmap | null | undefined): boolean {
  return Boolean(heatmap?.length) && heatmapPeaks(heatmap!).length > 0;
}
