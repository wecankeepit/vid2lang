import type { Engine, ArmVariant, ReportKind } from './report.js';
import type { MotionMeasure, MotionStatus } from './motion.js';
import type { HeatmapBucket } from './heatmap.js';
import type { TranscriptSource } from './transcript.js';
import type { StoredEyesPartial } from './eyes.js';
import type { Connections, InferenceRoute } from '../router.js';

/**
 * Firestore document shapes. Written as plain types rather than zod schemas: these docs
 * carry Timestamp values from whichever SDK wrote them, so they are not JSON and are not
 * part of the emitted JSON Schema. The client and admin SDKs disagree on the Timestamp
 * class, so documents are generic over it and each side pins its own.
 */
export interface TimestampLike {
  toDate(): Date;
  toMillis(): number;
}

export const COLLECTIONS = {
  users: 'users',
  jobs: 'jobs',
  videos: 'videos',
  runs: 'runs',
  tasks: 'tasks',
  reports: 'reports',
  searches: 'searches',
  workers: 'workers',
  /**
   * Drive files to remove, written by whatever removed the report they belonged to.
   *
   * A queue rather than a direct call because the Google credential lives on the worker and
   * the thing that deletes a report is a Cloud Function. It carries the file id explicitly,
   * because the document that knew it is the one being deleted — reconstructing it
   * afterwards is not possible and guessing it from a filename would be a way to delete
   * somebody else's file.
   */
  driveDeletions: 'driveDeletions',
} as const;

/**
 * `reports/{videoId}_{kind}` — the doc id encodes both, so build it here, once.
 *
 * `ReportKind` rather than `Engine`, which is a widening and not a change: every existing
 * caller passes an engine and still compiles. It is also what makes a free report a distinct
 * document rather than a competing version of a paid one — and therefore what makes dedupe
 * correct for free by construction, since the key was already (video, kind) and a free report
 * simply cannot occupy a paid one's id.
 */
export function reportDocId(videoId: string, engine: ReportKind): string {
  return `${videoId}_${engine}`;
}

/** `reports/{videoId}/{engine}/{runId}.md` in Cloud Storage, plus a `latest.md` alias. */
export function reportStoragePath(videoId: string, engine: ReportKind, runId: string): string {
  return `reports/${videoId}/${engine}/${runId}.md`;
}
export function latestReportStoragePath(videoId: string, engine: ReportKind): string {
  return `reports/${videoId}/${engine}/latest.md`;
}

/**
 * The PDF twin, in the same prefix as the Markdown it was made from.
 *
 * Same prefix on purpose: `storage.rules` grants read on `reports/{videoId}/{engine}/{file}`
 * for any file, so the PDF needs no rule of its own. Putting it anywhere else would have
 * meant a second rule saying the same thing about the same objects.
 */
export function reportPdfStoragePath(videoId: string, engine: ReportKind, runId: string): string {
  return `reports/${videoId}/${engine}/${runId}.pdf`;
}
export function latestReportPdfStoragePath(videoId: string, engine: ReportKind): string {
  return `reports/${videoId}/${engine}/latest.pdf`;
}

export interface UserSettings {
  batchCap: number;
  defaultEngines: Engine[];
  /**
   * Retired. It chose the local Whisper model, and no model runs on the worker now (audio is
   * transcribed by a subscription seat). Kept because older reports carry the `whisper_*`
   * source it selected, and so stored settings documents that name it stay valid.
   */
  whisperModelSize: 'tiny' | 'base' | 'small' | 'medium' | 'large-v3';
  /**
   * Longest video whose audio the worker will transcribe, in minutes (the key keeps its old
   * name). Above it the auto caption track is kept and the run says so. A subscription seat
   * answers part by part, so without a ceiling one very long video spends seats and parks the
   * queue.
   */
  whisperMaxMinutes: number;
  /**
   * Whether a Gemini run that Gemini refuses to fetch by URL should queue itself for the
   * local worker to retry from a downloaded file. Off means the run still parks at
   * `needs_file`, but waits for someone to ask for it rather than queueing on its own.
   */
  autoFilePath: boolean;
  /**
   * How many tasks the worker runs at once (the key keeps its old name).
   *
   * Two, measured while a local Whisper still ran: a pair of concurrent Whisper runs finished 175 minutes
   * of audio in 103 minutes against 164 serial, and the machine gave up another 330% of CPU
   * when asked for it (docs/CALIBRATION.md). The realised gain is **1.25–1.57×** depending on
   * what else the machine is doing — the clean figure was measured on an idle Mac and the
   * lower one while someone was building and testing on it.
   *
   * Hardware-specific. A machine with fewer performance cores will not see this, and a third
   * concurrent task is untested.
   */
  whisperConcurrency: number;
  /**
   * The language the reader wants the report in. BCP-47; `en` by default.
   *
   * Applies to everything the report *produces or quotes*, which is a wider surface than it
   * first looks: the analysis prompt states it explicitly rather than trusting an English
   * prompt to draw an English answer, and the title, source description and transcript are
   * translated when the source language differs.
   *
   * Not applied to the engine transcript, which is the engine's own words and is kept for
   * comparison — translating it would remove the only reason it is there.
   */
  reportLanguage: string;
  /**
   * How long an uploaded file is kept after it has been processed.
   *
   * The report is the durable artefact; the media is an input we happened to need. Keeping
   * multi-gigabyte files indefinitely in a bucket that also holds every report is how a
   * personal archive becomes an expensive one. Seven days is long enough to re-run a video
   * whose analysis went wrong without anyone re-uploading it.
   */
  uploadRetentionDays: number;
  /**
   * Monthly ceiling in USD, enforced per engine by both the Function and the worker.
   *
   * **This is an owner-level setting living on a per-user document, and the copy on a
   * non-owner's document means nothing.** All accounts share one pot: `capForEngine` and
   * `capFor` resolve through the account flagged `owner: true` and never read the caller's.
   * `onUserCreated` writes the default onto every account regardless, so other people's
   * documents each carry an inert `{gemini: 10, twelvelabs: 10}` that nothing reads and
   * nothing displays.
   *
   * **Do not surface or edit this per-user without first making it mean something per-user.**
   * That is plumbing in `capForEngine`, `budgetVerdict` and the New job disclosure — not a
   * form field. The dormant value is not a feature waiting to be switched on; it is a default
   * that was never asked a question, and a settings form over it would silently replace a
   * shared $25 with somebody's $10.
   *
   * It fails quietly and in the safe-looking direction, which is why it would sit there: no
   * one is over-billed, a job simply pauses partway and the disclosure quotes a number that
   * was never theirs. A wrong limit that stops work produces no bill and no alarm.
   *
   * Contrast `batchCap` directly below, which *is* genuinely per-user and read from the
   * caller. Same shape of field, opposite ownership — one is about money and belongs to the
   * payer, the other is about the size of one submission and belongs to the submitter. The
   * difference is who bears the consequence.
   */
  monthlySpendCapUsd: Record<Engine, number>;
  /**
   * The Drive folder every report's PDF is copied into, or absent for "do not copy".
   *
   * An id chosen from a list the worker publishes, not a pasted link. Drive does not show a
   * folder id anywhere a person would find it, so asking for one would mean asking someone
   * to dig it out of a URL — and a wrong one fails at write time, a hundred reports later.
   *
   * Absent is the default and means off. Nothing is copied anywhere until this is set, which
   * is the only sensible default for a feature that writes into somebody's own Drive.
   */
  driveFolderId?: string | null;
  /**
   * The chosen folder's path, as it read when it was chosen.
   *
   * Stored so the page can say where reports are going without re-reading the folder list,
   * and so the choice stays legible if the list is ever stale. The id is what is authoritative.
   */
  driveFolderPath?: string | null;
  /**
   * Where AI goes for a user connected to both bloomwinnow and OpenRouter (bucket iii):
   * `auto` (the default, and what absence means) tries bloomwinnow first with OpenRouter as
   * the last paid backup; `openrouter` sends it straight there. Shown and honoured only in
   * bucket iii. Client-writable, and the rules accept only those two words.
   */
  inferenceRoute?: InferenceRoute;
  /**
   * This user's own monthly spend cap in dollars, across every paid route of theirs
   * (`userMonthlyCapUsd`; default $10). **Per-user, and not `monthlySpendCapUsd` above**, which
   * is the owner's shared per-engine pot. Client-writable, and the rules bound it to a sane number.
   */
  spendCapUsd?: number;
}

