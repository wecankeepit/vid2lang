import { onSchedule } from 'firebase-functions/v2/scheduler';
import { REGION } from '../lib/options.js';
import { sweepStuckCloudTasks } from '../lib/cloudJob.js';

/**
 * Every five minutes: clear the start marker on a cloud task nothing has claimed for
 * `config/placement.cloudJobRetryMinutes` (default 15), so `startCloudJob` starts another
 * execution, up to `cloudJobMaxRestarts` (default 3) times. Does nothing until
 * `config/placement.cloudJobEnabled` is true; see `lib/cloudJob.ts`.
 */
export const sweepCloudTasks = onSchedule(
  { schedule: 'every 5 minutes', region: REGION, maxInstances: 1, timeoutSeconds: 120, memory: '256MiB' },
  async () => {
    await sweepStuckCloudTasks();
  },
);
