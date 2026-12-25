import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { parseFacebookUrl, facebookUrl, isFacebookUrl } from '../src/facebook.js';

describe('the three shapes a person pastes', () => {
  test('a reel URL', () => {
    assert.deepEqual(parseFacebookUrl('https://www.facebook.com/reel/1441426137789601'), {
      kind: 'video',
      videoId: '1441426137789601',
    });
  });

  test('a watch URL', () => {
    assert.deepEqual(parseFacebookUrl('https://www.facebook.com/watch/?v=1441426137789601'), {
      kind: 'video',
      videoId: '1441426137789601',
    });
    // Facebook serves it both with and without the trailing slash.
    assert.deepEqual(parseFacebookUrl('https://www.facebook.com/watch?v=1441426137789601'), {
      kind: 'video',
      videoId: '1441426137789601',
    });
  });

  test('a page videos URL, which also names the page', () => {
    assert.deepEqual(parseFacebookUrl('https://www.facebook.com/ValgrAI/videos/1441426137789601'), {
      kind: 'video',
      videoId: '1441426137789601',
      page: 'ValgrAI',
    });
  });

  test('a page videos URL with a slug before the id', () => {
    const ref = parseFacebookUrl(
      'https://www.facebook.com/ValgrAI/videos/capstone-week-day-one/1441426137789601',
    );
    assert.equal(ref?.videoId, '1441426137789601');
    assert.equal(ref?.page, 'ValgrAI');
  });

  test('the mobile and short hosts', () => {
    assert.ok(parseFacebookUrl('https://m.facebook.com/reel/1441426137789601'));
    assert.ok(parseFacebookUrl('https://web.facebook.com/reel/1441426137789601'));
    assert.ok(parseFacebookUrl('facebook.com/reel/1441426137789601'));
  });
});

describe('what must not parse', () => {
  test('a lookalike host is not Facebook', () => {
    // The host is matched exactly, never by suffix: this string ends with facebook.com and
    // is a different site entirely.
    assert.equal(parseFacebookUrl('https://facebook.com.evil.example/reel/1441426137789601'), null);
    assert.equal(parseFacebookUrl('https://notfacebook.com/reel/1441426137789601'), null);
    assert.equal(parseFacebookUrl('https://evil.example/www.facebook.com/reel/123456789'), null);
  });

  test('YouTube is not Facebook', () => {
    assert.equal(parseFacebookUrl('https://www.youtube.com/watch?v=jNQXAC9IVRw'), null);
    assert.equal(parseFacebookUrl('jNQXAC9IVRw'), null);
  });

  test('a page with no video is not a video', () => {
    assert.equal(parseFacebookUrl('https://www.facebook.com/ValgrAI'), null);
    assert.equal(parseFacebookUrl('https://www.facebook.com/ValgrAI/photos'), null);
  });

  test('a non-numeric or too-short id is not an id', () => {
    assert.equal(parseFacebookUrl('https://www.facebook.com/reel/abcdefghij'), null);
    assert.equal(parseFacebookUrl('https://www.facebook.com/reel/1234'), null);
  });

  test('empty and malformed input', () => {
    assert.equal(parseFacebookUrl(''), null);
    assert.equal(parseFacebookUrl('   '), null);
    assert.equal(parseFacebookUrl('not a url at all'), null);
  });
});

test('a reserved first segment is never read as a page name', () => {
  // Otherwise /watch/videos/123 would report a page called "watch", and that name goes on
  // to become a directory in the local mirror.
  const ref = parseFacebookUrl('https://www.facebook.com/watch/videos/1441426137789601');
  assert.equal(ref?.page, undefined);
});

test('the canonical URL round-trips', () => {
  const url = facebookUrl('1441426137789601');
  assert.equal(parseFacebookUrl(url)?.videoId, '1441426137789601');
});

test('isFacebookUrl agrees with the parser', () => {
  assert.equal(isFacebookUrl('https://www.facebook.com/reel/1441426137789601'), true);
  assert.equal(isFacebookUrl('https://www.youtube.com/watch?v=jNQXAC9IVRw'), false);
});
