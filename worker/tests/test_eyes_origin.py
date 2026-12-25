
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


def convert(text: str, start: float, end: float):
    return eyes._shots_from(text, start, end, eyes.Usage())  # noqa: SLF001


class TestAKnownEventClip:
    """A grey frame with a green bar shown from 8 s to 14 s of the clip. Asked 4-22 s; the gateway
    cut it from 0 (clip start 0, exact).
    """

    ANSWER = shots(0, 4, 10, 14.76, 18, texts=["bare", "bar appears", "bar gone", "squares cross"])

    def test_the_bar_appears_at_8_and_goes_at_14(self):
        result = convert(self.ANSWER, 4.0, 22.0)
        starts = [s["start"] for s in result.shots]
        assert starts[1] == pytest.approx(8.0), "the bar's true onset"
        assert result.shots[1]["end"] == pytest.approx(14.0), "the bar's true offset"


class TestChaplinsLostTail:
    """Chaplin 70-100 s on a clip the gateway began at 68.68. The model's shots ran 0 to 30."""

    BOUNDS = (0, 7.48, 11.2, 15.32, 17.84, 23.2, 25, 29.52, 30)

    def test_the_last_shot_ends_on_the_window_end_not_1_3_seconds_short(self):
        result = convert(shots(*self.BOUNDS), 70.0, 100.0)
        assert result.shots[0]["start"] == 70.0
        assert result.shots[-1]["end"] == 100.0, "98.68 under the earlier-of rule"
        assert result.clipped == 0 and result.dropped_outside == 0

    def test_the_run_is_contiguous_to_the_end(self):
        result = convert(shots(*self.BOUNDS), 70.0, 100.0)
        for a, b in zip(result.shots, result.shots[1:], strict=False):
            assert b["start"] == pytest.approx(a["end"])
