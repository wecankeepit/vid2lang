"""The worker's half of the fence that stops a long download being paid for twice.

A seat route for a three-hour video downloads the file before it asks anything, and the
download alone can run for many minutes. Two mechanisms, in two languages, keep that from
turning into a second paid analysis:

- **Here**: the heartbeat covers the whole handler, so a task that is still downloading does
  not look abandoned and is not released and re-claimed.
- **In `functions`**: a run whose task is in flight is deferred with no time limit at all, so
  the 19-minute grace never applies to it. `functions/test/workerRoute.test.ts` asserts that
  half, and says so.

Neither half is any use alone: a heartbeat that stops during the download would let the task be
re-claimed, and a grace that overtook an in-flight task would pay Gemini while the worker was
still working. Each test names the other so a change to one is a change someone has to make
twice, deliberately.

`test_release_stale.py` already proves the sweeper keys on the heartbeat rather than on when
the task was claimed. What is left, and what this file adds, is that **nothing inside the
handler runs outside the heartbeat** -- a heartbeat wrapped around only the ask would satisfy
that file and still lose every long download.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from vid2lang_worker.daemon import HANDLERS, Daemon
from vid2lang_worker.queue import STALE_AFTER, Heartbeat, Task


@dataclass
class RecordingQueue:
    """A queue that records when the heartbeat was touched, and when work ran."""

    beats: list[float] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    db: Any = None

    def heartbeat(self, task: Task) -> None:
        self.beats.append(time.monotonic())

    def start(self, task: Task) -> None:
        self.started.append(task.task_id)

    def complete(self, task: Task) -> None:
        self.completed.append(task.task_id)

    def fail(self, task: Task, message: str) -> None:
        pass


def a_task() -> Task:
    return Task(
        task_id="t1",
        type="gemini_file_analyze",
        video_id="v1",
        job_id=None,
        run_id="r1",
        payload={},
        attempts=0,
    )


class TestTheHeartbeatCoversTheWholeHandler:
    def test_it_beats_while_work_is_still_running(self) -> None:
        """Not only after. The beats have to land *during* the handler, because that is when
        `release_stale` would otherwise come for the task."""
        queue = RecordingQueue()
        inside: list[int] = []

        with Heartbeat(queue, a_task(), 0.01):  # type: ignore[arg-type]
            time.sleep(0.08)
            inside.append(len(queue.beats))

        assert inside[0] >= 2, f"no beat landed during the work: {queue.beats}"

    def test_a_handler_longer_than_the_stale_window_keeps_beating(self) -> None:
        """The property that matters, proved for every duration rather than by waiting ten
        minutes: the beats keep coming for as long as the work runs, so the elapsed time never
        reaches `STALE_AFTER` without one.

        Scaled down -- a 0.01 s interval against a 0.1 s "window" stands in for 30 s against
        ten minutes -- because the thing under test is the loop, not the clock.
        """
        queue = RecordingQueue()
        window = 0.1
        interval = 0.01

        with Heartbeat(queue, a_task(), interval):  # type: ignore[arg-type]
            time.sleep(window * 2)

        gaps = [b - a for a, b in zip(queue.beats, queue.beats[1:], strict=False)]

        assert queue.beats, "nothing beat at all"
        assert max(gaps, default=0.0) < window, f"a gap longer than the window: {gaps}"
        assert STALE_AFTER.total_seconds() > interval, "the real interval must be the shorter"

    def test_it_stops_once_the_work_is_done(self) -> None:
        """So a finished task does not look alive forever."""
        queue = RecordingQueue()

        with Heartbeat(queue, a_task(), 0.01):  # type: ignore[arg-type]
            time.sleep(0.05)
        settled = len(queue.beats)
        time.sleep(0.05)

        assert len(queue.beats) == settled, "it kept beating after the work finished"

    def test_beating_resumes_after_a_failed_beat(self) -> None:
        """**A blip must not end the beating**, which is the thing that would actually cost
        money: one failed write, no more beats, and a task still downloading goes stale, is
        re-claimed, and the run it belongs to gets paid for on the other side.

        Asserting only that the *work* finished proved nothing -- the beat runs on a daemon
        thread, so an exception there kills that thread and leaves the handler running either
        way. A version that caught only `ValueError` passed such a test. This one requires a
        beat to land *after* the failure.
        """
        queue = RecordingQueue()
        calls: list[int] = []
        real = queue.heartbeat

        def flaky(task: Task) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("firestore down")
            real(task)

        queue.heartbeat = flaky  # type: ignore[method-assign]
        done: list[bool] = []

        with Heartbeat(queue, a_task(), 0.01):  # type: ignore[arg-type]
            #: The handler keeps running; the beat has to catch up with it. The sleep covers
            #: the one-second back-off the beat takes after a failure.
            time.sleep(1.4)
            done.append(True)

        assert done == [True], "the work itself must never be taken down by a beat"
        assert len(calls) >= 2, "it gave up after the first failure"
        assert queue.beats, "no beat ever landed after the failure"


class TestNothingInTheHandlerRunsOutsideIt:
    @staticmethod
    def _dispatch(queue: RecordingQueue, handler: Any, *, heartbeat_seconds: float) -> None:
        """Run one task through `Daemon.run_task` itself.

        The real method, not a reimplementation of it: the claim here is about where the
        daemon puts the heartbeat, so a copy of its body in a test would assert only that the
        copy is right. The handler is registered in `HANDLERS` because `run_task` looks it up
        by task type, which is also how a real refactor would reach it.
        """
        daemon = Daemon.__new__(Daemon)
        daemon.queue = queue  # type: ignore[assignment]
        daemon.config = type("C", (), {"heartbeat_seconds": heartbeat_seconds})()  # type: ignore[assignment]
        task = a_task()
        original = HANDLERS.get(task.type)
        HANDLERS[task.type] = handler
        try:
            daemon.run_task(task)
        finally:
            if original is None:
                HANDLERS.pop(task.type, None)
            else:
                HANDLERS[task.type] = original

    def test_the_download_is_inside_the_heartbeat(self) -> None:
        """**The structural half of the fence.**

        A download is the first thing a seat run does and the longest thing it does before any
        ask. This drives the daemon's own dispatch with a handler that reports whether a beat
        was possible while it ran -- so a refactor that moved the heartbeat to wrap only the
        analysis, leaving the download outside it, fails here.
        """
        queue = RecordingQueue()
        beat_during_download: list[bool] = []

        def handler(task: Task, config: Any, db: Any) -> None:
            #: Stand-in for `gemini_file.download`: the slow part, before anything is asked.
            start = len(queue.beats)
            deadline = time.monotonic() + 0.1
            while time.monotonic() < deadline and len(queue.beats) == start:
                time.sleep(0.005)
            beat_during_download.append(len(queue.beats) > start)

        self._dispatch(queue, handler, heartbeat_seconds=0.01)

        assert beat_during_download == [True], "the download ran outside the heartbeat"

    def test_the_task_is_marked_started_before_the_work(self) -> None:
        """Which is what makes the Functions side see it as in flight at all. Without this the
        run looks like nothing is claimed, the grace resumes, and 19 minutes later Gemini is
        paid for a video the worker is still downloading."""
        queue = RecordingQueue()
        order: list[str] = []

        def handler(task: Task, config: Any, db: Any) -> None:
            order.append(f"work after {len(queue.started)} started")

        self._dispatch(queue, handler, heartbeat_seconds=30.0)

        assert order == ["work after 1 started"]
