import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  FREE_BATCH_CAP,
  isFreeOnly,
  chunkCount,
  estimateJobUsd,
  parseFacebookUrl,
  parseYouTubeUrl,
  isPaidKind,
  reportDocId,
  ReportKind,
  satisfies,
  type Engine,
  type SourceType,
} from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { db } from '../lib/firebase.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { budgetVerdict } from '../lib/budget.js';
import { YOUTUBE_API_KEY } from '../lib/secrets.js';
import { expand, PREVIEW_LIMIT, type ExpandedVideo } from '../lib/youtube.js';

/**
 * Video, channel, playlist, or @handle URL -> the preview list the new-job page selects
 * from, priced per arm before anything is committed.
 *
 * This runs before a job exists, so it writes nothing. Its whole job is to give the user
 * enough to decide: how many videos, how long, what it will cost each way, and which of
 * them one arm or the other cannot take.
 */

export interface ExpandUrlRequest {
  url: string;
  /** Engines to price. Defaults to Gemini only, matching the job default. */
  engines?: ReportKind[];
}

export interface ExpandUrlResponse {
  sourceType: SourceType;
  sourceUrl: string;
  channelTitle: string | null;
  videos: ExpandedVideo[];
  totalDurationSeconds: number;
  /** True when the source has more videos than the preview shows. */
  truncated: boolean;
  previewLimit: number;
  estimatedCostUsd: Record<Engine, number>;
  /**
   * Which of these videos already have a report for each requested engine.
   *
   * The preview is where a person decides, so it is where the price has to be true. Without
   * this the page would offer a channel at $2.19 and the job would then do — correctly —
   * nothing, because `createJob` skips what is already analysed. A number that describes work
   * that will not happen is the same defect as a job that quietly does less than was asked,
   * seen from the other end.
   */
  alreadyAnalysed: { videoId: string; engines: ReportKind[] }[];
  /** Per-video notes the UI shows as warnings: live streams, private videos, long videos. */
  warnings: { videoId: string; message: string }[];
  /**
   * What is left of this month's cap, per engine, beside what this job would cost.
   *
   * Here rather than anywhere else because this is the call a person makes *before* deciding.
   * The cap is enforced at dispatch — a run over it pauses and resumes when the cap is raised
   * or the month turns over — which is the right place to enforce it and the worst possible
   * place to first *mention* it. Submitting a $12.40 job with $6.10 left currently produces a
   * job that starts, stops partway, and says nothing about why; the person watching sees a
   * progress bar that stopped moving.
   *
   * Deliberately not a refusal. The job is legitimate, the runs are held rather than lost,
   * and turning this into a 402 would mean deciding on somebody's behalf that they would
   * rather not start than start and wait. What it does is put the number in front of them
   * while they can still act on it: raise the cap, select fewer videos, or go ahead knowing
   * where it will stop.
   *
   * Absent when the spend cannot be read, which is a different statement from zero remaining
   * and has to stay different: the dispatcher already distinguishes "over budget" from
   * "budget unreadable" because the fixes are unrelated, and a page that rendered an
   * unreadable budget as $0.00 left would send somebody to raise a cap that was never the
   * problem.
   */
  budget?: Partial<Record<Engine, { spentUsd: number; capUsd: number; remainingUsd: number }>>;
}

const SOURCE_TYPE: Record<string, SourceType> = {
  video: 'video',
  playlist: 'playlist',
  channel: 'channel',
  handle: 'channel',
  user: 'channel',
  custom: 'channel',
};


/**
 * Expanding a URL into videos, callable-independent.
 *
 * The API's POST /jobs does in one call what the browser does in two — preview, then submit
 * — so it needs the same expansion the preview page uses rather than a second one.
 */
