import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_REPORT_LANGUAGE,
  languageName,
  needsTranslation,
  primaryLanguage,
  sameLanguage,
} from '../src/language.js';

/**
 * One judgement — "is this the same language" — made at five surfaces. It lives here because
 * five copies of it is five chances for the title, the description, the transcript, the
 * prompt and the backfill to disagree about the same video.
 */

describe('primaryLanguage', () => {
  test('takes the primary subtag and lowercases it', () => {
    for (const [input, want] of [
      ['zh-Hans', 'zh'],
      ['en-US', 'en'],
      ['EN_GB', 'en'],
      ['en-orig', 'en'],
      ['fr', 'fr'],
      ['  ZH  ', 'zh'],
    ] as const) {
      assert.equal(primaryLanguage(input), want, input);
    }
  });

  test('nothing in, empty out', () => {
    assert.equal(primaryLanguage(null), '');
    assert.equal(primaryLanguage(undefined), '');
    assert.equal(primaryLanguage('   '), '');
  });
});

describe('sameLanguage', () => {
  test('regional variants are the same language', () => {
    // Distinguishing en-GB from en-US would translate a video into the language it is in.
    assert.ok(sameLanguage('en-GB', 'en-US'));
    assert.ok(sameLanguage('zh-Hans', 'zh-Hant'));
    assert.ok(sameLanguage('en-orig', 'en'));
  });

  test('three-letter codes match their two-letter equivalents', () => {
    // Whisper, YouTube and Gemini do not agree on which to use.
    assert.ok(sameLanguage('eng', 'en'));
    assert.ok(sameLanguage('cmn', 'zh'));
    assert.ok(sameLanguage('fra', 'fr'));
  });

  test('different languages are different', () => {
    assert.ok(!sameLanguage('zh', 'en'));
    assert.ok(!sameLanguage('nn', 'en'));
  });

  test('an unknown tag matches nothing, including another unknown', () => {
    assert.ok(!sameLanguage(null, 'en'));
    assert.ok(!sameLanguage('en', ''));
    assert.ok(!sameLanguage(null, null));
  });
});

describe('needsTranslation', () => {
  test('a different language needs it', () => {
    assert.ok(needsTranslation('zh', 'en'));
    assert.ok(needsTranslation('en', 'fr'));
  });

  test('the same language does not', () => {
    assert.ok(!needsTranslation('en', 'en'));
    assert.ok(!needsTranslation('en-GB', 'en'));
  });

  test('an unknown source language is never translated', () => {
    // The transcript path has always refused to guess here: translating on no evidence puts
    // a second set of words in the report for no reason. The rest now agrees with it.
    assert.ok(!needsTranslation(null, 'en'));
    assert.ok(!needsTranslation('', 'en'));
    assert.ok(!needsTranslation(undefined, 'fr'));
  });

  test('the default target is English', () => {
    assert.equal(DEFAULT_REPORT_LANGUAGE, 'en');
    assert.equal(needsTranslation('zh'), true);
    assert.equal(needsTranslation('en'), false);
  });
});

describe('languageName', () => {
  test('names a language for a heading', () => {
    assert.equal(languageName('en'), 'English');
    assert.equal(languageName('zh'), 'Chinese');
    assert.equal(languageName('fr'), 'French');
  });

  test('a regional tag is named by its primary subtag', () => {
    assert.equal(languageName('zh-Hans'), 'Chinese');
  });

  test('a tag nothing can name comes back as its primary subtag', () => {
    // Intl throws RangeError on a malformed tag and returns the code unchanged for a
    // well-formed one it does not know. Either way a heading gets something printable
    // rather than an exception.
    assert.equal(languageName('zzz-not-a-language'), 'zzz');
    assert.equal(languageName('zzz'), 'zzz');
    assert.equal(languageName(''), '');
  });
});
