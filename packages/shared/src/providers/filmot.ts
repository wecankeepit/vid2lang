import { z } from 'zod';

/**
 * One normalized result shape across every way we can search captions. Two adapters sit
 * behind this interface: the official Filmot API on RapidAPI, which is the one in use, and
 * our own caption index built from yt-dlp pulls, which is the fallback that depends on
 * nobody if that access ever lapses.
 *
 * Fields other than `videoId` are optional because the adapters differ in what they can
 * return; the search UI degrades to whatever the active adapter provides.
 */
export const CaptionHit = z.object({
  videoId: z.string(),
  title: z.string().nullable().optional(),
  channel: z.string().nullable().optional(),
  channelId: z.string().nullable().optional(),
  publishedAt: z.string().nullable().optional(),
  durationSeconds: z.number().nullable().optional(),
  /** The matched caption text. */
  snippet: z.string().nullable().optional(),
  /** Offset of the match, when the adapter reports one; drives the deep link. */
  startSeconds: z.number().nullable().optional(),
  language: z.string().nullable().optional(),
});
export type CaptionHit = z.infer<typeof CaptionHit>;

export const ChannelHit = z.object({
  channelId: z.string(),
  name: z.string().nullable().optional(),
  subscriberCount: z.number().nullable().optional(),
  videoCount: z.number().nullable().optional(),
  thumbnailUrl: z.string().nullable().optional(),
});
export type ChannelHit = z.infer<typeof ChannelHit>;

export interface SearchPage<T> {
  results: T[];
  page: number;
  hasMore: boolean;
  /** Provider quota left after this call, surfaced in the UI when the adapter reports it. */
  quotaRemaining?: number | null;
}

export interface SubtitleSearchOptions {
  page?: number;
  language?: string;
  channelId?: string;
  minDurationSeconds?: number;
  maxDurationSeconds?: number;
}

/** Which adapter answered, recorded on saved searches so results stay interpretable. */
export type FilmotProviderId = 'rapidapi' | 'local_index';

export interface FilmotProvider {
  readonly id: FilmotProviderId;

  /**
   * Full-text search over the caption corpus. Filmot's operators (quoted phrase, AND/OR,
   * NEAR/N) pass through as written; adapters that do not support them say so via
   * `capabilities`.
   */
  searchSubtitles(query: string, options?: SubtitleSearchOptions): Promise<SearchPage<CaptionHit>>;

  searchChannels(query: string): Promise<SearchPage<ChannelHit>>;

  /** Filmot's cross-language search: find where `query` in `srcLang` was rendered in `dstLang`. */
  searchTransverso(
    query: string,
    srcLang: string,
    dstLang: string,
  ): Promise<SearchPage<CaptionHit>>;

  capabilities(): FilmotCapabilities;
}

export interface FilmotCapabilities {
  operators: boolean;
  timestamps: boolean;
  transverso: boolean;
  channelSearch: boolean;
  pagination: boolean;
}