/**
 * The Drive folders the Settings dropdown offers, at `users/{uid}/drive/folders`.
 *
 * Published by the worker, because it is the only part of this system holding a Google
 * token — the browser has none, and giving it one would mean a second OAuth flow for a
 * choice made roughly once.
 */
export interface DriveFoldersDoc<T = TimestampLike> {
  folders: { id: string; path: string }[];
  /** When the worker last enumerated. A list months old is worth saying so on the page. */
  refreshedAt: T;
  /**
   * Why the list could not be refreshed, when it could not be.
   *
   * Carried to the browser rather than left in a log on a machine nobody is looking at: a
   * locked keyring or a revoked grant is something only a person can fix, and the Settings
   * page is where that person is.
   */
  error?: string | null;
}

export interface UserDoc<T = TimestampLike> {
  uid: string;
  email: string;
  displayName: string | null;
  /** The gate. Security rules read this field and nothing else grants access. */
  allowlisted: boolean;
  /**
   * Exactly one account carries this, and it decides whose *operational* settings apply.
   *
   * The spend cap, the Whisper concurrency of one particular Mac, the retention of one
   * particular bucket, the Google Drive folder reports are copied into: all of these are
   * properties of the deployment rather than preferences of whoever is signed in. They were
   * read as `users.limit(1)` while there was only one account, which stopped being correct
   * the moment there were four.
   *
   * Not client-writable — the rules permit a user to change only `settings`, `displayName`
   * and `lastSeenAt` on their own document — so no account can promote itself.
   */
  owner?: boolean;
  /**
   * Who granted this account access, and when.
   *
   * `ALLOWLIST_EMAILS` used to be the only way in, and one argument for it was that changing
   * a live allowlist left a commit behind. Granting in Firestore instead keeps other people's
   * addresses out of a repository's permanent history — but it also removes that record, so
   * the record moves here. "Who can see this, and since when" should be answerable without a
   * git log.
   */
  grantedBy?: string | null;
  grantedAt?: T | null;
  /**
   * And who took it away. Revocation with no record is worse than a grant with no record:
   * the question "why can this person no longer see anything" has no other answer, and the
   * document is the only place it can live now that changing access no longer leaves a
   * commit. Kept alongside `grantedBy` rather than replacing it, so the history reads as
   * granted-then-revoked rather than as never-granted.
   */
  revokedBy?: string | null;
  revokedAt?: T | null;
  settings: UserSettings;
  /**
   * What this account has connected (docs/MULTI-USER.md §3.1). Server-written only: the rules
   * stop a client changing any field but `settings`, `displayName` and `lastSeenAt`.
   *
   * Holds what the user may read — a label, a limit, an expiry — and **never a key
   * reference**, because rules grant whole documents. The reference is in
   * `users/{uid}/connectionKeys/{name}`, closed to every client. The bucket is computed from
   * this (`bucketOf`), never stored. The owner's bloomwinnow is implied rather than stored
   * (`effectiveConnections`).
   */
  connections?: Connections<T>;
  /**
   * The Filmot plan's remaining allowance, as of the last call. Read from the service's
   * response headers rather than counted here: a local counter drifts the moment anything
   * else uses the same key.
   */
  filmotQuota?: {
    requestsLimit: number | null;
    requestsRemaining: number | null;
    requestsResetSeconds: number | null;
    subtitleSearchesLimit: number | null;
    subtitleSearchesRemaining: number | null;
    resultRowsLimit: number | null;
    resultRowsRemaining: number | null;
    observedAt: string;
  };
  createdAt: T;
  lastSeenAt: T;
}

/**
 * Where a job's videos came from. `search` is its own kind because a job built from caption
 * search has no single URL behind it — recording the query instead is what makes the job
 * list legible a month later.
 */
export type SourceType = 'video' | 'channel' | 'playlist' | 'search' | 'facebook' | 'upload';

/**
 * Where a video came from.
 *
 * Absent on everything written before Facebook support, and those are all YouTube, so the
 * reader treats a missing value as `youtube` rather than requiring a backfill.
 */
export type Platform = 'youtube' | 'facebook' | 'upload';
export type JobStatus =
  | 'draft'
  | 'queued'
  | 'running'
  | 'done'
  | 'failed'
  | 'cancelled'
  /**
   * Every remaining run is held by the monthly cap. Nothing is running and nothing will
   * until the cap is raised or the month turns over.
   *
   * Distinct from `running` because it has to be. A held job under `running` is a progress
   * bar that never moves and a status that says it is fine — which reads as breakage to
   * anybody who did not build this, and the true cause is money. Distinct from `failed`
   * because nothing failed and nothing needs fixing; it resumes on its own.
   */
  | 'paused';

export interface JobCounts {
  queued: number;
  running: number;
  done: number;
  failed: number;
  /**
   * Runs held by the monthly spend cap.
   *
   * Its own bucket because held work is neither queued nor failed, and folding it into
   * either one tells the reader something untrue. Under `queued` a job sits at 0/1 forever
   * and looks broken; under `failed` it looks like something needs fixing. It is neither: it
   * is waiting for money, and it resumes by itself.
   *
   * Optional on the way in — `jobCounts` fills it — because every job document written
   * before this existed has no such field, and the whole reason `counts` is optional on
   * `JobDoc` is that declaring a field required has never made one appear.
   */
  paused: number;
}

/**
 * A job's counts, with absence decided once instead of at every call site.
 *
 * Spreading a missing `counts` is the quiet version of this bug and the worse one: `{...
 * undefined}` is `{}`, so `counts.queued - 1` is `NaN`, and `NaN` is what gets written back
 * to the document. No throw, no log, just a job whose progress bar and completion status are
 * both nonsense from then on. The loud version — `Object.values(undefined)` during render —
 * at least announced itself, by taking the whole web app down.
 *
 * Zeros are the honest default *for the server*, where the arithmetic has to continue and a
 * job that recorded nothing has counted nothing. The web deliberately decides differently and
 * shows "unknown", because there a missing field and a field of zeros are different claims:
 * one says the job counted nothing, the other says nobody knows. The rule is decided once per
 * side and written down, which is not the same as being decided twice by accident.
 */
export function jobCounts(job: Pick<JobDoc<unknown>, 'counts'>): JobCounts {
  return { queued: 0, running: 0, done: 0, failed: 0, paused: 0, ...(job.counts ?? {}) };
}

/**
 * A job's counts, recomputed from the stages of its runs.
 *
 * Derived rather than incremented, and that is a correction rather than a preference. The
 * increments drifted: settling clamps the source bucket at zero (`Math.max(0, n - 1)`, so a
 * re-delivery cannot go negative) while the destination is incremented unconditionally — so
 * whenever the cache and the runs already disagreed, a transition *invented* an item and the
 * total grew. Found by watching a three-video job report four.
 *
 * Recomputing has no such failure mode. It is idempotent by construction, so a re-delivered
 * trigger is a no-op rather than something that needs a guard; it self-heals a document
 * written before `paused` existed instead of carrying the error forward; and there is no
 * "which bucket did this come from" question to get wrong. The cost is reading a job's runs
 * — at most a batch cap's worth, and the client already runs that exact query on every job
 * page.
 *
 * The lesson underneath is the one this project keeps meeting: a counter maintained beside
 * the thing it counts is a second source of truth, and the two only have to disagree once.
 */
