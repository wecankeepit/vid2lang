import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import type { Engine } from '@vid2lang/shared';
import { requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { GEMINI_API_KEY } from '../lib/secrets.js';

/**
 * Arm A. Batch runs go through this Function rather than the browser so they proceed with
 * the tab closed and so the key never ships to the client; Firebase AI Logic in the browser
 * is reserved for the interactive quick preview on the new-job page.
 *
 * Phase 4 implements it: YouTube URL -> Gemini with structured output against the analysis
 * schema, clipping for videos past the length limit, retries, token accounting, then the
 * shared renderer and an upload to Storage.
 */
export interface RunGeminiArmRequest {
  videoId: string;
  jobId?: string | null;
}

export interface RunGeminiArmResponse {
  runId: string;
  engine: Engine;
  storagePath: string;
}

export const runGeminiArm = onCall<RunGeminiArmRequest, Promise<RunGeminiArmResponse>>(
  { ...CALLABLE_OPTIONS, secrets: [GEMINI_API_KEY], timeoutSeconds: 540, memory: '1GiB' },
  async (request) => {
    await requireOwnerAccount(request);
    const videoId = request.data?.videoId;
    if (!videoId) throw new HttpsError('invalid-argument', 'videoId is required');

    logger.info('runGeminiArm called', { videoId, jobId: request.data?.jobId ?? null });
    throw new HttpsError('unimplemented', 'Arm A lands in PLAN.md Phase 4.');
  },
);
