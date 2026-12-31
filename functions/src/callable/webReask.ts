import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type RunDoc } from '@vid2lang/shared';
import { requireAllowlisted, requireOwnerAccount } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { db } from '../lib/firebase.js';
import { queueWebReask } from '../lib/tasks.js';

/**
 * The "try a subscription seat" button for a video the paid Gemini route refused.
 *
 * Two calls rather than one, because the button has to be *drawn* before it can be pressed:
 * `webReaskStatus` says whether the seat route is open, and `startWebReask` queues the single
 * worker task. Without the first, a reader would click, wait, and only then be told the
 * switch is off.
 *
 * ## Why this file may read the switch when `lib/` may not
 *
 * `gatewayFallback.test.ts` fences `runArm.ts`, `geminiEyes.ts`, `bloomwinnowVideo.ts` and
 * `gemini.ts` off from `videoSub`, for a stated reason: a reader there "would be dead code at
 * best, and at worst would put a channel list on a path that has no file to send". Both
 * halves are about the **routing** path, and neither applies to reading the switch in order
 * to describe it to a person. Nothing here chooses a channel; the worker still makes that
 * decision, re-reads the switch itself, and refuses on its own if it has since gone off --
 * so this read is advisory and the worker's is authoritative.
 *
 * That distinction is now asserted in the fence test rather than left to this comment,
 * because a fence narrowed silently by putting the read in an unlisted file is not a fence.
 */

async function videoSubOn(): Promise<boolean> {
  try {
    const snap = await db.collection('config').doc('bloomwinnow').get();
    const data = snap.data() ?? {};
    //: Both switches, as `bloomwinnow_video.video_sub_enabled` requires: `videoSub` alone
    //: means nothing, it only chooses between seats and the paid API once `video` is on.
    //: `=== true`, never truthiness -- an absent field is not `false`, and reading it as such
    //: is the bug this project has hit before.
    return data.video === true && data.videoSub === true;
  } catch (error) {
    //: Unreadable is not "off". Reported as unavailable with its own reason, so the button
    //: explains itself rather than claiming the owner switched something off.
    logger.warn('could not read the bloomwinnow switches', { error: String(error) });
    return false;
  }
}

export interface WebReaskStatusRequest {
  videoId: string;
  runId: string;
}

export interface WebReaskStatusResponse {
  /** Whether the button should be pressable. */
  available: boolean;
  /** Why not, for the disabled button's own words. Null when available. */
  why: string | null;
  /** Whether the one re-ask has already been used. */
  alreadyAsked: boolean;
}

export const webReaskStatus = onCall<WebReaskStatusRequest, Promise<WebReaskStatusResponse>>(
  CALLABLE_OPTIONS,
  async (request) => {
    await requireAllowlisted(request);
    const { videoId, runId } = request.data ?? {};
    if (!videoId || !runId) {
      throw new HttpsError('invalid-argument', 'videoId and runId are both required');
    }

    const existing = await db
      .collection(COLLECTIONS.tasks)
      .where('videoId', '==', videoId)
      .where('type', '==', 'gemini_web_reask')
      .limit(1)
      .get();
    if (!existing.empty) {
      return {
        available: false,
        why: 'A subscription seat has already been asked about this video once.',
        alreadyAsked: true,
      };
    }

    if (!(await videoSubOn())) {
      return {
        available: false,
        why: 'Subscriptions are switched off at the moment; try again later.',
        alreadyAsked: false,
      };
    }

    return { available: true, why: null, alreadyAsked: false };
  },
);

export interface StartWebReaskRequest {
  videoId: string;
  runId: string;
}

export interface StartWebReaskResponse {
  taskId: string;
}

export const startWebReask = onCall<StartWebReaskRequest, Promise<StartWebReaskResponse>>(
  CALLABLE_OPTIONS,
  async (request) => {
    await requireOwnerAccount(request);

    const { videoId, runId } = request.data ?? {};
    if (!videoId || !runId) {
      throw new HttpsError('invalid-argument', 'videoId and runId are both required');
    }

    const runRef = db
      .collection(COLLECTIONS.videos)
      .doc(videoId)
      .collection(COLLECTIONS.runs)
      .doc(runId);
    const run = (await runRef.get()).data() as RunDoc | undefined;
    if (!run) throw new HttpsError('not-found', 'no such run');

    //: Only a blocked run. Queueing this for any other run would have the worker download,
    //: upload and ask about a video whose report already exists.
    if (run.failureKind !== 'content_blocked') {
      throw new HttpsError(
        'failed-precondition',
        'this run was not refused on content, so there is nothing for a seat to retry',
      );
    }

    if (!(await videoSubOn())) {
      throw new HttpsError(
        'failed-precondition',
        'Subscriptions are switched off at the moment; try again later.',
      );
    }

    const taskId = await queueWebReask(videoId, runId, run.jobId);
    //: `null` means the once-only guard found an earlier task. Not an error the caller did
    //: anything to cause, but not a queue either, so it must not report a task id.
    if (!taskId) {
      throw new HttpsError(
        'already-exists',
        'A subscription seat has already been asked about this video once.',
      );
    }

    logger.info('web re-ask queued by hand', { videoId, runId, taskId });
    return { taskId };
  },
);
