import { ref, uploadBytesResumable, type UploadTask } from 'firebase/storage';
import {
  newUploadId,
  uploadRejection,
  uploadStoragePath,
  type LibraryUpload,
  type UploadItem,
} from '@vid2lang/shared';
import { storage } from './firebase.js';
import { inOwnLibrary } from './library.js';
import { uploadToGoogle } from './ownUpload.js';

/**
 * Getting a file from someone's disk into the bucket.
 *
 * Resumable rather than a single `uploadBytes`, because these are the largest things this
 * app moves — up to two gigabytes — and a plain upload gives no progress and no recovery
 * from a dropped connection. The SDK's resumable task reports bytes as they go, which is
 * the difference between a five-minute upload and a five-minute freeze.
 *
 * The client picks the video id and the storage path, and the Cloud Function checks both
 * against the caller's own uid before it will write a job. That check is not a formality:
 * without it a job document could name a path in someone else's prefix, and the worker would
 * happily read it.
 */

export interface PendingUpload {
  /** Stable across renders, so React can key a row that is being replaced by progress. */
  key: string;
  file: File;
  videoId: string;
  storagePath: string;
  /** 0 to 1, or null before it starts. */
  progress: number | null;
  status: 'ready' | 'uploading' | 'done' | 'error' | 'rejected';
  message?: string;
}

export function prepare(file: File, uid: string): PendingUpload {
  const videoId = newUploadId();
  const rejection = uploadRejection(file.name, file.size);
  return {
    key: `${file.name}:${file.size}:${file.lastModified}`,
    file,
    videoId,
    storagePath: uploadStoragePath(uid, videoId, file.name),
    progress: null,
    // Rejected files stay in the list rather than vanishing. Someone who drags in twelve
    // files and gets ten needs to be told which two were dropped and why.
    status: rejection ? 'rejected' : 'ready',
    message: rejection ? `${file.name} ${rejection}.` : undefined,
  };
}

/**
 * Upload one file, reporting progress as it goes.
 *
 * Returns the item to send to `createJob`. The caller uploads before creating the job so
 * that a job never exists pointing at bytes that failed to arrive — the reverse order would
 * leave a video document whose media never shows up, and the worker would fail it minutes
 * later for a reason nobody could act on.
 */
export function upload(
  pending: PendingUpload,
  onProgress: (fraction: number) => void,
): { promise: Promise<UploadItem | LibraryUpload>; cancel: () => void } {
  if (inOwnLibrary()) {
    return { promise: uploadToGoogle(pending, onProgress), cancel: () => {} };
  }
  if (!storage) {
    return {
      promise: Promise.reject(new Error('Storage is not configured.')),
      cancel: () => {},
    };
  }

  const task: UploadTask = uploadBytesResumable(
    ref(storage, pending.storagePath),
    pending.file,
    {
      contentType: pending.file.type || 'application/octet-stream',
      // Carried for the retention sweep and for anyone reading the bucket directly; the
      // authoritative copy of both lives on the video document.
      customMetadata: { originalName: pending.file.name, videoId: pending.videoId },
    },
  );

  const promise = new Promise<UploadItem>((resolve, reject) => {
    task.on(
      'state_changed',
      (snapshot) => {
        const total = snapshot.totalBytes || pending.file.size || 1;
        onProgress(Math.min(1, snapshot.bytesTransferred / total));
      },
      (error) => reject(error),
      () =>
        resolve({
          videoId: pending.videoId,
          storagePath: pending.storagePath,
          originalName: pending.file.name,
          sizeBytes: pending.file.size,
        }),
    );
  });

  return { promise, cancel: () => task.cancel() };
}

/** Bytes as a person reads them, for the row beside each file. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(0)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}
