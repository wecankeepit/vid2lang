import { zipSync, strToU8 } from 'fflate';
import { hasCurrentPdf, type ReportDoc } from '@vid2lang/shared';
import { readBytes, readReport } from './storage.js';
import { baseName, safe, zipPaths } from './zip-names.js';

/**
 * Getting reports out of the app.
 *
 * The reports are the durable output of this whole system, so they have to be trivially
 * removable from it — a corpus you can only read through one web app is a corpus with a
 * dependency. A `.md` file and a zip of `.md` files are the least locked-in shape available.
 */

/** Hand the browser a file. Revoked on the next tick; the click has already happened. */
export function save(filename: string, bytes: BlobPart, type: string): void {
  const url = URL.createObjectURL(new Blob([bytes], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

export async function downloadReport(report: ReportDoc): Promise<void> {
  const markdown = await readReport(report.storagePath);
  if (markdown === null) throw new Error(`Nothing stored at ${report.storagePath}.`);
  save(filenameFor(report), markdown, 'text/markdown;charset=utf-8');
}

/**
 * The PDF twin.
 *
 * Its own function rather than a flag on `downloadReport`, because the two differ in more
 * than a filename: one is text the app has usually already fetched to render the page, and
 * the other is a document the app never reads and only passes through.
 */
export async function downloadReportPdf(report: ReportDoc): Promise<void> {
  if (!report.pdfPath) throw new Error('This report has no PDF yet.');
  const bytes = await readBytes(report.pdfPath);
  if (bytes === null) throw new Error(`Nothing stored at ${report.pdfPath}.`);
  save(filenameFor(report, 'pdf'), bytes, 'application/pdf');
}

export interface ZipProgress {
  /** Counted in reports, not in files. A twin is one row of the list, however many objects. */
  done: number;
  total: number;
  failed: string[];
  /**
   * Reports whose Markdown is in the zip but whose PDF is not yet made.
   *
   * Separate from `failed` because it is a different fact about a different thing. A report
   * in `failed` could not be fetched and is missing from the archive; one in here is present
   * and complete as Markdown, and its twin simply has not been rendered yet. Folding the two
   * together would have a fresh job's reports show up as download errors.
   */
  missingPdf: string[];
}

/**
 * Zip a set of reports, each as its Markdown and its PDF twin.
 *
 * Fetched a few at a time rather than all at once: a channel's worth of reports is a few
 * hundred Storage requests, and firing them together is how you get throttled by the service
 * you are trying to read from. The batch is smaller than it was because each report is now
 * two objects — the number of requests in flight is what the limit is about, so halving the
 * batch keeps it where it was rather than doubling it.
 */
export async function downloadReports(
  reports: ReportDoc[],
  name: string,
  onProgress?: (progress: ZipProgress) => void,
): Promise<ZipProgress> {
  const files: Record<string, Uint8Array> = {};
  const failed: string[] = [];
  const missingPdf: string[] = [];
  const BATCH = 3;
  // Names are decided for the whole download before any of it is fetched, because whether a
  // report may use the plain name depends on what the others are called.
  const paths = zipPaths(reports);

  for (let index = 0; index < reports.length; index += BATCH) {
    const batch = reports.slice(index, index + BATCH);
    await Promise.all(
      batch.map(async (report) => {
        try {
          const markdown = await readReport(report.storagePath);
          if (markdown === null) failed.push(paths.get(report.videoId)!.md);
          else files[paths.get(report.videoId)!.md] = strToU8(markdown);
        } catch {
          failed.push(paths.get(report.videoId)!.md);
        }

        // The PDF is fetched only when the report says it has a current one. Asking for a
        // path derived from the Markdown's would be a 404 per report on every archive
        // written before this feature existed — slow, and indistinguishable in the UI from
        // a real fetch failure.
        if (!hasCurrentPdf(report)) {
          missingPdf.push(paths.get(report.videoId)!.pdf);
          return;
        }
        try {
          const bytes = await readBytes(report.pdfPath!);
          if (bytes === null) missingPdf.push(paths.get(report.videoId)!.pdf);
          else files[paths.get(report.videoId)!.pdf] = bytes;
        } catch {
          failed.push(paths.get(report.videoId)!.pdf);
        }
      }),
    );
    onProgress?.({
      done: Math.min(index + BATCH, reports.length),
      total: reports.length,
      failed,
      missingPdf,
    });
  }

  if (!Object.keys(files).length) {
    throw new Error('None of those reports could be fetched.');
  }

  save(`${safe(name)}.zip`, zipSync(files, { level: 6 }), 'application/zip');
  return { done: reports.length, total: reports.length, failed, missingPdf };
}

/** One report on its own, where there is nothing for it to contest a name with. */
function filenameFor(report: ReportDoc, extension: 'md' | 'pdf' = 'md'): string {
  return `${baseName(report, false)}.${extension}`;
}
