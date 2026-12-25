import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseTimestamp, formatTimestamp, rebase } from '../src/types/timestamp.js';
import { TimestampString } from '../src/types/timestamp.js';

test('parses MM:SS and HH:MM:SS', () => {
  assert.equal(parseTimestamp('0:00'), 0);
  assert.equal(parseTimestamp('1:12'), 72);
  assert.equal(parseTimestamp('01:02:03'), 3723);
  assert.equal(parseTimestamp('100:30'), 6030);
});

test('formats seconds as HH:MM:SS', () => {
  assert.equal(formatTimestamp(0), '00:00:00');
  assert.equal(formatTimestamp(72), '00:01:12');
  assert.equal(formatTimestamp(3723), '01:02:03');
  assert.equal(formatTimestamp(-5), '00:00:00');
});

test('round-trips through seconds', () => {
  for (const seconds of [0, 59, 60, 3599, 3600, 86399]) {
    assert.equal(parseTimestamp(formatTimestamp(seconds)), seconds);
  }
});

test('rebase shifts a chunk-relative timestamp to absolute', () => {
  // Chunk 2 of a long video starts 2 h in; "0:30" inside it is really 2:00:30.
  assert.equal(formatTimestamp(rebase(parseTimestamp('0:30'), 7200)), '02:00:30');
});

test('TimestampString rejects malformed input', () => {
  for (const good of ['0:00', '12:34', '1:02:03']) {
    assert.equal(TimestampString.safeParse(good).success, true, good);
  }
  for (const bad of ['', '90', '1:60', '1:2:3:4', 'abc', '12:345']) {
    assert.equal(TimestampString.safeParse(bad).success, false, bad);
  }
});
