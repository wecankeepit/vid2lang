import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { EMAIL_LINK_NOTE, actionCodeSettings, cleanEmail, linkErrorMessage } from './emailLink.js';

describe('the sign-in link settings', () => {
  test('it returns to the app root, finishing in the page', () => {
    assert.deepEqual(actionCodeSettings('https://your-project-id.web.app'), { url: 'https://your-project-id.web.app/', handleCodeInApp: true });
    assert.deepEqual(actionCodeSettings('https://your-project-id.web.app/'), { url: 'https://your-project-id.web.app/', handleCodeInApp: true });
    assert.equal(actionCodeSettings('http://localhost:5173').url, 'http://localhost:5173/');
  });
});

describe('what counts as an address', () => {
  test('a plain address is kept, trimmed', () => {
    assert.equal(cleanEmail('  a@b.co '), 'a@b.co');
  });
  test('anything else is refused', () => {
    for (const bad of ['', 'a', 'a@b', '@b.co', 'a b@c.de', 'a@b.c o', `${'x'.repeat(250)}@b.co`]) {
      assert.equal(cleanEmail(bad), null, bad);
    }
  });
});

describe('the words for a failed link', () => {
  test('known codes are put plainly, unknown ones keep the original message', () => {
    assert.match(linkErrorMessage('auth/expired-action-code', 'x'), /expired/);
    assert.match(linkErrorMessage('auth/invalid-action-code', 'x'), /already have been used/);
    assert.match(linkErrorMessage('auth/operation-not-allowed', 'x'), /not turned on/);
    assert.match(linkErrorMessage('auth/blocking-function-error-response', 'x'), /Only invited addresses/);
    assert.doesNotMatch(linkErrorMessage('auth/blocking-function-error-response', 'x'), /allowlist|not on|list/i);
    assert.equal(linkErrorMessage('auth/weird', 'original'), 'original');
    assert.equal(linkErrorMessage(undefined, 'original'), 'original');
  });
});

describe('what the form says to everyone', () => {
  test('the note is the neutral line and names no address or list', () => {
    assert.equal(EMAIL_LINK_NOTE, 'Only invited addresses can sign in. If you were invited, use the address the invitation went to.');
    assert.doesNotMatch(EMAIL_LINK_NOTE, /allowlist|@/);
  });
});
