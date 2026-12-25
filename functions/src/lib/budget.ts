import { Timestamp } from 'firebase-admin/firestore';
import { logger } from 'firebase-functions';
import {
  COLLECTIONS,
  EYES_SPEND,
  capFor,
  eyesMonth,
  checkBudget,
  kindsBillingTo,
  monthStart,
  potShareUsd,
  runBilled,
  type BudgetVerdict,
  type Engine,
  type RunDoc,
} from '@vid2lang/shared';
import { db } from './firebase.js';
import { owner } from './owner.js';

/**
 * What one engine has cost this month, and whether the next run fits.
 *
 * Derived from the run documents rather than a counter: a counter drifts, misses runs that
 * billed before failing, and cannot be checked. Summing what the runs recorded is slower and
 * always right, and at this project's scale "slower" is one indexed query per dispatch.
 */

/**
 * `excludeRunId` keeps a run from counting itself.
 *
 * The dispatcher claims a run — which moves it to `analyzing`, a billed stage — before
 * checking the budget, and the run already carries its own estimate from job creation. Left
 * in, it appears once as spend and once as what the run would add, so a cap behaves as though
 * it were smaller than it says. With a cap of $0 the outcome is the same either way, which is
 * exactly why it would have gone unnoticed.
 */
export async function spentThisMonthUsd(
  engine: Engine,
  { now = new Date(), excludeRunId }: { now?: Date; excludeRunId?: string } = {},
): Promise<number> {
  const since = Timestamp.fromDate(monthStart(now));
  /**
   * `in`, not `==`, because **`engine` on a run is the report kind, not the budget**.
   *
   * An agentic run calls Gemini's models on Gemini's key and spends from the Gemini cap, but
   * it is written with `engine: 'agentic'`, so an equality filter counted none of it: $7.2070
   * of agentic against $3.5611 of gemini in November, invisible to a cap that is supposed to
   * describe one AI Studio prepay balance.
   *
   * The existing `runs` COLLECTION_GROUP index on (engine, startedAt) serves this. Firestore
   * runs `in` as a disjunction of equality queries, each using that same index, so no new
   * index is needed — verified against production rather than assumed. A collection-group
   * query on `engine` *alone* would need a single-field COLLECTION_GROUP index that does not
   * exist, which is what an ad hoc query without the date range hits.
   */
  const snapshot = await db
    .collectionGroup(COLLECTIONS.runs)
    .where('engine', 'in', kindsBillingTo(engine))
    .where('startedAt', '>=', since)
    .get();

  let total = 0;
  for (const document of snapshot.docs) {
    const run = document.data() as RunDoc;
    if (run.runId === excludeRunId) continue;
    /**
     * A run for a user with their own means is billed to them, not to this pot. `ownerUid` is
     * written only for such a user (`placement.ts`), so a run without it, which is every run
     * before multi-user and every owner's run, is summed exactly as it always was
     * (docs/USER-SPEND.md).
     */
    if (run.ownerUid) continue;
    /**
     * A failure Google did not charge for is not spend.
     *
     * `failed` is in the billed stages because a run can fail *after* a billed response —
     * `invalid_output` is exactly that — so the stage alone cannot answer it and the failure
     * kind has to. Three content-blocked runs held $0.52 of a $25 cap on 2026-10-09 against
     * requests that returned 400, and Google's billing documentation says a 400 is not
     * charged. The rule lives in `runBilled` so this sum and anything else that totals cost
     * cannot drift apart; what counts and why is documented on `UNBILLED_FAILURE_KINDS`.
     */
    if (!runBilled(run)) continue;
    total += potShareUsd(run.usage?.estimatedCostUsd ?? 0, run.usage?.ledgeredUsd);
  }
  return total + (await eyesSpentThisMonthUsd(engine, now));
}

