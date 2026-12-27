"""OpenRouter pieces are shown a little of the video past each inner boundary, then trimmed.

A cut half a second before the end of a piece was missed by the piece it ended, and the next
piece began after it (live check 2026-12-19, Chaplin 70-100 s, the cut at 99.52 s). Both
OpenRouter routes (the cut file and the link) now ask for `OVERLAP_SECONDS` more on each side of
an inner boundary and keep only the span they own (`eyes_v1.trim_to_span`). Seat and owner pieces
are cut exactly as they always were.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import test_eyes_range
from test_eyes_link import LinkBackend, paid_request, rig
from test_eyes_range import (  # noqa: F401 - plumbing is the autouse fixture the fake needs
    FakeDb,
    plumbing,
    range_answer,
)

from vid2lang_worker import eyes_range as er
from vid2lang_worker import eyes_v1
from vid2lang_worker import router as r

source = test_eyes_range.source  # the real 40 s clip, a keyframe every 2 s


def answer_of(shots: list[tuple[float, float]], events: list[float], *, shift: float = 0.0) -> str:
    """A model answer with these shots (relative to the clip unless `shift` makes them absolute)."""
    base = json.loads(range_answer(10.0))
    shot = base["shots"][0]
    base["shots"] = [{**shot, "start": a + shift, "end": b + shift, "visible": f"s{i}"}
                     for i, (a, b) in enumerate(shots)]
    base["events"] = [
        {**base["events"][0], "id": f"e{n}", "shot": next(
            i for i, (a, b) in enumerate(shots) if a <= t <= b), "what": f"at {t}",
         "start": t + shift}
        for n, t in enumerate(events, 1)
    ]
    return json.dumps(base)


def parsed(text: str, start: float, end: float, *, base: float = 0.0) -> eyes_v1.RangeAnswer:
    return eyes_v1.parse_range_answer(text, start, end, clip_start=base, offset_exact=False)


class TestTheTrim:
    def test_it_keeps_what_the_window_owns_and_cuts_the_shots_at_its_edges(self) -> None:
        got = eyes_v1.trim_to_span(
            parsed(answer_of([(0, 3), (3, 20), (20, 31.5)], [1.0, 10.0, 25.0]), 0, 31.5),
            2.0, 30.0)
        assert [(s["start"], s["end"]) for s in got.shots] == [(2.0, 3.0), (3.0, 20.0),
                                                              (20.0, 30.0)]
        assert [e["start"] for e in got.events] == [10.0, 25.0], "1.0 is another window's"

    def test_events_follow_their_shots_when_a_shot_before_them_is_dropped(self) -> None:
        got = eyes_v1.trim_to_span(
            parsed(answer_of([(0, 1), (1, 12), (12, 20)], [5.0, 15.0]), 0, 20), 2.0, 20.0)
        assert [s["start"] for s in got.shots] == [2.0, 12.0]
        assert [(e["shot"], e["start"]) for e in got.events] == [(0, 5.0), (1, 15.0)]

    def test_a_point_on_the_end_belongs_to_the_next_window_unless_this_is_the_last(self) -> None:
        text = answer_of([(0, 10), (10, 20)], [10.0])
        assert eyes_v1.trim_to_span(parsed(text, 0, 20), 0, 10.0).events == []
        assert len(eyes_v1.trim_to_span(parsed(text, 0, 20), 0, 10.0, closed_end=True).events) == 1

    def test_the_cut_a_window_would_lose_is_in_the_one_that_sees_it_mid_clip(self) -> None:
        """99.52 of a 70-100 s ask: the window ending at 100 now sees it 2 s from its end."""
        a = eyes_v1.trim_to_span(
            parsed(answer_of([(0, 29.5), (29.5, 31.5)], []), 0, 31.5), 0.0, 30.0)
        assert [s["end"] for s in a.shots] == [29.5, 30.0], "the boundary survives the trim"

    def test_coverage_is_worked_out_again_for_the_span(self) -> None:
        got = eyes_v1.trim_to_span(parsed(answer_of([(0, 10), (10, 20)], []), 0, 31.5), 0, 30)
        assert got.coverage["complete"] is False
        assert got.coverage["gaps"] == [{"start": 20.0, "end": 30.0}]
        assert [w["code"] for w in got.warnings].count("tail_uncovered") == 1
        whole = eyes_v1.trim_to_span(parsed(answer_of([(0, 10), (10, 31.5)], []), 0, 31.5), 0, 30)
        assert whole.coverage["complete"] is True
        assert not [w for w in whole.warnings if w["code"] == "tail_uncovered"]

    def test_a_mover_first_seen_in_the_context_is_first_seen_at_the_edge(self) -> None:
        text = json.loads(answer_of([(0, 31.5)], []))
        text["movers"][0]["first_seen"] = 31.0
        got = eyes_v1.trim_to_span(parsed(json.dumps(text), 0, 31.5), 0, 30)
        assert got.movers[0]["firstSeen"] == 30.0

    def test_trimming_is_not_a_drop(self) -> None:
        full = parsed(answer_of([(0, 3), (3, 31.5)], [1.0, 20.0]), 0, 31.5)
        got = eyes_v1.trim_to_span(full, 2.0, 30.0)
        assert got.coverage["droppedEntries"] == full.coverage["droppedEntries"]

    def test_an_answer_with_nothing_in_its_own_span_is_refused(self) -> None:
        with pytest.raises(eyes_v1.EyesError):
            eyes_v1.trim_to_span(parsed(answer_of([(0, 3)], []), 0, 3), 5.0, 10.0)


class TestTheContext:
    @pytest.mark.parametrize(
        ("unit", "request_span", "context"),
        [
            ((0.0, 30.0), (0.0, 75.0), (0.0, 1.5)),
            ((30.0, 60.0), (0.0, 75.0), (1.5, 1.5)),
            ((60.0, 75.0), (0.0, 75.0), (1.5, 0.0)),
            ((0.0, 30.0), (0.0, 30.0), (0.0, 0.0)),
            ((10.5, 40.0), (10.0, 40.0), (0.5, 0.0)),
            ((30.0, 31.0), (0.0, 32.0), (1.5, 1.0)),
        ],
    )
    def test_some_at_an_inner_boundary_none_at_the_requests_own_edges_nor_past_them(
        self,
        unit: tuple[float, float],
        request_span: tuple[float, float],
        context: tuple[float, float],
    ) -> None:
        assert er.context_for(er.Unit(*unit), *request_span) == context


class Pieces(LinkBackend):
    """OpenRouter for a cut file: priced by the clip, answered over the clip's own length."""

    def __init__(self, answers: list[str] | None = None) -> None:
        super().__init__(answers)
        self.script = list(answers or [])

    @property
    def ranges(self) -> list[r.Ask]:
        """The picture asks, without the sound ask the paid route follows each with."""
        return [a for a in self.asks if "were not given the audio" not in a.prompt]

    def measure(self, ask: r.Ask) -> r.Estimate:
        return r.Estimate(budget_usd=0.5, estimated_cost_usd=0.5, model="google/gemini-3.5-flash")

    def ask(self, ask: r.Ask) -> r.Answer:
        assert ask.media is not None
        self.asks.append(ask)
        length = (ask.media.end_s or 0.0) - (ask.media.start_s or 0.0)
        sound = "were not given the audio" in ask.prompt
        scripted = self.script.pop(0) if self.script and not sound else None
        got = r.Answer(
            status=r.STATUS_DONE, finished=True, answer=scripted or range_answer(length),
            answered_by=r.AnsweredBy(tier=r.TIER_PAID, surface="openrouter", channel="api",
                                     model="google/gemini-3.5-flash"),
            model="google/gemini-3.5-flash", cost_usd=0.2, cost_complete=True, ledgered=True,
            way="file", free=False,
        )
        return got


