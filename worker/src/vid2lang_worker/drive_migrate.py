"""The one-off that moves an existing Drive folder onto the flat naming scheme.

Separate from `drive_sync` because the two have opposite temperaments. The sweep runs
unattended forever and must never stop the worker, so every failure there is caught, parked
with a reason and retried. This runs once, against a person's own Drive, with somebody
watching — so it does the reverse: **it stops on the first thing it did not expect.**

That is the whole design. A migration that carries on past a surprise finishes with a folder
in a state nobody planned and a summary saying it worked, and the only way to find out what
actually happened is to read a hundred files by hand. Stopping leaves a partial migration,
which is recoverable by running it again, because every step is idempotent: a file already
renamed and already moved is recognised and skipped.

Three things make it safe to run:

**Nothing is destroyed.** Files are renamed in place, by id, so every link anybody saved
keeps opening the same report. Files that go are trashed, not deleted, and come back from
the bin for thirty days. Folders are trashed too, and only after being read and found empty.

**Every step is checked afterwards, not assumed.** A rename that returns 200 and a folder
that contains the renamed file are different claims. Each file is read back.

**Every step is written down before the next one starts.** The journal records the previous
name and the previous parents of every file touched, so the change is reversible by someone
who has only that file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .drive import Drive
from .drive_flatten import Plan, Report, plan
from .log import get

log = get("drive-migrate")


class Surprise(RuntimeError):
    """Something the plan did not describe. The migration stops rather than improvising."""


@dataclass
class Outcome:
    renamed: int = 0
    already: int = 0
    queued: int = 0
    folders_removed: int = 0
    folders_kept: list[str] = field(default_factory=list)
    #: Every folder a renamed file was moved out of. Collected as the renames happen rather
    #: than derived afterwards, because afterwards the files are no longer in them and there
    #: is nothing left to read the answer from.
    parents_left: set[str] = field(default_factory=set)
    stopped: str | None = None

    def __str__(self) -> str:
        parts = [
            f"{self.renamed} renamed",
            f"{self.already} already correct",
            f"{self.queued} queued for the bin",
            f"{self.folders_removed} empty folders removed",
        ]
        if self.folders_kept:
            parts.append(f"{len(self.folders_kept)} folders left alone because they are not empty")
        if self.stopped:
            parts.append(f"STOPPED: {self.stopped}")
        return ", ".join(parts)


def collect(db: Any) -> list[Report]:
    """Every report, in the terms the plan needs.

    The publication year is on the video and the rest is on the report, which is why this
    exists rather than the plan reading Firestore itself: `plan()` takes a snapshot and
    touches nothing, so what a person reviewed is what runs.
    """
    published: dict[str, Any] = {}
    for doc in db.collection("videos").stream():
        published[doc.id] = (doc.to_dict() or {}).get("publishedAt")

    reports = []
    for doc in db.collection("reports").stream():
        data = doc.to_dict() or {}
        if not (data.get("engine") and data.get("videoId")):
            continue
        video_id = str(data["videoId"])
        reports.append(
            Report(
                doc_id=doc.id,
                video_id=video_id,
                engine=str(data["engine"]),
                channel=data.get("channel") or "",
                title=data.get("titleTranslated") or data.get("title") or "",
                published_at=published.get(video_id),
                drive_file_id=data.get("driveFileId"),
            )
        )
    return reports


def _record(journal: Path, entry: dict) -> None:
    """Append one line to the journal, flushed, before the next step begins.

    A line per step rather than a document written at the end: the run that needs the journal
    most is the one that stopped in the middle, and a summary written on the way out is
    exactly the one that never gets written.
    """
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), **entry}) + "\n")
        handle.flush()


def flatten(
    db: Any,
    folder_id: str,
    ready: Plan,
    drive: Drive | None = None,
    journal: Path | None = None,
    apply: bool = False,
) -> Outcome:
    """Run the reviewed plan against Drive.

    `ready` is passed in rather than computed here, so the list a person approved is the list
    that executes — recomputing it at the last moment is how a migration comes to do
    something nobody read.

    `apply` defaults to False and every write is behind it, so the default behaviour of this
    function against a real Drive is to say what it would do.
    """
    drive = drive or Drive()
    journal = journal or Path.home() / "vid2lang" / "drive-migration.jsonl"
    outcome = Outcome()

    if not ready.runnable:
        outcome.stopped = "two files would end up with one name"
        return outcome

    for step in ready.renames:
        before = drive.describe(step.drive_file_id)
        if before is None:
            outcome.stopped = f"{step.video_id}: the file we recorded is not in Drive"
            return outcome
        if before.get("trashed"):
            outcome.stopped = f"{step.video_id}: the file is already in the bin"
            return outcome

        parents = [str(p) for p in (before.get("parents") or [])]
        outcome.parents_left.update(p for p in parents if p != folder_id)

        if before.get("name") == step.new_name and parents == [folder_id]:
            # Idempotent by design: this is what a second run of a migration that stopped
            # halfway sees, and it has to be a no-op rather than a surprise.
            outcome.already += 1
            continue

        clash = [fid for fid in drive.name_taken(step.new_name, folder_id)
                 if fid != step.drive_file_id]
        if clash:
            # Drive has no unique-name constraint, so this would not fail — it would produce
            # two rows a person cannot tell apart, silently.
            outcome.stopped = f"{step.video_id}: {len(clash)} file(s) already have that name"
            return outcome

        if not apply:
            outcome.renamed += 1
            continue

        _record(journal, {
            "action": "rename",
            "fileId": step.drive_file_id,
            "videoId": step.video_id,
            "from": before.get("name"),
            "fromParents": parents,
            "to": step.new_name,
            "toParent": folder_id,
        })
        drive.relocate(step.drive_file_id, step.new_name, folder_id, parents)

        after = drive.describe(step.drive_file_id)
        if not after or after.get("name") != step.new_name:
            outcome.stopped = f"{step.video_id}: the rename did not take"
            return outcome
        if [str(p) for p in (after.get("parents") or [])] != [folder_id]:
            outcome.stopped = f"{step.video_id}: the file is not in the chosen folder afterwards"
            return outcome

        db.collection("reports").document(step.doc_id).set(
            {"driveFileName": step.new_name, "driveError": None}, merge=True
        )
        outcome.renamed += 1
        log.info("renamed %s in place", step.video_id)

    for gone in ready.removals:
        if not apply:
            outcome.queued += 1
            continue
        from google.cloud import firestore  # noqa: PLC0415 - optional dependency, as elsewhere

        _record(journal, {
            "action": "queue-trash",
            "fileId": gone.drive_file_id,
            "videoId": gone.video_id,
            "reason": gone.reason,
        })
        db.collection("driveDeletions").document(f"{gone.doc_id}_flatten").set(
            {
                "driveFileId": gone.drive_file_id,
                "videoId": gone.video_id,
                "reportId": gone.doc_id,
                "reason": gone.reason,
                "deletedAt": None,
                "requestedAt": firestore.SERVER_TIMESTAMP,
            }
        )
        db.collection("reports").document(gone.doc_id).set(
            {"driveFileId": None, "driveFileLink": None, "driveFileName": None,
             "driveSyncedRunId": None},
            merge=True,
        )
        outcome.queued += 1

    return outcome


def remove_empty_folders(
    db: Any, folder_id: str, parents: set[str], drive: Drive | None = None, apply: bool = False
) -> Outcome:
    """Trash the channel folders the migration emptied — only the ones that are actually empty.

    Read first, always. "Every file I know about has left" and "this folder is empty" are
    different claims: a folder may also hold something a person put there themselves, and
    trashing that because our own bookkeeping said the folder was ours would be the worst
    thing in this whole migration. A folder that is not empty is left and named in the
    result, for somebody to look at.

    Done after the removals have drained rather than in the same pass, because a superseded
    file still sitting in a channel folder makes that folder non-empty, and it would be left
    behind for a reason that has already been fixed.
    """
    drive = drive or Drive()
    outcome = Outcome()
    for parent in sorted(parents):
        if parent == folder_id:
            continue
        held = drive.contents(parent)
        if held:
            outcome.folders_kept.append(parent)
            log.info("leaving a folder alone: it still holds %d item(s)", len(held))
            continue
        if apply:
            drive.trash(parent)
        outcome.folders_removed += 1
    return outcome


def build(db: Any, remove: dict[str, str] | None = None) -> Plan:
    """The plan, from production, using the same `plan()` the dry run printed."""
    return plan(collect(db), remove=remove)
