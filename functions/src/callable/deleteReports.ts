import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import {
  COLLECTIONS,
  reportDocId,
  type ReportDoc,
  type ReportKind,
  type TaskDoc,
} from '@vid2lang/shared';
import { requireAllowlisted } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { storageWriter } from '../lib/storage.js';

/**
 * Remove reports, and only reports.
 *
 * the owner asked for this looking at the deployed page, and the scope of the verb is the
 * whole design. **Delete removes the report document and its rendered `.md` and `.pdf`. It
 * keeps the analysis and it keeps the runs.** That is what makes deleting safe to do without
 * thinking: the expensive thing — what a model was paid to produce — survives, so getting a
 * report back is a re-render that costs nothing rather than a second invoice.
 *
 * **It does not touch Google Drive.** A copy in somebody's own Drive is theirs; it is filed
 * where they put it and may be linked from somewhere we cannot see. Supersession is the only
 * thing in this system allowed to remove a Drive file, it does so because it is replacing
 * that exact file with a better one, and even then it trashes rather than deletes. A person
 * tidying the reports list is not asking us into their Drive, so the confirmation says so
 * out loud rather than leaving them to find out either way.
 *
 * **A callable, not a rules change.** The browser cannot write `reports` and must not start:
 * granting the client delete on that collection to save one round trip would mean the
 * collection is client-writable, and the next thing that needs writing there is written from
 * the client too. Allowlisted and App Check enforced, like everything else that costs or
 * destroys.
 *
 * **No tombstone.** Whether a missing report was deleted or never rendered is answered from
 * the run, per pair, by `wasDeleted` — see `lib/report.ts`. A deleted-marker document would
 * be a second source of truth about existence, and two sources of truth about existence is
 * how a report comes back from the dead.
 */

export interface DeleteReportsRequest {
  /** The (video, kind) pairs to remove. One or many; the UI confirms the count either way. */
  reports: { videoId: string; engine: ReportKind }[];
}

export interface DeleteReportsResponse {
  /** Reports that were there and are now gone. */
  deleted: number;
  /** Reports that were already absent. Not an error: two tabs, one list. */
  alreadyGone: number;
  /** Rendered files removed from storage — `.md` and `.pdf`, current and `latest`. */
  filesRemoved: number;
  /** Queued `render_pdf` tasks cancelled, so nothing can write to what was just removed. */
  tasksCancelled: number;
  /** Left alone on purpose, and named so the caller can say so. */
  driveCopiesKept: number;
}

const MAX_PER_CALL = 100;

/**
 * The deletion itself, callable-independent.
 *
 * Extracted for the same reason `createJobForCaller` and `expandUrlForCaller` are: anything
 * else that needs to delete a report — the HTTPS API, a one-off run against production —
 * reaches exactly this rather than reimplementing it. A hand-written Firestore delete beside
 * it would skip the storage cleanup, leave the queued PDF task alive, and not mark the run,
 * and would do all three silently because each omission looks like nothing happening.
 */
