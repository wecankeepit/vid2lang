import {
  COLLECTIONS,
  bucketOf,
  effectiveConnections,
  type Bucket,
  type Connections,
  type TimeLike,
} from '@vid2lang/shared';
import { db } from './firebase.js';


export interface Placement {
  uid?: string;
  runner?: string;
}

type PlacementUser = {
  owner?: boolean;
  connections?: Connections<TimeLike> | null;
} | null | undefined;

/** The pure half: a user document in, the fields to add to their tasks out. */
export function placementOf(uid: string | null | undefined, user: PlacementUser, now: Date = new Date()): Placement {
  if (!uid || !user || user.owner === true) return {};
  const connections = effectiveConnections(user);
  const bucket: Bucket = bucketOf(connections, now);
  if (bucket === 'none') return {};
  if (bucket === 'i') return { uid, runner: 'cloud' };
  const machineId = connections.bloomwinnow?.machineId;
  return typeof machineId === 'string' && machineId
    ? { uid, runner: `local:${machineId}` }
    : { uid };
}

/** The placement for tasks made on behalf of `uid`. A user that cannot be read is the owner's. */
export async function placementFor(uid: string | null | undefined): Promise<Placement> {
  if (!uid) return {};
  try {
    const snapshot = await db.collection(COLLECTIONS.users).doc(uid).get();
    return placementOf(uid, snapshot.exists ? (snapshot.data() as PlacementUser) : null);
  } catch {
    // An unreadable user is placed as before. Failing to create a task over this would turn a
    // read error into a lost job; the owner's behaviour is the one that is known to work.
    return {};
  }
}

/** The placement for a task that belongs to a job: that job's owner's. */
export async function placementForJob(jobId: string | null | undefined): Promise<Placement> {
  if (!jobId) return {};
  try {
    const job = await db.collection(COLLECTIONS.jobs).doc(jobId).get();
    const ownerUid = (job.data() as { ownerUid?: unknown } | undefined)?.ownerUid;
    return typeof ownerUid === 'string' ? placementFor(ownerUid) : {};
  } catch {
    return {};
  }
}

/**
 * The placement for a task that belongs to a run: the run's own `ownerUid` when it has one (a
 * rerun has no job), else its job's owner, else the `jobId` the caller already holds.
 */
export async function placementForRun(
  videoId: string,
  runId: string | null | undefined,
  jobId?: string | null,
): Promise<Placement> {
  if (runId) {
    try {
      const run = await db.collection(COLLECTIONS.videos).doc(videoId).collection(COLLECTIONS.runs).doc(runId).get();
      const data = run.data() as { ownerUid?: unknown; jobId?: unknown } | undefined;
      if (typeof data?.ownerUid === 'string' && data.ownerUid) return placementFor(data.ownerUid);
      if (typeof data?.jobId === 'string' && data.jobId) return placementForJob(data.jobId);
    } catch {
      // Falls through to the job the caller passed.
    }
  }
  return placementForJob(jobId);
}
