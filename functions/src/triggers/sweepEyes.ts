import { onSchedule } from 'firebase-functions/v2/scheduler';
import { REGION } from '../lib/options.js';
import { runEyesSweep } from '../lib/eyesSweep.js';

/**
 * Delete an eyes request's uploaded media once the request is over, and expire stored
 * results at 30 days. The decisions are in `lib/eyesSweep.ts`, where a test can reach them.
 */
export const sweepEyes = onSchedule(
  { schedule: 'every 24 hours', region: REGION, timeoutSeconds: 540, memory: '512MiB' },
  async () => {
    await runEyesSweep();
  },
);
