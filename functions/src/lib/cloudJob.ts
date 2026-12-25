import { applicationDefault } from 'firebase-admin/app';
import { FieldValue, Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type TaskDoc } from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Start the cloud worker when a task is aimed at it (docs/MULTI-USER.md §3.4).
 *
 * The cloud runner is a Cloud Run **Job** (`vid2lang-worker-cloud`), not a service: nothing
 * listens, so something has to start an execution when a `runner: 'cloud'` task is written,
 * whether a creator wrote it there or the offline takeover moved it. One execution runs
 * `vid2lang-worker --runner cloud run --once`, claims every cloud task waiting and exits.
 *
 * **Off until `config/placement.cloudJobEnabled` is `true`**, read on every task write so
 * switching it is data, not a deploy. Unreadable config is off.
 *
 * **Idempotent per attempt.** A trigger can be delivered twice and a task is written several
 * times. The execution is claimed inside a transaction that re-reads the task and records
 * `cloudExecution.attempt`; a second delivery for the same attempt finds the marker and does
 * nothing. When the worker's stale release returns a claimed task to `pending` it has bumped
 * `attempts`, so that is a new attempt and gets a new execution: a retry, not a loop.
 *
 * **IAM.** The call is `run.jobs.run` with no overrides (the worker claims whatever is waiting,
 * so there is nothing to override), which `roles/run.invoker` on that one job carries. Passing a
 * task id as an override would need `roles/run.jobsExecutorWithOverrides` instead; this does not.
 */

export const CLOUD_JOB_NAME = 'vid2lang-worker-cloud';
export const CLOUD_JOB_REGION = 'us-central1';

export interface CloudJobConfig {
  enabled: boolean;
  retryMinutes: number;
  maxRestarts: number;
}

export const DEFAULT_CLOUD_JOB_RETRY_MINUTES = 15;
export const DEFAULT_CLOUD_JOB_MAX_RESTARTS = 3;

function positiveNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback;
}

/** `config/placement`, read for the sweep: the switch, how long a claim may sit, how many restarts. */
export async function readCloudJobConfig(
  read: () => Promise<{ data(): Record<string, unknown> | undefined }> = () => db.doc('config/placement').get(),
): Promise<CloudJobConfig> {
  try {
    const data = (await read()).data() ?? {};
    return {
      enabled: data.cloudJobEnabled === true,
      retryMinutes: positiveNumber(data.cloudJobRetryMinutes, DEFAULT_CLOUD_JOB_RETRY_MINUTES),
      maxRestarts: Math.floor(positiveNumber(data.cloudJobMaxRestarts, DEFAULT_CLOUD_JOB_MAX_RESTARTS)),
    };
  } catch {
    return { enabled: false, retryMinutes: DEFAULT_CLOUD_JOB_RETRY_MINUTES, maxRestarts: DEFAULT_CLOUD_JOB_MAX_RESTARTS };
  }
}

export async function cloudJobEnabled(
  read: () => Promise<{ data(): Record<string, unknown> | undefined }> = () => db.doc('config/placement').get(),
): Promise<boolean> {
  try {
    return (await read()).data()?.cloudJobEnabled === true;
  } catch {
    return false;
  }
}

/** The one thing worth testing about a task before claiming for it, so the trigger can skip cheaply. */
export function wantsCloudExecution(task: TaskDoc<unknown> | undefined): boolean {
  if (!task || task.runner !== 'cloud' || task.status !== 'pending') return false;
  return task.cloudExecution?.attempt !== (task.attempts ?? 0);
}

export type Claim = 'claimed' | 'already' | 'not_eligible';

/** Claim the execution for this task's current attempt, once, in a transaction. */
export async function claimCloudExecution(taskId: string): Promise<Claim> {
  const ref = db.collection(COLLECTIONS.tasks).doc(taskId);
  return db.runTransaction(async (tx) => {
    const task = (await tx.get(ref)).data() as TaskDoc<Timestamp> | undefined;
    if (!task || task.runner !== 'cloud' || task.status !== 'pending') return 'not_eligible';
    const attempt = task.attempts ?? 0;
    if (task.cloudExecution?.attempt === attempt) return 'already';
    tx.update(ref, {
      cloudExecution: { attempt, claimedAt: FieldValue.serverTimestamp() },
      cloudExecutionError: FieldValue.delete(),
    });
    return 'claimed';
  });
}

/** What starting an execution returns: the operation's name, which names the execution. */
export type RunJob = () => Promise<{ name: string }>;

/** `run.jobs.run` on the cloud job, as the Functions runtime account. */
export const runCloudJob: RunJob = async () => {
  const project = process.env.GCLOUD_PROJECT ?? process.env.GOOGLE_CLOUD_PROJECT;
  if (!project) throw new Error('no project id in the environment');
  const { access_token } = await applicationDefault().getAccessToken();
  const url = `https://run.googleapis.com/v2/projects/${project}/locations/${CLOUD_JOB_REGION}/jobs/${CLOUD_JOB_NAME}:run`;
  const response = await fetch(url, {
    method: 'POST',
    headers: { authorization: `Bearer ${access_token}`, 'content-type': 'application/json' },
    body: '{}',
  });
  const text = await response.text();
  if (!response.ok) throw new Error(`jobs.run answered ${response.status}: ${text.slice(0, 300)}`);
  let name = '';
  try {
    name = String((JSON.parse(text) as { name?: unknown }).name ?? '');
  } catch {
    // The operation body is only for the log; the execution started either way.
  }
  return { name };
};

