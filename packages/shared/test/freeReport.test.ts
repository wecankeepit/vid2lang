import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport, type Report } from '../src/index.js';

/**
 * A report no model wrote.
 *
 * The point of the design is that this is the *same* document with the model-written sections
 * absent, produced by the same renderer — so the thing to test is not that a second format
 * exists, but that absence is declared rather than left to be deduced from what is missing.
 */

const free = (): Report => ({
  front_matter: {
    video_id: 'vid1',
    title: 'A Talk',
    report_language: 'en',
    channel: 'Demo',
    channel_id: 'UC1',
    published_at: '2026-01-01T00:00:00Z',
    duration_seconds: 600,
    url: 'https://www.youtube.com/watch?v=vid1',
    engine: 'free',
    // Empty rather than "none": nothing downstream should be able to print a model name
    // that never ran.
    model: '',
    arm_variant: 'url',
    transcript_source: 'youtube_manual',
    generated_at: '2026-09-13T00:00:00Z',
    run_id: 'run1',
    vid2lang_version: '0.1.0',
  },
  transcript: {
    source: 'youtube_manual',
    segments: [{ start_seconds: 0, end_seconds: 4, text: 'Real words from the captions.' }],
  },
  source_description: 'What the uploader wrote.',
  processing_notes: [],
});

describe('a free report', () => {
  test('says what it is instead of looking like a broken one', () => {
    const md = renderReport(free());
    assert.match(md, /## About this report/);
    assert.match(md, /No model has read this video/);
    // The reader is told what is missing and why, not left to notice.
    assert.match(md, /no summary, no topic list/);
  });

  test('the model-written sections are absent, not stubbed', () => {
    const md = renderReport(free());
    for (const heading of [
      '## Summary',
      '## Topics & keywords',
      '## Visual description',
      '## Style & production',
      '## Chapters',
      '## Engine transcript',
    ]) {
      assert.ok(!md.includes(heading), `${heading} should not be there at all`);
    }
  });

  test('the transcript is real and is rendered normally', () => {
    // The whole value of a free report. Everything else is absent; this is not.
    const md = renderReport(free());
    assert.match(md, /## Transcript/);
    assert.match(md, /Real words from the captions\./);
    assert.match(md, /_Source: youtube_manual\._/);
  });

  test('the kind is in the front matter, so nothing has to infer it', () => {
    // Declared, never inferred. A reader that worked out "free" by noticing the sections
    // were missing would report the same thing for a paid report that went wrong.
    const md = renderReport(free());
    assert.match(md, /^engine: free$/m);
    assert.match(md, /^model: ""$/m);
  });

  test('a paid report is unchanged', () => {
    // The renderer produces both, so the risk is that teaching it one changes the other.
    const paid = free();
    paid.front_matter.engine = 'gemini';
    paid.front_matter.model = 'gemini-3.8-flash';
    paid.analysis = {
      summary: 'It is about something.',
      topics: ['one'],
      visual_description: { setting: 'A room', depicted: 'Someone talks', people_objects: [], on_screen_text: [] },
      chapters: [],
      style_production: { format: 'talk', shot_types: [], pacing: 'even', editing: 'plain', tone: 'calm', music_sound: 'none' },
    };
    const md = renderReport(paid);
    assert.match(md, /## Summary/);
    assert.ok(!md.includes('## About this report'), 'the free note must not appear on a paid report');
  });
});
