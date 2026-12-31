import { useEffect, useState } from 'react';
import {
  collectionGroup,
  doc,
  getCountFromServer,
  limit,
  onSnapshot,
  orderBy,
  query,
  where,
  type QuerySnapshot,
} from 'firebase/firestore';
import {
  COLLECTIONS,
  LIBRARY_RUNS,
  type ReportKind,
  reportDocId,
  type Engine,
  type JobDoc,
  type ReportDoc,
  type RunDoc,
  type VideoDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { useAuth } from './auth.js';
import { inOwnLibrary, shelf } from './library.js';

/**
 * Live reads. Everything the app displays is written by Cloud Functions and the worker, so
 * the client only ever subscribes — which is also what the security rules allow.
 */

export interface Loadable<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
}

const LOADING = { data: null, loading: true, error: null } as const;

export function useJobs(max = 50): Loadable<(JobDoc & { id: string })[]> {
  const { user } = useAuth();
  const [state, setState] = useState<Loadable<(JobDoc & { id: string })[]>>(LOADING);

  useEffect(() => {
    if (!db || !user) {
      // Resolve rather than returning into a permanent LOADING. Nothing reaches this today
      // because the auth gate renders first, but "spins forever" is a state with no exit and
      // no message, which is the worst thing a loading flag can do.
      setState({ data: null, loading: false, error: null });
      return;
    }
    const q = query(
      shelf(db, COLLECTIONS.jobs),
      where('ownerUid', '==', user.uid),
      orderBy('createdAt', 'desc'),
      limit(max),
    );
    return onSnapshot(
      q,
      (snapshot) => setState({ data: withIds<JobDoc>(snapshot), loading: false, error: null }),
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [user, max]);

  return state;
}

export function useJob(jobId: string | undefined): Loadable<JobDoc & { id: string }> {
  const [state, setState] = useState<Loadable<JobDoc & { id: string }>>(LOADING);

  useEffect(() => {
    if (!db || !jobId) return;
    return onSnapshot(
      doc(shelf(db, COLLECTIONS.jobs), jobId),
      (snapshot) =>
        setState({
          data: snapshot.exists() ? ({ id: snapshot.id, ...snapshot.data() } as JobDoc & { id: string }) : null,
          loading: false,
          error: null,
        }),
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [jobId]);

  return state;
}

export function useVideos(videoIds: string[] | undefined): Loadable<Record<string, VideoDoc>> {
  const [state, setState] = useState<Loadable<Record<string, VideoDoc>>>(LOADING);
  const key = (videoIds ?? []).join(',');

  useEffect(() => {
    if (!db || !videoIds?.length) {
      setState({ data: {}, loading: false, error: null });
      return;
    }
    // `in` takes 30 values; a job is capped well below that, but chunk anyway so a raised
    // cap does not silently drop videos from the monitor.
    const chunks = chunk(videoIds, 30);
    const accumulated: Record<string, VideoDoc> = {};
    const unsubscribes = chunks.map((ids) =>
      onSnapshot(
        query(shelf(db!, COLLECTIONS.videos), where('videoId', 'in', ids)),
        (snapshot) => {
          for (const document of snapshot.docs) {
            accumulated[document.id] = document.data() as VideoDoc;
          }
          setState({ data: { ...accumulated }, loading: false, error: null });
        },
        (error) => setState({ data: null, loading: false, error: error.message }),
      ),
    );
    return () => unsubscribes.forEach((fn) => fn());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  return state;
}

/**
 * The reports that currently exist for a set of videos.
 *
 * Live, and live is the point: it answers "what is there *now*", which after a deletion is a
 * different answer from a moment ago. Deriving it from run stages instead would say what was
 * once produced, and this project has spent a day on the difference between a record of
 * something happening and the thing still being there.
 *
 * Chunked at 30 like `useVideos`, for the same reason: `in` takes thirty values and a job
 * capped below that today is not a guarantee about a cap raised tomorrow. Removing the chunk
 * would drop reports silently, which on a delete button means offering to remove less than
 * was asked and reporting success.
 */
export function useReportsFor(
  videoIds: string[] | undefined,
): Loadable<(ReportDoc & { id: string })[]> {
  const [state, setState] = useState<Loadable<(ReportDoc & { id: string })[]>>(LOADING);
  const key = (videoIds ?? []).join(',');

  useEffect(() => {
    if (!db || !videoIds?.length) {
      setState({ data: [], loading: false, error: null });
      return;
    }
    const chunks = chunk(videoIds, 30);
    const perChunk = new Map<number, (ReportDoc & { id: string })[]>();
    const unsubscribes = chunks.map((ids, index) =>
      onSnapshot(
        query(shelf(db!, COLLECTIONS.reports), where('videoId', 'in', ids)),
        (snapshot) => {
          // Replaced per chunk rather than accumulated, because a deletion is a *removal*
          // from a snapshot and an accumulator has no way to express that — the row would
          // stay in the list, and the button would offer to delete it again.
          perChunk.set(index, withIds<ReportDoc>(snapshot));
          setState({ data: [...perChunk.values()].flat(), loading: false, error: null });
        },
        (error) => setState({ data: null, loading: false, error: error.message }),
      ),
    );
    return () => unsubscribes.forEach((fn) => fn());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  return state;
}

/** Every run belonging to one job, across all its videos. */
export function useJobRuns(jobId: string | undefined): Loadable<(RunDoc & { videoId: string })[]> {
  const [state, setState] = useState<Loadable<(RunDoc & { videoId: string })[]>>(LOADING);

  useEffect(() => {
    if (!db || !jobId) return;
    const q = query(
      // A visitor's runs are one flat collection that carries the video's id.
      inOwnLibrary() ? shelf(db, LIBRARY_RUNS) : collectionGroup(db, COLLECTIONS.runs),
      where('jobId', '==', jobId),
    );
    return onSnapshot(
      q,
      (snapshot) =>
        setState({
          data: snapshot.docs.map((d) => ({
            ...(d.data() as RunDoc),
            // runs live at videos/{videoId}/runs/{runId}; the parent is the video.
            videoId: inOwnLibrary() ? (d.get('videoId') as string) : (d.ref.parent.parent?.id ?? ''),
          })),
          loading: false,
          error: null,
        }),
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [jobId]);

  return state;
}

function withIds<T>(snapshot: QuerySnapshot): (T & { id: string })[] {
  return snapshot.docs.map((d) => ({ id: d.id, ...(d.data() as T) }));
}

function chunk<T>(values: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < values.length; i += size) out.push(values.slice(i, i + size));
  return out;
}

/**
 * How many reports the list loads at once.
 *
 * Raised from 200 because one free pass over a channel of a few hundred videos puts the
 * corpus past it immediately. It is still a ceiling, which is the point of `total` below:
 * a limit nobody can see is how a page shows less than exists and looks complete doing it.
 */
export const REPORT_PAGE_SIZE = 500;

export interface ReportList {
  reports: (ReportDoc & { id: string })[];
  /**
   * How many reports exist, which is not how many were loaded.
   *
   * Counted on the server rather than inferred from the array, because the array is capped.
   * The header used to read "N of N" over the loaded set — true about what it had, silent
   * about what it did not, and indistinguishable from a complete list. Same family as the
   * zip that emitted 47 files for 48 reports and reported success.
   */
  total: number | null;
}

/** Every report, newest first. Small enough to hold in memory and filter client-side. */
export function useReports(max = REPORT_PAGE_SIZE): Loadable<ReportList> {
  const [state, setState] = useState<Loadable<ReportList>>(LOADING);

  useEffect(() => {
    if (!db) return;
    const all = shelf(db, COLLECTIONS.reports);
    const q = query(all, orderBy('generatedAt', 'desc'), limit(max));

    // One aggregate read, not a second subscription: the true count changes rarely and
    // costs one document read rather than the collection.
    let total: number | null = null;
    void getCountFromServer(all)
      .then((snapshot) => {
        total = snapshot.data().count;
        setState((current) =>
          current.data ? { ...current, data: { ...current.data, total } } : current,
        );
      })
      .catch(() => {
        // A count that cannot be read is left null, and the page says "at least N" rather
        // than inventing a total. Not knowing is a state worth rendering.
      });

    return onSnapshot(
      q,
      (snapshot) => {
        const reports = withIds<ReportDoc>(snapshot);
        /**
         * When the subscription came back under the limit, it *is* the whole collection, and
         * it is live — so it outranks the aggregate, which was read once at mount and does
         * not change again.
         *
         * That used to be harmless because nothing removed reports. Delete makes it wrong in
         * the direction this page has already been burned by: after deleting two of five,
         * the count read "3 of 3 loaded, 5 in the archive" and invited somebody to go looking
         * for two reports that no longer exist. Overstating the archive is the same defect as
         * understating it, and it is worse here, because the missing rows are ones the reader
         * removed on purpose.
         */
        setState({
          data: { reports, total: reports.length < max ? reports.length : total },
          loading: false,
          error: null,
        });
      },
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [max]);

  return state;
}

/** One report document, by video and engine. */
export function useReport(
  videoId: string | undefined,
  /**
   * `ReportKind`, not `Engine`, because a free report is a report.
   *
   * This read `Engine` while doing `reports/{videoId}_{engine}` with whatever it was given,
   * and `ReportDetail` has always rendered free reports by passing `engine as Engine` — a
   * cast standing in for a type. The same narrowness was on `latestRunByEngine` until
   * 2026-10-09, where 116 of 120 videos held a `free` key the type said was impossible.
   */
  engine: ReportKind | undefined,
): Loadable<ReportDoc> {
  const [state, setState] = useState<Loadable<ReportDoc>>(LOADING);

  useEffect(() => {
    if (!db || !videoId || !engine) return;
    return onSnapshot(
      doc(shelf(db, COLLECTIONS.reports), reportDocId(videoId, engine)),
      (snapshot) =>
        setState({
          data: snapshot.exists() ? (snapshot.data() as ReportDoc) : null,
          loading: false,
          error: null,
        }),
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [videoId, engine]);

  return state;
}

/** Both engines' reports for one video, for the compare view. */
export function useReportPair(
  videoId: string | undefined,
): Loadable<Partial<Record<Engine, ReportDoc>>> {
  const [state, setState] = useState<Loadable<Partial<Record<Engine, ReportDoc>>>>(LOADING);

  useEffect(() => {
    if (!db || !videoId) return;
    const q = query(shelf(db!, COLLECTIONS.reports), where('videoId', '==', videoId));
    return onSnapshot(
      q,
      (snapshot) => {
        // Keyed by kind, not engine: a video can now have a free report alongside its
        // analysed ones, and dropping it here would make the compare view claim it does not
        // exist rather than that there is nothing to compare it against.
        const pair: Partial<Record<ReportKind, ReportDoc>> = {};
        for (const document of snapshot.docs) {
          const report = document.data() as ReportDoc;
          pair[report.engine] = report;
        }
        setState({ data: pair, loading: false, error: null });
      },
      (error) => setState({ data: null, loading: false, error: error.message }),
    );
  }, [videoId]);

  return state;
}
