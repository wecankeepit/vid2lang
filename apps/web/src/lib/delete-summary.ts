import type { DeleteReportsResponse } from './callables.js';

/**
 * What a finished delete actually did, in a sentence.
 *
 * Every number is reported, including the ones that mean "nothing happened", because the
 * zip button on this same page shipped once with a `failed` list that nothing rendered — the
 * download came back a file short and the page said it had worked. A count with no reader is
 * the same defect either way round.
 */
export function deleteSummary(result: DeleteReportsResponse, ownLibrary = false): string {
  const parts = [
    `Deleted ${result.deleted} report${result.deleted === 1 ? '' : 's'}`,
    `${result.filesRemoved} file${result.filesRemoved === 1 ? '' : 's'} removed`,
  ];
  if (result.alreadyGone) {
    // Not an error and not silence: two tabs on one list is the ordinary way this happens.
    parts.push(`${result.alreadyGone} already gone`);
  }
  if (result.tasksCancelled) {
    parts.push(`${result.tasksCancelled} queued PDF task${result.tasksCancelled === 1 ? '' : 's'} cancelled`);
  }
  if (result.driveCopiesKept) {
    // Said every time there is one. A person who has just deleted something has a right to
    // know that a copy of it is still in their Drive, without having to go and look.
    parts.push(
      `${result.driveCopiesKept} Drive cop${result.driveCopiesKept === 1 ? 'y is' : 'ies are'} untouched`,
    );
  }
  // A visitor's analysis goes with the report: what they delete, this site does not keep.
  if (!ownLibrary) parts.push('the analysis and runs are kept, so re-rendering costs nothing');
  return `${parts.join(' · ')}.`;
}