/**
 * What the eyes API has billed this month, for the budget it shares with everything else.
 *
 * **Eyes requests are not runs.** They have no job and no run document, so the sum
 * above could never see them: a month of $20 in runs and $4 of eyes spend read as $20, and a
 * $2 window was admitted against a $25 cap that was already $1 short. They are written by the
 * worker into `eyesSpend/{eyesId}__{attempt}`, one document per attempt (a `fresh` or a retry
 * reuses the request's id, which is why the ledger is not a field on the request).
 *
 * Eyes paid calls go to Gemini on the Gemini key, so only that engine's budget carries them.
 * A single-field equality on a top-level collection is automatically indexed.
 */
export async function eyesSpentThisMonthUsd(engine: Engine, now: Date = new Date()): Promise<number> {
  if (engine !== 'gemini') return 0;
  const snapshot = await db.collection(EYES_SPEND).where('month', '==', eyesMonth(now)).get();
  let total = 0;
  for (const document of snapshot.docs) {
    const data = document.data() as { paidUsd?: unknown; ledgeredUsd?: unknown; billedToUid?: unknown };
    // An attempt a user's own means paid for is theirs, not the pot's (docs/USER-SPEND.md).
    if (typeof data.billedToUid === 'string' && data.billedToUid) continue;
    const paid = data.paidUsd;
    if (typeof paid === 'number' && Number.isFinite(paid) && paid > 0) total += potShareUsd(paid, data.ledgeredUsd);
  }
  return total;
}

/**
 * The cap from the owner's settings.
 *
 * The cap is pinned to one account deliberately: the family share a pot rather than each
 * holding a budget, so `spentThisMonthUsd` sums across every owner and the ceiling comes from
 * one place. This used to read the first allowlisted account, which was the same thing while
 * there was one of them and an arbitrary choice once there were four.
 *
 * Lets `owner()` throw rather than catching it. `budgetVerdict` already fails closed on a
 * budget it cannot evaluate and reports `budget.unreadable` distinct from over budget — so
 * an ambiguous owner holds runs with an accurate reason instead of silently enforcing
 * somebody else's ceiling.
 */
export async function capForEngine(engine: Engine): Promise<number> {
  // Reads the owner's document, never the caller's, and that is the contract rather than an
  // implementation detail: every account carries a `monthlySpendCapUsd` because
  // `onUserCreated` writes the default, and on a non-owner it is dormant data. Changing this
  // to read the caller would turn three inert defaults into three real caps without anyone
  // deciding to. See the field's own comment in `types/firestore.ts`.
  const { user } = await owner();
  return capFor(engine, user.settings?.monthlySpendCapUsd);
}

export async function budgetVerdict(
  engine: Engine,
  wouldAddUsd: number,
  { now = new Date(), excludeRunId }: { now?: Date; excludeRunId?: string } = {},
): Promise<BudgetVerdict & { unknown?: boolean }> {
  let spent: number;
  let cap: number;
  try {
    [spent, cap] = await Promise.all([
      spentThisMonthUsd(engine, { now, excludeRunId }),
      capForEngine(engine),
    ]);
  } catch (error) {
    /**
     * A spend guard that cannot read the spend must not shrug and carry on. Failing closed
     * is the only safe direction — an index still building, or Firestore unavailable, is
     * not evidence that there is room in the budget. The reason has to say the budget was
     * unreadable rather than exceeded, because the fix is completely different.
     */
    const message = error instanceof Error ? error.message : String(error);
    logger.error('could not evaluate the budget', { engine, message });
    return {
      allowed: false,
      spentUsd: 0,
      capUsd: 0,
      wouldAddUsd,
      remainingUsd: 0,
      unknown: true,
      reason: `Could not read this month's ${engine} spend, so the run is held rather than risked: ${message.slice(0, 200)}`,
    };
  }

  const verdict = checkBudget(spent, cap, wouldAddUsd);
  if (!verdict.allowed) {
    logger.warn('run held back by the monthly cap', {
      engine,
      spentUsd: verdict.spentUsd,
      capUsd: verdict.capUsd,
      wouldAddUsd,
    });
  }
  return verdict;
}
