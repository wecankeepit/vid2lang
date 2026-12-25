import { Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  WORKER_STALE_AFTER_SECONDS,
  paysForOwnAi,
  type Connections,
  type TimeLike,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { owner as readOwner } from './owner.js';

/**
 * When a user's machine is off, their waiting work moves to the cloud
 * (docs/MULTI-USER.md §3.4, "after stage 4").
 *
 * A task that names `local` (or no runner at all, which is the original local worker) and has
 * sat `pending` for longer than a threshold, while the machine it is waiting on has not been
 * heard from, is re-targeted to `cloud` **if its user has OpenRouter connected**. Without that
 * there is nobody to pay for the cloud's AI, so the work waits for the machine, as it should.
 * The owner is included once an OpenRouter account is connected.
 *
 * **Off until the cloud worker exists.** Re-targeting a task to a runner nobody is running
 * strands it, so nothing here acts unless `config/placement.takeoverEnabled` is `true`. The
 * manager turns it on when a cloud worker is claiming `cloud` tasks. Until then this function
 * runs, reads, and reports what it would have moved.
 *
 * Config, read each pass so changing it is data, not a deploy (`config/placement`):
 *   takeoverEnabled          false
 *   takeoverAfterMinutes     10
 *   heartbeatStaleSeconds    WORKER_STALE_AFTER_SECONDS
 *
 * What it will not do, each pinned by a test:
 *  - move a task a worker has claimed (the move is a transaction that re-reads the task);
 *  - move anything while the machine's heartbeat is fresh, however long the task has waited,
 *    because a busy machine is not an offline one;
 *  - move a task that is not `pending`, or already `cloud`, or for a user with no OpenRouter.
 */

export interface PlacementConfig {
  takeoverEnabled: boolean;
  takeoverAfterMinutes: number;
  heartbeatStaleSeconds: number;
}

export const DEFAULT_PLACEMENT_CONFIG: PlacementConfig = {
  takeoverEnabled: false,
  takeoverAfterMinutes: 10,
  heartbeatStaleSeconds: WORKER_STALE_AFTER_SECONDS,
};

function positive(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback;
}

export async function readPlacementConfig(): Promise<PlacementConfig> {
  try {
    const data = (await db.doc('config/placement').get()).data() ?? {};
    return {
      takeoverEnabled: data.takeoverEnabled === true,
      takeoverAfterMinutes: positive(data.takeoverAfterMinutes, DEFAULT_PLACEMENT_CONFIG.takeoverAfterMinutes),
      heartbeatStaleSeconds: positive(data.heartbeatStaleSeconds, DEFAULT_PLACEMENT_CONFIG.heartbeatStaleSeconds),
    };
  } catch {
    // Unreadable config is "off": a takeover is something to do on purpose.
    return DEFAULT_PLACEMENT_CONFIG;
  }
}

export interface Heartbeat {
  machineId: string | null;
  lastSeenAt: Date | null;
}

/** Every document in `workers/`: never a lookup by host, which changes with DHCP. */
export async function readHeartbeats(): Promise<Heartbeat[]> {
  const snapshot = await db.collection(COLLECTIONS.workers).get();
  return snapshot.docs.map((doc) => {
    const data = doc.data() as { machineId?: unknown; lastSeenAt?: unknown };
    const seen = data.lastSeenAt;
    return {
      machineId: typeof data.machineId === 'string' && data.machineId ? data.machineId : null,
      lastSeenAt: seen instanceof Timestamp ? seen.toDate() : seen instanceof Date ? seen : null,
    };
  });
}

/**
 * Whether the machine a task is waiting on is offline.
 *
 * A task with no `runner` waits on the original mini: the heartbeat documents with no
 * `machineId`, of which there may be several (the same host has written under more than one
 * name). `local:<id>` waits on documents naming that id. **No document at all counts as
 * offline**: a machine that has never reported cannot be waited for.
 */
export function machineOffline(
  runner: string | undefined,
  heartbeats: readonly Heartbeat[],
  now: Date,
  staleSeconds: number,
): boolean {
  const wanted = runner && runner.startsWith('local:') ? runner.slice('local:'.length) : null;
  const seen = heartbeats
    .filter((beat) => (wanted === null ? beat.machineId === null : beat.machineId === wanted))
    .flatMap((beat) => (beat.lastSeenAt ? [beat.lastSeenAt.getTime()] : []));
  if (!seen.length) return true;
  return now.getTime() - Math.max(...seen) >= staleSeconds * 1000;
}

export type TakeoverSkip =
  | 'not_pending'
  | 'claimed'
  | 'already_cloud'
  | 'too_young'
  | 'unknown_runner'
  | 'no_openrouter'
  | 'machine_online';

interface TaskLike {
  status?: unknown;
  claimedBy?: unknown;
  runner?: unknown;
  createdAt?: unknown;
}

/** The pure decision for one task. `null` means: move it. */
export function takeoverSkip(
  task: TaskLike,
  ownAi: boolean,
  heartbeats: readonly Heartbeat[],
  now: Date,
  config: PlacementConfig,
): TakeoverSkip | null {
  if (task.status !== 'pending') return 'not_pending';
  if (task.claimedBy) return 'claimed';
  const runner = typeof task.runner === 'string' && task.runner ? task.runner : undefined;
  if (runner === 'cloud') return 'already_cloud';
  if (runner !== undefined && !runner.startsWith('local:')) return 'unknown_runner';
  const created = task.createdAt instanceof Timestamp ? task.createdAt.toDate() : null;
  if (!created || now.getTime() - created.getTime() < config.takeoverAfterMinutes * 60_000) return 'too_young';
  if (!ownAi) return 'no_openrouter';
  if (!machineOffline(runner, heartbeats, now, config.heartbeatStaleSeconds)) return 'machine_online';
  return null;
}

export interface TakeoverResult {
  enabled: boolean;
  looked: number;
  moved: string[];
  wouldMove: string[];
  skipped: Partial<Record<TakeoverSkip, number>>;
}

/**
 * The move, as a transaction that looks at the task again: a worker may have claimed it, or
 * another pass moved it, between the query that found it and now.
 */
export async function moveTask(
  ref: FirebaseFirestore.DocumentReference,
  ownAi: boolean,
  uid: string | null,
  heartbeats: readonly Heartbeat[],
  now: Date,
  config: PlacementConfig,
): Promise<boolean> {
  return db.runTransaction(async (tx) => {
    const fresh = await tx.get(ref);
    const current = fresh.data() as (TaskLike & { runner?: unknown }) | undefined;
    if (!current || takeoverSkip(current, ownAi, heartbeats, now, config) !== null) return false;
    const from = typeof current.runner === 'string' && current.runner ? current.runner : 'mini';
    tx.update(ref, {
      runner: 'cloud',
      takenOverAt: Timestamp.fromDate(now),
      takenOverFrom: from,
      // The cloud worker has no "owner" to default to; it is told whose the task is.
      ...(uid ? { uid } : {}),
    });
    return true;
  });
}

/** One pass. Safe to run any number of times: a moved task is `cloud` and is never moved again. */
export async function sweepOfflineTasks(now: Date = new Date(), limit = 500): Promise<TakeoverResult> {
  const config = await readPlacementConfig();
  const result: TakeoverResult = { enabled: config.takeoverEnabled, looked: 0, moved: [], wouldMove: [], skipped: {} };
  const skip = (why: TakeoverSkip) => {
    result.skipped[why] = (result.skipped[why] ?? 0) + 1;
  };

  const pending = await db.collection(COLLECTIONS.tasks).where('status', '==', 'pending').limit(limit).get();
  if (pending.empty) return result;
  const heartbeats = await readHeartbeats();

  // Whose each task is, resolved once per user per pass.
  const payers = new Map<string, boolean>();
  let ownerUid: string | undefined;
  const payerFor = async (uid: string | undefined): Promise<{ uid: string | null; ownAi: boolean }> => {
    let resolved = uid;
    if (!resolved) {
      if (ownerUid === undefined) {
        try {
          ownerUid = (await readOwner()).uid;
        } catch {
          ownerUid = '';
        }
      }
      resolved = ownerUid || undefined;
    }
    if (!resolved) return { uid: null, ownAi: false };
    let ownAi = payers.get(resolved);
    if (ownAi === undefined) {
      const user = (await db.collection(COLLECTIONS.users).doc(resolved).get()).data() as
        | { connections?: Connections<TimeLike> | null }
        | undefined;
      ownAi = paysForOwnAi(user, now);
      payers.set(resolved, ownAi);
    }
    return { uid: resolved, ownAi };
  };

  for (const doc of pending.docs) {
    result.looked += 1;
    const task = doc.data() as TaskLike & { uid?: unknown; runner?: unknown };
    const { uid, ownAi } = await payerFor(typeof task.uid === 'string' && task.uid ? task.uid : undefined);
    const why = takeoverSkip(task, ownAi, heartbeats, now, config);
    if (why) {
      skip(why);
      continue;
    }
    if (!config.takeoverEnabled) {
      result.wouldMove.push(doc.id);
      continue;
    }
    const moved = await moveTask(doc.ref, ownAi, uid, heartbeats, now, config);
    if (moved) result.moved.push(doc.id);
    else skip('claimed');
  }

  if (result.moved.length || result.wouldMove.length) {
    logger.info('offline takeover', {
      enabled: result.enabled,
      moved: result.moved.length,
      wouldMove: result.wouldMove.length,
      skipped: result.skipped,
    });
  }
  return result;
}
