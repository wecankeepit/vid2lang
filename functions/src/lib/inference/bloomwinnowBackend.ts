import {
  askTextAndWait as clientAskTextAndWait,
  type TextAnswer,
  type TextAsk,
} from '../bloomwinnow.js';
import {
  askVideo as clientAskVideo,
  measureVideo as clientMeasureVideo,
  readVideoJob as clientReadVideoJob,
  type VideoJob,
  type VideoMeasurement,
  type VideoSpec,
} from '../bloomwinnowVideo.js';
import type { InferenceBackend } from './router.js';

/**
 * The only backend in stage 1: bloomwinnow, through the two clients that already exist.
 *
 * It adds nothing and removes nothing. Every method hands its arguments to the client
 * unchanged and returns what the client returned, so the requests on the wire are the ones
 * the call sites made before there was a router. `test/inferenceRouterGolden.test.ts` holds
 * that to account against request bodies captured from the code as it stood before.
 *
 * The OpenRouter backend (docs/MULTI-USER.md §3.3) is stage 3 and registers beside this one.
 */
export const bloomwinnowBackend: InferenceBackend = {
  name: 'bloomwinnow',
  askTextAndWait: (ask: TextAsk, deadlineMs: number): Promise<TextAnswer> =>
    clientAskTextAndWait(ask, deadlineMs),
  askVideo: (spec: VideoSpec, waitSeconds?: number): Promise<VideoJob> =>
    clientAskVideo(spec, waitSeconds),
  readVideoJob: (videoId: string, waitSeconds?: number): Promise<VideoJob> =>
    clientReadVideoJob(videoId, waitSeconds),
  measureVideo: (spec: VideoSpec): Promise<VideoMeasurement> => clientMeasureVideo(spec),
};
