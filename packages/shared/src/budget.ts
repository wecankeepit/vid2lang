import type { Engine } from './types/report.js';

/**
 * The monthly spend cap.
 *
 * Both arms bill by the minute or the token, and both are dispatched by machinery that will
 * happily keep going while nobody is watching — a twenty-video job, a scheduled retry, a
 * worker draining a queue overnight. The cap is what stops an accident from being an
 * expensive accident.
 *
 * Spend is derived from the run documents rather than kept in a counter. A counter drifts:
 * it misses runs that failed after billing, double-counts a redelivery, and has no way to be
 * checked. Summing what the runs themselves recorded is slower and always right.
 */

export const DEFAULT_MONTHLY_CAP_USD: Record<Engine, number> = {
  gemini: 10,
  twelvelabs: 10,
};

/** `2026-09`, the key a month's spend is reported under. */
export function monthKey(at: Date = new Date()): string {
  return `${at.getUTCFullYear()}-${String(at.getUTCMonth() + 1).padStart(2, '0')}`;
}

/** First instant of the UTC month containing `at`. */
export function monthStart(at: Date = new Date()): Date {
  return new Date(Date.UTC(at.getUTCFullYear(), at.getUTCMonth(), 1));
}

export interface BudgetVerdict {
  allowed: boolean;
  spentUsd: number;
  capUsd: number;
  /** What this run is expected to add. */
  wouldAddUsd: number;
  remainingUsd: number;
  reason: string | null;
}

/**
 * May this run proceed?
 *
 * The estimate is included in the comparison rather than only the spend so far: letting a run
 * start because the cap is not *yet* breached, and blowing through it on that one run, would
 * make the cap a suggestion. A cap of zero pauses everything, which is a legitimate way to
 * stop an engine without editing code.
 */
export function checkBudget(
  spentUsd: number,
  capUsd: number,
  wouldAddUsd: number,
): BudgetVerdict {
  const remainingUsd = Math.max(0, capUsd - spentUsd);
  const allowed = spentUsd + wouldAddUsd <= capUsd;

  return {
    allowed,
    spentUsd,
    capUsd,
    wouldAddUsd,
    remainingUsd,
    reason: allowed
      ? null
      : `$${spentUsd.toFixed(2)} spent of a $${capUsd.toFixed(2)} monthly cap, and this run ` +
        `is estimated at $${wouldAddUsd.toFixed(2)}. Raise the cap in settings or wait for ` +
        `the month to turn over.`,
  };
}

/** The cap for one engine, falling back to the default when settings say nothing usable. */
export function capFor(
  engine: Engine,
  caps: Partial<Record<Engine, number>> | undefined,
): number {
  const configured = caps?.[engine];
  return typeof configured === 'number' && Number.isFinite(configured) && configured >= 0
    ? configured
    : DEFAULT_MONTHLY_CAP_USD[engine];
}
