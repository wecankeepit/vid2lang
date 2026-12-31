import { httpsCallable } from 'firebase/functions';
import { functions } from './firebase.js';
import { callLibrary, inOwnLibrary } from './library.js';

export interface SharedReport {
  engine: string;
  title: string;
  channel: string;
  model: string;
  videoId: string;
  originalTitle: string;
  markdown: string;
  thumbnailUrl: string | null;
  pdfAvailable: boolean;
  transcriptSource: string | null;
}

export async function manageReportShare(videoId: string, action: 'get' | 'create' | 'revoke') {
  if (inOwnLibrary()) return callLibrary<{ token: string | null }>('share', { videoId, op: action });
  if (!functions) throw new Error('Firebase is not configured.');
  return (await httpsCallable<{ videoId: string; action: string }, { token: string | null }>(
    functions, 'manageReportShare',
  )({ videoId, action })).data;
}

export async function getSharedReports(token: string) {
  if (!functions) throw new Error('Firebase is not configured.');
  return (await httpsCallable<{ token: string }, { reports: SharedReport[] }>(
    functions, 'getSharedReports',
  )({ token })).data;
}


export async function getSharedReportPdf(token: string, engine: string): Promise<Uint8Array<ArrayBuffer>> {
  if (!functions) throw new Error('Firebase is not configured.');
  const result = await httpsCallable<{ token: string; engine: string }, { base64: string }>(
    functions, 'getSharedReportPdf',
  )({ token, engine });
  return Uint8Array.from(atob(result.data.base64), (char) => char.charCodeAt(0));
}
