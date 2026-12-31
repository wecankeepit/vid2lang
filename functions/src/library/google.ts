import { GoogleGenAI, PartMediaResolutionLevel } from '@google/genai';
import { logger } from 'firebase-functions';
import {
  TRANSCRIBE_FPS,
  MetadataTranslation,
  TRANSCRIBE_SYSTEM_INSTRUCTION,
  TranscribedWindow,
  metadataInstruction,
  metadataSchema,
  needsTranslation,
  transcribePrompt,
  transcribeSchema,
  type Transcript,
  type TranscriptSegment,
} from '@vid2lang/shared';
import { GeminiError, MODEL, withRetry, type MediaFile } from '../lib/gemini.js';

/** The calls to Google that only a visitor's library makes, each on the visitor's own key. */

const WINDOW_SECONDS = 600;
const AT_ONCE = 4;

export function videoRef(url: string): MediaFile {
  return { uri: url, mimeType: 'video/*', audioOnly: false };
}

async function askWindow(
  client: GoogleGenAI,
  media: MediaFile,
  start: number,
  end: number,
  language: string,
): Promise<TranscribedWindow> {
  const response = await withRetry('transcribe', () =>
    client.models.generateContent({
      model: MODEL,
      contents: [
        {
          role: 'user',
          parts: [
            {
              fileData: { fileUri: media.uri, mimeType: media.mimeType },
              // Sound has no frames to clip or sample, so an audio file is sent whole and the
              // span travels in the words of the request.
              ...(media.audioOnly
                ? {}
                : {
                    mediaResolution: { level: PartMediaResolutionLevel.MEDIA_RESOLUTION_LOW },
                    videoMetadata: {
                      startOffset: `${start}s`,
                      endOffset: `${end}s`,
                      fps: TRANSCRIBE_FPS,
                    },
                  }),
            },
            { text: transcribePrompt(start, end, language) },
          ],
        },
      ],
      config: {
        systemInstruction: TRANSCRIBE_SYSTEM_INSTRUCTION,
        responseMimeType: 'application/json',
        responseJsonSchema: transcribeSchema(),
      },
    }),
  );
  let parsed: unknown;
  try {
    parsed = JSON.parse(response.text ?? '');
  } catch {
    throw new GeminiError('the transcript came back cut off', 'invalid_output');
  }
  const checked = TranscribedWindow.safeParse(parsed);
  if (!checked.success) throw new GeminiError('the transcript had the wrong shape', 'invalid_output');
  return checked.data;
}

/**
 * Put a window's times on the whole video's clock.
 *
 * A clipped request is asked for times from the start of the video, and the model may still count
 * from the start of the clip. No window after the first can contain a true time smaller than its
 * own length, so the median says which clock it used.
 */
export function onVideoClock<T extends { start: number }>(
  segments: readonly T[],
  start: number,
  end: number,
): T[] {
  const times = segments.map((s) => s.start).sort((a, b) => a - b);
  const median = times[Math.floor(times.length / 2)] ?? 0;
  const shift = start > 0 && median < start ? start : 0;
  return segments
    .map((s) => ({ ...s, start: Math.min(end, Math.max(start, s.start + shift)) }))
    .sort((a, b) => a.start - b.start);
}

export interface Transcribed {
  transcript: Transcript;
  /** Spans nobody could write down, for the report to name. */
  missing: { start: number; end: number }[];
}

export async function transcribe(
  apiKey: string,
  media: MediaFile,
  durationSeconds: number,
  language: string,
): Promise<Transcribed> {
  const client = new GoogleGenAI({ apiKey });
  const total = Math.max(1, Math.ceil(durationSeconds));
  const queue: { start: number; end: number }[] = [];
  for (let start = 0; start < total; start += WINDOW_SECONDS) {
    queue.push({ start, end: Math.min(total, start + WINDOW_SECONDS) });
  }
  const answers: { start: number; end: number; answer: TranscribedWindow }[] = [];
  const missing: { start: number; end: number }[] = [];
  let firstError: unknown;

  async function one(span: { start: number; end: number }, mayHalve: boolean): Promise<void> {
    try {
      const answer = await askWindow(client, media, span.start, span.end, language);
      answers.push({ ...span, answer });
    } catch (error) {
      // Dense speech with a translation can outgrow one answer. Half of it fits.
      if (mayHalve && error instanceof GeminiError && error.kind === 'invalid_output' && span.end - span.start > 60) {
        const middle = Math.floor((span.start + span.end) / 2);
        await one({ start: span.start, end: middle }, false);
        await one({ start: middle, end: span.end }, false);
        return;
      }
      firstError ??= error;
      missing.push(span);
    }
  }
  async function lane(): Promise<void> {
    for (let span = queue.shift(); span; span = queue.shift()) await one(span, true);
  }
  await Promise.all(Array.from({ length: Math.min(AT_ONCE, queue.length) }, lane));
  if (!answers.length) throw firstError ?? new GeminiError('no transcript', 'internal');

  answers.sort((a, b) => a.start - b.start);
  missing.sort((a, b) => a.start - b.start);

  const segments: TranscriptSegment[] = [];
  const translated: { index: number; text: string }[] = [];
  const heard = new Map<string, number>();
  for (const { start, end, answer } of answers) {
    const spoken = answer.segments.filter((s) => s.text.trim());
    if (spoken.length && answer.language && answer.language !== 'none') {
      heard.set(answer.language, (heard.get(answer.language) ?? 0) + spoken.length);
    }
    for (const line of onVideoClock(spoken, start, end)) {
      if (line.translation?.trim()) {
        translated.push({ index: segments.length, text: line.translation.trim() });
      }
      segments.push({
        start_seconds: line.start,
        text: line.text.trim(),
        speaker: line.speaker?.trim() || null,
      });
    }
  }
  const spokenIn = [...heard].sort((a, b) => b[1] - a[1])[0]?.[0] ?? null;

  if (!segments.length) {
    if (missing.length) throw firstError ?? new GeminiError('no transcript', 'internal');
    return {
      transcript: { source: 'none_no_speech', language: 'none', detail: null, segments: [] },
      missing,
    };
  }
  return {
    transcript: {
      source: 'gemini_transcribed',
      language: spokenIn,
      detail: MODEL,
      segments,
      ...(translated.length && needsTranslation(spokenIn, language)
        ? {
            translation: {
              language,
              model: MODEL,
              generated_at: new Date().toISOString(),
              segments: translated,
              note: null,
            },
          }
        : {}),
    },
    missing,
  };
}