export async function deleteReportsForCaller(
  uid: string,
  data: DeleteReportsRequest,
): Promise<DeleteReportsResponse> {
    const asked = data?.reports;
    if (!Array.isArray(asked) || !asked.length) {
      throw new HttpsError('invalid-argument', 'reports must be a non-empty array');
    }
    if (asked.length > MAX_PER_CALL) {
      throw new HttpsError(
        'invalid-argument',
        `That is ${asked.length} reports; the limit for one call is ${MAX_PER_CALL}.`,
      );
    }

    // Deduplicated before anything is read. The same pair twice would delete once and then
    // report the second as "already gone", which is true and useless — it reads as though
    // something was missing when nothing was.
    const pairs = new Map<string, { videoId: string; engine: ReportKind }>();
    for (const entry of asked) {
      const videoId = entry?.videoId?.trim();
      const engine = entry?.engine;
      if (!videoId || !engine) {
        throw new HttpsError('invalid-argument', 'each report needs a videoId and an engine');
      }
      pairs.set(reportDocId(videoId, engine), { videoId, engine });
    }

    const writer = storageWriter();
    const response: DeleteReportsResponse = {
      deleted: 0,
      alreadyGone: 0,
      filesRemoved: 0,
      tasksCancelled: 0,
      driveCopiesKept: 0,
    };

    for (const [docId, { videoId, engine }] of pairs) {
      const ref = db.collection(COLLECTIONS.reports).doc(docId);
      const snapshot = await ref.get();
      if (!snapshot.exists) {
        response.alreadyGone += 1;
        continue;
      }
      const report = snapshot.data() as ReportDoc<Timestamp>;

      /**
       * Tasks first, and this ordering is the bug that was already paid for once.
       *
       * A `render_pdf` task queued for this report, claimed after the document goes, used to
       * write its three PDF fields back with `merge: true` — which does not fail on a
       * missing document, it *creates* one. The report came back as a three-field fragment
       * with no title, no body and no run, and looked like a corrupt report rather than a
       * deleted one. The worker now checks existence first, but a check followed by a write
       * is a window, so the task is removed before the document rather than after.
       */
      response.tasksCancelled += await cancelPdfTasks(videoId, engine);

      // Then the rendered files. `deleteReport` ignores what is not there, because the PDF
      // twin may never have been made and a re-render racing this should not turn tidying
      // into an error.
      response.filesRemoved += await writer.deleteReport(
        report.storagePath,
        report.latestStoragePath,
        report.pdfPath,
        report.latestPdfPath,
      );

      if (report.driveFileId) response.driveCopiesKept += 1;

      await ref.delete();
      response.deleted += 1;

      /**
       * Mark the run, so nothing renders this report again on the reader's behalf.
       *
       * `onTranscriptReady` re-renders a report whenever better words arrive, which is right
       * for a report that exists and wrong for one somebody removed: a deletion is not
       * staleness, and having it reappear because a caption track improved is the system
       * overruling the person using it.
       *
       * On the run rather than in a tombstone document, because the run is already the
       * history of this pair and a separate record of what does not exist is a second source
       * of truth about existence. It supersedes itself: a later re-render creates a new run,
       * and the new run carries no mark.
       */
      await db
        .collection(COLLECTIONS.videos)
        .doc(videoId)
        .collection(COLLECTIONS.runs)
        .doc(report.runId)
        .set({ reportDeletedAt: Timestamp.now() }, { merge: true });

      /**
       * `latestRunByEngine` is deliberately left alone for an engine, and deliberately
       * removed for `free`, and the asymmetry is not an oversight.
       *
       * For a paid engine the pointer is how `createJob` finds the run whose stage says this
       * pair has already been analysed. Removing it would make the very next submission of
       * that video look like work never done — and pay a model again for an analysis still
       * sitting in the bucket. The pointer has never claimed a report exists; it names a run,
       * the run is still there, and that is exactly what it is for.
       *
       * For `free` the pointer is also an instruction: `onTranscriptReady` renders a free
       * report for every `free` key it finds. Left in place, the next transcript improvement
       * would quietly recreate the thing somebody just deleted. Nothing is protected by
       * keeping it — a free report costs nothing to make again — so it goes.
       */
      if (engine === 'free') {
        await db
          .collection(COLLECTIONS.videos)
          .doc(videoId)
          .set({ latestRunByEngine: { free: FieldValue.delete() } }, { merge: true });
      }

      logger.info('report deleted', { videoId, engine, uid, hadDriveCopy: Boolean(report.driveFileId) });
    }

    return response;
}

export const deleteReports = onCall<DeleteReportsRequest, Promise<DeleteReportsResponse>>(
  { ...CALLABLE_OPTIONS, timeoutSeconds: 120 },
  async (request) => {
    const uid = await requireAllowlisted(request);
    return deleteReportsForCaller(uid, request.data);
  },
);

/**
 * Remove any `render_pdf` task for this pair that has not finished.
 *
 * `done` and `failed` tasks are left: they are the queue's history, they cannot write
 * anything, and deleting them would erase the record of a PDF that failed to render for a
 * reason somebody might still want.
 *
 * A claimed task is removed too. The worker holding it will find the report gone and stop —
 * and if it is mid-write, the transaction on its side refuses to write to a document that no
 * longer exists. Two guards, because this is the one that has already gone wrong.
 */
async function cancelPdfTasks(videoId: string, engine: ReportKind): Promise<number> {
  const queued = await db
    .collection(COLLECTIONS.tasks)
    .where('type', '==', 'render_pdf')
    .where('videoId', '==', videoId)
    .where('status', 'in', ['pending', 'claimed', 'running'])
    .get();

  let removed = 0;
  for (const doc of queued.docs) {
    // Filtered here rather than in the query: `payload.engine` is not indexed and a video
    // has at most a handful of these. Filtering in code after a *bounded* read is fine; the
    // shape to avoid is filtering after a `limit`, which returns the filtered subset of the
    // first n rather than the first n matching.
    const task = doc.data() as TaskDoc<Timestamp>;
    if ((task.payload as { engine?: string })?.engine !== engine) continue;
    await doc.ref.delete();
    removed += 1;
  }
  return removed;
}