class TestTheCutFileRoute:
    def run(self, source: Path, *, seats: bool, **req: Any) -> tuple[Any, Pieces]:
        backend = Pieces()
        h = rig(backend, FakeDb(paid_request(start=0.0, end=40.0, **req)),
                fetch=lambda _p, _w: source, seats=seats)
        h.seats_on = seats
        h.run()
        assert h.db.doc["status"] == "done", h.db.doc.get("failure")
        return h, backend

    def test_a_seatless_worker_shows_each_piece_some_of_its_neighbours(self, source: Path) -> None:
        h, backend = self.run(source, seats=False, durationSeconds=40.0)
        first, second = (ask.media.end_s for ask in backend.ranges)  # type: ignore[union-attr]
        assert 31.0 <= first <= 33.5, "30 s and its 1.5 s of context after"
        assert 11.5 <= second <= 13.5, "10 s and 1.5 s of context before, from the keyframe"

    def test_the_windows_it_stores_are_the_pieces_not_the_context(self, source: Path) -> None:
        h, _ = self.run(source, seats=False, durationSeconds=40.0)
        assert [(w["start"], w["end"]) for w in h.db.doc["windows"]] == [(0.0, 30.0), (30.0, 40.0)]

    def test_a_point_on_the_requests_last_second_is_kept(self, source: Path) -> None:
        backend = Pieces([range_answer(31.7), answer_of([(0, 6), (6, 12.0)], [12.0])])
        h = rig(backend, FakeDb(paid_request(start=0.0, end=40.0, durationSeconds=40.0)),
                fetch=lambda _p, _w: source, seats=False)
        h.seats_on = False
        h.run()
        assert h.db.doc["status"] == "done", h.db.doc.get("failure")
        assert h.db.doc["result"]["events"][-1]["start"] == 40.0

    def test_the_result_is_contiguous_with_no_shot_in_two_pieces(self, source: Path) -> None:
        h, _ = self.run(source, seats=False, durationSeconds=40.0)
        shots = h.db.doc["result"]["shots"]
        assert shots[0]["start"] == 0.0 and shots[-1]["end"] == 40.0
        for before, after in zip(shots, shots[1:], strict=False):
            assert after["start"] >= before["end"] - 0.15, (before, after)
        events = h.db.doc["result"]["events"]
        starts = [e["start"] for e in events]
        assert starts == sorted(starts) and len(set(starts)) == len(starts)

    def test_a_worker_with_seats_cuts_exactly_what_it_always_did(self, source: Path) -> None:
        """One seat-sized unit: the whole 40 s asked once, not chunked into paid-sized pieces."""
        _, backend = self.run(source, seats=True, durationSeconds=40.0)
        [only] = backend.ranges
        assert only.media is not None and only.media.end_s >= 40.0 and not only.media.start_s


