/**
 * Cloud Functions entry point. Every export here becomes a deployed function, so keep this
 * file a manifest and nothing else — anything imported at module scope runs on every cold
 * start of every function in the codebase.
 */
import { applyGlobalOptions } from './lib/options.js';

applyGlobalOptions();

export { filmotSearch } from './callable/filmotSearch.js';
export { expandUrl } from './callable/expandUrl.js';
export { createJob } from './callable/createJob.js';
export {
  createApiKey,
  listApiKeysCallable,
  revokeApiKeyCallable,
} from './callable/apiKeys.js';
export {
  startOpenRouterConnect,
  finishOpenRouterConnect,
  connectOpenRouterWithKey,
  disconnectOpenRouter,
} from './callable/openrouterConnection.js';
export { rerunEngine } from './callable/rerunEngine.js';
export { queueFilePath } from './callable/queueFilePath.js';
export { webReaskStatus, startWebReask } from './callable/webReask.js';
export { runGeminiArm } from './callable/runGeminiArm.js';
export { deleteReports } from './callable/deleteReports.js';
export { api } from './api/index.js';
export { onTaskWrite } from './triggers/onTaskWrite.js';
export { onRunCreated } from './triggers/onRunCreated.js';
export { retryDeferredRuns } from './triggers/retryDeferredRuns.js';
export { offlineTakeover } from './triggers/offlineTakeover.js';
export { startCloudJob } from './triggers/startCloudJob.js';
export { sweepCloudTasks } from './triggers/sweepCloudTasks.js';
export { sweepUploads } from './triggers/sweepUploads.js';
export { sweepEyes } from './triggers/sweepEyes.js';
export { onTranscriptReady } from './triggers/onTranscriptReady.js';
export { onMotionMeasured } from './triggers/onMotionMeasured.js';
export { onAnalysisReady } from './triggers/onAnalysisReady.js';
export { onUserCreated, onUserSignedIn } from './triggers/onUserCreated.js';

export { manageReportShare, getSharedReports, getSharedReportPdf } from './callable/shareReports.js';
export { previewEyes } from './callable/previewEyes.js';
export { shapeParagraphs } from './callable/shapeParagraphs.js';

// The product for a person who brings their own keys. Closed until `config/library` opens it.
export { library, onLibraryRun, onLibraryWindow } from './library/index.js';
