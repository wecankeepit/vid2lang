import type { ReportKind } from './types/report.js';

export const FREE_BATCH_CAP = 1000;
export const DEFAULT_BATCH_CAP = 20;
export const MAX_PAID_BATCH_CAP = 100;

export function isFreeOnly(kinds: readonly ReportKind[]): boolean {
  return kinds.length > 0 && kinds.every((kind) => kind === 'free');
}

/** Free jobs have their own cap; selecting any paid engine retains the account cap. */
export function jobBatchCap(kinds: readonly ReportKind[], configured?: number): number {
  if (isFreeOnly(kinds)) return FREE_BATCH_CAP;
  if (typeof configured !== 'number' || !Number.isFinite(configured) || configured < 1) {
    return DEFAULT_BATCH_CAP;
  }
  return Math.min(Math.floor(configured), MAX_PAID_BATCH_CAP);
}
