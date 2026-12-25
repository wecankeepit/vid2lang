import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { renderReport, deepLink } from '../src/render/report.js';
import { emitFrontMatter } from '../src/render/yaml.js';
import { isEnglish, transcriptSourceLabel } from '../src/types/transcript.js';
import { sampleReport } from './fixtures.js';

/** The section order is a contract: the compare view and downstream tools parse against it. */
const SECTION_ORDER = [
  '## Source description',
  '## Summary',
  '## Topics & keywords',
  '## Visual description',
  '## Style & production',
  '## Chapters',
  '## Transcript',
  '## Engine transcript',
  '## Processing notes',
];

test('renders every section, in the schema order', () => {
  const md = renderReport(sampleReport());
  let cursor = -1;
  for (const heading of SECTION_ORDER) {
    const at = md.indexOf(`\n${heading}\n`);
    assert.ok(at > cursor, `${heading} missing or out of order`);
    cursor = at;
  }
});

test('front matter is fenced, complete, and machine-readable', () => {
  const md = renderReport(sampleReport());
  assert.ok(md.startsWith('---\n'));
  const end = md.indexOf('\n---\n');
  const fm = md.slice(4, end);
  for (const key of [
    'video_id', 'title', 'channel', 'channel_id', 'published_at', 'duration_seconds',
    'url', 'language_spoken', 'engine', 'model', 'arm_variant', 'transcript_source',
    'generated_at', 'run_id', 'vid2lang_version',
  ]) {
    assert.match(fm, new RegExp(`^${key}: `, 'm'), `front matter missing ${key}`);
  }
  // A date-shaped value must be quoted or a YAML reader turns it into a Date.
  assert.match(fm, /^published_at: "2024-01-01"$/m);
});

test('chapters render as HH:MM:SS deep links', () => {
  const md = renderReport(sampleReport());
  assert.match(md, /- \[00:00:00\]\(https:\/\/www\.youtube\.com\/watch\?v=dQw4w9WgXcQ&t=0s\) — \*\*Cold open\*\*/);
  assert.match(md, /\[00:01:12\].*&t=72s\)/);
});

test('transcript paragraphs break on the mark interval', () => {
  const md = renderReport(sampleReport(), { markIntervalSeconds: 30 });
  const body = md.slice(md.indexOf('## Transcript'), md.indexOf('## Engine transcript'));
  // 18 s and 22 s belong together; 75 s is past the interval and starts a new paragraph.
  assert.match(body, /\*\*\[00:00:18\].*\*\* Bees are remarkable animals\. They pollinate/);
  assert.match(body, /\*\*\[00:01:15\].*\*\* Here is how that actually happens\./);
  assert.match(body, /_Source: youtube_manual \(en\.vtt\)\._/);
});

test('the engine transcript is present but collapsed', () => {
  const md = renderReport(sampleReport());
  const body = md.slice(md.indexOf('## Engine transcript'));
  assert.match(body, /<details>/);
  assert.match(body, /Bees are remarkable animals\./);
});

