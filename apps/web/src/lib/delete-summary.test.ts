import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { deleteSummary } from './delete-summary.js';

/**
 * What the page says after a delete.
 *
 * Worth a test rather than eyeballing, because the zip button on this same page shipped with
 * a `failed` list that nothing rendered: the download came back a file short and the page
 * reported success. A count that no reader ever reaches is the same defect whichever
 * direction it runs in, so each one is asserted to appear.
 */

const none = {
  deleted: 0,
  alreadyGone: 0,
  filesRemoved: 0,
  tasksCancelled: 0,
  driveCopiesKept: 0,
};

describe('the delete summary', () => {
  test('always says the analysis is kept', () => {
    // The sentence that makes deleting safe to do. If it is ever conditional, somebody will
    // delete a report believing they have thrown away what a model was paid for.
    assert.match(deleteSummary({ ...none, deleted: 1, filesRemoved: 4 }), /re-rendering costs nothing/);
  });

  test('counts the reports and the files', () => {
    const text = deleteSummary({ ...none, deleted: 3, filesRemoved: 11 });
    assert.match(text, /Deleted 3 reports/);
    assert.match(text, /11 files removed/);
  });

  test('singular reads as English', () => {
    const text = deleteSummary({ ...none, deleted: 1, filesRemoved: 1 });
    assert.match(text, /Deleted 1 report\b/);
    assert.match(text, /1 file removed/);
  });

  test('a Drive copy left behind is always mentioned', () => {
    // A person who has just deleted something has a right to know a copy is still in their
    // own Drive, without going to look.
    assert.match(deleteSummary({ ...none, deleted: 1, driveCopiesKept: 1 }), /1 Drive copy is untouched/);
    assert.match(deleteSummary({ ...none, deleted: 2, driveCopiesKept: 2 }), /2 Drive copies are untouched/);
  });

  test('no Drive copy means no claim about Drive', () => {
    assert.doesNotMatch(deleteSummary({ ...none, deleted: 1 }), /Drive/);
  });

  test('reports already gone are said, not swallowed', () => {
    // Two tabs on one list is the ordinary way this happens, and it is not an error.
    assert.match(deleteSummary({ ...none, deleted: 1, alreadyGone: 2 }), /2 already gone/);
  });

  test('cancelled PDF tasks are said too', () => {
    assert.match(deleteSummary({ ...none, deleted: 1, tasksCancelled: 1 }), /1 queued PDF task cancelled/);
  });

  test('a no-op still produces a sentence rather than a blank', () => {
    assert.match(deleteSummary(none), /Deleted 0 reports/);
  });
});
