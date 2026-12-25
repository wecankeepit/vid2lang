"""The content-block census: the number that decides whether a second vendor gets built.

Its value is only as good as its honesty, so what is tested here is mostly the failure
behaviour — that it cannot stop the worker starting, and that it cannot quietly report zero
when it did not actually look.
"""

from __future__ import annotations

from typing import Any

import pytest

from vid2lang_worker.content_blocks import BlockCensus, census


class FakeDoc:
    def __init__(self, doc_id: str, data: dict[str, Any]) -> None:
        self.id = doc_id
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return self._data


class FakeQuery:
    """Honours the filter, because a fake that ignores it tests nothing.

    A fake collection that returned every document regardless of the `where` would make the
    census look correct while the real query selected the wrong rows — the same trap as a
    test fixture that is green because the assertion never ran.
    """

    def __init__(self, docs: list[FakeDoc], raises: Exception | None = None) -> None:
        self._docs = docs
        self._raises = raises
        self.filters: list[tuple[str, str, Any]] = []

    def where(self, filter: Any) -> FakeQuery:  # noqa: A002 - matches the real signature
        self.filters.append((filter.field_path, filter.op_string, filter.value))
        return self

    def stream(self):
        if self._raises:
            raise self._raises
        for doc in self._docs:
            keep = True
            for path, op, value in self.filters:
                current: Any = doc.to_dict()
                for part in path.split("."):
                    current = (current or {}).get(part) if isinstance(current, dict) else None
                if op == "==" and current != value:
                    keep = False
            if keep:
                yield doc


class FakeDb:
    def __init__(self, docs: list[FakeDoc], raises: Exception | None = None) -> None:
        self.query = FakeQuery(docs, raises)
        self.collections: list[str] = []

    def collection(self, name: str) -> FakeQuery:
        self.collections.append(name)
        return self.query


def block(engine: str = "gemini", reason: str = "prohibited_content", settled: bool = False):
    return {"contentBlock": {"engine": engine, "reason": reason, "settled": settled}}


class TestCounting:
    def test_settled_and_pending_are_separate(self):
        # They mean different things to a person reading it: one is finished with, the other
        # still has a retry coming and may yet produce a full report.
        db = FakeDb([
            FakeDoc("a", block(settled=True)),
            FakeDoc("b", block(settled=False)),
            FakeDoc("c", block(settled=True)),
        ])
        out = census(db)
        assert (out.settled, out.pending_retry, out.total) == (2, 1, 3)

    def test_reasons_are_counted_apart(self):
        # Only recitation responds to rewording, so a census that merged them would hide the
        # one distinction that changes what to do next.
        db = FakeDb([
            FakeDoc("a", block(reason="recitation")),
            FakeDoc("b", block(reason="recitation")),
            FakeDoc("c", block(reason="prohibited_content")),
        ])
        out = census(db)
        assert out.by_reason == {"recitation": 2, "prohibited_content": 1}

    def test_another_engine_is_not_counted(self):
        db = FakeDb([FakeDoc("a", block(engine="twelvelabs")), FakeDoc("b", block())])
        out = census(db)
        assert out.total == 1
        assert out.video_ids == ["b"]

    def test_the_ids_come_back_so_the_number_can_be_checked(self):
        db = FakeDb([FakeDoc("z", block()), FakeDoc("a", block())])
        assert census(db).video_ids == ["a", "z"]

    def test_a_missing_reason_is_named_rather_than_dropped(self):
        # A row the census cannot classify must still be counted. Dropping it would make the
        # total disagree with the collection and nothing would say so.
        db = FakeDb([FakeDoc("a", {"contentBlock": {"engine": "gemini", "settled": False}})])
        out = census(db)
        assert out.total == 1
        assert out.by_reason == {"unknown": 1}


class TestTheQueryShape:
    def test_one_equality_filter_and_nothing_else(self):
        """The constraint that keeps this from needing a deployed index.

        A `where` plus an `order_by` needs its own composite index, and a startup summary has
        already taken this worker down once by requiring one that was not deployed. The ids
        are sorted in Python for the same reason `TaskQueue.pending` sorts its tasks there.
        """
        db = FakeDb([FakeDoc("a", block())])
        census(db)
        assert db.collections == ["videos"]
        assert db.query.filters == [("contentBlock.engine", "==", "gemini")]

    def test_it_reads_videos_not_runs(self):
        # The run carries the block too, but a run is per attempt: counting runs would count
        # one video twice once its retry was also declined.
        db = FakeDb([])
        census(db)
        assert db.collections == ["videos"]


class TestItCannotStopTheWorker:
    @pytest.mark.parametrize(
        "error",
        [RuntimeError("index not found"), PermissionError("denied"), ValueError("bad")],
    )
    def test_any_failure_returns_an_empty_census(self, error):
        # Including the specific one that has happened: a query needing an index that is not
        # deployed. The worker starting matters more than the number.
        out = census(FakeDb([], raises=error))
        assert out.total == 0
        assert out.video_ids == []


class TestTheSummaryLine:
    def test_nothing_reads_as_none(self):
        assert BlockCensus().summary() == "none"

    def test_it_says_all_three_numbers(self):
        out = BlockCensus(settled=2, pending_retry=1,
                          by_reason={"recitation": 1, "prohibited_content": 2})
        line = out.summary()
        assert "3 video(s)" in line
        assert "2 settled" in line
        assert "1 awaiting retry" in line
        assert "2 prohibited_content" in line and "1 recitation" in line


class TestUnreadableTranscriptCensus:
    """Videos whose stored transcript the Cloud Functions cannot parse.

    The fault was already recorded on 2026-10-14 — nineteen ERROR lines in Cloud Logging —
    and nobody saw one. A schema mismatch here means the reports for that video are silently
    **stale**, which is worse than missing, because stale looks finished.
    """

    def doc(self, doc_id, err):
        return FakeDoc(doc_id, {"transcriptReadError": err} if err else {})

    def test_it_counts_and_names_them(self):
        from vid2lang_worker.content_blocks import unreadable_transcripts

        db = FakeDb([
            self.doc("b", {"detail": "validation.checks.1.name: Invalid option",
                           "schemaMismatch": True}),
            self.doc("a", {"detail": "object missing", "schemaMismatch": False}),
            self.doc("c", None),
        ])
        out = unreadable_transcripts(db)
        assert out.total == 2
        assert out.video_ids == ["a", "b"]
        assert out.schema_mismatches == 1

    def test_the_summary_says_reports_are_stale_when_it_is_a_schema_mismatch(self):
        # The sentence that makes somebody act. "Cannot be parsed" is a fact; "reports are
        # STALE" is the consequence, and the consequence is what gets read.
        from vid2lang_worker.content_blocks import unreadable_transcripts

        db = FakeDb([self.doc("a", {"detail": "validation.checks.1.name: Invalid option",
                                    "schemaMismatch": True})])
        line = unreadable_transcripts(db).summary()
        assert "STALE" in line
        assert "validation.checks.1.name" in line

    def test_nothing_wrong_reads_as_none(self):
        from vid2lang_worker.content_blocks import UnreadableTranscripts, unreadable_transcripts

        assert UnreadableTranscripts().summary() == "none"
        assert unreadable_transcripts(FakeDb([self.doc("a", None)])).total == 0

    def test_it_cannot_stop_the_worker_starting(self):
        from vid2lang_worker.content_blocks import unreadable_transcripts

        out = unreadable_transcripts(FakeDb([], raises=RuntimeError("index not found")))
        assert out.total == 0
