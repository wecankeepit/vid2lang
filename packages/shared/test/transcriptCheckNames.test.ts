import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { TRANSCRIPT_CHECK_NAMES, Transcript, TranscriptCheck } from '../src/index.js';

/** Every check name the Python worker constructs, read from its source. */
function checkNamesInWorkerSource(): Set<string> {
  const names = new Set<string>();
  for (const file of ['transcript.py', 'validation.py', 'audio_transcript.py']) {
    const path = fileURLToPath(
      new URL(`../../../worker/src/vid2lang_worker/${file}`, import.meta.url),
    );
    const source = readFileSync(path, 'utf8');
    for (const m of source.matchAll(/Check\(\s*(?:name=)?"([a-z_]+)"/g)) {
      names.add(m[1]!);
    }
  }
  return names;
}

/**
 * The check-name field, which took eighteen reports down on 2026-10-14.
 *
 * `TranscriptCheck.name` was `z.enum([...five names])`. The worker added three more and every
 * transcript written afterwards failed `Transcript.safeParse` — so `parseTranscript` returned
 * null, `onTranscriptReady` received no transcript, and the re-render was skipped **in
 * silence**. The transcripts themselves were correct; the reports stayed rendered from the
 * interim automatic track. Nothing errored anywhere a person would look.
 */

const transcript = (names: string[]) => ({
  source: 'whisper_large_v3',
  language: 'en',
  segments: [{ start_seconds: 0, end_seconds: 4, text: 'a line of speech' }],
  validation: {
    manualAccepted: false,
    checks: names.map((name) => ({ name, passed: true, detail: 'detail' })),
  },
});

describe('a new check name cannot take a transcript down', () => {
  test('every name the worker writes today parses', () => {
    /**
     * **Read out of the worker's own source, not copied from it.**
     *
     * This list used to be a hand-maintained array with a comment saying where the real one
     * lived. That is a second copy of the thing whose drift caused the outage, and it drifted
     * on the very next check name added — `speech_coverage` went into the worker and this
     * test went on asserting the old eight, green.
     *
     * Parsing Python from a TypeScript test is ugly, and it is the only version of this test
     * that can actually fail when the worker changes. The regex covers both forms the worker
     * uses, `Check("name", ...)` and `Check(name="name", ...)`, on one line or wrapped.
     */
    const written = [...checkNamesInWorkerSource()];
    assert.ok(
      written.length >= 8,
      `only found ${written.length} check names in the worker source; the regex has probably ` +
        'stopped matching rather than the worker having stopped writing them',
    );
    for (const name of written) {
      assert.equal(TranscriptCheck.safeParse({ name, passed: true, detail: 'd' }).success,
                   true, name);
    }
    // And the authoring list stays in step with them, so a reader switching on the value
    // sees the same set the worker writes — plus the names only STORED reports carry. The
    // worker stopped writing these two when it stopped running a local model (2026-12-18);
    // they stay in the list so a reader switching on a stored report's check still knows them.
    const retired = ['window_coverage', 'speech_coverage'];
    assert.deepEqual([...TRANSCRIPT_CHECK_NAMES].sort(), [...written, ...retired].sort());
  });

  test('a name nobody has heard of still parses', () => {
    /**
     * The actual requirement. A check name is additive information written by the Python
     * worker, and this project's rule is strict on write, tolerant on read — because a schema
     * is also what parses what is already written. An enum here is strict on read.
     */
    const parsed = Transcript.safeParse(transcript(['something_added_next_year']));
    assert.equal(parsed.success, true, JSON.stringify(parsed.error?.issues?.[0]));
  });

  test('the whole transcript survives a mix of known and unknown names', () => {
    const parsed = Transcript.safeParse(
      transcript(['whisper_agreement', 'segment_lengths', 'a_future_check']),
    );
    assert.equal(parsed.success, true);
    assert.equal(parsed.data!.validation!.checks.length, 3);
  });

  test('the fields that are load-bearing are still enforced', () => {
    // Tolerant on the name is not tolerant on everything: a check missing `passed` is
    // malformed and should still be refused.
    assert.equal(TranscriptCheck.safeParse({ name: 'speech', detail: 'd' }).success, false);
    assert.equal(TranscriptCheck.safeParse({ name: 'speech', passed: 'yes', detail: 'd' })
                   .success, false);
    assert.equal(TranscriptCheck.safeParse({ passed: true, detail: 'd' }).success, false);
  });
});
