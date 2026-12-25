import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { agreementOf, compareAnalyses, formatDrift } from '../src/compare.js';
import { AnalysisResult, StoredAnalysisResult } from '../src/types/analysis.js';

function analysis(overrides: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    summary: '',
    topics: [],
    visual_description: { setting: '', depicted: '', people_objects: [], on_screen_text: [] },
    style_production: {
      format: '',
      shot_types: [],
      pacing: '',
      editing: '',
      tone: '',
      music_sound: '',
    },
    chapters: [],
    ...overrides,
  };
}

function section(left: AnalysisResult, right: AnalysisResult, key: string) {
  const found = compareAnalyses(left, right).find((s) => s.key === key);
  assert.ok(found, `no ${key} section`);
  return found!;
}

describe('prose sections', () => {
  test('the words only one engine used are surfaced', () => {
    // This is the case the compare view exists for: on the same 53 seconds one engine said
    // 3D and the other 2D, and nobody skimming two paragraphs would catch it.
    const left = analysis({
      visual_description: {
        setting: 'A dark grid plane.',
        depicted: '3D animated white peg pieces move along yellow paths. A red circle marks the target.',
        people_objects: [],
        on_screen_text: [],
      },
    });
    const right = analysis({
      visual_description: {
        setting: 'A dark grid plane.',
        depicted: '2D animated white pegs move along yellow paths.',
        people_objects: [],
        on_screen_text: [],
      },
    });

    const depicted = section(left, right, 'depicted');
    assert.equal(depicted.kind, 'prose');
    if (depicted.kind !== 'prose') return;
    assert.ok(depicted.onlyLeft.includes('3d'), depicted.onlyLeft.join(','));
    assert.ok(depicted.onlyLeft.includes('red'));
    assert.ok(depicted.onlyLeft.includes('circle'));
    assert.ok(depicted.onlyRight.includes('2d'), depicted.onlyRight.join(','));
    // What both said is not distinctive and should not clutter either list.
    for (const shared of ['yellow', 'paths', 'animated', 'white', 'move']) {
      assert.ok(!depicted.onlyLeft.includes(shared), shared);
      assert.ok(!depicted.onlyRight.includes(shared), shared);
    }
  });

  test('identical text is close agreement with nothing distinctive', () => {
    const same = analysis({ summary: 'A man explains a puzzle involving pegs on a grid.' });
    const summary = section(same, same, 'summary');
    assert.equal(agreementOf(summary), 'close');
    if (summary.kind !== 'prose') return;
    assert.deepEqual(summary.onlyLeft, []);
    assert.deepEqual(summary.onlyRight, []);
    assert.equal(summary.overlap, 1);
  });

  test('unrelated text is divergent', () => {
    const left = analysis({ summary: 'A documentary about deep sea molluscs.' });
    const right = analysis({ summary: 'Two people assemble flat-pack furniture.' });
    assert.equal(agreementOf(section(left, right, 'summary')), 'divergent');
  });

  test('one engine saying nothing is a disagreement, not agreement', () => {
    const left = analysis({ summary: 'A man explains a puzzle.' });
    const right = analysis({ summary: '' });
    assert.equal(agreementOf(section(left, right, 'summary')), 'divergent');
  });

  test('neither engine saying anything is empty rather than perfect agreement', () => {
    assert.equal(agreementOf(section(analysis(), analysis(), 'summary')), 'empty');
  });

  test('connective words do not count as agreement', () => {
    // Without a common-word filter, two unrelated sentences share "the", "a", "of" and look
    // like partial agreement.
    const left = analysis({ summary: 'The video shows a study of the migration of birds.' });
    const right = analysis({ summary: 'The video shows a review of the assembly of a desk.' });
    const summary = section(left, right, 'summary');
    if (summary.kind !== 'prose') return;
    assert.ok(summary.overlap < 0.3, `overlap was ${summary.overlap}`);
  });
});

describe('list sections', () => {
  test('items are split into shared and one-sided, case-insensitively', () => {
    const left = analysis({ topics: ['Geometry', 'puzzles', 'MoMath'] });
    const right = analysis({ topics: ['geometry', 'logic'] });
    const topics = section(left, right, 'topics');
    assert.equal(topics.kind, 'list');
    if (topics.kind !== 'list') return;
    assert.deepEqual(topics.both, ['Geometry']);
    assert.deepEqual(topics.onlyLeft, ['puzzles', 'MoMath']);
    assert.deepEqual(topics.onlyRight, ['logic']);
  });

  test('agreement follows how much is shared', () => {
    const close = section(
      analysis({ topics: ['a', 'b', 'c'] }),
      analysis({ topics: ['a', 'b', 'c'] }),
      'topics',
    );
    assert.equal(agreementOf(close), 'close');

    const divergent = section(
      analysis({ topics: ['a', 'b', 'c'] }),
      analysis({ topics: ['x', 'y', 'z'] }),
      'topics',
    );
    assert.equal(agreementOf(divergent), 'divergent');
  });

  test('on-screen text only one engine read is a one-sided list', () => {
    const left = analysis({
      visual_description: {
        setting: '',
        depicted: '',
        people_objects: [],
        on_screen_text: ['MoMath'],
      },
    });
    const onScreen = section(left, analysis(), 'on_screen_text');
    if (onScreen.kind !== 'list') return;
    assert.deepEqual(onScreen.onlyLeft, ['MoMath']);
    assert.deepEqual(onScreen.onlyRight, []);
  });
});

