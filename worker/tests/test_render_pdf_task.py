"""The PDF twin task, and the three ways it refuses to write.

This handler had no test at all until a delete feature made its failure mode matter. It is
the one that resurrected a deleted report as a three-field fragment through `set(merge=True)`,
so what is asserted here is mostly what it declines to do.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from google.api_core.exceptions import NotFound

from vid2lang_worker import tasks as tasks_module
from vid2lang_worker.queue import Task


@dataclass
class FakeRef:
    data: dict | None
    updates: list[dict] = field(default_factory=list)

    def get(self) -> FakeSnapshot:
        return FakeSnapshot(self.data)

    def update(self, patch: dict) -> None:
        # The behaviour under test, and the reason there is no `set` on this fake: Firestore's
        # `update` refuses to create a document, and `set(merge=True)` is happy to. Swapping
        # the handler back to `set` makes the deleted-while-rendering test fail with exactly
        # the three-field fragment the incident produced — checked, not assumed.
        if self.data is None:
            raise NotFound("no document to update")
        self.updates.append(patch)
        self.data.update(patch)


@dataclass
class FakeSnapshot:
    data: dict | None

    @property
    def exists(self) -> bool:
        return self.data is not None

    def to_dict(self) -> dict | None:
        return self.data


@dataclass
class FakeDb:
    ref: FakeRef

    def collection(self, name: str) -> FakeDb:
        return self

    def document(self, doc_id: str) -> FakeRef:
        return self.ref


@dataclass
class FakeStore:
    text: str | None = "# A report"
    written: list[str] = field(default_factory=list)

    def read_text(self, path: str) -> str | None:
        return self.text

    def write_bytes(self, path: str, data: bytes, content_type: str) -> None:
        self.written.append(path)


def _task(run_id: str | None = "run1") -> Task:
    return Task(
        task_id="t1",
        type="render_pdf",
        video_id="vid1",
        job_id=None,
        run_id=run_id,
        payload={"engine": "gemini", "storagePath": "reports/vid1/gemini/run1.md"},
    )


class _Rendered:
    data = b"%PDF-1.7"

    def __str__(self) -> str:
        return "1 page"


def _fake_render(markdown: str, title: str = "report", **kwargs) -> _Rendered:
    return _Rendered()


@pytest.fixture(autouse=True)
def _no_real_rendering(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    """Neither WeasyPrint nor a bucket. This file is about the Firestore write."""
    store = FakeStore()
    monkeypatch.setattr(tasks_module, "storage_for", lambda config: store)
    monkeypatch.setattr(tasks_module.pdf_module, "render_pdf", _fake_render)
    return store


class TestItWritesWhenItShould:
    def test_a_live_report_gets_its_pdf_paths(self):
        ref = FakeRef({"runId": "run1", "title": "A Talk"})
        tasks_module.run_render_pdf_task(_task(), config=None, db=FakeDb(ref))
        assert ref.data["pdfPath"] == "reports/vid1/gemini/run1.pdf"
        assert ref.data["latestPdfPath"] == "reports/vid1/gemini/latest.pdf"
        assert ref.data["pdfRunId"] == "run1"


class TestItRefusesToResurrect:
    def test_a_report_deleted_before_the_task_started_is_not_recreated(self):
        """The cheap guard: the document is already gone when the task is claimed."""
        ref = FakeRef(None)
        tasks_module.run_render_pdf_task(_task(), config=None, db=FakeDb(ref))
        assert ref.updates == []
        assert ref.data is None

    def test_a_report_deleted_while_the_pdf_was_rendering_is_not_recreated(self, monkeypatch):
        """The guard that matters, and the one that used to be missing.

        Rendering takes seconds. Deleting takes one click in another tab. The existence check
        at the top of the handler passes, the render runs, and by the time the write happens
        the document is gone — at which point `set(merge=True)` would not fail, it would
        *create* a report with three PDF fields and nothing else. `update` refuses.
        """
        ref = FakeRef({"runId": "run1", "title": "A Talk"})

        def vanish(markdown: str, title: str = "report", **kwargs) -> _Rendered:
            ref.data = None  # deleted, right here, after the check and before the write
            return _Rendered()

        monkeypatch.setattr(tasks_module.pdf_module, "render_pdf", vanish)

        tasks_module.run_render_pdf_task(_task(), config=None, db=FakeDb(ref))

        assert ref.data is None, "the deleted report came back"
        assert ref.updates == []

    def test_a_superseded_run_does_not_publish_over_the_newer_one(self):
        # `pdfRunId` naming a run whose Markdown nobody is reading would make `hasCurrentPdf`
        # hide a PDF that is in fact fine.
        ref = FakeRef({"runId": "run2", "title": "A Talk"})
        tasks_module.run_render_pdf_task(_task(run_id="run1"), config=None, db=FakeDb(ref))
        assert "pdfPath" not in ref.data


class TestItFailsLoudlyWhenItShould:
    def test_a_missing_markdown_is_an_error_rather_than_a_silent_skip(self, _no_real_rendering):
        _no_real_rendering.text = None
        ref = FakeRef({"runId": "run1"})
        with pytest.raises(FileNotFoundError):
            tasks_module.run_render_pdf_task(_task(), config=None, db=FakeDb(ref))
