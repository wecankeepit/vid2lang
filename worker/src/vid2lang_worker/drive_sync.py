"""Keeping a Drive folder in step with the archive.

What the owner asked for: pick a folder, and every report's PDF turns up in it — the ones
already made and the ones made from then on.

The design follows the local mirror rather than inventing a second one. Same by-channel
layout, same filenames, same collision rule, so `~/vid2lang/reports` and the Drive folder are
recognisably the same thing and a person moving between them is not learning two conventions.

**Nothing here may fail a report.** By the time this runs the report is rendered, stored in
the bucket, recorded in Firestore and written to disk. Drive is a copy of a copy. So every
failure is caught, written to `driveError` where a person can read it, and retried on the
next sweep; none of it is ever raised into the render path.

**The sweep has one question.** Any report whose `driveSyncedRunId` does not equal its
`runId` needs copying. That covers a report just rendered, a report whose Drive file someone
deleted, and — on the first pass — the entire existing archive, which is what makes the
retrospective sweep and the ongoing one the same code rather than two things that must agree.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import owner as owner_module
from .drive import Drive, DriveError, folder_paths
from .drive_flatten import file_name, flat_names, rank
from .google_auth import GoogleAuthError
from .log import get

log = get("drive-sync")

#: Where the folder list is published for the Settings dropdown.
FOLDERS_DOC = ("drive", "folders")


@dataclass
class Result:
    uploaded: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    skipped_no_pdf: int = 0
    #: Reports that are not their video's preferred engine. One file per video is the rule,
    #: so the second copy is not uploaded — and if it is already up there, it is queued to go.
    skipped_second_copy: int = 0
    #: Reports for which no flat name could be built, which today means no publication date.
    #: Counted separately from a failure because nothing went wrong; something is missing.
    skipped_no_name: int = 0

    def __str__(self) -> str:
        parts = [f"{self.uploaded} new", f"{self.updated} updated", f"{self.unchanged} current"]
        if self.skipped_no_pdf:
            parts.append(f"{self.skipped_no_pdf} with no PDF yet")
        if self.skipped_second_copy:
            parts.append(f"{self.skipped_second_copy} second copies")
        if self.skipped_no_name:
            parts.append(f"{self.skipped_no_name} with no publication date")
        if self.failed:
            parts.append(f"{self.failed} failed")
        return ", ".join(parts)


def owner(db: Any) -> tuple[str, dict] | None:
    """The account whose Drive folder reports are copied into.

    Was `limit(1)`, on the grounds that a multi-user version would need a folder per user and
    inventing that would be inventing a requirement. The requirement arrived — three family
    members share the library — but only for the budget: Drive stays the owner's alone. So the
    selector had to become specific rather than first-found, because the worker holds *one*
    person's Google token and resolving somebody else's folder id against it is either a
    failure or, worse, a collision with an id that happens to exist in the wrong Drive.

    Returns None rather than raising, because every caller here already treats "no owner" as
    "do nothing" — which is the correct behaviour for a copy of a copy.
    """
    try:
        return owner_module.owner(db)
    except owner_module.OwnerError as error:
        log.warning("not copying to Drive: %s", error)
        return None
    except Exception:  # noqa: BLE001 - Drive must never stop the worker
        log.warning("could not determine the owner; not copying to Drive", exc_info=True)
        return None


def forget_folders(db: Any) -> bool:
    """Delete the published folder list.

    The list is a copy of somebody's Drive filing held in a second system, and it exists for
    one job: rendering a dropdown so they can choose. That job finishes. Keeping the snapshot
    afterwards would mean their folder names — "Private records", a blinded-review folder —
    sit in Firestore indefinitely for no remaining purpose.

    So it is removed as soon as a folder has been chosen, and can be removed by hand at any
    time from the Settings page or here. Choosing a different folder later means publishing
    the list again, which is a command rather than a timer, and that is the right shape: the
    copy exists while it is being used and not otherwise.
    """
    found = owner(db)
    if not found:
        return False
    uid, _ = found
    ref = db.collection("users").document(uid).collection(FOLDERS_DOC[0]).document(FOLDERS_DOC[1])
    if not ref.get().exists:
        return False
    ref.delete()
    log.info("removed the published Drive folder list")
    return True


def publish_folders(db: Any, drive: Drive | None = None) -> int:
    """Enumerate Drive's folders and publish them for the Settings dropdown.

    Its own step rather than part of the sync: it needs no chosen folder, so it can run
    before anything has been configured — which is the only way the dropdown has anything in
    it the first time somebody opens the page.

    A failure is published too. A locked keyring is something only a person can fix, and the
    page they would fix it from is the one that would otherwise show an empty list with no
    explanation.
    """
    found = owner(db)
    if not found:
        log.warning("no user document, so there is nobody to publish a folder list for")
        return 0
    uid, _ = found

    from google.cloud import firestore  # noqa: PLC0415 - optional dependency, like elsewhere

    ref = db.collection("users").document(uid).collection(FOLDERS_DOC[0]).document(FOLDERS_DOC[1])

    try:
        folders = (drive or Drive()).folders()
    except (DriveError, GoogleAuthError) as error:
        log.warning("could not list Drive folders: %s", error)
        ref.set(
            {"error": str(error)[:500], "refreshedAt": firestore.SERVER_TIMESTAMP},
            merge=True,
        )
        return 0

    paths = folder_paths(folders)
    rows = sorted(
        ({"id": f.id, "path": paths[f.id]} for f in folders),
        key=lambda row: row["path"].lower(),
    )
    ref.set({"folders": rows, "refreshedAt": firestore.SERVER_TIMESTAMP, "error": None})
    # The count and nothing else. These paths are somebody's filing — "Private records", a
    # blinded-review folder — and a log is the same data with none of the rules on it. Nothing
    # in this module may print a Drive path; if a future debug line needs one, it needs an id.
    log.info("published %d Drive folder(s) for the Settings dropdown", len(rows))
    return len(rows)


def process_deletions(db: Any, drive: Drive | None = None, limit: int = 50) -> int:
    """Remove Drive files whose reports have gone.

    A queue rather than a direct call, because the Google credential lives on this machine and
    the thing that deletes a report is a Cloud Function. The file id is carried explicitly in
    the request: the document that knew it is the one being deleted, so it cannot be looked up
    afterwards — and deriving it from a filename would be a way to trash somebody else's file.

    Requests are marked done rather than removed. This is the only record that a file in a
    person's own Drive was removed by us, and "it vanished" is not an answer to offer somebody
    about their own filing.
    """
    from google.cloud import firestore  # noqa: PLC0415 - optional dependency, as elsewhere

    pending = [
        doc
        for doc in db.collection("driveDeletions")
        .where(filter=firestore.FieldFilter("deletedAt", "==", None))
        .limit(limit)
        .stream()
    ]
    # A request written without the field at all — by an older writer, or by hand — is still
    # pending. The `==None` query does not return those, so they are picked up here.
    if not pending:
        pending = [
            doc
            for doc in db.collection("driveDeletions").limit(limit).stream()
            if not (doc.to_dict() or {}).get("deletedAt")
        ]
    if not pending:
        return 0

    drive = drive or Drive()
    done = 0
    for doc in pending:
        data = doc.to_dict() or {}
        file_id = str(data.get("driveFileId") or "")
        if not file_id:
            doc.reference.set({"error": "no driveFileId to act on"}, merge=True)
            continue
        try:
            existed = drive.trash(file_id)
            doc.reference.set({"deletedAt": firestore.SERVER_TIMESTAMP, "error": None}, merge=True)
            done += 1
            log.info(
                "trashed Drive file for %s (%s)%s",
                data.get("videoId"),
                data.get("reason") or "no reason recorded",
                "" if existed else " — it was already gone",
            )
        except Exception as error:  # noqa: BLE001 - Drive must never stop the worker
            doc.reference.set({"error": str(error)[:500]}, merge=True)
            log.warning("could not trash Drive file %s: %s", file_id, error)
    return done


def sync(
    db: Any, storage: Any, drive: Drive | None = None, limit: int | None = None, force: bool = False
) -> Result:
    """Copy every report whose Drive file is missing or out of date.

    `limit` bounds one pass, so the sweep the daemon runs between tasks cannot turn into a
    hundred uploads while a transcript waits. The first pass over an existing archive is
    meant to be run deliberately from the CLI, where there is no queue to starve.
    """
    result = Result()

    found = owner(db)
    if not found:
        return result
    uid, user = found

    folder_id = ((user.get("settings") or {}).get("driveFolderId") or "").strip()
    if not folder_id:
        # Off, and off is the default. Nothing is written into anybody's Drive until they
        # have said where.
        return result

    # A choice has been made, so the list that existed to support making it has no remaining
    # purpose — and it is a copy of this person's Drive filing. Removed on the first sweep
    # after the choice rather than left sitting in Firestore forever.
    try:
        forget_folders(db)
    except Exception:  # noqa: BLE001 - housekeeping must never stop the sync
        log.debug("could not remove the folder list; continuing", exc_info=True)

    rows = []
    for doc in db.collection("reports").stream():
        data = doc.to_dict() or {}
        if not (data.get("engine") and data.get("videoId")):
            continue
        rows.append((doc, data))

    # The publication year is on the video, not the report, and it is half of the name. One
    # read of a collection with one document per video, rather than a `get` per report.
    published: dict[str, str | None] = {}
    for doc in db.collection("videos").stream():
        published[doc.id] = (doc.to_dict() or {}).get("publishedAt")

    # Which report is *the* report for each video. One file per video is a rule this has to
    # maintain, not just something the migration did once: without it the next sweep uploads
    # the Twelve Labs twin again as a second copy of the same talk, and the folder degrades
    # back one file at a time where nobody is looking.
    keeper: dict[str, str] = {}
    for doc, data in sorted(rows, key=lambda row: (rank(str(row[1]["engine"])), row[0].id)):
        keeper.setdefault(str(data["videoId"]), doc.id)

    # Resolved over the whole set, because whether a name is contested is a property of the
    # set. Flat names have no engine and no channel folder left in them to tell two videos
    # apart, and Drive will hold two files under one name without saying anything.
    buildable = {}
    for doc, data in rows:
        video_id = str(data["videoId"])
        if keeper.get(video_id) != doc.id:
            continue
        named = file_name(
            data.get("channel", ""),
            data.get("titleTranslated") or data.get("title", ""),
            published.get(video_id),
        )
        if named is not None:
            buildable[video_id] = named
    names, contested = flat_names(buildable)
    for ids in contested.values():
        log.info(
            "%d videos want one name; all of them take the longer form (%s)",
            len(ids),
            ", ".join(ids),
        )

    drive = drive or Drive()

    # Removals before additions: a superseded file should leave before the folder is walked
    # again, and doing it here means the deletion queue drains on the same schedule without
    # a second sweep to forget about.
    try:
        process_deletions(db, drive)
    except Exception:  # noqa: BLE001 - housekeeping must never stop the sync
        log.warning("could not process Drive deletions; continuing", exc_info=True)

    for doc, data in rows:
        if limit is not None and (result.uploaded + result.updated + result.failed) >= limit:
            break

        video_id = str(data["videoId"])
        run_id = str(data.get("runId") or "")

        if keeper.get(video_id) != doc.id:
            result.skipped_second_copy += 1
            retire_second_copy(db, doc, data)
            continue

        # The name is consulted before the "nothing to do" check rather than after, because
        # a title or a backfilled date can change the correct name while the run id stays
        # put. Checking `driveSyncedRunId` alone would leave a file permanently current under
        # a name the rule no longer produces, which is the shape of bug that never reports
        # itself.
        filename = names.get(video_id)
        if filename is None:
            result.skipped_no_name += 1
            doc.reference.set(
                {"driveError": "no publication date, so no name can be built"}, merge=True
            )
            continue

        if (
            not force
            and data.get("driveFileId")
            and data.get("driveSyncedRunId") == run_id
            and data.get("driveSyncedPdfHash") == data.get("pdfContentHash")
            and data.get("driveFileName") == filename
        ):
            result.unchanged += 1
            continue

        # No PDF, nothing to copy. Not a failure: the twin is made by another task and this
        # report will be picked up by the pass after it lands.
        if not (data.get("pdfPath") and data.get("pdfRunId") == run_id):
            result.skipped_no_pdf += 1
            continue

        try:
            pdf = storage.read_bytes(str(data["pdfPath"]))
            if pdf is None:
                raise DriveError(f"nothing stored at {data['pdfPath']}")

            existing = str(data.get("driveFileId") or "")
            if existing and drive.exists(existing):
                uploaded = drive.update_pdf(existing, pdf)
                # The title may have changed since — a translation landing, say — and so may
                # the rule. Drive follows the current name rather than keeping the one it was
                # first given, and it does it by id, so a saved link still opens.
                drive.rename(uploaded.id, filename)
                result.updated += 1
            else:
                # Flat: the chosen folder itself is the parent. No channel folder, because a
                # folder holding one file is filing that hides what is in it.
                uploaded = drive.create_pdf(filename, folder_id, pdf)
                result.uploaded += 1

            doc.reference.set(
                {
                    "driveFileId": uploaded.id,
                    "driveFileLink": uploaded.link,
                    "driveFileName": filename,
                    "driveSyncedRunId": run_id,
                    "driveSyncedPdfHash": data.get("pdfContentHash"),
                    "driveError": None,
                },
                merge=True,
            )
            # Ids, not names. A report title is the person's material and a log is the same
            # data with none of the rules on it — the same reason `publish_folders` prints a
            # count and never a path.
            log.info("copied %s/%s to Drive %s", video_id, data["engine"], uploaded.id)

        except (DriveError, GoogleAuthError, OSError) as error:
            # Parked, with the reason where somebody can read it. Never raised: the report is
            # finished and this is a copy of it.
            result.failed += 1
            log.warning("could not copy %s to Drive: %s", doc.id, error)
            doc.reference.set({"driveError": str(error)[:500]}, merge=True)

    return result


def retire_second_copy(db: Any, doc: Any, data: dict) -> bool:
    """Queue the removal of a Drive file belonging to a report that is no longer the keeper.

    One file per video has to be an invariant rather than a migration, and this is the half
    that keeps it true going forward: a video that gains a Gemini report after a Twelve Labs
    one has two files in Drive for one talk until the loser's is taken away.

    The pointer is cleared in the same breath as the request is written. If it were left, the
    next sweep would see a `driveFileId` on a report that is not the keeper and queue the
    same removal again on every pass — and the sweep after the file was trashed would be
    queueing a trash request for a file already in the bin, forever.
    """
    file_id = str(data.get("driveFileId") or "")
    if not file_id:
        return False

    from google.cloud import firestore  # noqa: PLC0415 - optional dependency, as elsewhere

    db.collection("driveDeletions").document(f"{doc.id}_secondcopy").set(
        {
            "driveFileId": file_id,
            "videoId": data.get("videoId"),
            "reportId": doc.id,
            "reason": (
                f"one file per video: {data.get('engine')} is the second copy for "
                f"{data.get('videoId')}"
            ),
            "deletedAt": None,
            "requestedAt": firestore.SERVER_TIMESTAMP,
        }
    )
    doc.reference.set(
        {
            "driveFileId": None,
            "driveFileLink": None,
            "driveFileName": None,
            "driveSyncedRunId": None,
        },
        merge=True,
    )
    log.info("queued the second Drive copy of %s for removal", data.get("videoId"))
    return True
