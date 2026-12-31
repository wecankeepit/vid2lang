import type { LibraryKeyName } from '@vid2lang/shared';

/** What each of a visitor's keys is for and where it comes from, in one place for every page. */
export const KEY_HELP: Record<
  LibraryKeyName,
  { label: string; needed: string; where: string; url: string; cost: string }
> = {
  gemini: {
    label: 'Gemini',
    needed: 'Needed for every report: Gemini watches the video, listens to it and writes the report.',
    where: 'Google AI Studio, Get API key',
    url: 'https://aistudio.google.com/apikey',
    cost: 'Google bills your own account. New job shows an estimate before you start.',
  },
  youtube: {
    label: 'YouTube',
    needed: 'Needed to look up a YouTube address: titles, lengths, channels and playlists. Not needed for your own files.',
    where: 'Google Cloud: enable the YouTube Data API v3, then create an API key',
    url: 'https://console.cloud.google.com/apis/library/youtube.googleapis.com',
    cost: 'Free, up to a daily limit.',
  },
  filmot: {
    label: 'Filmot',
    needed: 'Needed only for the Search page, which finds videos by what was said in them.',
    where: 'RapidAPI, Filmot Tube Metadata Archive',
    url: 'https://rapidapi.com/Jopik1/api/filmot-tube-metadata-archive',
    cost: 'RapidAPI bills your own account; see its page for the plans.',
  },
};
