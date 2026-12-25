import { z } from 'zod';

/**
 * A timestamp as an engine returns it: `MM:SS` or `HH:MM:SS`. Engines are prompted for
 * `MM:SS`, but both arms occasionally emit the hour field on long videos, so accept both
 * and normalize on the way in.
 */
export const TimestampString = z
  .string()
  .regex(/^\d{1,3}:[0-5]\d(:[0-5]\d)?$/, 'expected MM:SS or HH:MM:SS');

export type TimestampString = z.infer<typeof TimestampString>;

/** `MM:SS` / `HH:MM:SS` -> seconds. Throws on anything the regex above would reject. */
export function parseTimestamp(value: string): number {
  const parts = value.split(':');
  if (parts.length < 2 || parts.length > 3) {
    throw new Error(`unparseable timestamp: ${value}`);
  }
  const nums = parts.map((p) => {
    const n = Number(p);
    if (!Number.isInteger(n) || n < 0) throw new Error(`unparseable timestamp: ${value}`);
    return n;
  }) as number[];
  return nums.length === 3
    ? nums[0]! * 3600 + nums[1]! * 60 + nums[2]!
    : nums[0]! * 60 + nums[1]!;
}

/** Seconds -> `HH:MM:SS`, the form the rendered report always uses. */
export function formatTimestamp(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(h)}:${pad(m)}:${pad(s)}`;
}

/**
 * Re-base a chunk-relative timestamp to absolute. Videos past an engine's length limit are
 * analyzed in pieces (ffmpeg cuts for Arm B, start/end offsets for Arm A); every timestamp
 * an engine returns for chunk N is relative to that chunk's own start.
 */
export function rebase(seconds: number, chunkOffsetSeconds: number): number {
  return seconds + chunkOffsetSeconds;
}
