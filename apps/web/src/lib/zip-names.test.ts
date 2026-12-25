import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { ReportDoc } from '@vid2lang/shared';
import { zipPaths } from './zip-names.js';

/**
 * What the zip calls each file.
 *
 * Tested here rather than by driving a download, because a browser will not let a test look
 * inside the file it just saved — and this is the part that was wrong. Two reports wanting
 * one filename meant the zip quietly contained one of them.
 */

function report(fields: Partial<ReportDoc>): ReportDoc {
  return {
    videoId: 'vid1',
    engine: 'gemini',
    runId: 'run1',
    storagePath: 'reports/vid1/gemini/run1.md',
    latestStoragePath: 'reports/vid1/gemini/latest.md',
    transcriptSource: 'whisper_large_v3',
    model: 'gemini-3.8-flash',
    armVariant: 'url',
    summary: '',
    title: 'A Talk',
    channel: 'Demo',
    generatedAt: '2026-09-12T00:00:00.000Z',
    ...fields,
  } as ReportDoc;
}

test('a report and its twin share a stem, so they sort together', () => {
  const paths = zipPaths([report({})]);
  assert.deepEqual(paths.get('vid1'), {
    md: 'Demo/A Talk.gemini.md',
    pdf: 'Demo/A Talk.gemini.pdf',
  });
});

test('two reports wanting one filename both get the longer one', () => {
  // The production case: two uploads both titled `upload_test`. Before this, one of them was
  // simply absent from the zip and nothing said so.
  const paths = zipPaths([
    report({ videoId: 'up_a', title: 'upload_test', channel: 'Uploads' }),
    report({ videoId: 'up_b', title: 'upload_test', channel: 'Uploads' }),
  ]);
  assert.equal(paths.get('up_a')!.md, 'Uploads/upload_test.up_a.gemini.md');
  assert.equal(paths.get('up_b')!.md, 'Uploads/upload_test.up_b.gemini.md');
  // Nobody keeps the bare name. Which one kept it would otherwise depend on the sort order
  // of the page, and the file would imply it was the only report of that title.
  const names = [...paths.values()].map((p) => p.md);
  assert.ok(!names.includes('Uploads/upload_test.gemini.md'));
  assert.equal(new Set(names).size, 2);
});

test('an uncontested name stays short even when a contested one is present', () => {
  const paths = zipPaths([
    report({ videoId: 'up_a', title: 'upload_test', channel: 'Uploads' }),
    report({ videoId: 'up_b', title: 'upload_test', channel: 'Uploads' }),
    report({ videoId: 'vid9', title: 'Something Else', channel: 'Uploads' }),
  ]);
  assert.equal(paths.get('vid9')!.md, 'Uploads/Something Else.gemini.md');
});

test('the same video under two engines was never in contention', () => {
  const paths = zipPaths([
    report({ videoId: 'vid1', engine: 'gemini' }),
    report({ videoId: 'vid1', engine: 'twelvelabs' }),
  ]);
  // Keyed by videoId, so the second overwrites the first in this map — but the names it
  // produces differ, which is what the zip depends on. Checked by naming them one at a time.
  assert.equal(zipPaths([report({ engine: 'gemini' })]).get('vid1')!.md, 'Demo/A Talk.gemini.md');
  assert.equal(
    zipPaths([report({ engine: 'twelvelabs' })]).get('vid1')!.md,
    'Demo/A Talk.twelvelabs.md',
  );
  assert.equal(paths.size, 1);
});

test('a report with no usable title falls back to its id and is not doubled', () => {
  const paths = zipPaths([
    report({ videoId: 'vid1', title: '...' }),
    report({ videoId: 'vid1', title: '???' }),
  ]);
  // Both reduce to the video id, so the disambiguator would produce `vid1.vid1` — it is
  // suppressed rather than making a name that says nothing twice.
  assert.equal(paths.get('vid1')!.md, 'Demo/vid1.gemini.md');
});

test('the translated title leads, because that is what the reader navigates by', () => {
  const paths = zipPaths([
    report({ title: '对话Macaron AI CEO陈锴杰', titleTranslated: 'In Conversation' }),
  ]);
  assert.equal(paths.get('vid1')!.md, 'Demo/In Conversation.gemini.md');
});

test('a channel with nothing usable in its name still lands somewhere', () => {
  const paths = zipPaths([report({ channel: '///' })]);
  assert.equal(paths.get('vid1')!.md, 'unknown/A Talk.gemini.md');
});