export type StartResult = 'disabled' | 'skipped' | 'already' | 'started' | 'failed';

/**
 * One task write. Starts at most one execution for the task's current attempt. A failure to
 * start is recorded on the task and the claim kept (see below), so it is not retried in a loop.
 */
export async function startCloudExecutionFor(
  taskId: string,
  after: TaskDoc<unknown> | undefined,
  run?: RunJob,
): Promise<StartResult> {
  if (!wantsCloudExecution(after)) return 'skipped';
  // The emulator must never reach the real Cloud Run API, and its trigger would race any test
  // that states its own `run`. Only a caller that passes one starts anything there.
  if (run === undefined && process.env.FUNCTIONS_EMULATOR === 'true') return 'disabled';
  const start = run ?? runCloudJob;
  if (!(await cloudJobEnabled())) return 'disabled';

  const claim = await claimCloudExecution(taskId);
  if (claim === 'already') return 'already';
  if (claim === 'not_eligible') return 'skipped';

  const ref = db.collection(COLLECTIONS.tasks).doc(taskId);
  try {
    const { name } = await start();
    await ref.update({ 'cloudExecution.name': name });
    logger.info('cloud job execution started', { taskId, operation: name });
    return 'started';
  } catch (error) {
    const message = (error instanceof Error ? error.message : String(error)).slice(0, 400);
    logger.error('could not start the cloud job', { taskId, message });
    // The claim is KEPT. Releasing it would be a write, which re-fires the trigger, which tries
    // again at once: a loop against a failing API. A failed start waits for a new attempt (the
    // stale release bumps `attempts`) or for someone to clear `cloudExecution` by hand.
    await ref.update({ cloudExecutionError: message });
    return 'failed';
  }
}

export interface SweepResult {
  enabled: boolean;
  looked: number;
  restarted: string[];
  gaveUp: string[];
}

/**
 * Recover a task no execution ever claimed (a start that failed, or an execution that died or
 * was never scheduled before its claim). `startCloudExecutionFor` starts one execution per
 * attempt and nothing else retries, so a pending cloud task whose marker is older than
 * `retryMinutes` has its marker cleared inside a re-reading transaction; that write fires the
 * trigger, which starts one new execution. After `maxRestarts` restarts the sweep stops, leaves
 * the marker, and writes why on the task, so a task nothing can claim is a visible dead end and
 * not a loop. Does nothing unless `config/placement.cloudJobEnabled` is true.
 */
export async function sweepStuckCloudTasks(
  now: Date = new Date(),
  config?: CloudJobConfig,
  limit = 500,
  /** Runs between the query and the transactions, so a test can change a task in that gap. */
  afterQuery?: () => Promise<void>,
): Promise<SweepResult> {
  const cfg = config ?? (await readCloudJobConfig());
  const result: SweepResult = { enabled: cfg.enabled, looked: 0, restarted: [], gaveUp: [] };
  if (!cfg.enabled) return result;

  const snapshot = await db
    .collection(COLLECTIONS.tasks)
    .where('runner', '==', 'cloud')
    .where('status', '==', 'pending')
    .limit(limit)
    .get();
  const cutoff = now.getTime() - cfg.retryMinutes * 60_000;
  await afterQuery?.();

  for (const doc of snapshot.docs) {
    result.looked += 1;
    // Every pending cloud task goes through the transaction, which is the one place that decides:
    // it re-reads the task, so a decision here made on a stale read could not be acted on.
    const outcome = await db.runTransaction(async (tx) => {
      const task = (await tx.get(doc.ref)).data() as TaskDoc<Timestamp> | undefined;
      const at = task?.cloudExecution?.claimedAt?.toMillis?.();
      if (!task || task.runner !== 'cloud' || task.status !== 'pending' || at === undefined || at >= cutoff) {
        return 'skip' as const;
      }
      const restarts = task.cloudRestarts ?? 0;
      const waited = Math.round((now.getTime() - at) / 60_000);
      if (restarts >= cfg.maxRestarts) {
        const reason = `gave up after ${restarts} restarts; no execution claimed it${task.cloudExecutionError ? ` (last start error: ${task.cloudExecutionError.slice(0, 200)})` : ''}`;
        if (task.cloudRestartReason === reason) return 'skip' as const;
        tx.update(doc.ref, { cloudRestartReason: reason });
        return 'gave_up' as const;
      }
      tx.update(doc.ref, {
        cloudExecution: FieldValue.delete(),
        cloudRestarts: restarts + 1,
        cloudRestartReason: `restart ${restarts + 1} of ${cfg.maxRestarts}: nothing claimed the task ${waited} min after its execution was started${task.cloudExecutionError ? ` (start error: ${task.cloudExecutionError.slice(0, 200)})` : ''}`,
      });
      return 'restarted' as const;
    });
    if (outcome === 'restarted') result.restarted.push(doc.id);
    if (outcome === 'gave_up') result.gaveUp.push(doc.id);
  }
  if (result.restarted.length || result.gaveUp.length) {
    logger.warn('cloud task sweep', { restarted: result.restarted, gaveUp: result.gaveUp });
  }
  return result;
}
