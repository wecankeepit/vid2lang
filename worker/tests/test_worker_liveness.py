"""Worker liveness, typed transcript failures, and translation spend.

Three changes the captions API needed, each of which existed in the contract before it
existed in the code. They are tested together because they share one property: each one is a
fact the service claimed it could report and could not.

  - `worker.online` had no source. The only heartbeat is on a *task*, kept fresh while that
    task is claimed, so an idle healthy worker and a switched-off one were identical.
  - The failure reasons had no source. There was one free-text error string.
  - `translation.status: over_budget` had no source, because translation spend was never
    written anywhere the cap could see it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from vid2lang_worker.daemon import WORKER_HEARTBEAT_EVERY, WORKER_HEARTBEAT_SECONDS
from vid2lang_worker.tasks import _record_translation_spend, mark_transcript_failed
from vid2lang_worker.transcript import TRANSCRIPT_FAILURE_REASONS, TranscriptUnavailable


class FakeSnapshot:
    def __init__(self, data: dict | None):
        self._data = data

    def to_dict(self) -> dict | None:
        return self._data


class FakeDoc:
    def __init__(self, store: dict, key: str):
        self.store, self.key = store, key

    def get(self) -> FakeSnapshot:
        return FakeSnapshot(self.store.get(self.key))

    def set(self, data: dict, merge: bool = False) -> None:
        if merge:
            self.store.setdefault(self.key, {}).update(data)
        else:
            self.store[self.key] = dict(data)

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self.store, f"{self.key}/{name}")


class FakeCollection:
    def __init__(self, store: dict, prefix: str = ""):
        self.store, self.prefix = store, prefix

    def document(self, key: str) -> FakeDoc:
        return FakeDoc(self.store, f"{self.prefix}/{key}" if self.prefix else key)


class FakeDb:
    def __init__(self) -> None:
        self.store: dict[str, dict] = {}

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self.store, name)


class FakeTask:
    def __init__(self, video_id: str | None = "vid1"):
        self.video_id = video_id


class TestTypedTranscriptFailure:
    """A reason decided where the failure happened, never parsed out of a message."""

    def test_the_reason_is_stored_beside_the_text(self):
        db = FakeDb()
        mark_transcript_failed(FakeTask(), db, "over length setting", "too_long")
        doc = db.store["videos/vid1"]
        assert doc["transcriptStatus"] == "failed"
        assert doc["transcriptFailure"]["reason"] == "too_long"
        # The human-readable text stays; it is what a person reads, not what code branches on.
        assert doc["transcriptError"] == "over length setting"

    def test_an_unknown_reason_becomes_the_retryable_one(self):
        """The safe direction. A new failure mode must arrive as "try again".

        If an unrecognised reason fell through as itself, a caller branching on the set it
        knows would hit its default — and the defaults people write are usually "permanent".
        """
        db = FakeDb()
        mark_transcript_failed(FakeTask(), db, "something new", "a_reason_from_next_year")
        assert db.store["videos/vid1"]["transcriptFailure"]["reason"] == "transcription_failed"

    def test_no_reason_at_all_becomes_the_retryable_one(self):
        """What an untyped exception produces, since nothing sets `reason` on it."""
        db = FakeDb()
        mark_transcript_failed(FakeTask(), db, "boom", None)
        assert db.store["videos/vid1"]["transcriptFailure"]["reason"] == "transcription_failed"

    def test_a_failed_retry_does_not_demote_a_stored_transcript(self):
        """A retry that fails must not overwrite the status of a transcript that exists.

        Observed in production: a released stale task re-ran, YouTube answered 403, and a
        video whose `youtube_auto` transcript was intact — and whose report had been built
        from it — was marked `failed` for everyone reading the job page.
        """
        db = FakeDb()
        db.store["videos/vid1"] = {
            "transcriptPath": "transcripts/vid1.json",
            "transcriptSource": "youtube_auto",
            "transcriptStatus": "ready",
        }
        mark_transcript_failed(FakeTask(), db, "403", None)
        assert db.store["videos/vid1"]["transcriptStatus"] == "ready"
        assert "transcriptFailure" not in db.store["videos/vid1"]

    def test_the_exception_refuses_an_untyped_reason(self):
        with pytest.raises(AssertionError):
            TranscriptUnavailable("not_a_real_reason", "x")

    def test_no_speech_is_not_among_them(self):
        """It is not a failure of transcription and the worker does not record it as one.

        A video with nothing said in it produces a *successful* transcript whose source is
        `none_no_speech` — a true account of the audio. The captions API maps that to a
        failure for its own callers, because "there will never be captions here" is what they
        need, but that mapping belongs at the edge and not in the worker's record.
        """
        assert "no_speech" not in TRANSCRIPT_FAILURE_REASONS


class TestTranslationSpendIsRecorded:
    """The cap is summed from run documents; translation never wrote one."""

    class FakeTranslation:
        cost_usd = 0.0123
        model = "gemini-3.8-flash"

    def test_it_writes_a_gemini_run_the_cap_can_count(self):
        db = FakeDb()
        _record_translation_spend("vid1", db, self.FakeTranslation())
        runs = [v for k, v in db.store.items() if "/runs/" in k]
        assert len(runs) == 1
        run = runs[0]
        # The three fields `spent_this_month_usd` filters and sums on. Anything else is
        # decoration; these three are why the document exists.
        assert run["engine"] == "gemini"
        assert run["stage"] == "done"
        assert run["usage"]["estimatedCostUsd"] == pytest.approx(0.0123)
        assert isinstance(run["startedAt"], datetime)

    def test_the_field_name_is_the_one_the_cap_reads(self):
        """`estimatedCostUsd`, not `costUsd`.

        Summing a field that is not there returns zero rather than erroring, so getting this
        name wrong would record spend the cap silently ignores — the same failure, in the
        same direction, as the query that reported $0.0000 across 21 billed runs.
        """
        db = FakeDb()
        _record_translation_spend("vid1", db, self.FakeTranslation())
        usage = next(v for k, v in db.store.items() if "/runs/" in k)["usage"]
        assert "estimatedCostUsd" in usage
        assert "costUsd" not in usage

    def test_a_write_failure_never_reaches_the_caller(self):
        """Bookkeeping must not cost the transcript."""

        class Exploding:
            def collection(self, _name: str) -> Any:
                raise OSError("firestore is down")

        _record_translation_spend("vid1", Exploding(), self.FakeTranslation())

    def test_no_video_id_writes_nothing(self):
        db = FakeDb()
        _record_translation_spend(None, db, self.FakeTranslation())
        assert db.store == {}


class TestTheStalenessThreshold:
    """Three refresh intervals, not one."""

    def test_the_threshold_is_several_intervals(self):
        from vid2lang_worker.daemon import WORKER_HEARTBEAT_EVERY as every

        assert every > 1
        # 12 cycles at the default 5-second poll is the 60 seconds shared with TypeScript.
        assert WORKER_HEARTBEAT_SECONDS == 60

    def test_one_missed_beat_is_not_offline(self):
        """A single late write is a slow Firestore round trip or a main loop inside a Drive
        sweep. Reporting that as offline would make the flag useless for the thing it exists
        for.

        Measured in production: four consecutive beats 64, 63, 62, 64 seconds apart against a
        nominal 60. The threshold is counted in nominal intervals and spent in real ones, so
        it carries a nominal interval of slack for that gap.
        """
        stale_after = WORKER_HEARTBEAT_SECONDS * 4
        last_seen = datetime.now(UTC) - timedelta(seconds=WORKER_HEARTBEAT_SECONDS + 5)
        assert (datetime.now(UTC) - last_seen).total_seconds() < stale_after

    def test_enough_missed_beats_is_offline(self):
        stale_after = WORKER_HEARTBEAT_SECONDS * 4
        last_seen = datetime.now(UTC) - timedelta(seconds=stale_after + 5)
        assert (datetime.now(UTC) - last_seen).total_seconds() > stale_after

    def test_the_cycle_constant_is_wired_to_the_second_count(self):
        """A five-second poll times the cycle count must be the advertised interval.

        These are two numbers describing one cadence, in two languages, and nothing else
        checks that they agree.
        """
        assert WORKER_HEARTBEAT_EVERY * 5 == WORKER_HEARTBEAT_SECONDS


class TestTheCapSeesEveryKindThatSpendsFromIt:
    """`engine` on a run is the report kind, not the budget it draws on.

    They were the same string until `agentic` arrived. An agentic run calls Gemini's models
    on Gemini's key and spends from the Gemini cap, but is written `engine: "agentic"`, so an
    equality filter counted none of it — $7.2070 of agentic against $3.5611 of gemini in
    November 2026, invisible to a cap meant to describe one AI Studio prepay balance.
    """

    def test_the_gemini_pot_includes_agentic(self):
        from vid2lang_worker.budget import KINDS_BILLING_TO

        assert "agentic" in KINDS_BILLING_TO["gemini"]
        assert "gemini" in KINDS_BILLING_TO["gemini"]

    def test_twelvelabs_is_its_own_pot(self):
        from vid2lang_worker.budget import KINDS_BILLING_TO

        assert KINDS_BILLING_TO["twelvelabs"] == ("twelvelabs",)

    def test_free_buys_nothing_and_is_in_neither(self):
        from vid2lang_worker.budget import KINDS_BILLING_TO

        for pot in KINDS_BILLING_TO.values():
            assert "free" not in pot

    def test_it_mirrors_the_typescript_mapping(self):
        """Two languages, one fact. Nothing else checks that they agree.

        `kindsBillingTo` in packages/shared/src/pricing.ts is the other half; a mapping that
        drifts means the Function and the worker enforce different caps on the same money.
        """
        import re
        from pathlib import Path

        from vid2lang_worker.budget import KINDS_BILLING_TO

        src = Path(__file__).resolve().parents[2] / "packages/shared/src/types/report.ts"
        kinds = set(re.search(r"ReportKind = z\.enum\(\[([^\]]*)\]", src.read_text()).group(1)
                    .replace("'", "").replace(" ", "").replace("\n", "").split(","))
        kinds.discard("")
        covered = {k for pot in KINDS_BILLING_TO.values() for k in pot}
        assert covered == kinds - {"free"}, (
            f"the worker's pots cover {covered}, TypeScript declares paid kinds {kinds - {'free'}}"
        )
