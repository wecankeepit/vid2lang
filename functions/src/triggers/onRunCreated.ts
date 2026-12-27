import { onDocumentCreated } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type RunDoc } from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { BLOOMWINNOW_KEY, GEMINI_API_KEY } from '../lib/secrets.js';
import { runGeminiFor } from '../lib/runArm.js';

/**
 * The dispatcher for Arm A.
 *
 * `createJob` writes run documents and stops; this picks them up. Going through a trigger
 * rather than having the callable do the work is the whole reason Arm A lives in a Function:
 * a twenty-video job proceeds with the browser closed.
 *
 * Two constraints shape the options below.
 *
 * **Concurrency.** The Gemini key is on the free tier — low requests per minute, and 8 hours
 * of YouTube ingestion a day. A twenty-video job that fanned out into twenty simultaneous
 * calls would spend the whole allowance in a burst and get rate-limited for its trouble.
 * `maxInstances × concurrency` is the project-wide ceiling on runs in flight; two is
 * deliberately conservative and is the number to raise once there is billing.
 *
 * **Idempotency.** Event delivery is at-least-once, so this handler will sometimes run twice
 * for one write. `runGeminiFor` claims the run in a transaction and returns immediately if
 * it is not claimable, which turns a duplicate delivery into a no-op rather than a second
 * bill.
 */

/** Runs in flight project-wide. Raise once the key has billing behind it. */
export const MAX_CONCURRENT_RUNS = 2;

export const onRunCreated = onDocumentCreated(
  {
    document: `${COLLECTIONS.videos}/{videoId}/${COLLECTIONS.runs}/{runId}`,
    region: REGION,
    secrets: [GEMINI_API_KEY, BLOOMWINNOW_KEY],
    maxInstances: MAX_CONCURRENT_RUNS,
    concurrency: 1,
    /**
     * 540 seconds is the hard ceiling for event-driven functions — the platform rejects a
     * deployment asking for more ("timeoutSeconds must be between 0 and 540 for
     * event-handling functions"). A single short video is comfortably inside it, and a
     * chunked three-hour video may not be: those are several Gemini calls in series. When
     * that becomes real, the work moves behind Cloud Tasks (`onTaskDispatched`, which is
     * HTTP-backed and allows longer), leaving this trigger to do nothing but enqueue.
     * `runGeminiFor` warns on the run document when a plan looks likely to run over.
     */
    timeoutSeconds: 540,
    memory: '1GiB',
    retry: false,
  },
  async (event) => {
    const run = event.data?.data() as RunDoc | undefined;
    if (!run) return;

    // Arm B is the worker's job; it claims a twelvelabs_analyze task from the queue instead.
    // Agentic runs start here too — the analysis is Arm A's, and the eyes half is queued
    // onto the worker from inside `runGeminiFor`.
    if (run.engine !== 'gemini' && run.engine !== 'agentic') return;

    const { videoId, runId } = event.params;
    logger.info('dispatching arm A', { videoId, runId, jobId: run.jobId, kind: run.engine });

    await runGeminiFor({ videoId, runId }, GEMINI_API_KEY.value(), run.engine);
  },
);