describe('chapters', () => {
  const chapter = (start: string, title: string) => ({ start, title, gist: title });

  test('chapters near each other in time are paired, with the drift', () => {
    const left = analysis({ chapters: [chapter('0:00', 'Intro'), chapter('1:00', 'Rules')] });
    const right = analysis({ chapters: [chapter('0:03', 'Opening'), chapter('1:05', 'How to')] });
    const chapters = section(left, right, 'chapters');
    assert.equal(chapters.kind, 'chapters');
    if (chapters.kind !== 'chapters') return;

    assert.equal(chapters.aligned.length, 2);
    assert.equal(chapters.aligned[0]!.driftSeconds, 3);
    assert.equal(chapters.aligned[1]!.driftSeconds, 5);
    assert.equal(agreementOf(chapters), 'close');
  });

  test('a chapter only one engine saw is left unpaired, in timeline order', () => {
    const left = analysis({ chapters: [chapter('0:00', 'Intro'), chapter('5:00', 'Extra')] });
    const right = analysis({ chapters: [chapter('0:00', 'Intro')] });
    const chapters = section(left, right, 'chapters');
    if (chapters.kind !== 'chapters') return;

    assert.equal(chapters.aligned.length, 2);
    assert.equal(chapters.aligned[0]!.driftSeconds, 0);
    assert.equal(chapters.aligned[1]!.right, undefined);
    assert.equal(chapters.aligned[1]!.left?.title, 'Extra');
  });

  test('chapters far apart are not forced into a pair', () => {
    const left = analysis({ chapters: [chapter('0:00', 'A')] });
    const right = analysis({ chapters: [chapter('10:00', 'B')] });
    const chapters = section(left, right, 'chapters');
    if (chapters.kind !== 'chapters') return;
    // Ten minutes apart is not the same chapter, whatever the titles say.
    assert.equal(chapters.aligned.length, 2);
    assert.ok(chapters.aligned.every((pair) => pair.driftSeconds === null));
    assert.equal(agreementOf(chapters), 'divergent');
  });

  test('a right-only chapter appears even with no left chapters at all', () => {
    const chapters = section(analysis(), analysis({ chapters: [chapter('0:00', 'Only')] }), 'chapters');
    if (chapters.kind !== 'chapters') return;
    assert.equal(chapters.aligned.length, 1);
    assert.equal(chapters.aligned[0]!.right?.title, 'Only');
  });
});

test('drift reads as a duration', () => {
  assert.equal(formatDrift(5), '5s');
  assert.equal(formatDrift(59), '59s');
  assert.equal(formatDrift(75), '00:01:15');
});

test('every section of the schema is compared', () => {
  const keys = compareAnalyses(analysis(), analysis()).map((s) => s.key);
  for (const expected of [
    'summary', 'topics', 'setting', 'depicted', 'people_objects', 'on_screen_text',
    'format', 'shot_types', 'pacing', 'editing', 'tone', 'music_sound', 'chapters',
  ]) {
    assert.ok(keys.includes(expected as never), `${expected} is not compared`);
  }
});

describe('quoting is not a disagreement', () => {
  // From the 49-minute concert in the calibration set: both engines read the same song-title
  // cards, Gemini quoted them and Pegasus did not, and the section scored `divergent, both=0`
  // — the worst in the corpus, invented entirely out of punctuation.
  const titles = [
    'Every Breath You Take',
    'With or Without You',
    'Iris',
    'Have You Ever Really Loved a Woman?',
    'Dust in the Wind',
  ];

  test('straight and curly quotes around a list item are ignored', () => {
    const quoted = analysis({
      visual_description: {
        setting: '',
        depicted: '',
        people_objects: [],
        on_screen_text: [`"${titles[0]}"`, `“${titles[1]}”`, ...titles.slice(2)],
      },
    });
    const bare = analysis({
      visual_description: {
        setting: '',
        depicted: '',
        people_objects: [],
        on_screen_text: titles,
      },
    });

    const text = section(quoted, bare, 'on_screen_text');
    assert.equal(text.kind, 'list');
    if (text.kind !== 'list') return;
    assert.equal(text.both.length, titles.length);
    assert.equal(text.onlyLeft.length, 0);
    assert.equal(text.onlyRight.length, 0);
    assert.equal(agreementOf(text), 'close');
  });

  test('a question mark still separates two different titles', () => {
    // Only quotes and whitespace are stripped. Punctuation that distinguishes one title from
    // another has to survive, or the fix starts merging real differences.
    const left = analysis({ topics: ['Have You Ever Really Loved a Woman?'] });
    const right = analysis({ topics: ['Have You Ever Really Loved a Woman'] });
    const topics = section(left, right, 'topics');
    assert.equal(topics.kind, 'list');
    if (topics.kind !== 'list') return;
    assert.equal(topics.both.length, 0);
  });
});

