import type { Transcript } from './types/transcript.js';

/**
 * A short stable fingerprint of a transcript's *content*.
 *
 * The re-render guard used to compare transcript sources: a report was re-rendered when the
 * source changed and skipped when it did not. That is right for the case it was written for
 * — the same `ready` write arriving twice — and wrong for every other way a transcript
 * changes without changing its name. Whisper re-run on the same video, a corrected caption
 * track, a translation attached to an existing transcript: all of them keep the source they
 * had, and none of them ever reached a reader.
 *
 * Content decides instead. A fingerprint that matches means the same words, and skipping is
 * correct; a fingerprint that differs means the reader is looking at something out of date.
 *
 * Not a cryptographic hash and not trying to be. This runs in the browser as well as in
 * Functions, so it uses no platform API, and the failure it can have is a collision — two
 * different transcripts hashing alike, which costs a skipped re-render rather than wrong
 * output. Two independent 32-bit passes make that around one in 10^19 per comparison.
 */

/** FNV-1a, 32-bit, with the offset basis as a parameter so two passes can differ. */
function fnv1a(input: string, basis: number): number {
  let hash = basis >>> 0;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    // The FNV prime, 16777619, by shifts: a plain multiply overflows into a float and
    // silently stops being the algorithm.
    hash = (hash + ((hash << 1) + (hash << 4) + (hash << 7) + (hash << 8) + (hash << 24))) >>> 0;
  }
  return hash >>> 0;
}

/**
 * Everything about a transcript a reader would notice, in a fixed order.
 *
 * Deliberately not `JSON.stringify(transcript)`. Key order is not guaranteed across the
 * paths a transcript arrives by, and a whole-object hash would also change when a field
 * nobody renders changes — which would re-render every stored report the next time an
 * unrelated field was added to the type.
 */
function canonical(transcript: Transcript): string {
  const parts: string[] = [transcript.source, transcript.language ?? '', transcript.detail ?? ''];
  for (const segment of transcript.segments) {
    parts.push(`${segment.start_seconds}|${segment.speaker ?? ''}|${segment.text}`);
  }
  const translation = transcript.translation;
  if (translation) {
    parts.push(`~${translation.language}|${translation.model}|${translation.note ?? ''}`);
    for (const line of translation.segments) parts.push(`${line.index}|${line.text}`);
  }
  return parts.join('\n');
}

export function transcriptFingerprint(transcript: Transcript): string {
  const text = canonical(transcript);
  const a = fnv1a(text, 0x811c9dc5);
  const b = fnv1a(text, 0x01000193);
  // The length is in there because both passes are byte-order sensitive but neither is
  // length sensitive on its own.
  return `${a.toString(16).padStart(8, '0')}${b.toString(16).padStart(8, '0')}-${text.length.toString(36)}`;
}
