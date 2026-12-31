import { collection, type CollectionReference, type Firestore } from 'firebase/firestore';
import { httpsCallable } from 'firebase/functions';
import { LIBRARIES, libraryStoragePath, type LibraryKeyName } from '@vid2lang/shared';
import { functions } from './firebase.js';

/**
 * Whose shelves the pages read: the shared archive, or a visitor's own library.
 *
 * Every page is the same for both. What differs is where its documents and files are and which
 * function answers it, so that is decided here, once, and the pages do not ask. The rules decide
 * what may be read; this only decides where to look.
 */
let owner: string | null = null;

/** Set by the auth provider before any page renders. */
export function readShelvesOf(uid: string | null): void {
  owner = uid;
}

export function inOwnLibrary(): boolean {
  return owner !== null;
}

export function shelf(db: Firestore, name: string): CollectionReference {
  return owner ? collection(db, LIBRARIES, owner, name) : collection(db, name);
}

/** The storage path of an artifact the page works out for itself, not one read from a document. */
export function shelfPath(path: string): string {
  return owner ? libraryStoragePath(owner, path) : path;
}

export async function callLibrary<T>(action: string, data: object = {}, timeout = 120_000): Promise<T> {
  if (!functions) throw new Error('Firebase is not configured.');
  const call = httpsCallable<object, T>(functions, 'library', { timeout });
  return (await call({ ...data, action })).data;
}

export const saveLibraryKey = (name: LibraryKeyName, key: string) =>
  callLibrary('saveKey', { name, key });
export const removeLibraryKey = (name: LibraryKeyName) => callLibrary('removeKey', { name });
export const setLibraryLanguage = (language: string) => callLibrary('setLanguage', { language });
export const deleteLibrary = () => callLibrary('deleteEverything', {}, 540_000);
