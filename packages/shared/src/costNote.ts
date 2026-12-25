/**
 * The "Cost" row of a report's processing notes.
 *
 * **Printed from the run's own `usage`, never from a fresh estimate.** `fallbackUsd` is for a
 * run that recorded no figure, and is labelled an estimate.
 */
export interface CostNote {
  label: string;
  value: string;
}

export function costNote(
  usage: { estimatedCostUsd?: number | null } | null | undefined,
  fallbackUsd: number,
): CostNote[] {
  const spent = usage?.estimatedCostUsd;
  if (spent === null || spent === undefined) {
    return [{ label: 'Estimated cost', value: `$${fallbackUsd.toFixed(3)}` }];
  }
  if (spent <= 0) return [{ label: 'Cost', value: '$0' }];
  return [{ label: 'Cost', value: `$${spent.toFixed(3)}` }];
}