export async function expandUrlForCaller(
  uid: string,
  data: ExpandUrlRequest,
): Promise<ExpandUrlResponse> {
    // The caller is already known; the allowlist was checked before we got here.
    void uid;

    const url = data?.url?.trim();
    if (!url) throw new HttpsError('invalid-argument', 'url is required');

    /**
     * Facebook first, as in `createJob`, and for the same reason: nothing below applies.
     * There is no Data API to expand against, so the preview is built from the URL alone —
     * one video, no title, no duration, no estimate. The worker learns all of that when it
     * downloads the file.
     *
     * This is the step that was missing when Facebook support landed. `createJob` knew about
     * Facebook and the preview did not, which made the whole feature unreachable from the
     * page: pasting a reel returned "That does not look like a YouTube video".
     */
    const facebook = parseFacebookUrl(url);
    if (facebook) {
      logger.info('expandUrl (facebook)', { videoId: facebook.videoId });
      return {
        sourceType: 'facebook',
        sourceUrl: url,
        channelTitle: facebook.page ?? null,
        videos: [
          {
            videoId: facebook.videoId,
            title: `Facebook video ${facebook.videoId}`,
            description: '',
            channel: facebook.page ?? 'Facebook',
            channelId: facebook.page ?? '',
            // Null rather than 0: zero is a duration, and this is the absence of one.
            durationSeconds: 0,
            publishedAt: null,
            thumbnailUrl: null,
            privacyStatus: 'unknown',
            url,
            isLive: false,
          },
        ],
        totalDurationSeconds: 0,
        truncated: false,
        previewLimit: PREVIEW_LIMIT,
        // No duration, so no estimate. Zero would read as free.
        estimatedCostUsd: {} as Record<Engine, number>,
        // A Facebook video's id is not a YouTube id and the worker has to fetch the file
        // before anything about it is known, including its duration — so there is nothing to
        // check against the archive here and nothing to price. Empty rather than omitted:
        // the field means "these have reports", and none is a real answer.
        alreadyAnalysed: [],
        // A Facebook preview prices nothing, but the headroom is still true and is still
        // what somebody needs before submitting.
        budget: await headroom(normalizeEngines(data?.engines)),
        warnings: [
          {
            videoId: facebook.videoId,
            message:
              'Duration and cost are unknown until the local worker downloads the file. ' +
              'Facebook has no API to ask, and this video is analysed from the file rather ' +
              'than by URL.',
          },
        ],
      };
    }

    const ref = parseYouTubeUrl(url);
    if (!ref) {
      throw new HttpsError(
        'invalid-argument',
        'That does not look like a YouTube or Facebook video, channel, playlist, or @handle.',
      );
    }

    const engines = normalizeEngines(data?.engines);
    const previewLimit = isFreeOnly(normalizeEngines(data?.engines)) ? FREE_BATCH_CAP : PREVIEW_LIMIT;
    const result = await expand(ref, YOUTUBE_API_KEY.value(), previewLimit);

    const totalDurationSeconds = result.videos.reduce((sum, v) => sum + v.durationSeconds, 0);

    /**
     * Priced over what would actually run, using the same (video, engine) key `createJob`
     * deduplicates on — so the preview and the job cannot disagree about what a submission
     * costs. Read here rather than derived from anything, because "is there a report" is a
     * question only the archive can answer.
     */
    const reports = await db.getAll(
      ...result.videos.flatMap((video) =>
        ReportKind.options.map((kind) =>
          db.collection(COLLECTIONS.reports).doc(reportDocId(video.videoId, kind)),
        ),
      ),
    );
    const have = new Set(reports.filter((d) => d.exists).map((d) => d.id));
    // The same partial order the job uses. Asking it differently here is how a preview comes
    // to offer work the job will then skip.
    const covered = (videoId: string, requestedKind: ReportKind) =>
      ReportKind.options.some(
        (existing) => have.has(reportDocId(videoId, existing)) && satisfies(existing, requestedKind),
      );
    const alreadyAnalysed = result.videos
      .map((video) => ({
        videoId: video.videoId,
        engines: engines.filter((engine) => covered(video.videoId, engine)),
      }))
      .filter((row) => row.engines.length);

    // Every engine, not only the requested ones — the shape is `Record<Engine, number>` and
    // a consumer reading `estimatedCostUsd.twelvelabs` should get the zero it means rather
    // than `undefined`. `estimateJobUsd` has always returned it that way; an existing test
    // caught this the moment the total stopped going through it.
    const estimatedCostUsd = estimateJobUsd([], []);
    for (const video of result.videos) {
      for (const engine of engines) {
        if (engine === 'free' || covered(video.videoId, engine)) continue;
        estimatedCostUsd[engine] += estimateJobUsd([engine], [video.durationSeconds])[engine];
      }
    }

    logger.info('expandUrl', {
      kind: ref.kind,
      videos: result.videos.length,
      truncated: result.truncated,
      quotaUnits: result.quotaUnits,
    });

    return {
      sourceType: SOURCE_TYPE[ref.kind] ?? 'video',
      sourceUrl: url,
      channelTitle: result.channelTitle,
      videos: result.videos,
      totalDurationSeconds,
      truncated: result.truncated,
      previewLimit,
      estimatedCostUsd,
      alreadyAnalysed,
      warnings: warningsFor(result.videos, engines),
      budget: await headroom(engines),
    };
}

