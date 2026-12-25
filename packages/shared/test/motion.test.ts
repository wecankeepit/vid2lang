import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MOTION_MIN_DURATION_SECONDS,
  MotionClass,
  MotionMeasure,
  REDUCED_FPS,
  fpsFor,
} from '../src/types/motion.js';

/**
 * The contract between the worker, which can run ffmpeg, and the Cloud Function, which
 * cannot and therefore has to be told.
 */

describe('the frame rate a class asks for', () => {
  test('slides get a fifth of the frames', () => {
    assert.equal(fpsFor('slides'), REDUCED_FPS);
    assert.equal(REDUCED_FPS, 0.2);
  });

  test('a still takes the same reduced rate rather than a path of its own', () => {
    // Audio-only would be better for a still, but only by about 30%: at 0.2 fps its frames
    // already cost less than its audio. That is not enough to earn a download, an audio
    // extraction and an upload for a class the corpus has one of.
    assert.equal(fpsFor('still'), REDUCED_FPS);
  });

  test('real video gets Gemini\'s default, expressed as null rather than 1', () => {
    // Null and 1 are the same request but not the same code path: sending an explicit fps
    // means sending videoMetadata, and every report so far was produced without it. Null
    // keeps the unchanged lane byte-for-byte unchanged.
    assert.equal(fpsFor('video'), null);
    assert.equal(fpsFor(null), null);
    assert.equal(fpsFor(undefined), null);
  });

  test('an unmeasured video is analysed exactly as before', () => {
    // The important safety property. Every video that existed before this feature has no
    // class at all, and none of them may change behaviour because of it.
    assert.equal(fpsFor(undefined), null);
  });
});

describe('when a video is worth measuring', () => {
  test('the floor is ten minutes', () => {
    // Below it the classification costs more waiting than it saves: the saving runs at about
    // 57 video tokens a second, so a two-minute clip is worth half a cent.
    assert.equal(MOTION_MIN_DURATION_SECONDS, 600);
  });
});

describe('the measurement written to the video document', () => {
  test('it round-trips the shape the worker writes', () => {
    const parsed = MotionMeasure.safeParse({
      motion: 0.035,
      motionP90: 0.21,
      drift: 7.776,
      driftMax: 21.4,
      samples: 48,
      windows: 12,
      durationSeconds: 5215,
      class: 'slides',
    });
    assert.ok(parsed.success, parsed.success ? '' : parsed.error.message);
    assert.equal(parsed.data.class, 'slides');
  });

  test('an unknown class is rejected rather than passed through', () => {
    // A class the function does not understand would fall through `fpsFor` to null and
    // quietly analyse at full price, which is the failure that looks like it worked.
    const parsed = MotionMeasure.safeParse({
      motion: 0,
      motionP90: 0,
      drift: 0,
      driftMax: 0,
      samples: 1,
      windows: 1,
      durationSeconds: 1,
      class: 'static',
    });
    assert.equal(parsed.success, false);
  });

  test('the three classes are the three classes', () => {
    assert.deepEqual(MotionClass.options, ['still', 'slides', 'video']);
  });
});
