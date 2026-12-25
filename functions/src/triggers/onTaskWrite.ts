import { onDocumentWritten } from 'firebase-functions/v2/firestore';
import { logger } from 'firebase-functions';
import { COLLECTIONS, type TaskDoc } from '@vid2lang/shared';
import { REGION } from '../lib/options.js';

/**
 * Firestore is the queue and the status channel between the browser and the local worker;
 * neither ever talks to the other directly. This trigger is the third participant: it keeps
 * `jobs/{jobId}.counts` in step as tasks move through the worker, so the job monitor reads
 * one document instead of watching every task.
 *
 * Phase 3 implements the roll-up.
 */
export const onTaskWrite = onDocumentWritten(
  { document: `${COLLECTIONS.tasks}/{taskId}`, region: REGION },
  async (event) => {
    const before = event.data?.before.data() as TaskDoc | undefined;
    const after = event.data?.after.data() as TaskDoc | undefined;
    if (before?.status === after?.status) return;

    logger.debug('task status changed', {
      taskId: event.params.taskId,
      from: before?.status ?? null,
      to: after?.status ?? null,
    });
  },
);
