"""Where the line between a still image and a video sits, and why it is drawn twice.

The first version of this measure had one number — frame-to-frame difference — and put five
conference talks below a podcast that is genuinely one JPEG. Looking at the frames said why:
a slide deck with a webcam inset does not move at any instant and is a completely different
picture a minute later. One number cannot tell that from a cover image, and the difference
matters: sending one frame of a still podcast loses nothing, and sending one frame of a talk
throws away the deck.
"""

from __future__ import annotations

import pytest

from vid2lang_worker.motion import (
    FRAME_BYTES,
    STILL_DRIFT,
    STILL_MOTION_P90,
    WINDOW_SECONDS,
    Motion,
    MotionError,
    classify,
    difference,
    percentile,
    split_frames,
    window_starts,
)


def measured(motion_p90: float, drift: float) -> Motion:
    return Motion(
        motion=motion_p90 / 2,
        motion_p90=motion_p90,
        drift=drift,
        drift_max=drift,
        samples=48,
        windows=12,
        duration_seconds=1800.0,
    )


class TestDifference:
    def test_identical_frames_are_zero(self) -> None:
        frame = bytes([120]) * 16
        assert difference(frame, frame) == 0.0

    def test_it_is_the_mean_absolute_grey_level(self) -> None:
        assert difference(bytes([0, 0, 0, 0]), bytes([10, 10, 10, 10])) == 10.0
        assert difference(bytes([0, 0]), bytes([0, 20])) == 10.0

    def test_direction_does_not_matter(self) -> None:
        a, b = bytes([10, 200]), bytes([200, 10])
        assert difference(a, b) == difference(b, a)

    def test_mismatched_frames_are_an_error_not_a_number(self) -> None:
        # Silently comparing a truncated frame would produce a plausible small number, which
        # is the direction of calling something static.
        with pytest.raises(MotionError):
            difference(bytes([1, 2, 3]), bytes([1, 2]))


class TestSplitFrames:
    def test_whole_frames_only(self) -> None:
        assert len(split_frames(bytes(FRAME_BYTES * 3))) == 3

    def test_a_truncated_tail_is_discarded(self) -> None:
        # ffmpeg killed mid-frame would otherwise hand back a short frame to difference
        # against a full one.
        assert len(split_frames(bytes(FRAME_BYTES * 2 + 17))) == 2

    def test_nothing_in_nothing_out(self) -> None:
        assert split_frames(b"") == []


class TestWindowStarts:
    def test_windows_are_spread_across_the_video(self) -> None:
        starts = window_starts(1200.0, 12)
        assert len(starts) == 12
        assert starts == sorted(starts)

    def test_neither_end_is_sampled(self) -> None:
        # The first and last seconds of a talk are a title card and an end card, which are
        # still images in videos that are not.
        starts = window_starts(1200.0, 12)
        assert starts[0] > 0
        assert starts[-1] + WINDOW_SECONDS < 1200.0

    def test_a_short_video_gets_fewer_windows_rather_than_overlapping_ones(self) -> None:
        # Overlapping windows measure the same frames twice and report it as agreement.
        starts = window_starts(20.0, 12)
        assert len(starts) < 12
        assert all(b - a >= WINDOW_SECONDS for a, b in zip(starts, starts[1:], strict=False))

    def test_a_video_shorter_than_one_window_still_gets_one(self) -> None:
        assert window_starts(2.0, 12) == [0.0]

    def test_a_video_of_no_length_is_an_error(self) -> None:
        with pytest.raises(MotionError):
            window_starts(0.0)


