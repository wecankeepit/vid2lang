"""The router: what it refuses before any backend sees it, and its small shared rules."""

from __future__ import annotations

from typing import Any

import pytest

from vid2lang_worker import router as r


class Backend:
    name = "openrouter"

    def __init__(self) -> None:
        self.asks: list[r.Ask] = []

    def ask(self, ask: r.Ask) -> r.Answer:
        self.asks.append(ask)
        return r.Answer(status=r.STATUS_DONE, finished=True, answer="hello", handle="h1")

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return answer

    def measure(self, ask: r.Ask) -> r.Estimate:
        return r.Estimate(budget_usd=0.1, estimated_cost_usd=0.1)


def ask_for(**need: Any) -> r.Ask:
    return r.Ask(prompt="p", need=r.Need(**need), spend=r.Spend(allow_paid=True), request_id="x")


class TestWhatTheRouterRefusesBeforeTheBackendSeesIt:
    @pytest.mark.parametrize(
        "need",
        [
            {"crowd": r.CROWD_SYNTHESIZE},
            {"level": "genius"},
            {"modality_out": "song"},
            {"modalities_in": ("smell",)},
        ],
    )
    def test_an_ask_it_cannot_map(self, need: dict[str, Any]) -> None:
        backend = Backend()
        with pytest.raises(r.RouterError):
            r.Router(backend).ask(ask_for(**need))
        with pytest.raises(r.RouterError):
            r.Router(backend).measure(ask_for(**need))
        assert backend.asks == []

    def test_there_is_no_judge(self) -> None:
        assert "judge" not in r.CROWDS


class TestAnAsk:
    def test_the_backend_is_asked_once_and_the_answer_names_it(self) -> None:
        backend = Backend()
        router = r.Router(backend)
        answer = router.ask(ask_for())
        assert len(backend.asks) == 1 and answer.backend == "openrouter"
        assert router.read(answer).answer == "hello"
        assert router.measure(ask_for()).budget_usd == 0.1


class TestRequestIds:
    def test_the_parts_are_joined_and_made_safe(self) -> None:
        assert r.request_id("tr", "en", 0, "a b/c") == "tr:en:0:a-b-c"

    def test_it_is_cut_at_128(self) -> None:
        assert len(r.request_id("x" * 500)) == 128


class TestHeld:
    def test_a_ceiling_that_moves_is_held_and_nothing_else_is(self) -> None:
        assert r.Answer(reason="over_cap").held and r.Answer(reason="month_cap").held
        assert not r.Answer(reason="bad_file").held and not r.Answer().held


class TestTranscriptLines:
    SEGMENTS = {
        "segments": [
            {"start_seconds": 0, "end_seconds": 4, "text": "one"},
            {"start_seconds": 4, "end_seconds": 8, "text": "two"},
            {"start_seconds": 20, "text": "three"},
            {"start_seconds": 21, "end_seconds": 22, "text": "  "},
        ]
    }

    def test_times_stay_in_the_original_video(self) -> None:
        assert r.transcript_lines(self.SEGMENTS, 5, 10) == [{"start": 4.0, "end": 8.0,
                                                            "text": "two"}]

    def test_a_line_straddling_the_edge_is_kept_and_one_with_no_end_is_a_point(self) -> None:
        got = r.transcript_lines(self.SEGMENTS, 3, 30)
        assert [line["text"] for line in got] == ["one", "two", "three"]
        assert got[-1]["end"] == 20.0

    def test_no_transcript_is_no_lines(self) -> None:
        assert r.transcript_lines(None) == [] and r.transcript_lines({}) == []

    def test_it_is_trimmed_from_the_end_to_fit(self) -> None:
        got = r.transcript_lines(self.SEGMENTS, max_bytes=50)
        assert [line["text"] for line in got] == ["one"]
