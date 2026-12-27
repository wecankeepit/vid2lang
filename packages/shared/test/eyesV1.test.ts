import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { z } from 'zod';
import {
  EYES_V1_BEAT_GRAIN,
  EYES_V1_KNOWN_MOVERS,
  EYES_V1_NO_TRANSCRIPT,
  EYES_V1_OVERVIEW_USER_TEMPLATE,
  EYES_V1_SOUND_USER_TEMPLATE,
  EYES_V1_SYSTEM_INSTRUCTION,
  EYES_V1_USER_TEMPLATE,
  eyesV1UserPrompt,
} from '../src/prompt.js';
import { EyesV1Overview, EyesV1Result, EyesV1ShotMover, EyesV1Sound, EYES_V1_TIME_BASES } from '../src/types/eyesV1.js';
import { eyesJsonSchema } from '../src/types/eyes.js';

const here = dirname(fileURLToPath(import.meta.url));
const schemaDir = join(here, '..', 'schema');
const emitted = (name: string): Record<string, unknown> =>
  JSON.parse(readFileSync(join(schemaDir, name), 'utf8'));
const prompts = (): Record<string, string> => emitted('prompt.json') as Record<string, string>;

function depth(value: unknown): number {
  if (value && typeof value === 'object') {
    return 1 + Math.max(0, ...Object.values(value as object).map(depth));
  }
  return 0;
}

const judged = (text: string, certainty = 'clear') => ({ text, certainty });

describe('eyes.v1 limits of the gateway that carries it', () => {
  // bloomwinnow: "at most 20,000 characters as JSON and 12 levels deep". The range schema sat at
  // exactly 12 before `text` stopped being nullable, which is no margin: a counter that treats
  // an array as a level differently would refuse every ask.
  for (const name of ['eyes-v1.schema.json', 'eyes-v1-sound.schema.json', 'eyes-v1-overview.schema.json']) {
    test(`${name} stays well inside the gateway's size and depth`, () => {
      const schema = emitted(name);
      assert.ok(JSON.stringify(schema).length < 12_000, 'size');
      assert.ok(depth(schema) <= 12, `depth ${depth(schema)}`);
    });
  }

  test('the emitted files are the schemas the source describes, not a stale copy', () => {
    const fresh = (s: z.ZodType) => z.toJSONSchema(s, { target: 'draft-2020-12', io: 'output' });
    const strip = (o: Record<string, unknown>) => {
      const { $id, title, description, ...rest } = o as Record<string, unknown>;
      void $id; void title; void description;
      return rest;
    };
    assert.deepEqual(strip(emitted('eyes-v1.schema.json')), fresh(EyesV1Result));
    assert.deepEqual(strip(emitted('eyes-v1-sound.schema.json')), fresh(EyesV1Sound));
    assert.deepEqual(strip(emitted('eyes-v1-overview.schema.json')), fresh(EyesV1Overview));
  });

  test('the report schema is not touched: eyes.schema.json is still the old one', () => {
    const { $id, title, description, ...rest } = emitted('eyes.schema.json') as Record<string, unknown>;
    void $id; void title; void description;
    assert.deepEqual(rest, eyesJsonSchema());
  });
});

describe('eyes.v1 shape', () => {
  test("a shot mover's keys are in the contract's delivery order", () => {
    // A model writes keys in the order the schema lists them, so this order IS the delivery
    // order: if one prompt cannot carry six, the last ones are the ones that give.
    assert.deepEqual(Object.keys(EyesV1ShotMover.shape), [
      'id', 'doing', 'position', 'attention', 'manner', 'travel', 'speaking',
    ]);
  });

  test('a well-formed answer parses and a missing mover field does not', () => {
    const mover = {
      id: 'm1', doing: judged('skates'), position: judged('centre'), attention: judged('', 'cannot_tell'),
      manner: judged('light'), travel: judged('away'), speaking: judged('no', 'unsure'),
    };
    const answer = {
      shots: [{
        start: 0, end: 5, visible: 'A man skates.',
        camera: { size: 'wide', angle: null, movement: 'static', transition_in: 'none' },
        movers: [mover],
      }],
      movers: [{
        id: 'm1', kind: 'person', group_size: null, label: 'the skater', look: 'hat', first_seen: 0,
        manner: { energy: judged('x'), tempo: judged('x'), weight: judged('x'), hesitation: judged('x'),
                  comic_timing: judged('', 'cannot_tell') },
        facing: judged('away', 'unsure'),
      }],
      events: [{ id: 'e1', shot: 0, mover: 'm1', what: 'leans', start: 3, end: null, time_basis: 'clock' }],
      on_screen_text: [{ text: 'Hi', start: 1, end: 2, time_basis: 'clock' }],
    };
    assert.ok(EyesV1Result.safeParse(answer).success);
    const broken = structuredClone(answer) as typeof answer;
    delete (broken.shots[0]!.movers[0] as Record<string, unknown>).speaking;
    assert.equal(EyesV1Result.safeParse(broken).success, false);
  });

  test('a camera value outside the vocabulary is refused by the schema', () => {
    const shot = { start: 0, end: 1, visible: 'x', movers: [],
      camera: { size: 'huge', angle: null, movement: null, transition_in: null } };
    assert.equal(EyesV1Result.safeParse({ shots: [shot], movers: [], events: [], on_screen_text: [] }).success, false);
  });

  test('the model is never offered a basis it cannot know', () => {
    // frame_count was removed after a seat reading the file said it for every timed claim.
    assert.deepEqual([...EYES_V1_TIME_BASES], ['clock', 'shot_boundary', 'transcript_line', 'order_only']);
    assert.ok(!EYES_V1_USER_TEMPLATE.includes('frame_count'));
  });
});