class TestPercentile:
    def test_it_returns_a_value_the_video_produced(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        assert percentile(values, 0.9) in values

    def test_the_ends_are_the_ends(self) -> None:
        values = [5.0, 1.0, 3.0]
        assert percentile(values, 0.0) == 1.0
        assert percentile(values, 1.0) == 5.0

    def test_no_samples_is_an_error(self) -> None:
        with pytest.raises(MotionError):
            percentile([], 0.9)


class TestClassify:
    """The three classes, against the numbers the corpus actually produced."""

    def test_the_one_genuinely_static_video_in_the_corpus(self) -> None:
        # 8iudNYHjQGo: a logo card for 35 minutes. Two frames 20 minutes apart are the same
        # frame; 0.302 is encoder noise.
        assert classify(measured(0.129, 0.302)) == "still"

    def test_the_five_slide_talks_are_not_static(self) -> None:
        # This is the case the first version of the measure got wrong. Frozen at any instant,
        # a different slide a minute later, and the slides are most of the content.
        for motion_p90, drift in [
            (0.210, 7.776),  # 1sJSQe7UVkM
            (0.383, 21.520),  # 3uoUKeoyXNE
            (0.550, 21.658),  # urTHj0KhLvU
            (0.298, 9.885),  # 9DrHEIRJITo
            (0.124, 14.774),  # d-uGjQHs8aU
            (0.057, 4.466),  # okpGffmFs_Q, a screen recording
        ]:
            assert classify(measured(motion_p90, drift)) == "slides", (motion_p90, drift)

    def test_ordinary_video_is_video(self) -> None:
        # The least active real video in the corpus, and the most.
        assert classify(measured(3.146, 3.842)) == "video"
        assert classify(measured(57.849, 56.443)) == "video"

    def test_motion_decides_before_drift_does(self) -> None:
        # A video that moves is video whatever its drift. Low drift with real motion is a
        # locked-off camera on a busy scene, not a still image.
        assert classify(measured(10.0, 0.0)) == "video"

    def test_an_audiobook_with_changing_chapter_captions_is_slides_not_still(self) -> None:
        # FLF8Tww3SGM: one illustration for two and a half hours, with a caption that reads
        # "Chapter 1 - The Boy Who Lived" and later "Chapter 3 - The Letters from 'No One'".
        # Confirmed by looking at two frames. Sending one frame of it would lose the chapter
        # structure, so `slides` is right — and this is the case that moved both cuts.
        assert classify(measured(0.860, 1.441)) == "slides"

    def test_the_thresholds_sit_in_the_measured_gaps(self) -> None:
        # Both cuts are between two populations rather than on top of either. If a future
        # measurement narrows a gap, this fails before the classifier starts guessing.
        #
        # 0.860 is the highest 90th-percentile motion of anything that is not real video;
        # 3.146 is the least active real video in 37 measurements. 0.308 is the highest drift
        # among five videos confirmed still by eye; 1.441 is that audiobook.
        assert 0.860 < STILL_MOTION_P90 < 3.146
        assert 0.308 < STILL_DRIFT < 1.441


class TestTheWorkerTask:
    """What the classify task must guarantee, given that a run is waiting on it."""

    def test_every_path_out_sets_a_terminal_status(self) -> None:
        # The property that matters: Arm A holds at `deferred` while the status is `pending`,
        # so a task that fails without writing leaves a run that never produces a report.
        import inspect

        from vid2lang_worker import tasks

        source = inspect.getsource(tasks.run_classify_motion_task)
        # Every early return is preceded by a finish() call.
        returns = [line.strip() for line in source.splitlines() if line.strip() == "return"]
        finishes = source.count("finish(")
        assert finishes >= len(returns), source
        for status in ('"skipped"', '"failed"', '"ready"'):
            assert status in source, f"{status} is not written anywhere"

    def test_it_refuses_a_task_with_no_video(self) -> None:
        from vid2lang_worker.queue import Task
        from vid2lang_worker.tasks import run_classify_motion_task

        task = Task(
            task_id="t", type="classify_motion", video_id=None, job_id=None, run_id=None,
            payload={}, attempts=0,
        )
        try:
            run_classify_motion_task(task, None, None)  # type: ignore[arg-type]
        except ValueError:
            return
        raise AssertionError("a task with no videoId must not be treated as work")
