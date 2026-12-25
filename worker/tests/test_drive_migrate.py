"""The one-off migration, and the things it refuses to do.

Most of this file is about stopping. The sweep's job is to never stop; this one's job is to
stop on the first thing it did not expect, because a migration that carries on past a
surprise finishes with a folder nobody planned and a summary saying it worked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from vid2lang_worker import drive_migrate
from vid2lang_worker.drive_flatten import Plan, Removal, Rename


@dataclass
class FakeDrive:
    """Drive as a dict of id -> {name, parents, trashed}, plus whatever else is in a folder."""

    files: dict[str, dict] = field(default_factory=dict)
    #: Extra ids a folder holds that the migration knows nothing about.
    strangers: dict[str, list[str]] = field(default_factory=dict)
    trashed: list[str] = field(default_factory=list)
    relocations: list[tuple[str, str, str]] = field(default_factory=list)
    #: Make the read-back disagree with what the write claimed.
    lie_on_readback: bool = False

    def describe(self, file_id: str) -> dict | None:
        return self.files.get(file_id)

    def name_taken(self, name: str, parent: str) -> list[str]:
        return [
            fid
            for fid, row in self.files.items()
            if row.get("name") == name and parent in row.get("parents", [])
            and not row.get("trashed")
        ]

    def relocate(self, file_id: str, name: str, parent: str, leaving: list[str]) -> None:
        self.relocations.append((file_id, name, parent))
        if self.lie_on_readback:
            return
        self.files[file_id] = {"id": file_id, "name": name, "parents": [parent]}

    def contents(self, parent: str) -> list[str]:
        held = [
            fid for fid, row in self.files.items()
            if parent in row.get("parents", []) and not row.get("trashed")
        ]
        return held + self.strangers.get(parent, [])

    def trash(self, file_id: str) -> bool:
        self.trashed.append(file_id)
        return True


@dataclass
class FakeDoc:
    id: str
    data: dict = field(default_factory=dict)

    def set(self, patch: dict, merge: bool = False) -> None:
        if merge:
            self.data.update(patch)
        else:
            self.data = dict(patch)


@dataclass
class FakeCollection:
    docs: dict[str, FakeDoc] = field(default_factory=dict)

    def document(self, doc_id: str) -> FakeDoc:
        return self.docs.setdefault(doc_id, FakeDoc(doc_id))

    def stream(self) -> list[FakeDoc]:
        return list(self.docs.values())


@dataclass
class FakeDb:
    collections: dict[str, FakeCollection] = field(default_factory=dict)

    def collection(self, name: str) -> FakeCollection:
        return self.collections.setdefault(name, FakeCollection())


def _plan(*renames: Rename, removals: list[Removal] | None = None) -> Plan:
    return Plan(renames=list(renames), removals=list(removals or []))


def _rename(video_id: str = "v1", file_id: str = "f1", name: str = "Demo 2026 a talk.pdf"):
    return Rename(doc_id=f"{video_id}_gemini", video_id=video_id, drive_file_id=file_id,
                  new_name=name, truncated=False)


FLAT = "flat-folder"


class TestItStopsRatherThanImprovising:
    def test_a_file_that_is_not_there_stops_the_run(self, tmp_path: Path):
        drive = FakeDrive(files={})
        outcome = drive_migrate.flatten(
            FakeDb(), FLAT, _plan(_rename()), drive=drive,
            journal=tmp_path / "j.jsonl", apply=True,
        )
        assert "not in Drive" in outcome.stopped
        assert drive.relocations == []

    def test_a_file_already_in_the_bin_stops_the_run(self, tmp_path: Path):
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"], "trashed": True}})
        outcome = drive_migrate.flatten(
            FakeDb(), FLAT, _plan(_rename()), drive=drive,
            journal=tmp_path / "j.jsonl", apply=True,
        )
        assert "already in the bin" in outcome.stopped

    def test_a_name_already_taken_stops_the_run(self, tmp_path: Path):
        # Drive has no unique-name constraint: this would not fail, it would leave two rows
        # in a folder that a person cannot tell apart.
        drive = FakeDrive(files={
            "f1": {"name": "old.pdf", "parents": ["chan"]},
            "squatter": {"name": "Demo 2026 a talk.pdf", "parents": [FLAT]},
        })
        outcome = drive_migrate.flatten(
            FakeDb(), FLAT, _plan(_rename()), drive=drive,
            journal=tmp_path / "j.jsonl", apply=True,
        )
        assert "already have that name" in outcome.stopped
        assert drive.relocations == []

    def test_a_rename_that_did_not_take_stops_the_run(self, tmp_path: Path):
        # A 200 from Drive and a folder containing the renamed file are different claims.
        drive = FakeDrive(
            files={"f1": {"name": "old.pdf", "parents": ["chan"]}}, lie_on_readback=True
        )
        outcome = drive_migrate.flatten(
            FakeDb(), FLAT, _plan(_rename()), drive=drive,
            journal=tmp_path / "j.jsonl", apply=True,
        )
        assert "did not take" in outcome.stopped

    def test_it_stops_before_the_second_file_rather_than_carrying_on(self, tmp_path: Path):
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})
        outcome = drive_migrate.flatten(
            FakeDb(), FLAT,
            _plan(_rename(video_id="v0", file_id="missing"), _rename()),
            drive=drive, journal=tmp_path / "j.jsonl", apply=True,
        )
        assert outcome.stopped and outcome.renamed == 0
        assert drive.relocations == []


class TestTheHappyPath:
    def test_the_file_keeps_its_id_and_lands_in_the_flat_folder(self, tmp_path: Path):
        drive = FakeDrive(files={"f1": {"name": "A Talk.gemini.pdf", "parents": ["chan"]}})
        db = FakeDb()

        outcome = drive_migrate.flatten(
            db, FLAT, _plan(_rename()), drive=drive,
            journal=tmp_path / "j.jsonl", apply=True,
        )

        assert outcome.stopped is None and outcome.renamed == 1
        assert drive.relocations == [("f1", "Demo 2026 a talk.pdf", FLAT)]
        assert drive.files["f1"]["parents"] == [FLAT]
        # The id is the whole reason this is a rename: every saved link still opens it.
        assert "f1" in drive.files

    def test_the_report_document_learns_its_new_name(self, tmp_path: Path):
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})
        db = FakeDb()
        drive_migrate.flatten(db, FLAT, _plan(_rename()), drive=drive,
                              journal=tmp_path / "j.jsonl", apply=True)
        doc = db.collection("reports").document("v1_gemini")
        assert doc.data["driveFileName"] == "Demo 2026 a talk.pdf"

    def test_the_journal_records_the_previous_name_and_parents(self, tmp_path: Path):
        # Written before the change, not after, because the run that needs the journal most
        # is the one that stopped in the middle.
        journal = tmp_path / "j.jsonl"
        drive = FakeDrive(files={"f1": {"name": "A Talk.gemini.pdf", "parents": ["chan"]}})
        drive_migrate.flatten(FakeDb(), FLAT, _plan(_rename()), drive=drive,
                              journal=journal, apply=True)
        line = journal.read_text().strip()
        assert '"from": "A Talk.gemini.pdf"' in line
        assert '"fromParents": ["chan"]' in line

    def test_running_it_twice_changes_nothing_the_second_time(self, tmp_path: Path):
        # What a second run of a migration that stopped halfway sees. It has to be a no-op
        # rather than a surprise, or recovering from a stop means editing the plan by hand.
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})
        journal = tmp_path / "j.jsonl"
        drive_migrate.flatten(FakeDb(), FLAT, _plan(_rename()), drive=drive,
                              journal=journal, apply=True)
        second = drive_migrate.flatten(FakeDb(), FLAT, _plan(_rename()), drive=drive,
                                       journal=journal, apply=True)
        assert (second.already, second.renamed) == (1, 0)
        assert len(drive.relocations) == 1


class TestNothingHappensWithoutApply:
    def test_the_default_writes_nothing_anywhere(self, tmp_path: Path):
        journal = tmp_path / "j.jsonl"
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})
        db = FakeDb()

        outcome = drive_migrate.flatten(db, FLAT, _plan(_rename()), drive=drive, journal=journal)

        assert outcome.renamed == 1
        assert drive.relocations == []
        assert not journal.exists()
        assert db.collection("reports").docs == {}


class TestRemovals:
    def test_a_removal_becomes_a_trash_request_with_its_reason(self, tmp_path: Path):
        removal = Removal(doc_id="v1_twelvelabs", video_id="v1", engine="twelvelabs",
                          drive_file_id="f2", reason="second copy")
        db = FakeDb()
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})

        drive_migrate.flatten(db, FLAT, _plan(_rename(), removals=[removal]), drive=drive,
                              journal=tmp_path / "j.jsonl", apply=True)

        queued = db.collection("driveDeletions").document("v1_twelvelabs_flatten")
        assert queued.data["driveFileId"] == "f2"
        assert queued.data["reason"] == "second copy"
        # Pending, by the shape `process_deletions` looks for — and it trashes rather than
        # deletes, so what this queues is recoverable from the bin for thirty days.
        assert queued.data["deletedAt"] is None

    def test_the_pointer_is_cleared_so_nothing_links_to_a_binned_file(self, tmp_path: Path):
        removal = Removal(doc_id="v1_twelvelabs", video_id="v1", engine="twelvelabs",
                          drive_file_id="f2", reason="second copy")
        db = FakeDb()
        drive = FakeDrive(files={"f1": {"name": "old.pdf", "parents": ["chan"]}})
        drive_migrate.flatten(db, FLAT, _plan(_rename(), removals=[removal]), drive=drive,
                              journal=tmp_path / "j.jsonl", apply=True)
        assert db.collection("reports").document("v1_twelvelabs").data["driveFileId"] is None


class TestEmptyFolders:
    def test_an_empty_folder_is_trashed(self):
        drive = FakeDrive(files={})
        outcome = drive_migrate.remove_empty_folders(
            FakeDb(), FLAT, {"chan"}, drive=drive, apply=True
        )
        assert outcome.folders_removed == 1 and drive.trashed == ["chan"]

    def test_a_folder_holding_something_we_did_not_put_there_is_left_alone(self):
        """The one that matters.

        "Every file I know about has left" and "this folder is empty" are different claims,
        and only the second justifies removing somebody's folder. A person's own file in a
        channel folder must not go in the bin because our bookkeeping thought the folder
        was ours.
        """
        drive = FakeDrive(strangers={"chan": ["his-own-notes"]})
        outcome = drive_migrate.remove_empty_folders(
            FakeDb(), FLAT, {"chan"}, drive=drive, apply=True
        )
        assert outcome.folders_removed == 0
        assert outcome.folders_kept == ["chan"]
        assert drive.trashed == []

    def test_the_chosen_folder_itself_is_never_removed(self):
        drive = FakeDrive()
        outcome = drive_migrate.remove_empty_folders(
            FakeDb(), FLAT, {FLAT}, drive=drive, apply=True
        )
        assert outcome.folders_removed == 0 and drive.trashed == []

    def test_nothing_is_trashed_without_apply(self):
        drive = FakeDrive()
        drive_migrate.remove_empty_folders(FakeDb(), FLAT, {"chan"}, drive=drive)
        assert drive.trashed == []