export function countsFromStages(stages: RunStage[]): JobCounts {
  const counts: JobCounts = { queued: 0, running: 0, done: 0, failed: 0, paused: 0 };
  for (const stage of stages) {
    if (stage === 'done') counts.done += 1;
    else if (stage === 'failed') counts.failed += 1;
    else if (stage === 'paused') counts.paused += 1;
    // `deferred` and `needs_file` are waiting on a clock or on the worker and will move on
    // their own, so they are queued. Everything mid-flight — downloading, transcribing,
    // analyzing, rendering, uploading — is running. An unrecognised stage counts as running
    // rather than being dropped: a bucket that silently omits a run makes the totals lie,
    // and a new stage added later should look unfinished, not vanish.
    else if (stage === 'queued' || stage === 'deferred' || stage === 'needs_file') {
      counts.queued += 1;
    } else counts.running += 1;
  }
  return counts;
}

/**
 * The job's status, from its counts. One implementation, because there were two.
 *
 * The same eight lines lived in `runArm.ts` and in `onAnalysisReady.ts`, character for
 * character, and both had to learn about held runs at the same moment or a job's status would
 * depend on which code path last touched it. That is not a hypothetical: they are the two
 * arms, they settle runs for the same job, and the one that ran last would have won.
 *
 * The order of the tests is the meaning. Anything still queued or running means the job is
 * going somewhere, whatever else is held. Only when nothing can progress on its own does
 * `paused` become the answer — and `failed` needs *every* run to have failed, because a job
 * where one video failed and nine succeeded is a done job with a failure in it.
 */
export function jobStatusFrom(counts: JobCounts): JobStatus {
  const settled = counts.done + counts.failed;
  const total = settled + counts.queued + counts.running + counts.paused;
  if (!total) return 'queued';
  if (counts.queued || counts.running) return 'running';
  if (counts.paused) return 'paused';
  return counts.failed === total ? 'failed' : 'done';
}

export interface JobDoc<T = TimestampLike> {
  ownerUid: string;
  sourceUrl: string;
  sourceType: SourceType;
  /** What was asked for: engines, or `free`. Widened with everything else that was keyed
   * by engine, so a job can request a report no model writes. */
  engines: ReportKind[];
  status: JobStatus;
  /**
   * Optional for the same reason as `counts` below, and it is the one that actually threw
   * a second time: `job.videoIds.length` on a document without it takes the page down as
   * surely as `Object.values(undefined)` did. Every array read out of a document belongs in
   * this category — a list the reader did not check is a list the reader assumed.
   */
  videoIds?: string[];
  /**
   * Optional because Firestore documents are whatever was written, not whatever the type
   * says. Both of these are set by every writer today and are absent from documents written
   * before they existed — `CIjoic0yMeZbp3jMIe4l`, created 2026-09-04, has no
   * `estimatedCostUsd` at all. Declaring them required did not make them present; it only
   * stopped the compiler from asking readers what absence means, and `Object.values` of a
   * field that is not there threw during render and took the whole application down with it.
   *
   * Marking them optional is the fix that makes the audit happen instead of being promised:
   * every reader now has to say what it does when the field is missing, and the compiler
   * refuses to build until each one has.
   */
  counts?: JobCounts;
  estimatedCostUsd?: Partial<Record<ReportKind, number>>;
  createdAt: T;
  updatedAt: T;
  error?: string | null;
}

export type TranscriptStatus = 'none' | 'pending' | 'ready' | 'failed';

/**
 * Why a transcript could not be made, decided where it failed rather than read back out of
 * a message.
 *
 * The captions API reports these to its caller, and a caller branches on them: `retryable`
 * decides whether submitting the same video again is worth anything. Deriving them from
 * `transcriptError` text would have worked until the first time somebody reworded a log
 * line, and then it would have mislabelled a transient failure as permanent in silence.
 *
 * **Anything that cannot be typed is `transcription_failed`**, which is the retryable one.
 * A new failure mode therefore arrives as "try again", never as "never again".
 */
export type TranscriptFailureReason =
  /** The video could not be read at all: private, removed, region- or age-locked. */
  | 'video_unavailable'
  /** Over the account's transcription length setting (`whisperMaxMinutes`), with no caption track to fall back to. */
  | 'too_long'
  /** Everything else, including anything we could not classify. */
  | 'transcription_failed'
  /**
   * Content the subscription seats refused. Final: asking again is refused again, and the paid
   * call never takes a refusal, so nothing is ever spent on it.
   */
  | 'transcription_refused';

/** Whether submitting the same video again could produce a different answer. */
export const TRANSCRIPT_FAILURE_RETRYABLE: Record<TranscriptFailureReason, boolean> = {
  video_unavailable: false,
  too_long: false,
  transcription_failed: true,
  transcription_refused: false,
};

export interface TranscriptFailure {
  reason: TranscriptFailureReason;
  /** For a person. Never branched on. */
  message: string;
}

/**
 * How often the worker refreshes its liveness document, in seconds — **nominally**.
 *
 * The worker beats every 12 poll cycles at a 5-second poll, so this is a floor rather than a
 * period: a cycle is the sleep plus whatever the loop did, and the loop also sweeps stale
 * tasks, interim transcripts, the mirror and Drive. Measured in production over four
 * consecutive beats: **64, 63, 62, 64 seconds**. Budget for the real figure being a few
 * percent above this one, never below it.
 *
 * Mirrored in `worker/src/vid2lang_worker/daemon.py`.
 */
export const WORKER_HEARTBEAT_SECONDS = 60;

/**
 * How long a worker may go unheard from before it is reported offline, in seconds.
 *
 * **Four nominal intervals, because three was not three.** A single missed beat is a slow
 * Firestore write or a main loop inside a Drive sweep, and reporting a healthy mini as
 * offline every time it is briefly late would make the flag useless for the thing it exists
 * for.
 *
 * The first version used three. At the measured 63-second cadence that is 2.86 real
 * intervals, so "offline" would have fired after **two** consecutive missed beats while the
 * constant said three — the margin was named in nominal intervals and spent in real ones.
 * Four nominal is 3.8 real, which keeps three missed beats inside the threshold with room
 * for the drift to grow.
 */
export const WORKER_STALE_AFTER_SECONDS = WORKER_HEARTBEAT_SECONDS * 4;

export interface WorkerDoc<T> {
  machineId?: string | null;
  /** Host plus pid at the time of writing. Changes on restart; the document id does not. */
  workerId: string;
  lastSeenAt: T;
  startedAt: T;
}

/** Whether a worker heard from at `lastSeenAt` counts as online now. */
export function isWorkerOnline(lastSeenAt: Date | null | undefined, now: Date = new Date()): boolean {
  if (!lastSeenAt) return false;
  return now.getTime() - lastSeenAt.getTime() < WORKER_STALE_AFTER_SECONDS * 1000;
}

