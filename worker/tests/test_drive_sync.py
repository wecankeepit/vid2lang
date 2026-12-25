"""What the Drive sync copies, what it leaves alone, and what it does when Drive says no.

The rule that matters most is the one about failure. By the time this runs the report is
rendered, in the bucket, in Firestore and on disk; Drive is a copy of a copy. So a Drive
outage has to park with a readable reason and let everything else through, and that is what
most of this file is about.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vid2lang_worker import drive_sync
from vid2lang_worker.drive import DriveError, Folder, UploadedFile, folder_paths

# --------------------------------------------------------------------------- fakes


@dataclass
class FakeDoc:
    id: str
    data: dict
    deleted: bool = False
    #: Subcollections by name, so `users/{uid}/drive/folders` can be reached the way the code
    #: reaches it rather than through a special case in the fake.
    children: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return self.data

    @property
    def reference(self) -> FakeDoc:
        return self

    @property
    def exists(self) -> bool:
        return not self.deleted

    def get(self) -> FakeDoc:
        return self

    def set(self, patch: dict, merge: bool = False) -> None:
        self.deleted = False
        if merge:
            self.data.update(patch)
        else:
            self.data = dict(patch)

    def delete(self) -> None:
        self.deleted = True
        self.data = {}

    def collection(self, name: str) -> FakeCollection:
        return self.children.setdefault(name, FakeCollection([]))


@dataclass
class FakeCollection:
    docs: list[FakeDoc]
    _limit: int | None = None
    _where: tuple[str, Any] | None = None

    def where(self, filter: Any = None) -> FakeCollection:  # noqa: A002 - matches the real name
        # Only the one filter `owner()` uses. A fake that accepted any filter and ignored it
        # would let a broken owner query pass every test in this file.
        return FakeCollection(self.docs, self._limit, (filter.field_path, filter.value))

    def stream(self) -> list[FakeDoc]:
        live = [d for d in self.docs if not d.deleted]
        if self._where:
            field, value = self._where
            live = [d for d in live if d.data.get(field) == value]
        return live[: self._limit] if self._limit else live

    def limit(self, count: int) -> FakeCollection:
        return FakeCollection(self.docs, _limit=count, _where=self._where)

    def document(self, doc_id: str) -> FakeDoc:
        for doc in self.docs:
            if doc.id == doc_id:
                return doc
        created = FakeDoc(doc_id, {}, deleted=True)
        self.docs.append(created)
        return created


@dataclass
class FakeDb:
    users: list[FakeDoc]
    reports: list[FakeDoc]
    videos: list[FakeDoc] = field(default_factory=list)
    deletions: list[FakeDoc] = field(default_factory=list)

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(
            {
                "users": self.users,
                "reports": self.reports,
                "videos": self.videos,
                "driveDeletions": self.deletions,
            }[name]
        )


@dataclass
class FakeStorage:
    objects: dict[str, bytes] = field(default_factory=dict)

    def read_bytes(self, path: str) -> bytes | None:
        return self.objects.get(path)


@dataclass
class FakeDrive:
    existing: set[str] = field(default_factory=set)
    created: list[tuple[str, str]] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    folders_made: list[str] = field(default_factory=list)
    fail_with: Exception | None = None

    def ensure_folder(self, name: str, parent: str) -> str:
        self.folders_made.append(name)
        return f"folder:{name}"

    def exists(self, file_id: str) -> bool:
        return file_id in self.existing

    def create_pdf(self, name: str, parent: str, data: bytes) -> UploadedFile:
        if self.fail_with:
            raise self.fail_with
        self.created.append((name, parent))
        return UploadedFile(id=f"file:{name}", link=f"https://drive/{name}")

    def update_pdf(self, file_id: str, data: bytes) -> UploadedFile:
        if self.fail_with:
            raise self.fail_with
        self.updated.append(file_id)
        return UploadedFile(id=file_id, link=f"https://drive/{file_id}")

    def rename(self, file_id: str, name: str) -> None:
        self.renamed.append((file_id, name))


def report(doc_id: str, **overrides: Any) -> FakeDoc:
    data = {
        "videoId": doc_id.rsplit("_", 1)[0],
        "engine": "gemini",
        "runId": "run1",
        "title": "A Talk",
        "channel": "Demo",
        "pdfPath": f"reports/{doc_id.rsplit('_', 1)[0]}/gemini/run1.pdf",
        "pdfRunId": "run1",
    }
    data.update(overrides)
    return FakeDoc(doc_id, data)


def world(
    reports: list[FakeDoc], folder: str | None = "chosen-folder", published: str = "2026-02-03"
) -> tuple[FakeDb, FakeStorage]:
    settings = {"driveFolderId": folder} if folder else {}
    # `owner: True` because the selector is now specific rather than first-found: the worker
    # holds one person's Google token, and resolving somebody else's folder id against it is
    # either a failure or a collision with an id that exists in the wrong Drive.
    #
    # A video document per report, because half the Drive name — the publication year — is
    # on the video and not on the report. A fake without them would make every test in this
    # file assert the no-name path by accident.
    videos = [
        FakeDoc(str(r.data["videoId"]), {"publishedAt": published})
        for r in {str(r.data["videoId"]): r for r in reports}.values()
    ]
    db = FakeDb(
        users=[FakeDoc("uid1", {"owner": True, "settings": settings})],
        reports=reports,
        videos=videos,
    )
    storage = FakeStorage(
        {str(r.data["pdfPath"]): b"%PDF-1.7" for r in reports if r.data.get("pdfPath")}
    )
    return db, storage


# --------------------------------------------------------------------------- tests


class TestOffByDefault:
    def test_no_chosen_folder_copies_nothing_and_reads_nothing(self):
        """Absent means off, and off is the default.

        Nothing is written into anybody's Drive until they have said where. This returns
        before it even reads the reports collection, so leaving the feature unconfigured
        costs nothing per sweep either.
        """
        db, storage = world([report("vid1_gemini")], folder=None)
        drive = FakeDrive()
        result = drive_sync.sync(db, storage, drive=drive)

        assert (result.uploaded, result.updated, result.failed) == (0, 0, 0)
        assert drive.created == [] and drive.folders_made == []

    def test_no_user_document_is_not_a_crash(self):
        db = FakeDb(users=[], reports=[report("vid1_gemini")])
        assert drive_sync.sync(db, FakeStorage(), drive=FakeDrive()).uploaded == 0


class TestWhatGetsCopied:
    def test_a_new_report_goes_flat_into_the_chosen_folder(self):
        """Flat, and named for a reader rather than for us.

        No channel folder: nineteen folders holding one file each is filing that hides what
        is in it. And no `.gemini` in the name — that is the name of our vendor inside
        somebody else's Drive, and it means nothing to the person reading the folder.
        """
        doc = report("vid1_gemini")
        db, storage = world([doc])
        drive = FakeDrive()

        result = drive_sync.sync(db, storage, drive=drive)

        assert result.uploaded == 1
        assert drive.folders_made == []
        assert drive.created == [("Demo 2026 a talk.pdf", "chosen-folder")]
        assert doc.data["driveFileId"] == "file:Demo 2026 a talk.pdf"
        assert doc.data["driveFileName"] == "Demo 2026 a talk.pdf"
        assert doc.data["driveSyncedRunId"] == "run1"
        assert doc.data["driveError"] is None

    def test_a_report_already_in_drive_at_this_run_and_name_is_left_alone(self):
        doc = report("vid1_gemini", driveFileId="file:x", driveSyncedRunId="run1",
                     driveFileName="Demo 2026 a talk.pdf")
        db, storage = world([doc])
        drive = FakeDrive(existing={"file:x"})

        result = drive_sync.sync(db, storage, drive=drive)

        assert (result.unchanged, result.uploaded, result.updated) == (1, 0, 0)
        assert drive.updated == []

    def test_a_file_whose_name_no_longer_matches_the_rule_is_not_current(self):
        """The run id alone stopped being enough when the name stopped coming from the run.

        A publication date backfilled, a translation landing, the naming rule amended — each
        changes the correct name while `runId` sits still. Without the name in the comparison
        this file would stay "synced" under a name the rule no longer produces, forever, and
        nothing anywhere would say so.
        """
        doc = report("vid1_gemini", driveFileId="file:x", driveSyncedRunId="run1",
                     driveFileName="A Talk.gemini.pdf")
        db, storage = world([doc])
        drive = FakeDrive(existing={"file:x"})

        result = drive_sync.sync(db, storage, drive=drive)

        assert result.unchanged == 0 and result.updated == 1
        assert drive.renamed == [("file:x", "Demo 2026 a talk.pdf")]

    def test_a_re_render_replaces_the_file_rather_than_adding_one(self):
        """The reason `driveFileId` is recorded at all.

        A second file would leave whatever link somebody saved pointing at a superseded
        report — worse than not syncing, because it still opens and still looks current.
        """
        doc = report("vid1_gemini", runId="run2", pdfRunId="run2",
                     pdfPath="reports/vid1/gemini/run2.pdf",
                     driveFileId="file:x", driveSyncedRunId="run1")
        db, storage = world([doc])
        drive = FakeDrive(existing={"file:x"})

        result = drive_sync.sync(db, storage, drive=drive)

        assert result.updated == 1 and drive.created == []
        assert drive.updated == ["file:x"]
        assert doc.data["driveSyncedRunId"] == "run2"

    def test_a_title_change_renames_the_drive_file(self):
        # Otherwise Drive keeps the name it was first given and stops matching the mirror —
        # which happens the moment a translation lands and the title becomes English.
        doc = report("vid1_gemini", titleTranslated="In Conversation", runId="run2",
                     pdfRunId="run2", pdfPath="reports/vid1/gemini/run2.pdf",
                     driveFileId="file:x", driveSyncedRunId="run1")
        db, storage = world([doc])
        drive = FakeDrive(existing={"file:x"})

        drive_sync.sync(db, storage, drive=drive)
        assert drive.renamed == [("file:x", "Demo 2026 in conversation.pdf")]

    def test_a_file_deleted_from_drive_is_created_again(self):
        # Recorded id, but the file is gone. Updating it would 404 forever; creating a new
        # one is what somebody deleting it and wanting it back would expect.
        doc = report("vid1_gemini", driveFileId="file:gone", driveSyncedRunId="run0")
        db, storage = world([doc])
        drive = FakeDrive(existing=set())

        result = drive_sync.sync(db, storage, drive=drive)
        assert result.uploaded == 1 and drive.updated == []

    def test_a_report_with_no_current_pdf_is_skipped_not_failed(self):
        """Waiting, not broken.

        The twin is made by another task. Counting this as a failure would make every fresh
        job look like a Drive outage for the minute between the report and its PDF.
        """
        doc = report("vid1_gemini", pdfPath=None, pdfRunId=None)
        db, storage = world([doc])

        result = drive_sync.sync(db, storage, drive=FakeDrive())
        assert (result.skipped_no_pdf, result.failed) == (1, 0)
        assert "driveError" not in doc.data

    def test_a_stale_pdf_does_not_get_copied_as_though_it_were_current(self):
        # `pdfRunId` is a run behind `runId`: the PDF on disk is last week's report. Copying
        # it would put a superseded document in Drive under a current name.
        doc = report("vid1_gemini", runId="run2", pdfRunId="run1")
        db, storage = world([doc])

        result = drive_sync.sync(db, storage, drive=FakeDrive())
        assert result.skipped_no_pdf == 1 and result.uploaded == 0


class TestOneFilePerVideo:
    """The half of the flat rename that keeps it true after the migration.

    Renaming the files once and leaving the sweep alone would have produced a folder that
    looked right the day it was done and degraded back one file at a time afterwards —
    which is worse than not doing it, because nobody re-checks a job reported as finished.
    """

    def test_the_second_copy_is_not_uploaded(self):
        gemini = report("vid1_gemini", engine="gemini")
        twelve = report("vid1_twelvelabs", videoId="vid1", engine="twelvelabs")
        db, storage = world([gemini, twelve])
        drive = FakeDrive()

        result = drive_sync.sync(db, storage, drive=drive)

        assert result.uploaded == 1 and result.skipped_second_copy == 1
        assert [name for name, _ in drive.created] == ["Demo 2026 a talk.pdf"]

    def test_a_second_copy_already_in_drive_is_queued_for_removal(self):
        gemini = report("vid1_gemini", engine="gemini")
        twelve = report("vid1_twelvelabs", videoId="vid1", engine="twelvelabs",
                        driveFileId="file:old", driveSyncedRunId="run1")
        db, storage = world([gemini, twelve])

        drive_sync.sync(db, storage, drive=FakeDrive())

        queued = [d for d in db.deletions if not d.deleted]
        assert len(queued) == 1
        assert queued[0].data["driveFileId"] == "file:old"
        assert queued[0].data["deletedAt"] is None
        assert "second copy" in queued[0].data["reason"]

    def test_the_pointer_is_cleared_so_the_request_is_not_written_every_sweep(self):
        # Left in place, the next sweep would see a `driveFileId` on a report that is not
        # the keeper and queue the same removal again — and keep queueing it against a file
        # already in the bin, forever.
        gemini = report("vid1_gemini", engine="gemini")
        twelve = report("vid1_twelvelabs", videoId="vid1", engine="twelvelabs",
                        driveFileId="file:old", driveSyncedRunId="run1")
        db, storage = world([gemini, twelve])

        drive_sync.sync(db, storage, drive=FakeDrive())
        assert twelve.data["driveFileId"] is None
        assert twelve.data["driveSyncedRunId"] is None

        before = len([d for d in db.deletions if not d.deleted])
        drive_sync.sync(db, storage, drive=FakeDrive())
        assert len([d for d in db.deletions if not d.deleted]) == before

    def test_gemini_wins_regardless_of_which_document_is_read_first(self):
        twelve = report("vid1_twelvelabs", videoId="vid1", engine="twelvelabs")
        gemini = report("vid1_gemini", engine="gemini")
        db, storage = world([twelve, gemini])  # the loser first

        drive_sync.sync(db, storage, drive=FakeDrive())
        assert gemini.data.get("driveFileId")
        assert twelve.data.get("driveFileId") is None


class TestANameThatCannotBeBuilt:
    def test_no_publication_date_parks_with_a_reason_rather_than_vanishing(self):
        """Not a failure and not silence.

        Half the name is the publication year and it lives on the video document. A report
        whose video has no date has no name, and the honest thing is to say so where the
        person looking at the report can read it — a skipped row with no explanation is how
        a file goes missing from a folder for a month without anybody noticing.
        """
        doc = report("vid1_gemini")
        db, storage = world([doc], published=None)

        result = drive_sync.sync(db, storage, drive=FakeDrive())

        assert (result.skipped_no_name, result.uploaded, result.failed) == (1, 0, 0)
        assert "no publication date" in doc.data["driveError"]


class TestFailureIsParkedNotRaised:
    def test_a_drive_error_is_recorded_and_the_pass_continues(self):
        first, second = report("vid1_gemini"), report("vid2_gemini")
        db, storage = world([first, second])
        drive = FakeDrive(fail_with=DriveError("Drive POST 503: backend error"))

        result = drive_sync.sync(db, storage, drive=drive)

        assert result.failed == 2
        assert "503" in first.data["driveError"]
        # And nothing claims to be synced.
        assert "driveSyncedRunId" not in first.data

    def test_a_missing_pdf_object_parks_rather_than_raising(self):
        doc = report("vid1_gemini")
        db, _ = world([doc])
        result = drive_sync.sync(db, FakeStorage({}), drive=FakeDrive())

        assert result.failed == 1
        assert "nothing stored at" in doc.data["driveError"]

    def test_a_parked_report_is_retried_on_the_next_pass(self):
        doc = report("vid1_gemini", driveError="Drive POST 503: backend error")
        db, storage = world([doc])
        drive = FakeDrive()

        result = drive_sync.sync(db, storage, drive=drive)
        assert result.uploaded == 1
        # Cleared by the success, so the page stops showing a reason that no longer holds.
        assert doc.data["driveError"] is None


class TestNamingMatchesEverythingElse:
    def test_two_videos_contesting_one_name_are_told_apart(self):
        # Flat naming took away everything that used to separate them — no engine in the
        # name, no channel folder around it — and Drive will hold two files under one name
        # without complaining, so the failure is two identical rows rather than an error.
        a = report("up_a_gemini", videoId="up_a", title="upload_test", channel="Uploads")
        b = report("up_b_gemini", videoId="up_b", title="upload_test", channel="Uploads")
        db, storage = world([a, b])
        drive = FakeDrive()

        drive_sync.sync(db, storage, drive=drive)
        assert sorted(name for name, _ in drive.created) == [
            "Uploads 2026 upload test.up_a.pdf",
            "Uploads 2026 upload test.up_b.pdf",
        ]

    def test_the_limit_bounds_one_pass(self):
        docs = [report(f"vid{i}_gemini", videoId=f"vid{i}", title=f"Talk {i}") for i in range(5)]
        db, storage = world(docs)
        drive = FakeDrive()

        result = drive_sync.sync(db, storage, drive=drive, limit=2)
        assert result.uploaded == 2 and len(drive.created) == 2


class TestTheMirrorIsNotDraggedAlong:
    def test_the_drive_sweep_does_not_use_the_mirror_s_naming(self):
        """Asserted rather than assumed, because they used to be one code path.

        the owner asked for the *local* mirror to stay hierarchical — `{channel}/{title}.pdf`,
        a corpus you grep — while Drive goes flat, a folder you read down. Those are now two
        conventions, and the way one gets dragged along by the other is a shared import that
        nobody notices until the mirror quietly goes flat too.
        """
        import inspect

        from vid2lang_worker import drive_sync, mirror

        source = inspect.getsource(drive_sync)
        assert "resolve_paths" not in source
        assert "from .mirror import" not in source
        # And the mirror still has its own, untouched.
        assert callable(mirror.resolve_paths)


class TestFolderPaths:
    def test_a_nested_folder_reads_as_a_path(self):
        # Names alone are not enough: three folders called `Reports` in three places are
        # three identical rows, and picking the wrong one is discovered much later.
        folders = [
            Folder(id="root-child", name="Automations", parent="rootid"),
            Folder(id="leaf", name="Instapaper", parent="root-child"),
        ]
        paths = folder_paths(folders)
        assert paths["leaf"] == "Automations/Instapaper"
        # A parent outside the list — the Drive root, or somebody else's folder — ends the
        # path rather than being invented.
        assert paths["root-child"] == "Automations"

    def test_a_cycle_cannot_hang_the_walk(self):
        folders = [
            Folder(id="a", name="A", parent="b"),
            Folder(id="b", name="B", parent="a"),
        ]
        paths = folder_paths(folders)
        assert paths["a"].endswith("A") and paths["b"].endswith("B")


class TestTheFolderListIsNotKept:
    """The published list is a copy of somebody's Drive filing.

    It exists so a dropdown can be rendered, which is a job that finishes. Leaving it in
    Firestore afterwards would mean folder names like "Private records" sitting in a second
    system indefinitely for no remaining purpose.
    """

    def seeded(self):
        user = FakeDoc("uid1", {"owner": True, "settings": {"driveFolderId": "chosen-folder"}})
        folders = user.collection("drive").document("folders")
        folders.set({"folders": [{"id": "f1", "path": "Automations/Instapaper"}]})
        return user, folders

    def test_choosing_a_folder_removes_the_list_on_the_next_sweep(self):
        user, folders = self.seeded()
        doc = report("vid1_gemini")
        db = FakeDb(users=[user], reports=[doc])
        storage = FakeStorage({str(doc.data["pdfPath"]): b"%PDF-1.7"})

        drive_sync.sync(db, storage, drive=FakeDrive())
        assert not folders.exists

    def test_forget_is_idempotent(self):
        user, folders = self.seeded()
        db = FakeDb(users=[user], reports=[])

        assert drive_sync.forget_folders(db) is True
        # Second call finds nothing and says so, rather than raising on a document that a
        # person may already have removed from the Settings page.
        assert drive_sync.forget_folders(db) is False

    def test_the_list_survives_while_no_folder_is_chosen(self):
        # It has to: it is the only way to make the choice. Removing it before then would
        # leave an empty dropdown and no way to fill it from the browser.
        user = FakeDoc("uid1", {"owner": True, "settings": {}})
        folders = user.collection("drive").document("folders")
        folders.set({"folders": [{"id": "f1", "path": "Automations/Instapaper"}]})

        drive_sync.sync(FakeDb(users=[user], reports=[]), FakeStorage(), drive=FakeDrive())
        assert folders.exists


def test_changed_pdf_refreshes_existing_drive_file_without_changing_its_id():
    doc = report("vid1_gemini", driveFileId="file:x", driveSyncedRunId="run1",
                 driveFileName="Demo 2026 a talk.pdf", pdfContentHash="new",
                 driveSyncedPdfHash="old")
    db, storage = world([doc])
    drive = FakeDrive(existing={"file:x"})
    result = drive_sync.sync(db, storage, drive=drive)
    assert result.updated == 1
    assert drive.updated == ["file:x"]
    assert drive.created == []
    assert doc.data["driveSyncedPdfHash"] == "new"
    assert drive_sync.sync(db, storage, drive=drive).unchanged == 1


def test_force_refreshes_a_current_pdf_in_place():
    doc = report("vid1_gemini", driveFileId="file:x", driveSyncedRunId="run1",
                 driveFileName="Demo 2026 a talk.pdf")
    db, storage = world([doc])
    drive = FakeDrive(existing={"file:x"})
    assert drive_sync.sync(db, storage, drive=drive, force=True).updated == 1
    assert drive.updated == ["file:x"]
    assert drive.created == []