describe('eyes.v1 prompts', () => {
  test('are emitted to prompt.json under their own keys, and the report prompt keys are untouched', () => {
    const p = prompts();
    assert.equal(p.eyesV1System, EYES_V1_SYSTEM_INSTRUCTION);
    assert.equal(p.eyesV1User, EYES_V1_USER_TEMPLATE);
    assert.equal(p.eyesV1NoTranscript, EYES_V1_NO_TRANSCRIPT);
    assert.equal(p.eyesV1KnownMovers, EYES_V1_KNOWN_MOVERS);
    assert.equal(p.eyesV1BeatGrain, EYES_V1_BEAT_GRAIN);
    assert.equal(p.eyesV1OverviewUser, EYES_V1_OVERVIEW_USER_TEMPLATE);
    assert.equal(p.eyesV1SoundUser, EYES_V1_SOUND_USER_TEMPLATE);
    assert.ok(p.eyesUser?.includes('on_screen_text; an empty list when there is none'));
    assert.ok(p.eyesSystem?.startsWith('You are producing a record of what a video shows, for a reader who cannot hear it.'));
  });

  test('the picture prompt never asks for sound, and keeps the line that forbids inferring it', () => {
    for (const text of [EYES_V1_SYSTEM_INSTRUCTION, EYES_V1_USER_TEMPLATE]) {
      assert.ok(/do not infer anything from sound/i.test(EYES_V1_SYSTEM_INSTRUCTION));
      assert.ok(!/music|instrument|sound effect/i.test(text.replace(/do not infer anything from sound/gi, '')));
    }
  });

  test('the no-transcript line never says the video is silent', () => {
    assert.ok(/no transcript is available/i.test(EYES_V1_NO_TRANSCRIPT));
    assert.ok(!/silent|no speech|no sound/i.test(EYES_V1_NO_TRANSCRIPT.replace('whether it has speech', '')));
  });

  test('the known-movers section keeps ids stable and says what to do when unsure', () => {
    assert.ok(EYES_V1_KNOWN_MOVERS.includes('{movers}') && EYES_V1_KNOWN_MOVERS.includes('{next_id}'));
    assert.ok(/use its id/i.test(EYES_V1_KNOWN_MOVERS));
    assert.ok(/do not list it in movers/i.test(EYES_V1_KNOWN_MOVERS));
    assert.ok(/treat it as new/i.test(EYES_V1_KNOWN_MOVERS));
  });

  test('the beat grain says order is the claim and lifts the length floor', () => {
    assert.ok(/as short as a tenth of a second/i.test(EYES_V1_BEAT_GRAIN));
    assert.ok(/the order is what the reader relies on/i.test(EYES_V1_BEAT_GRAIN));
    assert.ok(/order_only/.test(EYES_V1_BEAT_GRAIN));
    assert.ok(!/music|instrument|sound effect/i.test(EYES_V1_BEAT_GRAIN));
  });

  test('the overview prompt asks for orientation, never speech or sound, and keeps parts contiguous', () => {
    const t = EYES_V1_OVERVIEW_USER_TEMPLATE;
    assert.ok(t.includes('{duration}'));
    assert.ok(/not held to the second/i.test(t));
    assert.ok(/each end equal to the next start/i.test(t));
    assert.ok(/do not infer anything from sound/i.test(t));
    assert.ok(!/music|instrument|sound effect/i.test(t.replace(/do not infer anything from sound/gi, '')));
  });

  test('the sound prompt forbids counts, absence and speech', () => {
    assert.ok(/never count short repeated sounds/i.test(EYES_V1_SOUND_USER_TEMPLATE));
    assert.ok(/never say that nothing is audible/i.test(EYES_V1_SOUND_USER_TEMPLATE));
    assert.ok(/do not transcribe or summarise what is said/i.test(EYES_V1_SOUND_USER_TEMPLATE));
  });

  test('the window is filled in everywhere it appears', () => {
    const filled = eyesV1UserPrompt(70, 100);
    assert.ok(!filled.includes('{start}') && !filled.includes('{end}') && !filled.includes('{duration}'));
    assert.ok(filled.includes('seconds 70 to 100') && filled.includes('from 0 to 30'));
  });
});