export interface VideoDoc<T = TimestampLike> {
  videoId: string;
  title: string;
  channel: string;
  channelId: string;
  durationSeconds: number;
  publishedAt: string | null;
  /** The platform's own thumbnail URL, as served at fetch time. May expire. */
  thumbnailUrl: string | null;
  /**
   * Where the Reports list should get this video's thumbnail, decided once at write time so
   * the list does not re-derive it per row. See `thumbnail.ts`.
   */
  thumbnail?: { kind: 'stored' | 'youtube-cdn' | 'none'; url: string };
  /** Snapshot of the platform's metadata when the job was created; not kept current. */
  fetchedAt: T;
  /** Absent means YouTube: everything written before Facebook support was YouTube. */
  platform?: Platform;
  /**
   * The post text the platform serves: a YouTube description, a Facebook post body. Shown in
   * the report verbatim, so it is source-provided text and is never trusted as markup.
   * Absent on everything written before this field existed.
   */
  description?: string;
  /**
   * The canonical URL. Only written for platforms where it cannot be derived from the id —
   * a YouTube watch URL is a pure function of the video id, a Facebook one is not reliably.
   */
  url?: string;
  /**
   * True while the worker has not yet read the real title and duration off the media. Set
   * for Facebook, where Functions cannot run yt-dlp and there is no API to ask instead.
   */
  metadataPending?: boolean;
  /**
   * Which run produced the current report of each kind.
   *
   * `ReportKind`, not `Engine`, and this was wrong until 2026-10-09: `free` was widened
   * everywhere else a report kind is keyed — `reportDocId`, `JobDoc.engines`, `RunDoc.engine`
   * — and missed here. Production has held `free` keys the whole time (116 of 120 videos),
   * `report.ts` writes them and even deletes them by name, and the only reason nothing broke
   * is that `onTranscriptReady` casts this to `[ReportKind, string][]` on the way out. A cast
   * standing in for a type is a type that is wrong about its own data.
   */
  latestRunByEngine: Partial<Record<ReportKind, string>>;
  /**
   * YouTube's most-replayed graph, captured by the worker from the same yt-dlp probe that
   * decides which caption tracks to fetch.
   *
   * On the video rather than on the report because it is a fact about the video, not about
   * one rendering of it: both engines' reports and the free one all want the same graph, and
   * a re-render must not have to go and fetch it again.
   */
  heatmap?: HeatmapBucket[] | null;
  /**
   * That an engine declined this video's content, so a later job does not re-ask.
   *
   * On the video rather than only on the run because the thing recorded is a fact about the
   * *video*: a channel sweep or a dedupe pass creates new runs, and without this each one
   * rediscovers the block, spends a request, and arrives back here. `settled` is the end
   * state — the one retry happened and was declined again — and it is the flag meaning "do
   * not ask this engine about this video again unless a person asks for it".
   */
  contentBlock?: {
    engine: Engine;
    reason: ContentBlockReason;
    firstBlockedAt: T;
    settled: boolean;
  } | null;
  /**
   * Set when the stored transcript cannot be read, cleared the moment it can.
   *
   * Exists because a schema mismatch is otherwise invisible. On 2026-10-14 the worker began
   * writing `validation.checks[].name` values the shared enum did not list; every transcript
   * written afterwards failed to parse, `onTranscriptReady` returned early, and eighteen
   * reports stayed rendered from an older transcript while looking finished. The only record
   * was nineteen ERROR lines in Cloud Logging, which nobody reads unless they already suspect
   * something.
   *
   * `schemaMismatch` separates the two causes that need different fixes: the stored document
   * does not match the schema (deploy the schema) versus the object is missing or unreadable
   * (look at storage).
   */
  transcriptReadError?: {
    at: T;
    detail: string;
    schemaMismatch: boolean;
  } | null;
  transcriptStatus: TranscriptStatus;
  transcriptSource: TranscriptSource | null;
  /**
   * When the worker last published a transcript for this video.
   *
   * Written on every publish, which is what makes it the signal the re-render trigger
   * watches. `transcriptStatus` reaching `ready` and `transcriptSource` changing both miss
   * the case where the same source is republished with different words — Whisper re-run, a
   * corrected caption track, a translation attached — and under those two alone none of
   * those ever reached a reader.
   */
  transcriptUpdatedAt?: T | null;
  /**
   * Why the transcript could not be made, typed at the point of failure.
   *
   * Written beside `transcriptError`, which is the text a person reads. This is the one a
   * caller branches on — the captions API reports it, and `retryable` decides whether
   * submitting the same video again is worth anything.
   */
  transcriptFailure?: TranscriptFailure | null;
  /** The same failure as prose, for a person to read. Never branched on. */
  transcriptError?: string | null;
  /**
   * How much this video moves, measured by the worker before the analysis runs.
   *
   * `pending` holds Arm A back: a Cloud Function cannot run ffmpeg, so the only way the
   * analysis can know whether to ask for a fifth of the frames is to wait for the worker to
   * say. `skipped` is a video too short for the saving to be worth the wait.
   */
  motionStatus?: MotionStatus | null;
  motion?: MotionMeasure | null;
  /**
   * The language of the title and description as the platform served them.
   *
   * Detected once and stored, because it is a property of the video rather than of any run.
   * `null` means nobody has looked yet; the translator refuses to guess and leaves the text
   * alone, so an unfilled field costs a missing translation and never a wrong one.
   */
  titleLanguage?: string | null;
  descriptionLanguage?: string | null;
  /**
   * Translations of the title and description, keyed by primary language subtag.
   *
   * Cached on the video rather than recomputed per report: a title is a dozen tokens, but a
   * re-render happens every time a transcript improves, and paying for the same sentence on
   * every render is how a fraction of a cent becomes a habit. Keyed by language so a second
   * reader with a different setting adds an entry instead of overwriting one.
   */
  titleTranslations?: Record<string, TranslatedField>;
  descriptionTranslations?: Record<string, TranslatedField>;
  /**
   * Where the uploaded media sits in the bucket, for `platform: 'upload'` only.
   *
   * Cleared, not deleted, when the retention sweep removes the file: the video document and
   * its report are the durable artefacts, and a path pointing at bytes that are gone would
   * make every later read look like a failure.
   */
  uploadPath?: string | null;
  uploadOriginalName?: string | null;
  uploadSizeBytes?: number | null;
  /** When the retention sweep removed the media. The report outlives it. */
  uploadDeletedAt?: T | null;
}

/** One cached translation, with the model that produced it so the report can say so. */
export interface TranslatedField {
  text: string;
  model: string;
  translatedAt?: TimestampLike | null;
}

export type RunStage =
  | 'queued'
  | 'fetching_metadata'
  | 'downloading'
  | 'transcribing'
  | 'analyzing'
  | 'rendering'
  | 'uploading'
  | 'done'
  | 'failed'
  /** Not failed: the engine is out of quota for now and the run should be tried again. */
  | 'deferred'
  /**
   * Not failed either: this month's spend cap for the engine would be exceeded. Resumes when
   * the cap is raised or the month turns over, and never costs anything in the meantime.
   */
  | 'paused'
  /**
   * Not failed either: Gemini would not ingest the URL, but the same model can analyse the
   * same video from an uploaded file. The run waits here for the local worker to fetch the
   * media and take the file path (Arm A-prime). Distinct from `failed` because nothing is
   * wrong with the run — it just cannot be done from the cloud alone.
   */
  | 'needs_file';

/**
 * Why a run stopped. The distinction that matters is `refused_url`: it is the one failure
 * that is not really a failure, because the same model can analyse the same video from a
 * downloaded file. It parks the run at `needs_file` for the local worker rather than ending
 * it.
 */
/**
 * A route an inference request can take, most preferred first.
 *
 * `bloomwinnow-subscription` is step C and does not exist yet; it is named here so the two
 * routes that do exist are already spelled as members of a list rather than as a boolean, and
 * so a `gatewayFallback` written today reads the same way after step C ships.
 */
export type GatewayRoute = 'bloomwinnow-subscription' | 'bloomwinnow-api' | 'gemini-direct';

export type RunFailureKind =
  /** The engine would not ingest the URL: private, unlisted, region-locked, age-gated. */
  | 'refused_url'
  /** Rate limit or daily allowance. Retryable on a clock, not by changing anything. */
  | 'quota'
  /** Network, timeout, 5xx. Retryable immediately. */
  | 'transport'
  /** The engine answered, but not with something matching the analysis schema. */
  | 'invalid_output'
  /** The video is longer than the engine can take even chunked, or has no usable media. */
  | 'unsupported_media'
  /**
   * The engine refused the *content*, not the fetch. Its own safety or recitation filter.
   *
   * Distinct from `refused_url` and the distinction is load-bearing: `refused_url` means the
   * model could not reach the bytes, so handing it the same video as a file fixes it.
   * `content_blocked` means the model reached the bytes and declined them, so the file path
   * fixes nothing and routing there would burn a download and a second request to arrive at
   * the same refusal. Distinct from `unsupported_media`, which these were labelled as until
   * 2026-10-09, because "we cannot process this" and "we will not process this" are
   * different facts about the same video and only one of them is worth retrying.
   */
  | 'content_blocked'
  /** Anything else, which means a bug here rather than out there. */
  | 'internal';

