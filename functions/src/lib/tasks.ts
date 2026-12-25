import { Timestamp } from 'firebase-admin/firestore';
import { COLLECTIONS, type TaskDoc } from '@vid2lang/shared';
import { db } from './firebase.js';
import { placementForRun, type Placement } from './placement.js';

/**
 * A task for the local worker.
 *
 * Written by Functions and claimed by the worker; the queue is Firestore rather than a
 * broker because the worker is a laptop that comes and goes, and a task sitting in a
 * collection until someone starts the worker is exactly the behaviour wanted.
 */
export function newTask(
  taskId: string,
  type: TaskDoc['type'],
  videoId: string,
  jobId: string,
  runId: string | null,
  now: Timestamp,
  /**
   * Whose task this is and where it runs (`placement.ts`). Left out for the owner, so his
   * documents stay byte-identical: the keys are added only when there is something to say.
   */
  placement: Placement = {},
): TaskDoc<Timestamp> & Placement {
  return {
    taskId,
    type,
    videoId,
    jobId,
    runId,
    status: 'pending',
    claimedBy: null,
    claimedAt: null,
    heartbeatAt: null,
    attempts: 0,
    payload: {},
    createdAt: now,
    error: null,
    ...(placement.uid ? { uid: placement.uid } : {}),
    ...(placement.runner ? { runner: placement.runner } : {}),
  };
}

/**
 * Queue the Arm A-prime file path for a run Gemini refused to fetch, unless one is already
 * waiting.
 *
 * Idempotent on purpose: `onRunCreated` has `retry: false` but a redelivery is still
 * possible, and a second task for the same run would download and upload the same video
 * twice and bill for it twice.
 */
export async function queueFileAnalysis(
  videoId: string,
  runId: string,
  jobId: string | null,
): Promise<string | null> {
  const tasks = db.collection(COLLECTIONS.tasks);

  const existing = await tasks
    .where('runId', '==', runId)
    .where('type', '==', 'gemini_file_analyze')
    .where('status', 'in', ['pending', 'claimed', 'running'])
    .limit(1)
    .get();
  if (!existing.empty) return existing.docs[0]!.id;

  const ref = tasks.doc();
  await ref.set(
    newTask(ref.id, 'gemini_file_analyze', videoId, jobId ?? '', runId, Timestamp.now(), await placementForRun(videoId, runId, jobId)),
  );
  return ref.id;
}

/**
 * Queue the eyes half of an agentic run.
 *
 * Deduplicated like `queueFileAnalysis`: event delivery is at-least-once, and a second task
 * for the same run would pay Neon to describe the same film twice. The guard is the query,
 * not a flag on the task, because a crashed worker's task is released back to `pending` and
 * must still be findable.
 */
export async function queueAgenticEyes(
  videoId: string,
  runId: string,
  jobId: string | null,
): Promise<string | null> {
  const tasks = db.collection(COLLECTIONS.tasks);

  const existing = await tasks
    .where('runId', '==', runId)
    .where('type', '==', 'agentic_eyes')
    .where('status', 'in', ['pending', 'claimed', 'running'])
    .limit(1)
    .get();
  if (!existing.empty) return existing.docs[0]!.id;

  const ref = tasks.doc();
  await ref.set(newTask(ref.id, 'agentic_eyes', videoId, jobId ?? '', runId, Timestamp.now(), await placementForRun(videoId, runId, jobId)));
  return ref.id;
}
