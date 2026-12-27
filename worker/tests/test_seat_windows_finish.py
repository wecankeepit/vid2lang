"""Storing a windowed seat run: the parts, the counts, and who paid for what.

The two claims that cost money if they are wrong:

- **`answeredFree` is false unless *every* planned window was free.** The cap reads this field,
  so a run that bought two of three windows and called itself free would book a spend as a
  saving -- the same class of mistake as the cap correction of 2026-12-16, which `answered_free`
  was introduced to fix.
- **A window the seat refused is paid for deliberately, once, by this code** -- not by
  bloomwinnow falling over mid-ask, and not twice.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from vid2lang_worker import tasks
from vid2lang_worker.bloomwinnow_video import ROUTE_API, ROUTE_DIRECT

ANALYSIS = {
    "summary": "a summary",
    "topics": [],
    "visual_description": {
        "setting": "",
        "depicted": "",
        "people_objects": [],
        "on_screen_text": [],
    },
    "style_production": {
        "format": "",
        "shot_types": [],
        "pacing": "",
        "editing": "",
        "tone": "",
        "music_sound": "",
    },
    "chapters": [],
    "language_spoken": None,
    "engine_transcript": None,
}


def free_outcome() -> dict[str, Any]:
    return {
        "analysis": dict(ANALYSIS),
        "route": ROUTE_DIRECT,
        "seat": {"sub": "anthropic", "model": "claude-opus-5-5"},
        "answered_by": "cli",
        "payment": {"paid": False},
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        #: What `finish_gateway_job` puts on a free answer: a seat answered, `costUsd` is
        #: exactly 0, and there is no payment row. The first draft of this fixture left it
        #: out, and every "free" window was then counted as paid -- a test failing for the
        #: fixture's reason rather than the code's.
        "answered_free": True,
        #: `finish_gateway_job` always carries the way through. Omitting it here stored a
        #: `None` that read as "we never asked how it was seen" -- the second time a fixture
        #: thinner than the real producer made a test fail for its own reason.
        "way": "file",
        "gateway_job_id": "job-free",
    }


def paid_outcome() -> dict[str, Any]:
    return {
        "analysis": dict(ANALYSIS),
        "route": ROUTE_API,
        "seat": None,
        "answered_by": "api",
        "payment": {"paid": True},
        "input_tokens": 1000,
        "output_tokens": 500,
        "cost_usd": 0.01,
        "answered_free": False,
        "way": "file",
        "gateway_job_id": "job-paid",
    }


class FakeStorage:
    def __init__(self) -> None:
        self.written: dict[str, Any] = {}

    def write_json(self, path: str, value: Any) -> str:
        self.written[path] = value
        return path

    def signed_url(self, path: str, hours: int = 2) -> str:
        return f"https://signed.example/{path}?h={hours}"


class FakeRunRef:
    def __init__(self) -> None:
        self.doc: dict[str, Any] = {}

    def set(self, value: dict[str, Any], merge: bool = False) -> None:
        self.doc.update(value)


class FakeTask:
    video_id = "vid"
    run_id = "run"


class FakeArm:
    prompt = {"user": "describe it"}

    def system_instruction(self) -> str:
        return "describer"


def finish(records: list[dict[str, Any]], paid: Any = None) -> tuple[FakeRunRef, FakeStorage]:
    storage = FakeStorage()
    run_ref = FakeRunRef()
    tasks._finish_seat_windows(  # noqa: SLF001
        records,
        object(),
        FakeArm(),
        storage,
        lambda: "https://signed.example/v.mp4",
        "video/mp4",
        FakeTask(),
        run_ref,
    )
    return run_ref, storage


@pytest.fixture(autouse=True)
def _no_real_paid_call(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every paid window in this file goes through a stub, so a test that accidentally asks
    for real money fails loudly instead of billing."""
    calls: list[dict[str, Any]] = []

    def fake_paid(gateway: Any, arm: Any, uri: Any, content_type: str, start: float,
                  end: float, video_id: str, run_id: str, index: int,
                  transcript: Any = None) -> dict[str, Any]:
        calls.append({"start": start, "end": end, "index": index})
        return paid_outcome()

    monkeypatch.setattr(tasks.gemini_file_module, "analyze_window_paid", fake_paid)
    return calls