/**
 * Which filter declined the content. Two, because they behave differently.
 *
 * `prohibited_content` is the safety filter, which fires on the subject matter — the two
 * videos that provoked this are about jailbreaking LLMs and about AI safety research, and
 * Google's own message says it "can occasionally trigger by mistake on safe coding,
 * security, or biology-related queries". `recitation` is the copyright filter, which fires on
 * output that reproduces training data too closely and is sensitive to how the request is
 * phrased, which is why Google's guidance for it is to make the prompt more distinctive.
 */
export type ContentBlockReason = 'prohibited_content' | 'recitation';

/**
 * How a content block is described to a reader. One source, because there are two.
 *
 * The server writes it into the report's processing notes, which travel with the document and
 * are what somebody holding only a share link sees; the job page prints it in the run row.
 * Those were separate strings for about an hour, which is the same mistake as a prompt
 * retyped on the other side of a language boundary — the two would have drifted and the
 * report and the page would have disagreed about what happened.
 */
export function contentBlockSentence(reason: ContentBlockReason): string {
  return reason === 'recitation'
    ? 'visual analysis declined by Gemini (recitation filter)'
    : 'visual analysis declined by Gemini (prohibited-content filter)';
}

/** The longer version, for a reader who needs to know whether to do anything about it. */
export function contentBlockExplanation(reason: ContentBlockReason): string {
  return reason === 'recitation'
    ? 'Gemini declined to analyse this video (recitation filter — its output would have quoted the source too closely).'
    : 'Gemini declined to analyse this video (prohibited-content filter — it can fire on safe security, coding or biology subjects).';
}

/**
 * Failure kinds that are a 4xx or 5xx by construction, and therefore cost nothing.
 *
 * Google's billing documentation, verbatim: "If your request fails with a 400 or 500 error,
 * you won't be charged for the tokens used." Every kind listed here is produced by
 * `classify()` only from such a response, so a run that ended in one of them did not bill —
 * whatever `usage.estimatedCostUsd` says, because that figure is an estimate written at job
 * creation and a `measuredInputTokens` read back from response metadata is a measurement of
 * the request, not of a charge.
 *
 * **`invalid_output` and `internal` are deliberately absent.** `invalid_output` means the
 * model generated and returned text that did not parse — that generation was paid for. And
 * `internal` means a bug on this side, which may have happened after a billed response came
 * back. **A budget guard must round towards having spent more**, so anything not provably
 * unbilled counts, including a `failed` run with no `failureKind` recorded at all.
 *
 * Three runs on 2026-10-09 consumed $0.52 of a $25 cap for requests Google never charged
 * for, which is how this was found.
 */
export const UNBILLED_FAILURE_KINDS: ReadonlySet<RunFailureKind> = new Set([
  'refused_url',
  'quota',
  'transport',
  'unsupported_media',
  'content_blocked',
]);

/**
 * Whether a run's recorded cost is real spend.
 *
 * One function rather than a condition written at each call site, because there are two
 * readers already (the monthly sum and the job-level cost shown on the page) and the moment
 * they disagree the cap enforces a number nobody can reproduce.
 */
export function runBilled(run: Pick<RunDoc<unknown>, 'stage' | 'failureKind'>): boolean {
  if (!BILLED_STAGES.has(run.stage)) return false;
  if (run.stage !== 'failed') return true;
  return !(run.failureKind && UNBILLED_FAILURE_KINDS.has(run.failureKind));
}

/**
 * Stages whose spend has actually happened or is happening. A paused run cost nothing.
 *
 * Moved here from `functions/src/lib/budget.ts` so that `runBilled` and every test can see
 * the same set; a billing rule split across two packages is a billing rule with two answers.
 */
export const BILLED_STAGES: ReadonlySet<RunStage> = new Set([
  'downloading',
  'analyzing',
  'rendering',
  'uploading',
  'done',
  'failed',
]);

export interface RunUsage {
  inputTokens?: number;
  outputTokens?: number;
  analyzedMinutes?: number;
  estimatedCostUsd?: number;
  /**
   * The part of `estimatedCostUsd` that was written to a **user's own spend ledger**
   * (`users/{uid}/spend`), because an OpenRouter ask paid it. The owner's shared pot subtracts
   * it (`potShareUsd`), so a dollar is counted once, against the account that was charged, and
   * never again against the $25 Gemini pot. Absent means none was ledgered, which is every run
   * written before multi-user.
   */
  ledgeredUsd?: number;
  /** What countTokens actually measured, as opposed to what the estimator predicted. */
  measuredInputTokens?: number;
  estimatedInputTokens?: number;
  /**
   * The eyes windows' share of `estimatedCostUsd`, on an agentic run.
   *
   * **Beside the combined figure, never instead of it** — the spend cap reads
   * `estimatedCostUsd` and has to keep seeing the whole bill. This exists because the
   * combined field cannot be taken apart afterwards: asked how the last 30 days of Gemini
   * spend split between the report path, A-prime and eyes, the honest answer was that eyes
   * and the agentic analysis are one number here and no query separates them.
   *
   * Absent on every run written before 2026-12-16, and on every non-agentic run. An absent
   * value is "not recorded", not zero.
   */
  eyesCostUsd?: number;
}

/**
 * Which route produced a Gemini report.
 *
 * `worker-file`: the worker downloaded the video, staged it, and offered the file to a
 * subscription seat (the paid API only as the gateway's own last channel).
 * `functions-url`: today's path — Gemini fetches the YouTube URL, in chunks, and is paid for.
 *
 * Recorded on **both** routes, so the counts are complete and "how much did moving to seats
 * save" is a query rather than an inference.
 */
export type ReportRoute = 'worker-file' | 'functions-url';

