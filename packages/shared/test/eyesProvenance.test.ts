import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import {
  describeEyesWindow,
  renderEyesProvenance,
} from '../src/render/report.js';
import type { StoredEyesWindow } from '../src/types/eyes.js';

/**
 * The surfacing line: what each eyes description was made from.
 *
 * Driven through the renderer rather than asserted against its source, because a source-text
 * check proves only that a string was typed. Every case the wording promises is here: the file
 * way, the frames way, the paid call, no transcript, a transcript that was never recorded, and
 * a null model.
 */

const base: StoredEyesWindow = { start: 0, end: 300 };

function win(fields: Partial<StoredEyesWindow>): StoredEyesWindow {
  return { ...base, ...fields };
}

const has = (line: string, text: string) =>
  assert.ok(
    line.includes(text),
    `expected to contain ${JSON.stringify(text)}\n  got: ${line}`,
  );

const lacks = (line: string, text: string) =>
  assert.ok(
    !line.includes(text),
    `expected NOT to contain ${JSON.stringify(text)}\n  got: ${line}`,
  );

describe('the file way', () => {
  test('names the surface, the model, and the lines it was given', () => {
    assert.equal(
      describeEyesWindow(
        win({
          way: 'file',
          answeredBy: 'web',
          modelSurface: 'antigravity',
          model: 'gemini-4-neon-high',
          transcriptLines: 42,
        }),
      ),
      'Described from the video itself by antigravity (gemini-4-neon-high), with the 42 ' +
        'transcript lines covering this stretch.',
    );
  });

  test('carries no warning about fast motion, which is the frames way only', () => {
    lacks(
      describeEyesWindow(win({ way: 'file', transcriptLines: 1 })),
      'may be described wrongly',
    );
  });

  test('says "line" for one and "lines" for more', () => {
    has(
      describeEyesWindow(win({ way: 'file', transcriptLines: 1 })),
      'the 1 transcript line ',
    );
    has(
      describeEyesWindow(win({ way: 'file', transcriptLines: 2 })),
      'the 2 transcript lines ',
    );
  });
});

describe('the frames way', () => {
  const frames = win({
    way: 'frames',
    fps: 1,
    answeredBy: 'cli',
    modelSurface: 'Claude Code',
    model: 'claude-opus-5-5',
    transcriptLines: 9,
  });

  test('names the stills, the interval, the seat and the model', () => {
    has(
      describeEyesWindow(frames),
      'Described from still images, one every second, by Claude Code (claude-opus-5-5), with ' +
        'the 9 transcript lines covering this stretch.',
    );
  });

  test('warns that fast motion may be misread, as a risk and not a certainty', () => {
    has(describeEyesWindow(frames), 'may be described wrongly');
    lacks(describeEyesWindow(frames), 'can be described wrongly');
  });

  test('names the two failures that were actually observed', () => {
    has(describeEyesWindow(frames), 'appearing or disappearing');
    has(describeEyesWindow(frames), 'summarised rather than counted');
  });

  test('never claims frames is worse at on-screen text or at following the video', () => {
    const line = describeEyesWindow(frames).toLowerCase();

    lacks(line, 'text');
    lacks(line, 'less accurate');
    lacks(line, 'less reliable');
  });

  test('states a sub-second rate as the gap between stills', () => {
    has(
      describeEyesWindow(win({ way: 'frames', fps: 0.2 })),
      'one every 5 seconds',
    );
  });

  test('drops the interval rather than inventing one when fps was not recorded', () => {
    const line = describeEyesWindow(win({ way: 'frames' }));

    has(line, 'Described from still images by');
    lacks(line, 'one every');
  });
});

describe('the paid call', () => {
  test('says what made it and that it was the paid route', () => {
    assert.equal(
      describeEyesWindow(
        win({
          way: 'file',
          answeredBy: 'api',
          model: 'gemini-4-neon',
          transcriptLines: 0,
        }),
      ),
      'Described from the video itself by Gemini (gemini-4-neon) on the paid route, with no ' +
        'words for this stretch.',
    );
  });

  test('carries no price, which belongs nowhere in the report body', () => {
    assert.doesNotMatch(
      describeEyesWindow(win({ answeredBy: 'api', model: 'x' })),
      /\$|usd|cost/i,
    );
  });
});

describe('what it refuses to state', () => {
  test('never mentions audio, however the seat reported hearing', () => {
    for (const heard of [true, false, null, undefined]) {
      const line = describeEyesWindow(
        win({ way: 'file', transcriptLines: 0, ...({ heard } as object) }),
      ).toLowerCase();

      lacks(line, 'audio');
      lacks(line, 'sound');
      lacks(line, 'heard');
    }
  });

  test('says nothing at all about a transcript when the count was never recorded', () => {
    const absent = describeEyesWindow(
      win({ way: 'file', model: 'm', modelSurface: 's' }),
    );

    assert.equal(absent, 'Described from the video itself by s (m).');
    lacks(absent, 'transcript');
  });

  test('says "no words" only for an empty transcript that really was sent', () => {
    has(describeEyesWindow(win({ way: 'file', transcriptLines: 0 })), 'with no words for this stretch');
  });

  test('says nothing at all when none was sent, and when it was not recorded', () => {
    // The three stored answers collapse to two rendered ones on purpose: `null` (the paid
    // route sent none) and absent (never recorded) support no claim about a transcript, so
    // neither gets a clause, and the renderer never has to tell a stored null from a missing
    // key. Only `0` is a transcript we really sent, and it says so.
    const noneSent = describeEyesWindow(win({ way: 'file', transcriptLines: null }));
    const unrecorded = describeEyesWindow(win({ way: 'file' }));

    lacks(noneSent, 'transcript');
    lacks(noneSent, 'no words');
    lacks(unrecorded, 'transcript');
    lacks(unrecorded, 'no words');
    assert.equal(noneSent, unrecorded, 'the two render identically, which is what makes the split safe');
  });

  test('never leaves an empty pair of brackets when the model is null', () => {
    const line = describeEyesWindow(
      win({ way: 'file', modelSurface: 'antigravity', model: null }),
    );

    has(line, 'by antigravity (model not recorded)');
    lacks(line, '()');
  });

  test('says the model was not recorded on the paid route too', () => {
    has(
      describeEyesWindow(win({ answeredBy: 'api' })),
      'by Gemini (model not recorded) on the paid route',
    );
  });

  test('cites no shot count anywhere, since counts are not stable across asks', () => {
    for (const w of [
      win({ way: 'frames', fps: 1, transcriptLines: 3 }),
      win({ way: 'file', transcriptLines: 3 }),
      win({ answeredBy: 'api', model: 'm' }),
    ]) {
      assert.doesNotMatch(describeEyesWindow(w), /\bshots?\b/i);
    }
  });
});

describe('the block', () => {
  test('renders one row per window, in order, with its span', () => {
    const out = renderEyesProvenance([
      win({
        start: 0,
        end: 300,
        way: 'file',
        modelSurface: 'antigravity',
        model: 'g',
      }),
      win({
        start: 300,
        end: 420,
        way: 'frames',
        fps: 1,
        modelSurface: 'Claude Code',
      }),
    ]);

    has(out, 'How these descriptions were made');
    has(out, '**00:00:00–00:05:00** — Described from the video itself');
    has(out, '**00:05:00–00:07:00** — Described from still images');
    assert.ok(out.indexOf('00:00:00') < out.indexOf('00:05:00'));
  });

  test('renders nothing at all when no window was recorded', () => {
    assert.equal(renderEyesProvenance(undefined), '');
    assert.equal(renderEyesProvenance([]), '');
  });
});