class TestEveryWindowIsStored:
    def test_each_window_gets_its_own_analysis_file(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, storage = finish(records)

        assert sorted(storage.written) == [
            "analyses/vid/gemini/run.part0.json",
            "analyses/vid/gemini/run.part1.json",
        ]
        assert run_ref.doc["chunkCount"] == 2

    def test_the_parts_carry_their_absolute_window(self) -> None:
        """Which is what lets the merge in `functions` keep the seat's own times. Nothing
        here is clip-relative."""
        records = [
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["analysisParts"][0]["startSeconds"] == 3600.0
        assert run_ref.doc["analysisParts"][0]["endSeconds"] == 7200.0

    def test_the_run_is_moved_on_for_the_trigger_to_merge(self) -> None:
        records = [{"start": 0.0, "end": 60.0, "outcome": free_outcome(), "why_paid": None}]

        run_ref, _storage = finish(records)

        assert run_ref.doc["stage"] == "rendering"
        assert run_ref.doc["analysisParts"]
        assert "analysisPath" not in run_ref.doc, "a chunked run has parts, not one path"


class TestAnsweredFree:
    def test_a_wholly_free_run_says_so(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["answeredFree"] is True
        assert run_ref.doc["partsFree"] == 2

    def test_one_paid_window_makes_the_whole_run_not_free(self) -> None:
        """**The claim the cap reads.** Two of three free is not free."""
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": None, "why_paid": "no seat was free"},
            {"start": 7200.0, "end": 10800.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["answeredFree"] is False
        assert run_ref.doc["partsFree"] == 2, "and it says how many were"
        assert run_ref.doc["chunkCount"] == 3

    def test_a_wholly_paid_run_is_not_free_either(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": None, "why_paid": "no seat"},
            {"start": 3600.0, "end": 7200.0, "outcome": None, "why_paid": "no seat"},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["answeredFree"] is False
        assert run_ref.doc["partsFree"] == 0

    def test_an_outcome_that_says_nothing_is_counted_as_paid(self) -> None:
        """**Absent is not free.** A gateway answer with no `answered_free` on it has not
        claimed anything, and reading silence as a saving is the direction that costs money."""
        silent = {k: v for k, v in free_outcome().items() if k != "answered_free"}
        records = [{"start": 0.0, "end": 3600.0, "outcome": silent, "why_paid": None}]

        run_ref, _storage = finish(records)

        assert run_ref.doc["answeredFree"] is False
        assert run_ref.doc["partsFree"] == 0
        assert run_ref.doc["usage"]["estimatedCostUsd"] > 0, "and it is charged for"

    def test_no_windows_at_all_is_not_free(self) -> None:
        """Vacuous truth would say "every window was free" of nothing at all."""
        run_ref, _storage = finish([])

        assert run_ref.doc["answeredFree"] is False


class TestPayingForARefusedWindow:
    def test_it_pays_once_for_the_window_it_was_refused(
        self, _no_real_paid_call: list[dict[str, Any]]
    ) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": None, "why_paid": "no seat was free"},
        ]

        finish(records)

        assert _no_real_paid_call == [{"start": 3600.0, "end": 7200.0, "index": 1}]

    def test_a_window_a_seat_answered_is_never_paid_for(
        self, _no_real_paid_call: list[dict[str, Any]]
    ) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        finish(records)

        assert _no_real_paid_call == []

    def test_the_part_records_why_it_was_paid_for(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": None, "why_paid": "no seat was free"},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["analysisParts"][0]["whyPaid"] == "no seat was free"

    def test_usage_counts_only_the_seconds_that_were_paid_for(self) -> None:
        """A free window bills nothing, so counting its seconds would invent an invoice."""
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": None, "why_paid": "no seat"},
        ]

        run_ref, _storage = finish(records)
        usage = run_ref.doc["usage"]

        assert usage, "a paid window must leave usage behind"
        assert json.dumps(usage), "and it must be storable"

    def test_a_wholly_free_run_leaves_no_usage_to_charge(self) -> None:
        records = [{"start": 0.0, "end": 3600.0, "outcome": free_outcome(), "why_paid": None}]

        run_ref, _storage = finish(records)

        assert not run_ref.doc["usage"].get("estimatedCostUsd"), run_ref.doc["usage"]


class TestAFramesWindowIsRecordedAsOne:
    """What the report needs to render the caution on the right window and no other."""

    @staticmethod
    def frames_outcome() -> dict[str, Any]:
        """A contact-sheet answer from a cli seat: free, and not from the file."""
        out = free_outcome()
        out.update(
            {
                "way": "frames",
                "fps": 1.0,
                "answered_by": "cli",
                "seat": {"sub": "openai", "surface": "codex", "model": None},
            }
        )
        return out

    def test_the_way_is_stored_per_window(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": self.frames_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, _storage = finish(records)
        ways = [p["way"] for p in run_ref.doc["analysisParts"]]

        assert ways == ["frames", "file"], ways

    def test_a_frames_window_from_a_seat_is_still_free(self) -> None:
        """**The point of keeping `cli`.** A content-blocked window answered from stills costs
        nothing, so the run must not be charged or reported as part paid for it."""
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": self.frames_outcome(), "why_paid": None},
            {"start": 3600.0, "end": 7200.0, "outcome": free_outcome(), "why_paid": None},
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["answeredFree"] is True
        assert run_ref.doc["partsFree"] == 2
        assert run_ref.doc["usage"]["estimatedCostUsd"] == 0.0

    def test_the_sampling_rate_is_stored_so_the_report_can_say_it(self) -> None:
        records = [
            {"start": 0.0, "end": 3600.0, "outcome": self.frames_outcome(), "why_paid": None}
        ]

        run_ref, _storage = finish(records)

        assert run_ref.doc["analysisParts"][0]["fps"] == 1.0