describe('short fields are not judged on word overlap alone', () => {
  const pacing = (left: string, right: string) =>
    section(
      analysis({ style_production: { format: '', shot_types: [], pacing: left, editing: '', tone: '', music_sound: '' } }),
      analysis({ style_production: { format: '', shot_types: [], pacing: right, editing: '', tone: '', music_sound: '' } }),
      'pacing',
    );

  test('a shared term in a one-line field is agreement, not divergence', () => {
    // Measured on the screencast pair: overlap 0.11, which the old 25% bar called divergent
    // even though both engines say *steady*. Pacing and editing were 6/6 divergent because
    // of this, which is what drowned the real disagreements.
    const steady = pacing(
      'Steady and measured instructional pacing.',
      'Steady, with smooth transitions between different sections.',
    );
    assert.equal(steady.kind, 'prose');
    if (steady.kind !== 'prose') return;
    assert.ok(steady.overlap < 0.25, `overlap was ${steady.overlap}`);
    assert.ok(steady.words <= 16, `union was ${steady.words}`);
    assert.equal(agreementOf(steady), 'partial');
  });

  test('sharing nothing is still divergence, however short the field', () => {
    const opposed = pacing('Brisk and concise.', 'Slow and deliberate, letting viewers follow.');
    assert.equal(agreementOf(opposed), 'divergent');
  });

  test('an absence claimed by only one engine stays visible', () => {
    // The most systematic disagreement in the calibration set: Pegasus asserts silence on
    // four of six videos while Gemini describes specific audio. These two share every
    // content word they have, so without the denial guard the short-field rule would call
    // them agreement and bury the pattern.
    const sound = (left: string, right: string) =>
      section(
        analysis({ style_production: { format: '', shot_types: [], pacing: '', editing: '', tone: '', music_sound: left } }),
        analysis({ style_production: { format: '', shot_types: [], pacing: '', editing: '', tone: '', music_sound: right } }),
        'music_sound',
      );

    const denied = sound(
      'Calm ambient background music accompanying clear narration.',
      'No music or sound effects are used.',
    );
    assert.equal(agreementOf(denied), 'divergent');

    // and the guard is one-sided: both denying is agreement, not a flag.
    assert.notEqual(agreementOf(sound('No music at all.', 'No music is used.')), 'divergent');
  });
});

test('a closed shot-type vocabulary makes the field comparable at all', () => {
  // Before the vocabulary this field was `divergent` with `both=0` on all six calibration
  // pairs — not because the engines disagreed about the video but because they used
  // different words for the same thing. Set comparison over free text cannot score
  // "Medium close-up" against "Close-ups" as agreement, so the badge carried no information.
  const left = analysis({
    style_production: {
      format: '', shot_types: ['medium_shot', 'close_up', 'static'],
      pacing: '', editing: '', tone: '', music_sound: '',
    },
  });
  const right = analysis({
    style_production: {
      format: '', shot_types: ['close_up', 'medium_shot', 'handheld'],
      pacing: '', editing: '', tone: '', music_sound: '',
    },
  });

  const shots = section(left, right, 'shot_types');
  assert.equal(shots.kind, 'list');
  if (shots.kind !== 'list') return;
  assert.deepEqual(shots.both.sort(), ['close_up', 'medium_shot']);
  // And a real difference still shows: one engine saw a locked-off camera, the other a
  // handheld one, and that is a disagreement about the video rather than about vocabulary.
  assert.deepEqual(shots.onlyLeft, ['static']);
  assert.deepEqual(shots.onlyRight, ['handheld']);
  assert.equal(agreementOf(shots), 'close');
});

test('an analysis written before the shot-type vocabulary is still readable', () => {
  // The regression this guards against was live: making shot_types an enum in 8752e11 made
  // the deployed renderer reject all 21 analyses already in the bucket, so no report could
  // be re-rendered and a transcript upgrade on any existing video silently did nothing.
  // Strict on write, tolerant on read.
  const stored = {
    summary: 'A talk.',
    topics: ['evaluation'],
    visual_description: { setting: 'A room.', depicted: 'A person speaks.', people_objects: [], on_screen_text: [] },
    style_production: {
      format: 'talking head',
      // Exactly what was in the bucket, from before the vocabulary existed.
      shot_types: ['Webcam medium close-up', 'Static graphics card'],
      pacing: 'Steady.',
      editing: 'Cuts.',
      tone: 'Plain.',
      music_sound: 'Speech.',
    },
    chapters: [],
  };

  const strict = AnalysisResult.safeParse(stored);
  assert.equal(strict.success, false, 'the strict schema should still reject free text');

  const tolerant = StoredAnalysisResult.safeParse(stored);
  assert.ok(tolerant.success, JSON.stringify(tolerant.error?.issues?.slice(0, 2)));
  // And the original words survive rather than being coerced into the vocabulary: an
  // unmapped value quietly becoming "other" would make two engines that said different
  // things look like they agreed.
  assert.deepEqual(tolerant.data.style_production.shot_types, [
    'Webcam medium close-up',
    'Static graphics card',
  ]);
});
