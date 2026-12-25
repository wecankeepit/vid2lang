/** Display helpers shared across pages. */

export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

/** Longer spans read better in hours and minutes than in a clock. */
export function formatTotalDuration(seconds: number): string {
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

export function formatUsd(amount: number | null | undefined): string {
  // A Facebook job has no estimate at all until the worker has the file, so this is called
  // with undefined. It used to reach `.toFixed` and throw, taking the page down.
  if (amount == null || !Number.isFinite(amount)) return 'unknown';
  if (amount === 0) return '$0.00';
  // Below a cent, "$0.00" reads as free when it is not.
  if (amount < 0.01) return '<$0.01';
  return `$${amount.toFixed(2)}`;
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return '';
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? ''
    : date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}
