import { onDocumentWritten } from 'firebase-functions/v2/firestore';
import { COLLECTIONS, type TaskDoc } from '@vid2lang/shared';
import { REGION } from '../lib/options.js';
import { startCloudExecutionFor } from '../lib/cloudJob.js';

/**
 * Start a cloud worker execution when a task is aimed at `cloud` (a creator wrote it there, or
 * the offline takeover moved it). Does nothing until `config/placement.cloudJobEnabled` is true;
 * see `lib/cloudJob.ts`, which also says what IAM the call needs.
 */
export const startCloudJob = onDocumentWritten(
  { document: `${COLLECTIONS.tasks}/{taskId}`, region: REGION, memory: '256MiB', timeoutSeconds: 60 },
  async (event) => {
    const after = event.data?.after.data() as TaskDoc<unknown> | undefined;
    await startCloudExecutionFor(event.params.taskId, after);
  },
);
