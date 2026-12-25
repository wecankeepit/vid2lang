import type { Platform } from './types/firestore.js';

/**
 * Videos that came off someone's disk rather than off a platform.
 *
 * An upload has no URL, no channel, no publish date and no caption tracks — every one of
 * which the rest of the pipeline reaches for. Rather than teach each of those places about
 * uploads, an upload arrives looking as much like a Facebook video as possible: a video
 * document with `metadataPending`, a run at `needs_file`, and a worker task that fills in
 * what only the media can tell us. The one thing it cannot borrow is a watch URL, and that
 * absence is handled where it is felt — in the renderer's timestamps.
 */

/**
 * The prefix on every uploaded video's id.
 *
 * Ids are the document keys for `videos`, shared across platforms, and a YouTube id is 11
 * characters of the same alphabet a random id would use. A prefix nothing else can produce
 * is what stops a generated id from ever landing on someone's real video — this is a
 * namespace, not a label, and `isUploadId` is the only thing that should read it.
 */
export const UPLOAD_ID_PREFIX = 'up_';

/** Per file. Two gigabytes, matching the brief and comfortably under the Files API ceiling. */
export const MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024;

/**
 * Default for `UserSettings.uploadRetentionDays`.
 *
 * Long enough to re-run a video whose analysis went wrong without anyone re-uploading it,
 * short enough that a bucket holding reports does not fill with the inputs to them.
 */
export const DEFAULT_UPLOAD_RETENTION_DAYS = 7;

/**
 * Containers worth accepting.
 *
 * Extensions rather than MIME types because a browser's `file.type` is empty often enough to
 * matter — notably for `.mkv` and for files dragged from some archive tools — and a picker
 * that silently rejects a valid file is worse than one that accepts a file ffprobe will
 * later reject with a clear reason.
 */
export const UPLOAD_VIDEO_EXTENSIONS = ['mp4', 'mov', 'm4v', 'webm', 'mkv'] as const;
export const UPLOAD_AUDIO_EXTENSIONS = ['mp3', 'm4a', 'wav'] as const;
export const UPLOAD_EXTENSIONS = [
  ...UPLOAD_VIDEO_EXTENSIONS,
  ...UPLOAD_AUDIO_EXTENSIONS,
] as const;

/** The `accept` attribute for the file input, so the OS dialog filters sensibly. */
export const UPLOAD_ACCEPT = UPLOAD_EXTENSIONS.map((e) => `.${e}`).join(',');

/**
 * One uploaded file, as the browser hands it to `createJob`.
 *
 * Shared rather than declared on each side: the Function validates every field of this
 * against the caller's own uid, and a shape that drifted between the two would mean the
 * check and the thing it checks are describing different objects.
 */
export interface UploadItem {
  videoId: string;
  storagePath: string;
  originalName: string;
  sizeBytes: number;
}

export function isUploadId(videoId: string): boolean {
  return videoId.startsWith(UPLOAD_ID_PREFIX);
}

/** Whether this video has a page somewhere that a timestamp could link into. */
export function hasWatchUrl(platform: Platform | undefined, videoId: string): boolean {
  return platform !== 'upload' && !isUploadId(videoId);
}

export function uploadExtension(name: string): string {
  const dot = name.lastIndexOf('.');
  return dot < 0 ? '' : name.slice(dot + 1).toLowerCase();
}

export function isAudioOnlyUpload(name: string): boolean {
  return (UPLOAD_AUDIO_EXTENSIONS as readonly string[]).includes(uploadExtension(name));
}

/**
 * The title an uploaded file starts with: its own name, without the extension.
 *
 * It is the only thing the person chose, so it is the best title available until someone
 * renames it — and unlike a placeholder it is often genuinely descriptive.
 */
export function titleFromFilename(name: string): string {
  const base = name.replace(/^.*[\\/]/, '');
  const dot = base.lastIndexOf('.');
  const stem = dot > 0 ? base.slice(0, dot) : base;
  return stem.trim() || base.trim() || 'Untitled upload';
}

/** Why a file cannot be accepted, or null when it can. */
export function uploadRejection(name: string, sizeBytes: number): string | null {
  const extension = uploadExtension(name);
  if (!extension) return 'has no file extension, so its format cannot be told';
  if (!(UPLOAD_EXTENSIONS as readonly string[]).includes(extension)) {
    return `is a .${extension} file; accepted formats are ${UPLOAD_EXTENSIONS.join(', ')}`;
  }
  if (sizeBytes <= 0) return 'is empty';
  if (sizeBytes > MAX_UPLOAD_BYTES) {
    return `is ${(sizeBytes / 1024 ** 3).toFixed(2)} GB; the limit is 2 GB per file`;
  }
  return null;
}

/**
 * A new id for an uploaded file.
 *
 * Random rather than derived from the file's name or contents: two people uploading the
 * same recording should get two videos with two reports, because they are two jobs, and
 * hashing the bytes would silently merge them.
 */
export function newUploadId(random: () => string = defaultRandom): string {
  return `${UPLOAD_ID_PREFIX}${random()}`;
}

function defaultRandom(): string {
  const bytes = new Uint8Array(9);
  (globalThis.crypto ?? ({} as Crypto)).getRandomValues?.(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * Where an uploaded file lives in the bucket.
 *
 * Under the uploader's own uid so the Storage rule can be written as "your own prefix", and
 * under the video id so the retention sweep can delete one video's file without knowing
 * what it was called.
 */
export function uploadStoragePath(uid: string, videoId: string, originalName: string): string {
  return `uploads/${uid}/${videoId}/${safeUploadName(originalName)}`;
}

/**
 * A storage object name that cannot escape its prefix or confuse the rule that guards it.
 *
 * Slashes are the important one: a file literally named `../../reports/x.md` would otherwise
 * produce an object path that no longer starts with this user's uploads prefix. Control
 * characters go too — an object name is echoed back into the UI and into log lines.
 */
export function safeUploadName(name: string): string {
  const base = name.replace(/^.*[\\/]/, '');
  const cleaned = base
    // Control characters as escapes, not as literal bytes: an object name is echoed
    // back into the UI and into log lines, and a newline in one makes a log entry that
    // reads as two.
    .replace(/[\u0000-\u001f\u007f]/g, '')
    .replace(/[\\/:*?"<>|#[\]]/g, '_')
    .trim();
  return cleaned.slice(0, 200) || 'upload';
}
