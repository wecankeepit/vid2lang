"""Where a relative 0 in a seat's answer lands: measured, not assumed.

`eyes._shots_from` once took the earlier of the clip's real start and the asked start as zero,
on the argument that a seat shown a clip beginning at 68 s counts its span from 68. These tests
are the answers that refuted it, kept as data: a synthetic clip with events at known seconds
and the Chaplin window whose "lost last 1.3 s" was the offset itself. Both answers are the
shape antigravity returned on 2026-12-18 (file way, $0); only the visible text is abbreviated.

If a seat is ever measured counting from the clip, this is the file that changes, and it should
change with that measurement beside it.
"""

from __future__ import annotations

import json

import pytest

from vid2lang_worker import eyes


def shots(*bounds: float, texts: list[str] | None = None) -> str:
    pairs = list(zip(bounds, bounds[1:], strict=False))
    return json.dumps(
        {
            "shots": [
                {"start": a, "end": b, "visible": (texts or [f"shot {i}"])[i % len(texts or [1])]}
                for i, (a, b) in enumerate(pairs)
            ]
        }
    )


def convert(
    text: str, start: float, end: float, clip_start: float | None, way: str | None = "file"
):
    return eyes._shots_from(text, start, end, eyes.Usage(), clip_start, way)  # noqa: SLF001


class TestAKnownEventClip:
    """A grey frame with a green bar shown from 8 s to 14 s of the clip. Asked 4-22 s; the
    gateway cut it from 0 (clip start 0, exact). The seat's own shot boundaries were 0, 4, 10,
    14.76, 18: the bar appears at 4 and goes at 10, relative to the asked start."""

    ANSWER = shots(0, 4, 10, 14.76, 18, texts=["bare", "bar appears", "bar gone", "squares cross"])

    def test_the_bar_appears_at_8_and_goes_at_14(self):
        result = convert(self.ANSWER, 4.0, 22.0, clip_start=0.0)
        starts = [s["start"] for s in result.shots]
        assert starts[1] == pytest.approx(8.0), "the bar's true onset"
        assert result.shots[1]["end"] == pytest.approx(14.0), "the bar's true offset"

    def test_the_clip_start_is_recorded_and_not_used(self):
        result = convert(self.ANSWER, 4.0, 22.0, clip_start=0.0)
        assert result.clip_offset == 0.0


class TestChaplinsLostTail:
    """Chaplin 70-100 s on a clip the gateway began at 68.68. The model's shots ran 0 to 30."""

    BOUNDS = (0, 7.48, 11.2, 15.32, 17.84, 23.2, 25, 29.52, 30)

    def test_the_last_shot_ends_on_the_window_end_not_1_3_seconds_short(self):
        result = convert(shots(*self.BOUNDS), 70.0, 100.0, clip_start=68.68)
        assert result.shots[0]["start"] == 70.0
        assert result.shots[-1]["end"] == 100.0, "98.68 under the earlier-of rule"
        assert result.clipped == 0 and result.dropped_outside == 0

    def test_the_run_is_contiguous_to_the_end(self):
        result = convert(shots(*self.BOUNDS), 70.0, 100.0, clip_start=68.68)
        for a, b in zip(result.shots, result.shots[1:], strict=False):
            assert b["start"] == pytest.approx(a["end"])


class TestEachRoute:
    """Per route, so the table is a thing a reader can check against the evidence in
    `answer_origin`'s docstring."""

    @pytest.mark.parametrize("way", ["file", "frames", None])
    @pytest.mark.parametrize("clip_start", [None, 0.0, 68.68, 75.0])
    def test_zero_is_the_asked_start(self, way, clip_start):
        assert eyes.answer_origin(70.0, way) == 70.0
        result = convert(shots(0, 10), 70.0, 100.0, clip_start, way)
        assert result.shots[0]["start"] == 70.0 and result.shots[0]["end"] == 80.0
