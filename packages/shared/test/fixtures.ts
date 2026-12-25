import type { Report } from '../src/types/report.js';
import { VID2LANG_VERSION } from '../src/types/report.js';

/** A small, complete report used across the renderer tests. */
export function sampleReport(overrides: Partial<Report> = {}): Report {
  const base: Report = {
    front_matter: {
      video_id: 'dQw4w9WgXcQ',
      report_language: 'en',
      title: 'A Video About Bees',
      channel: 'Some Channel',
      channel_id: 'UC_x5XG1OV2P6uZZ5FSM9Ttw',
      published_at: '2024-01-01',
      duration_seconds: 213,
      url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
      language_spoken: 'en',
      engine: 'gemini',
      model: 'gemini-3.8-flash',
      arm_variant: 'url',
      transcript_source: 'youtube_manual',
      generated_at: '2026-09-03T18:00:00Z',
      run_id: 'run_abc123',
      vid2lang_version: VID2LANG_VERSION,
    },
    analysis: {
      summary: 'An explainer about bees. It runs three minutes and uses motion graphics.',
      topics: ['bees', 'pollination', 'agriculture'],
      visual_description: {
        setting: 'A meadow, then an animated diagram.',
        depicted: 'Close-up macro footage of bees intercut with vector animation.',
        people_objects: ['honeybee', 'hive frame'],
        on_screen_text: ['Apis mellifera'],
      },
      style_production: {
        format: 'explainer',
        shot_types: ['macro', 'wide_shot'],
        pacing: 'brisk',
        editing: 'hard cuts with graphic overlays',
        tone: 'curious',
        music_sound: 'light acoustic bed',
      },
      chapters: [
        { start: '0:00', title: 'Cold open', gist: 'A bee lands on a flower.' },
        { start: '1:12', title: 'How pollination works', gist: 'Animated diagram of transfer.' },
      ],
      engine_transcript: [{ start: '0:18', text: 'Bees are remarkable animals.', speaker: null }],
    },
    transcript: {
      source: 'youtube_manual',
      language: 'en',
      detail: 'en.vtt',
      segments: [
        { start_seconds: 18, text: 'Bees are remarkable animals.' },
        { start_seconds: 22, text: 'They pollinate a third of what we eat.' },
        { start_seconds: 75, text: 'Here is how that actually happens.' },
      ],
    },
    processing_notes: [{ label: 'Cost', value: '$0.03' }],
  };
  return { ...base, ...overrides };
}
