import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { thumbnailFor, thumbnailStoragePath, youtubeThumbnailUrl } from '../src/thumbnail.js';

describe('where a thumbnail comes from', () => {
  test('YouTube needs no download and no storage', () => {
    // The id is enough to build a public URL, so recording it costs nothing and serving it
    // costs nothing. Anything else would be storing a copy of a file Google already hosts.
    assert.deepEqual(thumbnailFor('jNQXAC9IVRw', 'youtube'), {
      kind: 'youtube-cdn',
      url: 'https://i.ytimg.com/vi/jNQXAC9IVRw/mqdefault.jpg',
    });
  });

  test('a video with no platform recorded is treated as YouTube', () => {
    // Everything written before Facebook support existed has no platform field.
    assert.equal(thumbnailFor('jNQXAC9IVRw', undefined).kind, 'youtube-cdn');
  });

  test('Facebook starts with nothing, because its URLs expire', () => {
    // The worker downloads one on claim and switches this to `stored`. Recording the
    // platform's own signed URL would give the list a link that works today and 404s later.
    assert.deepEqual(thumbnailFor('1441426137789601', 'facebook'), { kind: 'none', url: '' });
  });

  test('the fallback size is available for old videos', () => {
    assert.equal(youtubeThumbnailUrl('abc', 'hq'), 'https://i.ytimg.com/vi/abc/hqdefault.jpg');
  });

  test('stored thumbnails have one path, shared by the writer and the reader', () => {
    assert.equal(thumbnailStoragePath('1441426137789601'), 'thumbnails/1441426137789601.jpg');
  });
});