test('an empty transcript degrades rather than throwing', () => {
  const report = sampleReport();
  report.transcript = { source: 'gemini_nonverbatim', segments: [] };
  report.analysis!.engine_transcript = null;
  const md = renderReport(report);
  assert.match(md, /## Transcript\n\n_No transcript available yet\._/);
  assert.match(md, /## Engine transcript\n\n_gemini returned no transcript of its own\._/);
});

test('deepLink respects an existing query string', () => {
  assert.equal(deepLink('https://youtu.be/abc', 30), 'https://youtu.be/abc?t=30s');
  assert.equal(
    deepLink('https://www.youtube.com/watch?v=abc', 30),
    'https://www.youtube.com/watch?v=abc&t=30s',
  );
});

test('deepLink does not pretend a platform supports timestamps when it does not', () => {
  // Facebook ignores `t=`, so appending it produces a link that silently drops the part the
  // reader clicked for. The link still goes to the video; it just stops claiming to go to a
  // moment in it.
  const reel = 'https://www.facebook.com/reel/1441426137789601';
  assert.equal(deepLink(reel, 30), reel);
  // And a lookalike host gets nothing either, for the same reason the parser rejects it.
  assert.equal(
    deepLink('https://youtube.com.evil.example/watch?v=abc', 30),
    'https://youtube.com.evil.example/watch?v=abc',
  );
});

test('deepLink survives a string that is not a URL', () => {
  assert.equal(deepLink('not a url', 30), 'not a url');
});

test('the yaml emitter quotes what a reader would otherwise retype', () => {
  const out = emitFrontMatter({
    plain: 'gemini',
    numeric: '213',
    boolish: 'true',
    dated: '2024-01-01',
    colonised: 'a: b',
    empty: '',
    nothing: null,
    skipped: undefined,
    list: ['a', 'b'],
    count: 3,
  });
  assert.match(out, /^plain: gemini$/m);
  assert.match(out, /^numeric: "213"$/m);
  assert.match(out, /^boolish: "true"$/m);
  assert.match(out, /^dated: "2024-01-01"$/m);
  assert.match(out, /^colonised: "a: b"$/m);
  assert.match(out, /^empty: ""$/m);
  assert.match(out, /^nothing: null$/m);
  assert.doesNotMatch(out, /skipped/);
  assert.match(out, /^list: \[a, b\]$/m);
  assert.match(out, /^count: 3$/m);
});

test('the processing notes say why the transcript source was chosen', () => {
  // "youtube_manual" and "whisper_large_v3" both read as authoritative in a front matter
  // field. Which one the reader is holding, and what it was checked against, only shows up
  // if the report says so.
  const report = sampleReport();
  report.transcript.validation = {
    manualAccepted: false,
    checks: [
      { name: 'language', passed: false, detail: 'captions are pt but the audio is en (detected) — a translation' },
      { name: 'coverage', passed: true, detail: '354 segments, 98% of the running time' },
    ],
    note: 'whisper skipped: over length setting (180 min > 120 min)',
  };

  const md = renderReport(report);
  assert.match(md, /- Transcript validation: manual captions rejected/);
  assert.match(md, /- language: FAIL — captions are pt but the audio is en/);
  assert.match(md, /- coverage: pass — 354 segments/);
  assert.match(md, /- note: whisper skipped: over length setting/);
});

test('a report with no validation recorded says nothing about it', () => {
  // Every report written before this existed has no validation, and an empty heading or a
  // hedged "unknown" line in those is noise rather than information.
  const md = renderReport(sampleReport());
  assert.ok(!md.includes('Transcript validation'), md.slice(md.indexOf('## Processing notes')));
});

test('a video with no manual captions is not described as having them rejected', () => {
  // "rejected" implies there was something to reject. The owner's report said "manual captions
  // rejected" on a video that never had a manual track, which is wrong in the one line most
  // readers will read.
  const report = sampleReport();
  report.transcript.validation = {
    manualAccepted: false,
    checks: [
      { name: 'whisper_agreement', passed: true, detail: '0.96 token overlap with the automatic track' },
    ],
    note: 'no manual caption track',
  };

  const md = renderReport(report);
  assert.match(md, /- Transcript validation: no manual captions to check/);
  assert.ok(!md.includes('manual captions rejected'), 'still says rejected');
});

test('a manual track that failed its checks is still described as rejected', () => {
  const report = sampleReport();
  report.transcript.validation = {
    manualAccepted: false,
    checks: [{ name: 'language', passed: false, detail: 'captions are pt but the audio is en' }],
    note: null,
  };
  assert.match(renderReport(report), /- Transcript validation: manual captions rejected/);
});

describe('the source description', () => {
  test('is quoted verbatim, line breaks and all', () => {
    const report = sampleReport();
    report.source_description = 'Day 5 of the capstone week.\n\nDía 5 de la semana.\n#AIEvaluation';
    const md = renderReport(report);
    assert.match(md, /## Source description\n\n> Day 5 of the capstone week\.\n>\n> Día 5 de la semana\.\n> #AIEvaluation/);
  });

  test('cannot inject a section heading into the report', () => {
    // This is the reason every line is prefixed. The section order is a contract the compare
    // view and downstream parsers rely on, and an uploader can write anything in a caption.
    const report = sampleReport();
    report.source_description = 'Nice video\n\n## Summary\n\nThe model actually said something else.';
    const md = renderReport(report);

    // Exactly one real Summary heading, and the forged one is inert inside the quote.
    assert.equal(md.split('\n').filter((l) => l === '## Summary').length, 1);
    assert.match(md, /> ## Summary/);
  });

  test('cannot forge the end of the front matter', () => {
    const report = sampleReport();
    report.source_description = 'see below\n---\nnot front matter';
    const md = renderReport(report);
    const body = md.slice(md.indexOf('\n---\n') + 5);
    // The only unquoted `---` is the one closing the real front matter.
    assert.ok(!body.split('\n').includes('---'), body.slice(0, 400));
    assert.match(md, /> ---/);
  });

  test('says so when the platform served nothing, rather than vanishing', () => {
    // Present for every report: a missing section reads as a renderer bug, an explicit
    // "there was none" reads as a fact about the video.
    const md = renderReport(sampleReport());
    assert.match(md, /## Source description\n\n_The platform served no description for this video\._/);
  });

  test('is placed between the title and the summary', () => {
    const report = sampleReport();
    report.source_description = 'hello';
    const md = renderReport(report);
    assert.ok(md.indexOf('## Source description') < md.indexOf('## Summary'));
    assert.ok(md.indexOf(`# ${report.front_matter.title}`) < md.indexOf('## Source description'));
  });
});

describe('a video with no speech in it', () => {
  function noSpeech() {
    const report = sampleReport();
    report.transcript = {
      source: 'none_no_speech',
      segments: [],
      detail: 'Voice-activity detection found 0 s of speech in 55 s of audio.',
      language: null,
    };
    report.front_matter.transcript_source = 'none_no_speech';
    return report;
  }

  test('says so, instead of claiming the transcript is still coming', () => {
    // "No transcript available yet" was wrong twice over: nothing is pending, and there is
    // nothing to wait for. the owner found this on a music-only montage.
    const md = renderReport(noSpeech());
    assert.match(md, /## Transcript\n\n_No speech detected\./);
    assert.ok(!md.includes('_No transcript available yet._'));
    assert.match(md, /0 s of speech in 55 s of audio/);
  });

  test('the language becomes none rather than a two-letter code', () => {
    const report = noSpeech();
    report.front_matter.language_spoken = 'nn';
    assert.match(renderReport(report), /^language_spoken: none$/m);
  });

  test('but a video with speech keeps nn, because nn is Norwegian Nynorsk', () => {
    // Mapping on the string alone would relabel every genuine Nynorsk video as having no
    // dialogue. The transcript is the evidence, not the code Gemini returned.
    const report = sampleReport();
    report.front_matter.language_spoken = 'nn';
    assert.match(renderReport(report), /^language_spoken: nn$/m);
  });
});

test('transcript sources read as English, not as enum members', () => {
  // The Reports list showed the raw value. "none_no_speech" tells a reader the name of an
  // enum member; what they want to know is that the video has no dialogue in it.
  assert.equal(transcriptSourceLabel('none_no_speech'), 'no speech');
  assert.equal(transcriptSourceLabel('whisper_large_v3'), 'Whisper');
  assert.equal(transcriptSourceLabel('whisper_medium'), 'Whisper');
  assert.equal(transcriptSourceLabel('youtube_manual'), 'captions (manual)');
  assert.equal(transcriptSourceLabel('youtube_auto'), 'captions (automatic)');
  assert.equal(transcriptSourceLabel(null), '—');
  // An unknown source still shows something rather than blanking the column.
  assert.equal(transcriptSourceLabel('something_new'), 'something_new');
});

describe('validation wording, for checks that are findings rather than verdicts', () => {
  test('a silent video has not had its captions rejected', () => {
    // The same defect as "manual captions rejected" on a video with no manual track, which
    // came back the moment a new check was added: the verdict counted every check rather
    // than the ones that judge a manual track.
    const report = sampleReport();
    report.transcript.validation = {
      manualAccepted: false,
      checks: [
        { name: 'speech', passed: false, detail: 'VAD returned no segments; 0 s of speech in 56 s' },
      ],
      note: 'no speech in the audio',
    };
    const md = renderReport(report);
    assert.match(md, /- Transcript validation: no manual captions to check/);
    assert.ok(!md.includes('manual captions rejected'));
  });

  test('and a silent video has not FAILED anything by being silent', () => {
    const report = sampleReport();
    report.transcript.validation = {
      manualAccepted: false,
      checks: [{ name: 'speech', passed: false, detail: 'VAD returned no segments' }],
      note: null,
    };
    const md = renderReport(report);
    assert.match(md, /- speech: no speech — VAD returned no segments/);
    assert.ok(!md.includes('speech: FAIL'));
  });

  test('a caption track that failed a real test still says FAIL', () => {
    const report = sampleReport();
    report.transcript.validation = {
      manualAccepted: false,
      checks: [{ name: 'language', passed: false, detail: 'captions are pt but the audio is en' }],
      note: null,
    };
    const md = renderReport(report);
    assert.match(md, /- Transcript validation: manual captions rejected/);
    assert.match(md, /- language: FAIL — captions are pt/);
  });
});

describe('the English translation section', () => {
  const mandarin = () => {
    const report = sampleReport();
    return {
      ...report,
      transcript: {
        ...report.transcript,
        language: 'zh',
        translation: {
          language: 'en' as string,
          note: null as string | null,
          model: 'gemini-3.8-flash',
          generated_at: '2026-09-04T12:00:00.000Z',
          segments: [
            { index: 0, text: 'Bees are remarkable animals.' },
            { index: 1, text: 'They pollinate a third of what we eat.' },
            { index: 2, text: 'Here is how that actually happens.' },
          ],
        },
      },
    };
  };

  test('is absent entirely when there is nothing to translate', () => {
    // A heading saying "not applicable" in every English report would train the reader to
    // skip the one place the words appear when it is not.
    const md = renderReport(sampleReport());
    assert.ok(!md.includes('translation)'));
  });

  test('renders after the transcript and before the engine transcript', () => {
    const md = renderReport(mandarin());
    const transcript = md.indexOf('\n## Transcript\n');
    const translated = md.indexOf('\n## Transcript (English translation)\n');
    const engine = md.indexOf('\n## Engine transcript\n');
    assert.ok(transcript < translated && translated < engine);
  });

  test('says it is machine translation, and which model', () => {
    const md = renderReport(mandarin());
    assert.match(md, /Machine translation by gemini-3\.8-flash/);
    assert.match(md, /where the two disagree, the transcript is the record/);
  });

  test('keeps the transcript paragraphing, so the two read side by side', () => {
    const md = renderReport(mandarin());
    const section = md.split('## Transcript (English translation)')[1]!;
    // Segments at 18s and 22s share a paragraph; 75s starts a new one at the 30s interval.
    assert.match(section, /\*\*\[00:00:18\].*Bees are remarkable animals\. They pollinate/);
    assert.match(section, /\*\*\[00:01:15\].*Here is how that actually happens\./);
  });

  test('places lines by index, so a dropped one cannot shift the rest', () => {
    // The failure this guards against is not a crash: positional alignment would put the
    // 1:15 line under the 0:22 timestamp and read perfectly well while being wrong.
    const report = mandarin();
    report.transcript.translation.segments = [
      { index: 0, text: 'Bees are remarkable animals.' },
      { index: 2, text: 'Here is how that actually happens.' },
    ];
    const md = renderReport(report);
    const section = md.split('## Transcript (English translation)')[1]!;
    assert.match(section, /\*\*\[00:01:15\].*Here is how that actually happens\./);
    assert.match(section, /1 of 3 segments were not translated/);
  });

  test('an empty translation says so rather than rendering a blank section', () => {
    const report = mandarin();
    report.transcript.translation.segments = [];
    report.transcript.translation.note = 'The transcript was longer than the translation budget.';
    const md = renderReport(report);
    assert.match(md, /_No translation was produced\._/);
    assert.match(md, /longer than the translation budget/);
  });

  test('the heading names the target language, not its code', () => {
    // Intl.DisplayNames knows the tag, so a reader sees "Welsh" rather than "cy".
    const report = mandarin();
    report.transcript.translation.language = 'cy';
    const md = renderReport(report);
    assert.ok(md.includes('## Transcript (Welsh translation)'));
  });

  test('a tag nothing can name is printed as it came', () => {
    const report = mandarin();
    report.transcript.translation.language = 'zzz-not-a-language';
    const md = renderReport(report);
    assert.match(md, /## Transcript \(.*translation\)/);
  });
});

describe('isEnglish', () => {
  test('accepts every shape English arrives in', () => {
    // Whisper says `en`; caption tracks say `en-US`, `en-GB`, and `en-orig`.
    for (const code of ['en', 'EN', 'en-US', 'en-GB', 'en-orig', 'eng', ' en ']) {
      assert.equal(isEnglish(code), true, code);
    }
  });

  test('rejects other languages and the absence of one', () => {
    for (const code of ['zh', 'zh-Hans', 'es', 'nn', '', null, undefined]) {
      assert.equal(isEnglish(code), false, String(code));
    }
  });
});

describe('a report in the reader\'s language', () => {
  const chinese = () => {
    const report = sampleReport();
    return {
      ...report,
      front_matter: {
        ...report.front_matter,
        title: '对话Macaron AI CEO陈锴杰',
        title_translated: 'A conversation with Macaron AI CEO Chen Kaijie',
        report_language: 'en',
      },
      source_description: {
        original: '主播的话：\n\n我不知道你有没有这种感觉。',
        language: 'zh',
        translated: "The host says:\n\nI don't know whether you have felt this.",
        model: 'gemini-3.8-flash',
      },
    };
  };

  test('the H1 is the translation and the original sits under it', () => {
    // The reader navigates by the translated line; the original is what the video is
    // actually called and what they would paste into YouTube.
    const md = renderReport(chinese());
    assert.match(md, /^# A conversation with Macaron AI CEO Chen Kaijie$/m);
    assert.match(md, /^_Original title: 对话Macaron AI CEO陈锴杰_$/m);
  });

  test('front matter keeps the original as `title` and adds the translation beside it', () => {
    // Anything looking the video up by name needs its real name, so the translation is an
    // extra field rather than a replacement.
    const md = renderReport(chinese());
    assert.match(md, /^title: .*对话Macaron/m);
    assert.match(md, /^title_translated: .*Chen Kaijie/m);
    assert.match(md, /^report_language: en$/m);
  });

  test('an English video gets no translated title and no second line', () => {
    const md = renderReport(sampleReport());
    assert.match(md, /^# A Video About Bees$/m);
    assert.ok(!md.includes('Original title:'));
    assert.ok(!md.includes('title_translated'));
  });

  test('a title that translates to itself does not get printed twice', () => {
    const report = chinese();
    report.front_matter.title_translated = report.front_matter.title;
    const md = renderReport(report);
    assert.ok(!md.includes('Original title:'));
  });

  test('the source description keeps the original above the translation', () => {
    const md = renderReport(chinese());
    const section = md.split('## Source description')[1]!.split('## Summary')[0]!;
    const original = section.indexOf('主播的话');
    const label = section.indexOf('Machine translation into English');
    const translated = section.indexOf('The host says');
    assert.ok(original >= 0 && label > original && translated > label, section);
  });

  test('both description blocks are quoted, including the translated one', () => {
    // The injection defence has to cover the translation too: a model asked to translate a
    // description containing "## Summary" will translate it into something just as capable
    // of forging a heading.
    const md = renderReport(chinese());
    const section = md.split('## Source description')[1]!.split('## Summary')[0]!;
    for (const line of section.split('\n')) {
      if (line.includes('主播的话') || line.includes('The host says')) {
        assert.ok(line.startsWith('>'), `unquoted: ${line}`);
      }
    }
  });

  test('a description already in the reader\'s language gets one block, not two', () => {
    const md = renderReport(sampleReport());
    const section = md.split('## Source description')[1]!.split('## Summary')[0]!;
    assert.ok(!section.includes('Machine translation into'));
  });

  test('a plain string description still renders, because every stored report has one', () => {
    const report = { ...sampleReport(), source_description: 'Just a string, as stored.' };
    const md = renderReport(report);
    assert.match(md, /^> Just a string, as stored\.$/m);
  });
});

describe('a report for an uploaded file', () => {
  const uploaded = () => {
    const report = sampleReport();
    return {
      ...report,
      front_matter: { ...report.front_matter, url: '', video_id: 'up_9f2c1a' },
      analysis: {
        ...report.analysis!,
        chapters: [{ start: '0:00', title: 'Opening', gist: 'It begins.' }],
      },
    };
  };

  test('transcript timestamps are plain text, not dead links', () => {
    // A link to an empty string looks clickable and does nothing, which invites the click
    // and is worse than plain text.
    const md = renderReport(uploaded());
    const transcript = md.split('## Transcript')[1]!.split('## Engine transcript')[0]!;
    assert.match(transcript, /\*\*00:00:18\*\*/);
    assert.ok(!transcript.includes(']()'), 'no empty links');
    assert.ok(!/\[00:00:18\]/.test(transcript), 'the timestamp should not be a link at all');
  });

  test('chapter timestamps are plain text too', () => {
    const md = renderReport(uploaded());
    const chapters = md.split('## Chapters')[1]!.split('## Transcript')[0]!;
    assert.match(chapters, /- 00:00:00 — \*\*Opening\*\*/);
    assert.ok(!chapters.includes(']()'));
  });

  test('a video with a URL still gets links, unchanged', () => {
    // The regression that matters: uploads must not cost every other report its deep links.
    const md = renderReport(sampleReport());
    assert.match(md, /\*\*\[00:00:18\]\(https:\/\/www\.youtube\.com\/watch\?v=dQw4w9WgXcQ&t=18s\)\*\*/);
    assert.match(md, /\[00:00:00\]\(https:\/\/www\.youtube\.com\/watch\?v=dQw4w9WgXcQ&t=0s\)/);
  });
});
