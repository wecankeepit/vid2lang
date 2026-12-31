import { randomBytes } from 'node:crypto';
import { onCall, HttpsError } from 'firebase-functions/v2/https';
import { LIBRARIES, hasCurrentPdf, ReportKind, reportDocId, youtubeThumbnailUrl, type ReportDoc } from '@vid2lang/shared';
import { storage, db } from '../lib/firebase.js';
import { requireAllowlisted } from '../lib/auth.js';
import { CALLABLE_OPTIONS } from '../lib/options.js';
import { storageWriter } from '../lib/storage.js';

function videoIdFrom(data: unknown): string {
  const videoId = (data as { videoId?: unknown } | null)?.videoId;
  if (typeof videoId !== 'string' || !/^[\w-]{1,200}$/.test(videoId)) {
    throw new HttpsError('invalid-argument', 'A valid video ID is required.');
  }
  return videoId;
}

// Tokens and share management records are server-only under the default deny rules.
export const manageReportShare = onCall(CALLABLE_OPTIONS, async (request) => {
  const uid = await requireAllowlisted(request);
  const videoId = videoIdFrom(request.data);
  const action = request.data?.action;
  if (!['get', 'create', 'revoke'].includes(action)) {
    throw new HttpsError('invalid-argument', 'Unknown share action.');
  }
  const ref = db.collection('reportShareOwners').doc(`${uid}_${videoId}`);
  const reports = action === 'create'
    ? await db.collection('reports').where('videoId', '==', videoId).get() : null;
  if (reports?.empty) throw new HttpsError('not-found', 'No reports to share for this video.');
  return db.runTransaction(async (tx) => {
    const existing = (await tx.get(ref)).data();
    if (action === 'get') return { token: existing?.token ?? null };
    if (action === 'revoke') {
      if (existing?.token) tx.delete(db.collection('reportShares').doc(existing.token));
      tx.delete(ref);
      return { token: null };
    }
    if (existing?.token) return { token: existing.token as string };
    const token = randomBytes(32).toString('hex');
    tx.set(db.collection('reportShares').doc(token), {
      uid, videoId, reportIds: reports!.docs.map((doc) => doc.id),
    });
    tx.set(ref, { token });
    return { token };
  });
});

// Anonymous access is intentional; possession of a 256-bit token grants only this view.
export const getSharedReports = onCall(CALLABLE_OPTIONS, async (request) => {
  const token = request.data?.token;
  if (typeof token !== 'string' || !/^[a-f0-9]{64}$/.test(token)) {
    throw new HttpsError('not-found', 'This share link is unavailable.');
  }
  const shareRef = db.collection('reportShares').doc(token);
  const share = (await shareRef.get()).data();
  if (!share) throw new HttpsError('not-found', 'This share link is unavailable.');
  const own = share.library === true;
  // A visitor's own library is theirs to share; the shared archive is the allowlist's.
  const owner = own ? null : (await db.collection('users').doc(share.uid).get()).data();
  if (!own && !owner?.allowlisted) throw new HttpsError('not-found', 'This share link is unavailable.');
  const writer = storageWriter();
  const collection = own
    ? db.collection(LIBRARIES).doc(share.uid).collection('reports')
    : db.collection('reports');
  const ids = own
    ? (await collection.where('videoId', '==', share.videoId).get()).docs.map((doc) => doc.id)
    : (share.reportIds as string[]);
  const reports = await Promise.all(ids.map(async (id) => {
    const report = (await collection.doc(id).get()).data() as ReportDoc | undefined;
    if (!report || report.videoId !== share.videoId) return null;
    const markdown = await writer.readReport(report.storagePath);
    if (markdown === null) return null;
    // Only this report's presentation data is public. Thumbnail bytes are served through
    // the token gate, so private bucket objects never need public download URLs.
    let thumbnailUrl: string | null = null;
    if (report.thumbnail?.kind === 'youtube-cdn') {
      thumbnailUrl = youtubeThumbnailUrl(report.videoId);
    } else if (report.thumbnail?.kind === 'stored' && report.thumbnail.url === `thumbnails/${report.videoId}.jpg`) {
      try {
        const [bytes] = await storage().bucket(process.env.VID2LANG_BUCKET ?? 'your-project-id.firebasestorage.app')
          .file(report.thumbnail.url).download();
        thumbnailUrl = `data:image/jpeg;base64,${bytes.toString('base64')}`;
      } catch { /* Match the private page's placeholder when the thumbnail is missing. */ }
    }
    return {
      engine: report.engine, title: report.titleTranslated || report.title,
      videoId: report.videoId, originalTitle: report.title,
      channel: report.channel ?? '', model: report.model ?? '', markdown, thumbnailUrl,
      transcriptSource: report.transcriptSource ?? null, pdfAvailable: hasCurrentPdf(report),
    };
  }));
  if (!(await shareRef.get()).exists) throw new HttpsError('not-found', 'This share link is unavailable.');
  return { reports: reports.filter((report) => report !== null) };
});


/** Downloads use the same revocable video scope as the shared view. */
export const getSharedReportPdf = onCall(CALLABLE_OPTIONS, async (request) => {
  const token = request.data?.token;
  const kind = ReportKind.safeParse(request.data?.engine);
  if (typeof token !== 'string' || !/^[a-f0-9]{64}$/.test(token) || !kind.success) {
    throw new HttpsError('not-found', 'This shared PDF is unavailable.');
  }
  const shareRef = db.collection('reportShares').doc(token);
  const share = (await shareRef.get()).data();
  if (!share || share.library === true || !(await db.collection('users').doc(share.uid).get()).get('allowlisted')) {
    throw new HttpsError('not-found', 'This shared PDF is unavailable.');
  }
  const id = reportDocId(share.videoId, kind.data);
  if (!(share.reportIds as string[]).includes(id)) {
    throw new HttpsError('not-found', 'This shared PDF is unavailable.');
  }
  const report = (await db.collection('reports').doc(id).get()).data() as ReportDoc | undefined;
  if (!report || report.videoId !== share.videoId || !hasCurrentPdf(report)) {
    throw new HttpsError('not-found', 'This shared PDF is unavailable.');
  }
  const [bytes] = await storage().bucket(process.env.VID2LANG_BUCKET ?? 'your-project-id.firebasestorage.app')
    .file(report.pdfPath!).download();
  if (!(await shareRef.get()).exists) throw new HttpsError('not-found', 'This shared PDF is unavailable.');
  return { base64: bytes.toString('base64') };
});