/** `videos/{videoId}/runs/{runId}` */
export interface RunDoc<T = TimestampLike> {
  runId: string;
  jobId: string | null;
  /**
   * The account that asked for this run, **written only when it is not the owner's** (absent
   * means the owner, as everywhere else). Present on a run made without a job (`rerunEngine`,
   * whose `jobId` is null), where it is the only way a later task for the run can find out
   * whose it is. See `placement.ts`.
   */
  ownerUid?: string;
  /**
   * The engine, or `free`.
   *
   * A free run is not a fiction: a transcript is fetched and a document is rendered, so a
   * record saying so is accurate. What would be fictional is a `usage` block, which is why
   * that stays absent rather than zero — a zero is a measurement and this is the absence of
   * one. One run-shaped document rather than a parallel ledger, because a second count is a
   * second arithmetic that has to agree with the first, and every serious defect found in
   * this project has lived in exactly that gap.
   */
  engine: ReportKind;
  armVariant: ArmVariant;
  /** The model that ran, or empty for a free run. Never `"none"`. */
  model: string;
  stage: RunStage;
  chunkCount: number;
  startedAt: T;
  finishedAt: T | null;
  /**
   * What the run cost and consumed. **Absent for a free run**, not zero.
   *
   * A zero is a measurement; this is the absence of one, and readers that sum over it have
   * to say which they are looking at. `spentThisMonthUsd` already reads it as
   * `usage?.estimatedCostUsd ?? 0`, which is right for a sum — but anything that spreads or
   * reduces over the object itself is the `{...undefined}` shape again, now reachable by
   * design rather than by a document written before the field existed.
   */
  usage?: RunUsage;
  /** Which route produced this report. Absent on runs written before 2026-12-16. */
  reportRoute?: ReportRoute;
  /**
   * Why the route is not `worker-file`, in the `eyesNotOfferedWhy` shape.
   *
   * Null on a `worker-file` run. One of: the switch is off, the video is over the seat
   * limits, no worker was alive, the download failed, or no worker claimed the task in time.
   */
  reportRouteWhy?: string | null;
  /** When this run first began waiting for a worker to claim its analysis task. */
  workerWaitSince?: T | null;
  /**
   * A bloomwinnow video job this run is waiting on (Phase 16).
   *
   * Present only while a run is `deferred` on a job that outlived what a Function may wait
   * for. It is a pointer, not a result: the answer is read back from the gateway when the
   * sweeper re-enters, because every `requestId` is deterministic and a finished job is
   * given back rather than re-run. Keeping the answer out of Firestore also keeps a long
   * analysis away from the 1 MiB document limit.
   */
  bloomwinnow?: {
    pendingVideoId: string;
    chunkIndex: number;
  };
  /**
   * This run took the direct Gemini path because the gateway could not pay Google (Phase 16).
   *
   * **In Firestore rather than only in a log, and that is the point.** A lapsed key share
   * makes every run fall back quietly, so `config/bloomwinnow.video === true` and "the gateway
   * is actually being used" stop being the same thing — and nothing in a report, a cost or a
   * stage would say so. That is the same silence the `BLOOMWINNOW_KEY` binding test exists to
   * prevent, one layer up: a feature that is on, doing nothing, saying nothing.
   *
   * `reason` is the gateway's own `error.code` or a refused job's `reason`, never a message.
   * Absent on every run that did not fall back, so its presence is the whole signal.
   */
  /**
   * One entry per window of a seat-chunked analysis, in order, each with its own stored file.
   *
   * **Present instead of `analysisPath`, not beside it.** A video too long for one seat ask is
   * walked window by window on the worker, and each window's answer is stored on its own;
   * `onAnalysisReady` merges them with `mergeAbsoluteChunks` and writes the single analysis
   * the rest of the pipeline expects. The merge is in TypeScript because doing it in Python
   * too would be the same behaviour implemented twice across a language boundary.
   *
   * Times are **absolute seconds of the original video**. A seat is told where its clip sits
   * and answers in the original's timeline, so nothing here is clip-relative and nothing is
   * re-based on the way through.
   */
  analysisParts?: Array<{
    startSeconds: number;
    endSeconds: number;
    path: string;
    /** Why this window went to the paid channel, or null if a seat answered it. */
    whyPaid?: string | null;
    /**
     * How the seat saw this window: `file` or `frames`.
     *
     * Not the same evidence, so not presented as one. A contact-sheet (`frames`) answer counts
     * people and reads motion from stills, which is why such a window carries its own caution
     * in the report and a `file` window does not. Per window rather than per run, because a
     * long video routinely gets both.
     */
    way?: string | null;
    fps?: number | null;
    model?: string | null;
    modelSurface?: string | null;
    modelIsDefault?: boolean | null;
    answeredBy?: string | null;
    answeredFree?: boolean | null;
    gatewayJobId?: string | null;
    channelOffered?: string[] | null;
    seat?: Record<string, unknown> | null;
  }>;

  /** How many of `analysisParts` a subscription seat answered for nothing. */
  partsFree?: number;

  /**
   * Set by the worker only when the walk through the eyes windows ended early on the spending
   * cap. Absent means every window was described. See `StoredEyesPartial`.
   */
  eyesPartial?: StoredEyesPartial;

