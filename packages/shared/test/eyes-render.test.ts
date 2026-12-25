import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport } from '../src/render/report.js';
import { sampleReport } from './fixtures.js';

/**
 * The interleaved transcript is one heading with two kinds of entry on one clock. These
 * assert the properties a reader depends on rather than the exact prose: one section, both
 * streams present, ordered by time, and the on-screen text attached to the shot it belongs to.
 */

function transcriptPart(markdown: string): string {
  const start = markdown.indexOf('\n## Transcript\n');
  assert.ok(start >= 0, 'no Transcript section');
  const next = markdown.indexOf('\n## ', start + 1);
  return next === -1 ? markdown.slice(start) : markdown.slice(start, next);
}

describe('renderReport with an eyes transcript', () => {
  test('interleaves Seen and Heard under the one Transcript heading', () => {
    const report = sampleReport({
      eyes: {
        shots: [
          { start: 0, end: 10, visible: 'A wide shot of a stage.', on_screen_text: [] },
          { start: 18, end: 22, visible: 'A close-up of a slide.', on_screen_text: ['Bees'] },
          { start: 75, end: 80, visible: 'The presenter points at a chart.', on_screen_text: [] },
        ],
      },
    });

    const markdown = renderReport(report);
    const transcript = transcriptPart(markdown);

    assert.equal(transcript.match(/^## Transcript$/gm)?.length, 1);
    assert.equal(markdown.match(/^## Transcript$/gm)?.length, 1, 'the heading must not repeat');

    assert.match(transcript, /A wide shot of a stage\./);
    assert.match(transcript, /Bees are remarkable animals\./);
    assert.match(transcript, /· Seen\*\* — /);
    assert.match(transcript, /· Heard\*\* — /);
    assert.match(transcript, /_On screen: Bees_/);

    // Time order, not stream order: the opening shot precedes the first spoken line.
    const firstSeen = transcript.indexOf('A wide shot of a stage.');
    const firstHeard = transcript.indexOf('Bees are remarkable animals.');
    assert.ok(firstSeen >= 0 && firstHeard >= 0 && firstSeen < firstHeard);
  });

  test('groups entries under chapter headings when the analysis has them', () => {
    const report = sampleReport({
      eyes: { shots: [{ start: 0, end: 5, visible: 'An opening title.', on_screen_text: [] }] },
    });
    const markdown = renderReport(report);
    const transcript = transcriptPart(markdown);
    assert.match(transcript, /^### /m, 'the merged transcript should be navigable by heading');
  });

  test('leaves an ordinary report exactly as it was', () => {
    const markdown = renderReport(sampleReport());
    const transcript = transcriptPart(markdown);
    assert.doesNotMatch(transcript, /· Seen\*\* — /);
    assert.doesNotMatch(transcript, /· Heard\*\* — /);
    // The plain renderer still makes paragraphs with deep-linked timestamps.
    assert.match(transcript, /\[\d+(?::\d{2})+\]\(https:\/\/www\.youtube\.com\/watch\?v=dQw4w9WgXcQ&t=\d+s\)/);
  });

  test('a silent video still shows what the camera saw', () => {
    const report = sampleReport({
      transcript: { source: 'none_no_speech', language: null, detail: null, segments: [] },
      eyes: { shots: [{ start: 0, end: 8, visible: 'Rain on a window.', on_screen_text: [] }] },
    });
    const transcript = transcriptPart(renderReport(report));
    assert.match(transcript, /No speech detected/);
    assert.match(transcript, /Rain on a window\./);
  });
});
