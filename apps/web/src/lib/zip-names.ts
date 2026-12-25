/**
 * What a downloaded report is called.
 *
 * Its own module, with nothing imported from Firebase, for two reasons: naming is pure and
 * testable while fetching is neither, and `download.ts` reaches Cloud Storage at import time
 * through `firebase.ts`, which reads `import.meta.env` and therefore cannot be loaded by a
 * plain node test runner. Splitting it is what makes the rule below testable at all.
 */

import type { ReportDoc } from '@vid2lang/shared';

/**
 * Where every report in one download goes inside the zip.
 *
 * Decided for the whole set at once, and that is the point rather than a convenience. A
 * channel and a title do not identify a video: two uploads both called `upload_test` produce
 * one filename, and a zip keyed by filename silently keeps whichever was fetched last — 48
 * reports in, 47 files out, with nothing anywhere saying so. The worker's mirror had the same
 * bug and was rewriting the contested path on every single pass, so both are fixed with the
 * same rule and `mirror.resolve_paths` is its twin.
 *
 * When a name is contested every claimant takes the longer form, not just the losers:
 * awarding the short name to whichever came first would make it depend on the sort order of
 * the page, and would leave a file whose name implies it is the only report of that title.
 *
 * Exported so it can be tested without driving a download, which the browser will not let a
 * test observe.
 */
export function zipPaths(reports: ReportDoc[]): Map<string, { md: string; pdf: string }> {
  const claimants = new Map<string, number>();
  for (const report of reports) {
    const plain = baseName(report, false);
    claimants.set(plain, (claimants.get(plain) ?? 0) + 1);
  }

  const paths = new Map<string, { md: string; pdf: string }>();
  for (const report of reports) {
    const stem = baseName(report, (claimants.get(baseName(report, false)) ?? 0) > 1);
    const folder = safe(report.channel) || 'unknown';
    paths.set(report.videoId, { md: `${folder}/${stem}.md`, pdf: `${folder}/${stem}.pdf` });
  }
  return paths;
}

/**
 * `{title}.{engine}` — the reader's language, so a folder of reports is browsable by someone
 * who cannot read the original titles. The original is still in the front matter of every
 * file, so nothing is lost, and the worker's mirror uses the same rule.
 *
 * The twin shares the stem deliberately: `Talk.gemini.md` and `Talk.gemini.pdf` sort next to
 * each other in every file browser, which is what makes them legible as a pair.
 */
export function baseName(report: ReportDoc, disambiguate: boolean): string {
  const title = report.titleTranslated || report.title;
  const stem = safe(title) || report.videoId;
  // Not when the stem is already the id: `vid1.vid1.gemini.md` says nothing twice.
  const suffix = disambiguate && stem !== report.videoId ? `.${report.videoId}` : '';
  return `${stem}${suffix}.${report.engine}`;
}

/**
 * A filename every filesystem will accept. Trailing dots and spaces go too, not just
 * substituted characters: a title of "..." must not collapse into something that walks out
 * of the folder it was extracted into.
 */
export function safe(value: string): string {
  // Unicode-aware, so "Día 4" stays "Día 4" rather than becoming "D_a 4". The worker's
  // mirror uses the same rule; a person who downloads a channel and a person who greps
  // ~/vid2lang/reports should be looking at the same filenames.
  return value
    .split('')
    .map((character) => (/[\p{L}\p{N} ._-]/u.test(character) ? character : '_'))
    .join('')
    .replace(/\s+/g, ' ')
    .slice(0, 80)
    .replace(/^[ ._-]+|[ ._-]+$/g, '');
}