/**
 * This month's spend and cap for each paid engine being priced.
 *
 * `free` is skipped rather than reported as costing nothing: it has no cap, so there is no
 * headroom to show, and a row reading "$0.00 of $0.00" would look like an exhausted budget
 * rather than an absent one.
 *
 * Never throws. A preview that failed because the budget could not be read would be a page
 * that stopped working over a number it was only going to display — so the engine is simply
 * left out, and the reader is told the headroom is unknown rather than told a zero.
 */
async function headroom(
  engines: ReportKind[],
): Promise<ExpandUrlResponse['budget']> {
  const paid = engines.filter((kind): kind is Engine => kind !== 'free');
  if (!paid.length) return {};

  const entries = await Promise.all(
    paid.map(async (engine) => {
      try {
        // `wouldAddUsd` of zero: this asks what is left, not whether one particular run
        // fits. The per-run question is the dispatcher's and is asked with the real figure
        // once the video's class is known.
        const verdict = await budgetVerdict(engine, 0);
        if (verdict.unknown) return null;
        return [
          engine,
          {
            spentUsd: verdict.spentUsd,
            capUsd: verdict.capUsd,
            remainingUsd: verdict.remainingUsd,
          },
        ] as const;
      } catch {
        return null;
      }
    }),
  );
  return Object.fromEntries(entries.filter((entry) => entry !== null));
}

export const expandUrl = onCall<ExpandUrlRequest, Promise<ExpandUrlResponse>>(
  { ...CALLABLE_OPTIONS, secrets: [YOUTUBE_API_KEY], timeoutSeconds: 120 },
  async (request) => {
    const uid = await requireOwnerAccount(request);
    return expandUrlForCaller(uid, request.data);
  },
);

/**
 * The preview accepts the same kinds job creation does, `free` included.
 *
 * It did not, which meant the page could offer a free selection and get a preview priced as
 * though Gemini had been asked for. The two have to read the same request or the number
 * shown before the decision is about a different job from the one that runs.
 */
function normalizeEngines(requested: ReportKind[] | undefined): ReportKind[] {
  const kinds = (requested ?? ['gemini']).filter((e): e is ReportKind =>
    ReportKind.options.includes(e),
  );
  if (!kinds.length) throw new HttpsError('invalid-argument', 'No valid engine selected.');
  return [...new Set(kinds)];
}

/**
 * Everything the user should know before submitting. Not errors — a job can proceed with
 * any of these — but each one changes what will come back.
 */
function warningsFor(
  videos: ExpandedVideo[],
  kinds: ReportKind[],
): ExpandUrlResponse['warnings'] {
  // Every warning here is about what an engine can ingest or how it chunks, and a free
  // report ingests nothing. Filtering once at the top keeps the rest of the function
  // talking about engines rather than checking each time.
  const engines = kinds.filter(isPaidKind);
  const warnings: ExpandUrlResponse['warnings'] = [];

  for (const video of videos) {
    if (video.isLive) {
      warnings.push({
        videoId: video.videoId,
        message: 'Live or upcoming; there is nothing complete to analyze yet.',
      });
      continue;
    }
    if (video.durationSeconds === 0) {
      warnings.push({ videoId: video.videoId, message: 'No duration reported; may not be playable.' });
    }
    if (video.privacyStatus !== 'public' && engines.includes('gemini')) {
      warnings.push({
        videoId: video.videoId,
        message: `${video.privacyStatus} video: Gemini can only ingest public URLs, so this one needs Twelve Labs.`,
      });
    }
    for (const engine of engines) {
      const chunks = chunkCount(engine, video.durationSeconds);
      if (chunks > 1) {
        warnings.push({
          videoId: video.videoId,
          message: `Too long for one ${engine} pass; will be split into ${chunks} chunks.`,
        });
      }
    }
  }
  return warnings;
}
