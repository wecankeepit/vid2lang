import {
  COLLECTIONS,
  paysForOwnAi,
  type Connections,
  type TimeLike,
} from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * Whose a task is and where it runs (docs/MULTI-USER.md §2, §3.4).
 *
 * Two optional fields on a task, written when Functions creates it:
 *
 *  - `uid`: the account that asked, so the worker reads *that* user's connections and keys and
 *    writes spend to *that* user's ledger. **Absent means the deployment's owner**, which is
 *    every task written before multi-user and every task the owner makes now.
 *  - `runner`: `cloud`, or `local:<machineId>`. **Absent means the original local worker**, as the
 *    daemon's `runner_may_claim` reads it.
 *
 * **The owner's tasks are written exactly as they always were**: no `uid`, no `runner`, not
 * even an `undefined` key (a Firestore write of one throws, and a spread of an empty object is
 * how none is added). That is what keeps his documents byte-identical, and it is pinned by a
 * test that compares the whole document.
 *
 * Who gets what: someone with a valid OpenRouter connection of their own gets `uid` and the
 * cloud runner. Everyone else gets nothing, because their work runs on the owner's setup.
 * Stamping such a task with a `uid` would tell the worker to look for a connection that is not
 * there and fail what works today.
 */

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
  return paysForOwnAi(user, now) ? { uid, runner: 'cloud' } : {};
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
