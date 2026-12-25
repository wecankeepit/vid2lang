import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  parseYouTubeUrl,
  parseIso8601Duration,
  parseStartParam,
  watchUrl,
} from '../src/youtube.js';

const VIDEO = 'dQw4w9WgXcQ';
const CHANNEL = 'UCuAXFkgsw1L7xaCfnd5JJOw';
const PLAYLIST = 'PLrAXtmRdnEQy6nuLMfO6uJbZ2vKMlpZ4X';

test('video URLs in every shape people paste', () => {
  const forms = [
    `https://www.youtube.com/watch?v=${VIDEO}`,
    `http://youtube.com/watch?v=${VIDEO}`,
    `youtube.com/watch?v=${VIDEO}`,
    `https://m.youtube.com/watch?v=${VIDEO}`,
    `https://music.youtube.com/watch?v=${VIDEO}`,
    `https://youtu.be/${VIDEO}`,
    `https://www.youtube.com/shorts/${VIDEO}`,
    `https://www.youtube.com/embed/${VIDEO}`,
    `https://www.youtube.com/live/${VIDEO}`,
    `https://www.youtube-nocookie.com/embed/${VIDEO}`,
    VIDEO,
  ];
  for (const form of forms) {
    assert.deepEqual(parseYouTubeUrl(form), { kind: 'video', videoId: VIDEO }, form);
  }
});

test('a watch URL inside a playlist is still a video, and remembers the playlist', () => {
  const ref = parseYouTubeUrl(`https://www.youtube.com/watch?v=${VIDEO}&list=${PLAYLIST}`);
  assert.deepEqual(ref, { kind: 'video', videoId: VIDEO, playlistId: PLAYLIST });
});

test('a list with no video is a playlist', () => {
  assert.deepEqual(parseYouTubeUrl(`https://www.youtube.com/watch?list=${PLAYLIST}`), {
    kind: 'playlist',
    playlistId: PLAYLIST,
  });
  assert.deepEqual(parseYouTubeUrl(`https://www.youtube.com/playlist?list=${PLAYLIST}`), {
    kind: 'playlist',
    playlistId: PLAYLIST,
  });
});

test('a timestamp on a video URL is carried through', () => {
  assert.deepEqual(parseYouTubeUrl(`https://youtu.be/${VIDEO}?t=90`), {
    kind: 'video',
    videoId: VIDEO,
    startSeconds: 90,
  });
  assert.equal(parseStartParam('1h2m3s'), 3723);
  assert.equal(parseStartParam('90s'), 90);
  assert.equal(parseStartParam('2m'), 120);
  assert.equal(parseStartParam('nonsense'), null);
  assert.equal(parseStartParam(null), null);
});

test('channels, handles, legacy users, and custom names', () => {
  assert.deepEqual(parseYouTubeUrl(`https://www.youtube.com/channel/${CHANNEL}`), {
    kind: 'channel',
    channelId: CHANNEL,
  });
  assert.deepEqual(parseYouTubeUrl(CHANNEL), { kind: 'channel', channelId: CHANNEL });
  assert.deepEqual(parseYouTubeUrl('https://www.youtube.com/@veritasium'), {
    kind: 'handle',
    handle: 'veritasium',
  });
  // The tab suffix YouTube adds when you land on a channel page.
  assert.deepEqual(parseYouTubeUrl('https://www.youtube.com/@veritasium/videos'), {
    kind: 'handle',
    handle: 'veritasium',
  });
  assert.deepEqual(parseYouTubeUrl('@veritasium'), { kind: 'handle', handle: 'veritasium' });
  assert.deepEqual(parseYouTubeUrl('https://www.youtube.com/user/vsauce'), {
    kind: 'user',
    username: 'vsauce',
  });
  assert.deepEqual(parseYouTubeUrl('https://www.youtube.com/c/kurzgesagt'), {
    kind: 'custom',
    name: 'kurzgesagt',
  });
});

test('non-YouTube and malformed input is rejected rather than guessed at', () => {
  const rejected = [
    '',
    '   ',
    'https://vimeo.com/12345',
    'https://www.youtube.com/watch?v=tooshort',
    'https://www.youtube.com/watch',
    'https://www.youtube.com/channel/notachannelid',
    'https://notyoutube.com/watch?v=' + VIDEO,
    'https://www.youtube.com/@ab',
    'just some words',
  ];
  for (const input of rejected) {
    assert.equal(parseYouTubeUrl(input), null, JSON.stringify(input));
  }
});

test('a lookalike host is not YouTube', () => {
  // youtube.com.evil.example resolves to evil.example, and a substring match would take it.
  assert.equal(parseYouTubeUrl('https://youtube.com.evil.example/watch?v=' + VIDEO), null);
  assert.equal(parseYouTubeUrl('https://evilyoutube.com/watch?v=' + VIDEO), null);
});

test('ISO 8601 durations', () => {
  assert.equal(parseIso8601Duration('PT3M33S'), 213);
  assert.equal(parseIso8601Duration('PT1H2M3S'), 3723);
  assert.equal(parseIso8601Duration('PT45S'), 45);
  assert.equal(parseIso8601Duration('PT2H'), 7200);
  assert.equal(parseIso8601Duration('P1DT2H'), 93600);
  assert.equal(parseIso8601Duration('PT0S'), 0);
  // Live streams and unprocessed uploads come back with no duration at all.
  assert.equal(parseIso8601Duration('P0D'), 0);
  assert.equal(parseIso8601Duration('garbage'), 0);
});

test('watchUrl round-trips', () => {
  assert.deepEqual(parseYouTubeUrl(watchUrl(VIDEO)), { kind: 'video', videoId: VIDEO });
});
