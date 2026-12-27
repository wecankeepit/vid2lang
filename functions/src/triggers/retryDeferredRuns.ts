import { onSchedule } from 'firebase-functions/v2/scheduler';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type RunDoc } from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { BLOOMWINNOW_KEY, GEMINI_API_KEY } from '../lib/secrets.js';
import { db } from '../lib/firebase.js';
import { runGeminiFor } from '../lib/runArm.js';
import { MAX_CONCURRENT_RUNS } from './onRunCreated.js';

/**
 * Pick up runs that were parked — for quota, or for budget.
 *
 * `onRunCreated` only fires when a run document is written, so a run held back by a rate
 * limit or a spend cap would sit there forever without something to come back for it. This is
 * that something: it hands them to the same executor, which re-claims them transactionally
 * and re-checks the budget before spending anything.
 *
 * Deliberately small per pass. Both reasons a run gets parked are "there is not enough room
 * right now", so sweeping the whole backlog at once would only reproduce the condition.
 */

const SWEEP_LIMIT = MAX_CONCURRENT_RUNS;

export const retryDeferredRuns = onSchedule(
  {
    schedule: 'every 15 minutes',
    region: REGION,
    secrets: [GEMINI_API_KEY, BLOOMWINNOW_KEY],
    maxInstances: 1,
    timeoutSeconds: 540,
    memory: '1GiB',
  },
  async () => {
    const now = new Date();
    const [deferred, paused] = await Promise.all([
      db
        .collectionGroup(COLLECTIONS.runs)
        .where('stage', '==', 'deferred')
        .where('retryAfter', '<=', now)
        .orderBy('retryAfter')
        .limit(SWEEP_LIMIT)
        .get(),
      // Paused runs have no clock to wait for: they resume when the cap is raised or the
      // month turns over, and the executor's own budget check is what decides which.
      db
        .collectionGroup(COLLECTIONS.runs)
        .where('stage', '==', 'paused')
        .limit(SWEEP_LIMIT)
        .get(),
    ]);

    const documents = [...deferred.docs, ...paused.docs].slice(0, SWEEP_LIMIT);
    if (!documents.length) return;
    logger.info('reconsidering parked runs', {
      deferred: deferred.size,
      paused: paused.size,
    });

    for (const document of documents) {
      const run = document.data() as RunDoc;
      if (run.engine !== 'gemini') continue;
      const videoId = document.ref.parent.parent?.id;
      if (!videoId) continue;
      await runGeminiFor({ videoId, runId: document.id }, GEMINI_API_KEY.value());
    }
  },
);