/** Title and description in the reader's language. A failure costs the translation, nothing else. */
export async function translateMetadata(
  apiKey: string,
  video: { title: string; description?: string },
  language: string,
): Promise<MetadataTranslation | null> {
  try {
    const client = new GoogleGenAI({ apiKey });
    const response = await client.models.generateContent({
      model: MODEL,
      contents: JSON.stringify({
        title: video.title.slice(0, 500),
        description: (video.description ?? '').slice(0, 4000),
      }),
      config: {
        systemInstruction: metadataInstruction(language),
        responseMimeType: 'application/json',
        responseJsonSchema: metadataSchema(),
      },
    });
    return MetadataTranslation.parse(JSON.parse(response.text ?? ''));
  } catch (error) {
    logger.warn('library: metadata not translated', { kind: (error as Error)?.name });
    return null;
  }
}

const FILES = 'https://generativelanguage.googleapis.com';

export interface HeldFile {
  state: string;
  media: MediaFile;
  durationSeconds: number;
}

/** A file in the project the visitor's key belongs to. Null when it is not there (any more). */
export async function readFile(apiKey: string, name: string): Promise<HeldFile | null> {
  const response = await fetch(`${FILES}/v1beta/${name}`, { headers: { 'x-goog-api-key': apiKey } });
  if (response.status === 403 || response.status === 404) return null;
  if (!response.ok) throw new GeminiError(`Google's file store answered ${response.status}`, 'transport');
  const file = (await response.json()) as {
    uri?: string;
    mimeType?: string;
    state?: string;
    videoMetadata?: { videoDuration?: string };
  };
  const mimeType = file.mimeType ?? '';
  return {
    state: file.state ?? 'STATE_UNSPECIFIED',
    media: { uri: file.uri ?? '', mimeType, audioOnly: mimeType.startsWith('audio/') },
    durationSeconds: Number.parseFloat(file.videoMetadata?.videoDuration ?? '0') || 0,
  };
}

export async function deleteFile(apiKey: string, name: string): Promise<void> {
  await fetch(`${FILES}/v1beta/${name}`, {
    method: 'DELETE',
    headers: { 'x-goog-api-key': apiKey },
  }).catch(() => undefined);
}

/**
 * Open an upload to Google in the visitor's own project and hand back its address.
 *
 * The browser then sends the file straight there. It never passes through this site, which is why
 * a two-gigabyte video costs the site nothing and is not kept by it.
 */
export async function openUpload(
  apiKey: string,
  file: { name: string; sizeBytes: number; mimeType: string },
  origin: string | undefined,
): Promise<string> {
  const response = await fetch(`${FILES}/upload/v1beta/files`, {
    method: 'POST',
    headers: {
      'x-goog-api-key': apiKey,
      'X-Goog-Upload-Protocol': 'resumable',
      'X-Goog-Upload-Command': 'start',
      'X-Goog-Upload-Header-Content-Length': String(file.sizeBytes),
      'X-Goog-Upload-Header-Content-Type': file.mimeType,
      'Content-Type': 'application/json',
      // The browser that continues this upload is on another origin, and the upload answers
      // cross-origin requests only for the origin it was opened from.
      ...(origin ? { Origin: origin } : {}),
    },
    body: JSON.stringify({ file: { display_name: file.name.slice(0, 200) } }),
  });
  const url = response.headers.get('x-goog-upload-url');
  if (!response.ok || !url) {
    throw new GeminiError(`Google did not open the upload (${response.status})`, 'transport');
  }
  return url;
}