def absolute_answer(start: float, cut: float, end: float, event: float) -> str:
    return answer_of([(start, cut), (cut, end)], [event], shift=0.0)


class TestTheLinkRoute:
    def run(self, answers: list[str], **req: Any) -> tuple[Any, LinkBackend]:
        backend = LinkBackend(answers)
        h = rig(backend, FakeDb(paid_request(start=0.0, end=60.0, durationSeconds=120.0, **req)))
        h.run()
        assert h.db.doc["status"] == "done", h.db.doc.get("failure")
        return h, backend

    ANSWERS = [  # the model answers in the video's own seconds, over what it was shown
        answer_of([(0, 15), (15, 31.5)], [10.0, 20.0, 30.7]),
        answer_of([(28.5, 45), (45, 60)], [29.2, 31.0, 50.0]),
    ]

    def test_each_piece_is_shown_context_at_the_inner_boundary_only(self) -> None:
        _, backend = self.run(list(self.ANSWERS))
        assert [(a.media.start_s, a.media.end_s) for a in backend.asks] == [  # type: ignore[union-attr]
            (0.0, 31.5), (28.5, 60.0)]
        assert "seconds 28.5 to 60" in backend.asks[1].prompt

    def test_the_answers_are_trimmed_to_the_pieces_so_nothing_is_counted_twice(self) -> None:
        h, _ = self.run(list(self.ANSWERS))
        result = h.db.doc["result"]
        assert [(s["start"], s["end"]) for s in result["shots"]] == [
            (0.0, 15.0), (15.0, 30.0), (30.0, 45.0), (45.0, 60.0)]
        assert [e["start"] for e in result["events"]] == [10.0, 20.0, 31.0, 50.0]

    def test_the_windows_stay_the_pieces(self) -> None:
        h, _ = self.run(list(self.ANSWERS))
        assert [(w["start"], w["end"]) for w in h.db.doc["windows"]] == [(0.0, 30.0), (30.0, 60.0)]

    def test_a_point_on_a_boundary_is_one_windows_and_one_on_the_requests_end_is_kept(self) -> None:
        h, _ = self.run([
            answer_of([(0, 15), (15, 31.5)], [30.0]),
            answer_of([(28.5, 45), (45, 60)], [30.0, 60.0]),
        ])
        assert [e["start"] for e in h.db.doc["result"]["events"]] == [30.0, 60.0]

    def test_the_context_never_runs_past_the_end_of_the_video(self) -> None:
        backend = LinkBackend([answer_of([(0, 15), (15, 31.5)], []),
                               answer_of([(28.5, 45), (45, 60.0)], [])])
        h = rig(backend, FakeDb(paid_request(start=0.0, end=60.0, durationSeconds=60.0)))
        h.run()
        assert backend.asks[1].media.end_s == 60.0  # type: ignore[union-attr]

    def test_a_single_piece_has_no_boundary_so_no_context(self) -> None:
        backend = LinkBackend([range_answer(20.0)])
        h = rig(backend, FakeDb(paid_request()))
        h.run()
        media = backend.asks[0].media
        assert media is not None and (media.start_s, media.end_s) == (5.0, 25.0)
