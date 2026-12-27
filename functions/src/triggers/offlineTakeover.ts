import { onSchedule } from 'firebase-functions/v2/scheduler';
import { REGION } from '../lib/options.js';
import { sweepOfflineTasks } from '../lib/offlineTakeover.js';

/**
 * Every five minutes: move a bucket iii user's long-waiting tasks to the cloud when their
 * machine is offline. Does nothing until `config/placement.takeoverEnabled` is true; see
 * `lib/offlineTakeover.ts`.
 */
export const offlineTakeover = onSchedule(
  { schedule: 'every 5 minutes', region: REGION, maxInstances: 1, timeoutSeconds: 120, memory: '256MiB' },
  async () => {
    await sweepOfflineTasks();
  },
);