  /**
   * What each eyes window's claim about motion was made from (Step C).
   *
   * One entry per window rather than one per run, because a run is not guaranteed to be
   * homogeneous: a subscription seat can answer the first windows and fall over to the paid
   * call for the rest, and a single label would then be wrong for part of the run.
   *
   * `saw` absent means the job said nothing, which is every window answered by the paid
   * call. **Absent is not "video"** — a reader must not take silence for a watched video.
   */
  eyesMadeFrom?: Array<{
    start: number;
    end: number;
    saw?: string | null;
    way?: string | null;
    fps?: number | null;
    heard?: boolean | null;
    /**
     * Whether the seat ran a web search while answering this window.
     *
     * **`null` is not `false`.** `true` means a search is named in `seat.tools`; `false` means
     * the seat reported tools and none was a search; `null` means the seat reported no tools
     * at all — silence, not a denial. A video ask sends `acceptSiteSearch: true` and the
     * prompt tells the seat to answer only from the file, so this is how a reader finds out
     * whether a motion claim came from the frames or from the web.
     */
    searched?: boolean | null;
    /**
     * What the seat actually saw, when that was not what was asked for.
     *
     * §15.20 cuts on a keyframe, so a window from 70 s can hand a seat a clip beginning at
     * 68 s. `clipOffset` is where the clip really began; `clipped` and `droppedOutside` count
     * the entries that had to be held to, or excluded from, the seconds somebody asked about.
     *
     * A non-zero `droppedOutside` is not a fault — it is the guard working.
     */
    /**
     * Which channel THIS window was offered — not what answered it (`saw`/`way` say that).
     *
     * Per window because `videoSub` is re-read per window: a run can legitimately be half
     * `["web","api"]` and half `["api"]` if the switch goes off mid-job. The job-level
     * `eyesChannelOffered` cannot express that and is wrong for part of such a run.
     *
     * `null` means never offered — not "offered nothing", which is a different claim.
     */
    channel?: string[] | null;
    clipOffset?: number | null;
    clipped?: number;
    droppedOutside?: number;
    /**
     * How many transcript lines this window was GIVEN.
     *
     * **Three answers.** `null` is none sent at all, which is the paid route. `0` is an
     * empty one sent: a video with no speech, or none made yet. **Absent is not recorded**,
     * which is every window written before 2026-12-16.
     *
     * `null` and absent both render no clause, since neither supports a claim about a
     * transcript; only `0` says "no words for this stretch". So the report never depends on
     * telling a stored null from a missing key -- though Firestore does keep them apart, a
     * stored null being a present key with a null value.
     *
     * Never read `heard` for this. That is bloomwinnow's published capability, not what we
     * sent, and a seat can report hearing a video it was also given no words for.
     */
    transcriptLines?: number | null;
    /** The model the seat itself reported, never the one the ask named. */
    model?: string | null;
    /** The surface the seat ran on, e.g. `antigravity`, `claude-code`. */
    modelSurface?: string | null;
    /** Whether that model was the surface's default. */
    modelIsDefault?: boolean | null;
    /** Which channel answered: `web` or `cli` for a seat, `api` for the paid call. */
    answeredBy?: string | null;
    /** Whether this window cost nothing, by the three tests in `answered_free`. */
    answeredFree?: boolean | null;
    /**
     * True only on a window bloomwinnow cancelled past its budget (`stopped:
     * 'over_cap_stopped'`): its `billedUsd` is a floor taken from the last usage seen, and the
     * real bill may be higher. False on every finished window; absent before 2026-12-18.
     */
    billUncertain?: boolean;
    stopped?: string;
    billedUsd?: number;
  }>;
  /**
   * Whether a subscription seat was **offered** the eyes windows (Step C b).
   *
   * Not the same as whether one answered. Without this, a run where every `saw` is null is
   * indistinguishable from a run where the seats were never asked — and "a seat declined" and
   * "the switch was off" want different responses.
   */
  /**
   * Whether ANY window was offered to a seat. Prefer each window's own `channel` in
   * `eyesMadeFrom`: the switch is re-read per window, so this flag is a summary and is wrong
   * for part of a run whose switch changed mid-job.
   */
  eyesChannelOffered?: boolean;
  /**
   * Forced alignment of a seat transcript against the audio.
   *
   * `timed` is the field every caption consumer reads, and it means "these times are
   * trustworthy", not "times exist" — a paraphrase aligns to something, and shipping those
   * times as captions is the exact failure the check exists to prevent.
   *
   * Every part asked about has an entry, including when the aligner was unavailable and when
   * we gave up on it. A consumer reading "no entry" would have to guess, and both guesses are
   * wrong: absent-as-timed ships untrustworthy captions, absent-as-untimed hides that nothing
   * ever looked.
   *
   * `deferred` distinguishes "waiting for another attempt" from "no attempt is coming".
   */
  alignment?: {
    parts: Array<{
      partId: string;
      timed: boolean;
      accepted: boolean;
      offsetSeconds?: number;
      why?: string | null;
      error?: string | null;
      /**
       * How much of the speech the transcript accounts for, against the model's own greedy
       * decode of the same audio. **Never fold this into `timed`.** A transcript missing 13%
       * of its words still aligns well on the words it kept, and gating captions on coverage
       * would give a viewer nothing where they could have had most of it.
       *
       * `null` means unmeasurable (too little speech decoded to compare), which is **not** the
       * same as 1 and not the same as 0.
       */
      coverage?: number | null;
      /** Words the model heard. Its own error rate is coverage's noise floor, so this travels
       * beside the figure: measured 3–9 on three clips of clean-to-noisy speech. */
      decodedWords?: number | null;
      /** Decoded words absent from the transcript. */
      missingWords?: number | null;
      /** Decoded words the transcript has differently — the decode mishearing, not an omission.
       * Counted separately for exactly that reason. */
      substitutedWords?: number | null;
      /** The longest run of consecutive missing words, and where it starts (seconds into the
       * part). A dropped clause and a word lost here and there can share a coverage figure;
       * the run is what a viewer notices, and the time is what a report can quote. */
      longestMissingRun?: number | null;
      longestMissingAt?: number | null;
    }>;
    timedParts: number;
    totalParts: number;
    deferred: boolean;
    why?: string;
  };
  /**
   * Which route answered, when a subscription seat was offered the file (Step C).
   *
   * Read from the job's `answeredBy` and never from the channel that was requested, because
   * the two disagree exactly when it matters: a job that asked `["web","api"]` and fell over
   * reports `api`, and recording the request would book a paid call as a saving.
   *
   * Absent on every run that did not offer the file to a seat, which is every run before
   * `videoSub` and every one whose file was too big for one.
   */
  gatewayRoute?: GatewayRoute;
  gatewayFallback?: {
    reason: 'failed-precondition' | 'no_key' | 'key_unusable';
    /**
     * Which route was left and which answered instead.
     *
     * Added before any run carried the field, deliberately: step C puts onbrowser's
     * on-subscription seats in front of bloomwinnow's paid route, with the direct call last, and
     * at three routes `reason` alone stops being readable — it says why a run left a route and
     * not what fell back to what. Cheap now, awkward once runs exist with the one-field shape.
     *
     * The names are routes, not providers, because a provider can offer more than one: the paid
     * API and the on-subscription seats are both bloomwinnow and they fail for different
     * reasons.
     */
    from: GatewayRoute;
    to: GatewayRoute;
    at: T;
  };
  error: string | null;
  failureKind?: RunFailureKind | null;
  /**
   * Set with `failureKind: 'content_blocked'`. Carries the one retry, and its own ceiling.
   *
   * `attempt` is why this exists rather than being derived: `attempts` on this document
   * counts dispatcher *claims*, not model calls — `runArm.ts` increments it when it claims a
   * run, so the three blocked runs on 2026-10-09 each read `attempts: 2` having made exactly
   * one request to Google, which `serviceruntime` request counts confirm. Anything deciding
   * "have we retried yet" from `attempts` would answer yes before the first retry happened.
   */
  contentBlock?: {
    reason: ContentBlockReason;
    /** 1 on the first block, 2 after the one retry. There is never a third. */
    attempt: number;
    firstBlockedAt: T;
    /**
     * Whether the transcript-only report was actually produced.
     *
     * Recorded because the page says so, and it was briefly saying so without checking: the
     * fallback needs a finished transcript, and a video blocked before Whisper lands has
     * nothing to assemble. A row promising a report that does not exist is worse than the
     * failure it replaced, because the first thing the reader does is go looking for it.
     */
    reportRendered: boolean;
    /** Why there is no report, when there is none. Shown to the reader, not just logged. */
    fallbackDetail?: string | null;
  } | null;
  /** Set with `stage: 'deferred'`; the dispatcher does not retry before this. */
  retryAfter?: T | null;
  /** Set with `stage: 'paused'`: what the budget looked like when the run was held back. */
  budget?: {
    spentUsd: number;
    capUsd: number;
    wouldAddUsd: number;
    /**
     * True when the cap could not be evaluated at all rather than being exceeded. Both hold
     * the run, but "over budget" is fixed by raising the cap and "unreadable" is fixed by
     * whatever made Firestore unavailable — telling them apart is the whole point of the
     * flag, since the numbers beside it are meaningless in the second case.
     */
    unreadable?: boolean;
  } | null;
  /** Set with `stage: 'needs_file'`: the worker task queued to take the file path, if any. */
  fileTaskId?: string | null;
  /** Incremented each time the dispatcher picks the run up, so loops are visible. */
  attempts?: number;
  /** Where the rendered report landed, once there is one. */
  storagePath?: string | null;
  /**
   * Which transcript this run's report was rendered against. Set by the transcript upgrade
   * so a repeat delivery of the same transition does not re-render identical output.
   *
   * Kept for the runs that predate `transcriptFingerprintAtRender` and are still the guard's
   * only evidence about them.
   */
  transcriptSourceAtRender?: string | null;
  /**
   * A fingerprint of the transcript's content at render time. The source name is not enough:
   * Whisper re-run on the same video, a corrected caption track, and a translation attached
   * to an existing transcript all keep the source they had, and under a source comparison
   * none of them ever reached a reader.
   */
  transcriptFingerprintAtRender?: string | null;
  /**
   * When this run's report was deleted by somebody, if it was.
   *
   * The record of an event, on the run that produced the report, rather than a tombstone
   * document — a separate record of what does not exist is a second source of truth about
   * existence, and the two disagree the moment a report comes back. This supersedes itself
   * instead: a later re-render creates a new run, and that run carries no mark.
   *
   * Read by the transcript upgrade, which would otherwise recreate a deleted report the next
   * time better words arrived. Not read for billing: whether a pair has already been paid for
   * is answered by the run reaching `done`, which is true whether the report was deleted,
   * never rendered, or is being written right now.
   */
  reportDeletedAt?: T | null;
  /**
   * When this run first went back to the queue waiting for its motion classification.
   *
   * A field of its own because `startedAt` is rewritten on every claim, so it measures the
   * latest attempt rather than how long the run has been waiting — an anchor that resets
   * each time is an anchor that never expires.
   */
  motionWaitSince?: T | null;
  /**
   * Where the worker published the engine's raw analysis. Its appearance is what tells the
   * renderer an Arm B run is ready; Arm A renders inline and never sets it.
   */
  analysisPath?: string | null;

  /**
   * Where the worker published the eyes transcript.
   *
   * Its own field rather than folded into `analysisPath`: an agentic run publishes the
   * analysis first and the shot list later, and the render waits for the second. Keeping
   * them apart is what lets `onAnalysisReady` tell which half has just arrived.
   */
  eyesPath?: string | null;
}

export type TaskType =
  | 'transcript'
  | 'twelvelabs_analyze'
  | 'filmot_corpus'
  /** Arm A-prime: the same Gemini analysis, from a downloaded file rather than a URL. */
  | 'gemini_file_analyze'
  /**
   * One subscription-seat re-ask for a video the paid Gemini route refused on content.
   *
   * A separate type rather than a flag on `gemini_file_analyze`, so the once-only guard can
   * be a query on this type alone. It runs *after* the free report is published and
   * supersedes it on success, which is why a failure here costs a reader nothing.
   */
  | 'gemini_web_reask'
  /**
   * The eyes transcript for an agentic report, cut into windows and run on the worker.
   *
   * On the worker rather than in the Function because a five-minute window measured 171-491
   * seconds and an agentic report of any length is many windows; the 540-second event ceiling
   * is the constraint, and this is the only executor in the project without one.
   */
  | 'agentic_eyes'
  /**
   * Measure how much a video moves, so the analysis knows whether to ask for every frame.
   * A worker task because a Cloud Function cannot run ffmpeg, and Arm A waits on it.
   */
  | 'classify_motion'
  /**
   * Make the PDF twin of a report that has already been rendered to Markdown.
   *
   * A worker task for the same reason `classify_motion` is one, and it is worth being
   * precise about which reason. Not because the worker owns rendering — it does not; the
   * renderer of record is `renderReport` in this package, called by a Cloud Function that
   * writes the `.md` straight to the bucket. The reason is fonts. A PDF of this corpus has
   * to set Mandarin, Japanese, Korean, Arabic and Spanish, and a Cloud Functions container
   * ships none of those faces. The same document made there would be a page of tofu boxes
   * and would pass every structural check we have. The Mac has the fonts, so the Mac makes
   * the PDF — from the stored `.md`, so the twin cannot disagree with its original.
   */
  | 'render_pdf'
  /**
   * One time-ranged eyes request from the API (step D): a single window described and
   * written to `eyesRequests/{eyesId}`. `payload` is `{ eyesId, attempt }`; the rest is in
   * that document. See `types/eyesApi.ts`.
   */
  | 'eyes_range'
  /** The whole-file overview from the API. Same payload and document as `eyes_range`. */
  | 'eyes_overview';
