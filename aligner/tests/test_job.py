"""The job's contract: one bad part must not lose the others, and times must be trustworthy."""

from __future__ import annotations

from dataclasses import dataclass

from aligner.engine import Alignment
from aligner.job import align_part, run
from aligner.words import Unit


@dataclass
class FakeEngine:
    """Stands in for the acoustic model, which is the only seam a test cannot cross."""

    score: float = -0.5
    raises: bool = False
    script: str | None = "Latn"

    def align(self, audio_uri: str, text: str, language: str, offset_seconds: float = 0.0):
        if self.raises:
            raise RuntimeError("ffmpeg wrote no audio")
        words = text.split()
        return Alignment(
            units=[
                Unit(w, offset_seconds + i, offset_seconds + i + 1, self.score)
                for i, w in enumerate(words)
            ],
            script=self.script,
        )


PART = {"id": "p1", "audioUri": "gs://b/a.m4a", "text": "one two three", "offsetSeconds": 70.0}


def test_a_good_part_is_timed() -> None:
    result = align_part(PART, FakeEngine())
    assert result.timed is True and result.accepted is True
    assert result.why is None and result.error is None
    assert result.units[0]["start"] == 70.0, "absolute, not part-relative"


def test_a_failing_part_becomes_untimed_rather_than_raising() -> None:
    """A video's parts are independent. An exception here would lose the alignments of every

    other part in the execution, which is a far worse outcome than one untimed part.
    """
    result = align_part(PART, FakeEngine(raises=True))
    assert result.timed is False
    assert result.error is not None and "ffmpeg" in result.error
    assert result.units == []


def test_a_paraphrase_returns_times_and_is_still_not_timed() -> None:
    """The reason `timed` is not "times exist".

    A paraphrase aligns to *something* -- it produces times for every word. Shipping those as
    captions is exactly what the check exists to prevent, so `timed` means "trustworthy", and a
    low score makes it false even though `units` is full.
    """
    result = align_part(PART, FakeEngine(score=-9.0))
    assert result.units, "the premise: it did produce times"
    assert result.timed is False
    assert result.accepted is False
    assert result.why is not None and "below" in result.why


def test_one_bad_part_does_not_cost_the_others() -> None:
    manifest = {
        "videoId": "v1",
        "parts": [PART, {**PART, "id": "p2", "text": ""}, {**PART, "id": "p3"}],
    }
    outcome = run(manifest, FakeEngine())
    assert outcome["totalParts"] == 3
    assert outcome["timedParts"] == 2, "the empty part fails; the other two survive"
    assert [p["part_id"] for p in outcome["parts"]] == ["p1", "p2", "p3"]


def test_an_empty_part_is_not_timed() -> None:
    """No words means nothing was aligned. `judge` refuses it rather than passing vacuously."""
    result = align_part({**PART, "text": ""}, FakeEngine())
    assert result.timed is False


def test_a_character_script_part_is_judged_on_its_own_floor() -> None:
    """A Chinese part scoring -2.5 is honest, not a paraphrase. Under the Latin floor it would

    be refused for being Chinese.
    """
    chinese = align_part({**PART, "text": "a b c"}, FakeEngine(score=-2.5, script="Hans"))
    latin = align_part({**PART, "text": "a b c"}, FakeEngine(score=-2.5, script="Latn"))
    assert chinese.timed is True
    assert latin.timed is False, "the premise: the same score fails under the Latin floor"


def test_the_manifest_reports_how_many_parts_were_timed() -> None:
    """The figure a caption consumer needs: not "did it run" but "how much of it can be used"."""
    outcome = run({"videoId": "v", "parts": [PART, PART]}, FakeEngine(score=-9.0))
    assert outcome["timedParts"] == 0
    assert outcome["totalParts"] == 2


# === the peak memory the kernel saw, not the one Monitoring sampled =========================


def test_peak_memory_is_reported_in_gibibytes() -> None:
    """A plausible figure for this very process, which has certainly used more than a megabyte

    and less than a terabyte. The unit is the whole point: `ru_maxrss` is kibibytes on Linux and
    bytes on macOS, and getting it wrong by 1024 would make a container at its limit look idle.
    """
    from aligner.job import log_peak_memory

    peak = log_peak_memory()
    assert peak is not None
    assert 0.001 < peak < 10.0, f"{peak} GiB is not a believable figure here"


def test_the_run_result_carries_the_peak() -> None:
    """**Behaviourally, through `run`, not by reading the source.** The trap that already caught

    me today was a function with six passing tests and a call site nobody checked; an
    `assert "log_peak_memory()" in source` would have passed just as happily under
    `if False:`. Putting the figure in the result means the only way this test goes green is if
    the call actually happens on the path a real execution takes -- and it also means "did this
    part fit" is answerable from the run's own artifact rather than from its logs.
    """
    from aligner.job import run

    outcome = run({"videoId": "v", "parts": []}, object())

    assert "peakMemoryGib" in outcome
    assert outcome["peakMemoryGib"] is not None
    #: The ceiling has to be tight enough to catch a unit error. `ru_maxrss` is kibibytes
    #: on Linux and bytes on macOS, and a first version of this bounded the figure below
    #: 1000 GiB -- which a 1024x mistake sails straight through, since a ~120 MB test
    #: process then reads as 114 "GiB". A mutation dividing by the wrong power survived
    #: that bound. No process here, test or container, legitimately exceeds 10 GiB.
    assert 0.001 < outcome["peakMemoryGib"] < 10.0
