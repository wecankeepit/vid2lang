import type { LibraryUpload } from '@vid2lang/shared';
import { callLibrary } from './library.js';
import type { PendingUpload } from './uploads.js';

/**
 * Send a visitor's file straight to Google.
 *
 * The server opens the upload with the visitor's key and hands back an address good for this one
 * file, so the bytes never pass through this site and the key never reaches the browser.
 */
export async function uploadToGoogle(
  pending: PendingUpload,
  onProgress: (fraction: number) => void,
): Promise<LibraryUpload> {
  const { file, videoId } = pending;
  const { uploadUrl } = await callLibrary<{ uploadUrl: string }>('startUpload', {
    name: file.name,
    sizeBytes: file.size,
  });
  // XMLHttpRequest because fetch still cannot report how much of a body has been sent.
  const answer = await new Promise<string>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('POST', uploadUrl);
    request.setRequestHeader('X-Goog-Upload-Offset', '0');
    request.setRequestHeader('X-Goog-Upload-Command', 'upload, finalize');
    request.upload.onprogress = (event) => onProgress(event.loaded / (file.size || 1));
    request.onload = () =>
      request.status >= 200 && request.status < 300
        ? resolve(request.responseText)
        : reject(new Error(`Google did not take the file (answer ${request.status}). Try again.`));
    request.onerror = () => reject(new Error('The upload was cut off. Drop the file again.'));
    request.send(file);
  });
  const fileName = (JSON.parse(answer) as { file?: { name?: string } }).file?.name;
  if (!fileName) throw new Error('Google took the file but did not name it. Try again.');
  return { videoId, originalName: file.name, fileName };
}