export type TaskStatus = 'pending' | 'claimed' | 'running' | 'done' | 'failed';

/**
 * The worker queue. Firestore is the only channel between the web app and the worker: the
 * browser never talks to the Mac directly, so the UI works from any device.
 */
export interface TaskDoc<T = TimestampLike> {
  taskId: string;
  type: TaskType;
  videoId: string | null;
  jobId: string | null;
  runId: string | null;
  status: TaskStatus;
  /** Worker instance id, set inside the claiming transaction. */
  claimedBy: string | null;
  claimedAt: T | null;
  /** Stale heartbeat is how a crashed worker's task gets released back to `pending`. */
  heartbeatAt: T | null;
  attempts: number;
  payload: Record<string, unknown>;
  createdAt: T;
  error: string | null;
  /**
   * The account the task is for. **Absent means the deployment's owner** (every task written
   * before multi-user, and every task the owner makes now), so the worker reads and bills the
   * owner. Written by Functions only, for a user with something of their own connected.
   */
  uid?: string;
  /**
   * Where the task may run: `cloud`, or `local:<machineId>`. **Absent means the original Mac
   * mini.** A daemon claims a task only when this is absent or names it.
   */
  runner?: string;
  /** Set when the offline takeover moved the task to `cloud`: when, and from which runner. */
  takenOverAt?: T;
  takenOverFrom?: string;
  /**
   * Written by Functions when a Cloud Run Job execution was started for this `cloud` task: the
   * attempt it was started for (`attempts` at the time), when, and the execution's operation
   * name. Its presence for the current attempt is what stops a re-delivered trigger starting a
   * second execution. The worker never reads it.
   */
  cloudExecution?: { attempt: number; claimedAt: T; name?: string };
  /** Why starting an execution failed, if it did. The claim stays; a new attempt (or clearing it by hand) retries. */
  cloudExecutionError?: string;
  /**
   * How many times the retry sweep has cleared a stuck `cloudExecution` marker so another
   * execution would start, and why the latest one was cleared. The sweep stops at a cap and
   * writes the reason, so a task that no execution can claim does not restart forever.
   */
  cloudRestarts?: number;
  cloudRestartReason?: string;
}

export interface ReportDoc<T = TimestampLike> {
  videoId: string;
  /**
   * Which kind of report this is — an engine, or `free` for one no model wrote.
   *
   * Widened rather than joined by a second field, so there is one answer to "what produced
   * this" and the list, the compare view, the zip and the dedupe key all read it from the
   * same place. Readers that only understand the two engines keep working on the reports
   * they already had; what they must not do is treat an unfamiliar value as a failure.
   */
  engine: ReportKind;
  runId: string;
  storagePath: string;
  latestStoragePath: string;
  /**
   * The PDF twin, once the worker has made it. Absent until then, and absent for good on a
   * report whose PDF failed — which is why every reader treats it as optional rather than
   * assuming the path can be derived from `storagePath`. A derived path would be a link to
   * a 404, and the reader would find that out after clicking.
   */
  pdfPath?: string | null;
  latestPdfPath?: string | null;
  /**
   * Which run's Markdown the stored PDF was made from.
   *
   * Without it a re-render leaves a stale PDF beside a fresh `.md` and nothing in the
   * document says so: `latest.pdf` would still exist, still open, and still be last week's
   * report. Readers compare this against `runId` and offer the PDF only when they match.
   */
  pdfRunId?: string | null;
  /**
   * The Drive file this report's PDF was copied to, and which run's PDF is in it.
   *
   * The id is kept so a re-render replaces that file's content rather than adding a second
   * one — a link somebody saved has to keep opening the current report. `driveSyncedRunId`
   * is what makes the sweep's question cheap: anything where it does not equal `runId` needs
   * copying, which covers both a fresh report and the whole existing archive on the first
   * pass, without a second collection to track it.
   */
  driveFileId?: string | null;
  driveFileLink?: string | null;
  driveSyncedRunId?: string | null;
  /**
   * The name that file currently has in Drive.
   *
   * Recorded because the run id is no longer enough to answer "is this file correct?". A
   * name is built from the channel, the publication year and the title, and all three can
   * change without a re-render — a translation lands, a missing date is backfilled, the
   * naming rule itself is amended. With only `driveSyncedRunId` to go on, a file would stay
   * "current" under a name the rule no longer produces, indefinitely and silently.
   */
  driveFileName?: string | null;
  /**
   * Why this report is not in Drive, when it is not.
   *
   * A parked state with a reason, never an exception into the render path: the report is
   * finished, stored and mirrored, and Drive is a copy. Cleared on the sync that succeeds.
   */
  driveError?: string | null;
  transcriptSource: TranscriptSource;
  model: string;
  armVariant: ArmVariant;
  /** Denormalized for list views, so the list does not fetch every `.md` from Storage. */
  summary: string;
  title: string;
  /**
   * The title in the report's language, when the original is in another one.
   *
   * Denormalized like `title` and for the same reason — the list renders from these
   * documents — and kept beside the original rather than replacing it, so a search over the
   * list still matches what the video is really called.
   */
  titleTranslated?: string | null;
  /** The language this report's prose is in, so the list knows which text it is showing. */
  reportLanguage?: string | null;
  channel: string;
  /**
   * Denormalized for the same reason: the list would otherwise read a video document per
   * row to decide where one image comes from.
   */
  thumbnail?: { kind: 'stored' | 'youtube-cdn' | 'none'; url: string };
  generatedAt: T;
}

/**
 * Whether this report has a PDF a reader can actually be offered.
 *
 * One function because there are four readers — the report page, the zip, the HTTPS API and
 * the worker's own backfill — and "has a PDF" is two conditions, not one. A path that points
 * at the previous run's document is worse than no path: the button works, the file opens,
 * and the reader is quietly given a superseded report.
 */
export function hasCurrentPdf(report: Pick<ReportDoc, 'runId' | 'pdfPath' | 'pdfRunId'>): boolean {
  return Boolean(report.pdfPath) && report.pdfRunId === report.runId;
}

/**
 * Whether Drive holds this report's current PDF.
 *
 * Same shape and same reason as `hasCurrentPdf`: a `driveFileId` alone only says a file was
 * made once. Linking to it after a re-render would hand someone a superseded report that
 * looks current, which is worse than no link.
 */
export function isSyncedToDrive(
  report: Pick<ReportDoc, 'runId' | 'driveFileId' | 'driveSyncedRunId'>,
): boolean {
  return Boolean(report.driveFileId) && report.driveSyncedRunId === report.runId;
}

/**
 * One Drive file to remove, and why.
 *
 * The reason is stored because this is the only record that a file in somebody's own Drive
 * was deleted by us. "It vanished" is not an acceptable answer to ask a person to accept
 * about their own filing.
 */
export interface DriveDeletionDoc<T = TimestampLike> {
  driveFileId: string;
  videoId: string;
  kind: ReportKind;
  reason: string;
  requestedAt: T;
  /** Set when the worker has done it. Kept rather than deleted, as the record. */
  deletedAt?: T | null;
  /** Why it could not be done, when it could not. Retried on the next sweep. */
  error?: string | null;
}

export interface SearchDoc<T = TimestampLike> {
  ownerUid: string;
  query: string;
  provider: string;
  resultSnapshot: unknown[];
  createdAt: T;
}
