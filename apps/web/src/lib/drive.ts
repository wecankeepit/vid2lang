import { deleteDoc, doc, getDoc, onSnapshot, updateDoc } from 'firebase/firestore';
import { COLLECTIONS, type DriveFoldersDoc } from '@vid2lang/shared';
import { db } from './firebase.js';

/**
 * The Drive folder list, and the choice made from it.
 *
 * Read straight from Firestore rather than through a callable: this is one document the
 * owner is allowed to read, and the rules already say so. The list is written by the worker,
 * which is the only part of this system holding a Google token — the browser has none, and
 * giving it one would mean a second OAuth flow for a choice made roughly once.
 */

export interface DriveFolders {
  folders: { id: string; path: string }[];
  refreshedAt: string | null;
  error: string | null;
}

function docRef(uid: string) {
  if (!db) throw new Error('Firebase is not configured.');
  return doc(db, COLLECTIONS.users, uid, 'drive', 'folders');
}

/** Subscribe, so a `vid2lang-worker drive folders` run fills the dropdown without a reload. */
export function watchDriveFolders(
  uid: string,
  onChange: (value: DriveFolders | null) => void,
  onError: (error: Error) => void,
): () => void {
  return onSnapshot(
    docRef(uid),
    (snapshot) => {
      if (!snapshot.exists()) {
        onChange(null);
        return;
      }
      const data = snapshot.data() as DriveFoldersDoc<{ toDate(): Date }>;
      onChange({
        folders: data.folders ?? [],
        refreshedAt: data.refreshedAt?.toDate ? data.refreshedAt.toDate().toISOString() : null,
        error: data.error ?? null,
      });
    },
    (error) => onError(error as Error),
  );
}

export async function readDriveFolders(uid: string): Promise<DriveFolders | null> {
  const snapshot = await getDoc(docRef(uid));
  if (!snapshot.exists()) return null;
  const data = snapshot.data() as DriveFoldersDoc<{ toDate(): Date }>;
  return {
    folders: data.folders ?? [],
    refreshedAt: data.refreshedAt?.toDate ? data.refreshedAt.toDate().toISOString() : null,
    error: data.error ?? null,
  };
}

/**
 * Record the chosen folder.
 *
 * A direct document update rather than a callable, because the security rules already permit
 * exactly this and nothing else: a user may change `settings` on their own document and may
 * not touch `allowlisted`. A callable would re-implement that check in a second place.
 *
 * Both fields are written together. The id is what the worker acts on; the path is what the
 * page shows, and storing it means the choice stays legible even if the folder list is stale
 * or has not been published yet.
 */
/**
 * Delete the published folder list.
 *
 * The list names every folder this person owns in Drive — their filing, including whatever
 * they would not have chosen to copy anywhere. It exists so a dropdown can be rendered,
 * which is a job that finishes, so removing it has to be something they can do from the page
 * they are already on rather than a command on a machine they may not be sitting at.
 *
 * The rules permit delete and refuse write, which is the right pair: removing your own copy
 * of your own data is not an escalation, and a client that could *author* this list could
 * name a folder the worker then writes into.
 */
export async function forgetDriveFolders(uid: string): Promise<void> {
  await deleteDoc(docRef(uid));
}

export async function chooseDriveFolder(
  uid: string,
  folder: { id: string; path: string } | null,
): Promise<void> {
  if (!db) throw new Error('Firebase is not configured.');
  await updateDoc(doc(db, COLLECTIONS.users, uid), {
    'settings.driveFolderId': folder?.id ?? null,
    'settings.driveFolderPath': folder?.path ?? null,
  });
}
