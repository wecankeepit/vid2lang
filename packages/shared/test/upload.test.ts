import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_UPLOAD_BYTES,
  UPLOAD_ID_PREFIX,
  hasWatchUrl,
  isAudioOnlyUpload,
  isUploadId,
  newUploadId,
  safeUploadName,
  titleFromFilename,
  uploadRejection,
  uploadStoragePath,
} from '../src/upload.js';

describe('upload ids', () => {
  test('are prefixed so they can never collide with a real video id', () => {
    // Video documents are keyed by id across platforms, and a YouTube id is 11 characters of
    // the same alphabet a random id would use. The prefix is a namespace, not a label.
    const id = newUploadId(() => 'abc123');
    assert.equal(id, `${UPLOAD_ID_PREFIX}abc123`);
    assert.ok(isUploadId(id));
  });

  test('a YouTube or Facebook id is not an upload id', () => {
    assert.ok(!isUploadId('dQw4w9WgXcQ'));
    assert.ok(!isUploadId('1352989203395444'));
  });

  test('two uploads of the same file get different ids', () => {
    // Deliberately not derived from the bytes: two people uploading the same recording are
    // two jobs, and hashing the content would silently merge them.
    assert.notEqual(newUploadId(), newUploadId());
  });
});

describe('what has a watch URL', () => {
  test('an upload does not, by platform or by id', () => {
    assert.ok(!hasWatchUrl('upload', 'up_abc'));
    assert.ok(!hasWatchUrl(undefined, 'up_abc'));
  });

  test('everything else does', () => {
    assert.ok(hasWatchUrl('youtube', 'dQw4w9WgXcQ'));
    assert.ok(hasWatchUrl('facebook', '1352989203395444'));
    assert.ok(hasWatchUrl(undefined, 'dQw4w9WgXcQ'));
  });
});

describe('titles from filenames', () => {
  test('the extension goes and the rest stays', () => {
    assert.equal(titleFromFilename('Board meeting 2026-03-04.mp4'), 'Board meeting 2026-03-04');
    assert.equal(titleFromFilename('lecture.part2.mov'), 'lecture.part2');
  });

  test('a path is reduced to its filename', () => {
    assert.equal(titleFromFilename('/Users/me/Movies/clip.mp4'), 'clip');
    assert.equal(titleFromFilename('C:\\Videos\\clip.mp4'), 'clip');
  });

  test('a dotfile keeps its name rather than becoming empty', () => {
    assert.equal(titleFromFilename('.hidden'), '.hidden');
  });

  test('something unusable still yields a title', () => {
    assert.equal(titleFromFilename(''), 'Untitled upload');
  });
});

describe('which files are accepted', () => {
  test('the containers in the brief', () => {
    for (const name of ['a.mp4', 'a.mov', 'a.m4v', 'a.webm', 'a.mkv', 'a.mp3', 'a.m4a', 'a.wav']) {
      assert.equal(uploadRejection(name, 1024), null, name);
    }
  });

  test('case does not matter', () => {
    assert.equal(uploadRejection('HOLIDAY.MP4', 1024), null);
  });

  test('anything else is refused by name, with the name in the message', () => {
    const why = uploadRejection('notes.pdf', 1024);
    assert.match(why ?? '', /\.pdf/);
    assert.match(why ?? '', /accepted formats/);
  });

  test('a file with no extension is refused rather than guessed at', () => {
    assert.match(uploadRejection('recording', 1024) ?? '', /no file extension/);
  });

  test('empty and oversized files are refused', () => {
    assert.match(uploadRejection('a.mp4', 0) ?? '', /empty/);
    assert.match(uploadRejection('a.mp4', MAX_UPLOAD_BYTES + 1) ?? '', /limit is 2 GB/);
    assert.equal(uploadRejection('a.mp4', MAX_UPLOAD_BYTES), null, 'exactly at the cap is fine');
  });

  test('audio-only files are recognised, because they skip motion', () => {
    assert.ok(isAudioOnlyUpload('podcast.mp3'));
    assert.ok(isAudioOnlyUpload('interview.WAV'));
    assert.ok(!isAudioOnlyUpload('talk.mp4'));
  });
});

describe('where an upload is stored', () => {
  test('under the uploader and the video, so a rule and a sweep can both find it', () => {
    assert.equal(
      uploadStoragePath('uid1', 'up_abc', 'clip.mp4'),
      'uploads/uid1/up_abc/clip.mp4',
    );
  });

  test('a filename cannot escape its prefix', () => {
    // The one that matters. Without this, a file named to traverse would produce an object
    // path that no longer starts with this user's uploads prefix, and the Storage rule
    // guarding that prefix would never see it.
    const path = uploadStoragePath('uid1', 'up_abc', '../../reports/vid/gemini/latest.md');
    assert.ok(path.startsWith('uploads/uid1/up_abc/'), path);
    assert.equal(path.split('/').length, 4, path);
  });

  test('separators and control characters are removed from the stored name', () => {
    assert.equal(safeUploadName('a/b\\c.mp4'), 'c.mp4');
    assert.equal(safeUploadName('line\nbreak.mp4'), 'linebreak.mp4');
    assert.ok(!safeUploadName('we*ird?.mp4').includes('*'));
  });

  test('spaces survive, because filenames have them', () => {
    assert.equal(safeUploadName('Board meeting.mp4'), 'Board meeting.mp4');
  });

  test('a name that sanitises to nothing still produces an object name', () => {
    assert.equal(safeUploadName('///'), 'upload');
  });
});
