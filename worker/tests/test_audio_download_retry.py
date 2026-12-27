"""The audio download survives YouTube's transient 403, and a task that still loses it runs again.

2026-12-18: the first long-video run of the audio route died on `HTTP Error 403: Forbidden` at
the download, a failure that occurs about one run in three and ended the task with nothing asked
of any transcriber. Two layers now: the download retries with backoff, and a task whose download
failed on every attempt is queued again, later.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from vid2lang_worker import gemini_file
from vid2lang_worker import tasks as tasks_module
from vid2lang_worker import transcript as tr
from vid2lang_worker.queue import Task
from vid2lang_worker.transcript import AudioDownloadFailed, Segment, TranscriptUnavailable

FORBIDDEN = "ERROR: unable to download video data: HTTP Error 403: Forbidden"


def fake_yt_dlp(monkeypatch: pytest.MonkeyPatch, outcomes: list[Any], dest: Path) -> list[int]:
    """A yt_dlp whose n-th download raises the n-th outcome (an Exception) or writes a file."""
    calls: list[int] = []

    class YoutubeDL:
        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options

        def __enter__(self) -> YoutubeDL:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def download(self, urls: list[str]) -> None:
            calls.append(1)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                (dest / "vid.part").write_bytes(b"half")  # what a failed attempt leaves
                raise outcome
            (dest / "vid.mp3").write_bytes(b"audio")

    module = ModuleType("yt_dlp")
    module.YoutubeDL = YoutubeDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", module)
    return calls


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(tr.time, "sleep", lambda s: slept.append(s))
    return slept


class TestDownloadRetry:
    def test_a_403_then_success_returns_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        outcomes = [Exception(FORBIDDEN), Exception(FORBIDDEN), None]
        calls = fake_yt_dlp(monkeypatch, outcomes, tmp_path)
        assert tr.download_audio("vid", tmp_path).name == "vid.mp3"
        assert len(calls) == 3
        base = gemini_file.DOWNLOAD_BACKOFF_SECONDS
        assert sleeps == [base, base * 2]

    def test_a_403_on_every_attempt_raises_after_the_attempt_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        calls = fake_yt_dlp(monkeypatch, [Exception(FORBIDDEN)] * 10, tmp_path)
        with pytest.raises(Exception, match="403"):
            tr.download_audio("vid", tmp_path)
        assert len(calls) == tr.AUDIO_DOWNLOAD_ATTEMPTS == 4
        assert len(sleeps) == 3  # no sleep after the last attempt

    def test_a_settled_failure_is_not_retried(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        calls = fake_yt_dlp(monkeypatch, [Exception("Sign in to confirm your age")] * 4, tmp_path)
        with pytest.raises(Exception, match="age"):
            tr.download_audio("vid", tmp_path)
        assert len(calls) == 1 and sleeps == []

    def test_one_attempt_means_no_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        calls = fake_yt_dlp(monkeypatch, [Exception(FORBIDDEN)] * 4, tmp_path)
        with pytest.raises(Exception, match="403"):
            tr.download_audio("vid", tmp_path, attempts=1)
        assert len(calls) == 1 and sleeps == []

    def test_a_half_written_file_is_gone_before_the_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        fake_yt_dlp(monkeypatch, [Exception(FORBIDDEN), None], tmp_path)
        tr.download_audio("vid", tmp_path)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["vid.mp3"]

    def test_it_uses_the_video_downloads_definition_of_transient(self) -> None:
        # One definition: widening what the eyes path retries widens this too.
        assert "403" in gemini_file.TRANSIENT_DOWNLOAD_SIGNS


class TestTheFailureIsTyped:
    def run(self, monkeypatch: pytest.MonkeyPatch, *, fail_in: str, unreadable: bool) -> None:
        auto = tr.Transcript(source="youtube_auto", segments=[Segment(0.0, "a b c d e f", 3.0)])
        tracks = SimpleNamespace(manual=None, auto=auto, duration_seconds=100,
                                 detected_language="en", declared_language=None, heatmap=None)
        monkeypatch.setattr(tr, "fetch_tracks", lambda *a, **k: tracks)
        monkeypatch.setattr(tr, "_unreadable", lambda *a, **k: unreadable)

        def download(*a: Any, **k: Any) -> Path:
            if fail_in == "download":
                raise RuntimeError(FORBIDDEN)
            return Path("a.mp3")

        def transcriber(*a: Any) -> Any:
            raise RuntimeError("every seat failed")

        monkeypatch.setattr(tr, "download_audio", download)
        tr.for_video("vid", transcriber=transcriber)

    def test_a_download_that_lost_every_attempt_is_audio_download_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(AudioDownloadFailed) as caught:
            self.run(monkeypatch, fail_in="download", unreadable=False)
        assert caught.value.reason == "transcription_failed"

    def test_a_failed_transcriber_is_not_a_download_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(TranscriptUnavailable) as caught:
            self.run(monkeypatch, fail_in="transcriber", unreadable=False)
        assert not isinstance(caught.value, AudioDownloadFailed)
        assert caught.value.reason == "transcription_failed"

    def test_an_unreadable_video_is_video_unavailable_not_a_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(TranscriptUnavailable) as caught:
            self.run(monkeypatch, fail_in="download", unreadable=True)
        assert not isinstance(caught.value, AudioDownloadFailed)
        assert caught.value.reason == "video_unavailable"


class FakeQueue:
    made: list[dict[str, Any]] = []

    def __init__(self, config: Any) -> None:
        pass

    def enqueue(self, task_type: str, **kw: Any) -> str:
        FakeQueue.made.append({"type": task_type, **kw})
        return "new"


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    FakeQueue.made = []
    monkeypatch.setattr(tasks_module.queue, "TaskQueue", FakeQueue)
    return FakeQueue.made


def task(payload: dict[str, Any] | None = None) -> Task:
    return Task(task_id="t1", type="transcript", video_id="vid", job_id="j", run_id=None,
                payload=payload or {}, attempts=1)


class TestRequeue:
    def failure(self) -> AudioDownloadFailed:
        return AudioDownloadFailed("transcription_failed", "could not transcribe vid: 403")

    def test_a_lost_download_queues_the_task_again_later(
        self, queued: list[dict[str, Any]]
    ) -> None:
        before = datetime.now(UTC)
        assert tasks_module.requeue_after_download_failure(
            task({"captionsOnly": False}), None, self.failure()
        )
        (made,) = queued
        assert made["type"] == "transcript" and made["video_id"] == "vid"
        assert made["payload"] == {"captionsOnly": False, "downloadRetries": 1}
        wait = made["not_before"] - before
        assert timedelta(seconds=299) <= wait <= timedelta(seconds=305)

    def test_the_wait_grows_and_the_count_is_bounded(self, queued: list[dict[str, Any]]) -> None:
        waits = []
        for retries in range(len(tasks_module.DOWNLOAD_REQUEUE_SECONDS)):
            queued.clear()
            before = datetime.now(UTC)
            assert tasks_module.requeue_after_download_failure(
                task({"downloadRetries": retries}), None, self.failure())
            waits.append(round((queued[0]["not_before"] - before).total_seconds() / 60))
        assert waits == [5, 15, 60]
        queued.clear()
        assert not tasks_module.requeue_after_download_failure(
            task({"downloadRetries": 3}), None, self.failure())
        assert queued == []

    def test_a_failed_transcriber_is_not_queued_again(self, queued: list[dict[str, Any]]) -> None:
        # Re-running a failed or refused audio ask could spend again.
        for exc in (TranscriptUnavailable("transcription_failed", "x"),
                    TranscriptUnavailable("transcription_refused", "x"),
                    RuntimeError("boom")):
            assert not tasks_module.requeue_after_download_failure(task(), None, exc)
        assert queued == []

    def test_a_task_with_no_video_is_not_queued(self, queued: list[dict[str, Any]]) -> None:
        t = Task(task_id="t", type="transcript", video_id=None, job_id=None, run_id=None)
        assert not tasks_module.requeue_after_download_failure(t, None, self.failure())

    def test_the_daemon_requeues_when_a_transcript_task_loses_its_download(
        self, queued: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vid2lang_worker import daemon as daemon_module

        class Q:
            db = object()

            def start(self, t: Task) -> None: ...

            def fail(self, t: Task, error: str) -> None: ...

        def handler(t: Task, c: Any, db: Any) -> None:
            raise AudioDownloadFailed("transcription_failed", "403")

        monkeypatch.setitem(daemon_module.HANDLERS, "transcript", handler)
        monkeypatch.setattr(daemon_module, "mark_transcript_failed", lambda *a, **k: None)
        d = object.__new__(daemon_module.Daemon)
        d.queue = Q()
        d.config = SimpleNamespace(heartbeat_seconds=1)

        class HB:
            def __init__(self, *a: Any) -> None: ...
            def __enter__(self) -> None: ...
            def __exit__(self, *a: object) -> None: ...

        monkeypatch.setattr(daemon_module, "Heartbeat", HB)
        d.run_task(task())
        assert len(queued) == 1 and queued[0]["payload"]["downloadRetries"] == 1

    def test_a_requeue_that_cannot_be_made_does_not_hide_the_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vid2lang_worker import daemon as daemon_module

        failed: list[str] = []

        class Q:
            db = object()

            def start(self, t: Task) -> None: ...

            def fail(self, t: Task, error: str) -> None:
                failed.append(error)

        class HB:
            def __init__(self, *a: Any) -> None: ...
            def __enter__(self) -> None: ...
            def __exit__(self, *a: object) -> None: ...

        def handler(t: Task, c: Any, db: Any) -> None:
            raise AudioDownloadFailed("transcription_failed", "403")

        def broken(*a: Any) -> bool:
            raise RuntimeError("firestore down")

        monkeypatch.setitem(daemon_module.HANDLERS, "transcript", handler)
        monkeypatch.setattr(daemon_module, "mark_transcript_failed", lambda *a, **k: None)
        monkeypatch.setattr(daemon_module, "requeue_after_download_failure", broken)
        monkeypatch.setattr(daemon_module, "Heartbeat", HB)
        d = object.__new__(daemon_module.Daemon)
        d.queue = Q()
        d.config = SimpleNamespace(heartbeat_seconds=1)
        d.run_task(task())  # does not raise
        assert failed == ["403"]


class TestHowAFailureIsLogged:
    """An expected typed failure is one WARNING line; a bug keeps its traceback."""

    def run(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
    ) -> list[Any]:
        import logging

        from vid2lang_worker import daemon as daemon_module

        class Q:
            db = object()

            def start(self, t: Task) -> None: ...

            def fail(self, t: Task, error: str) -> None: ...

        class HB:
            def __init__(self, *a: Any) -> None: ...
            def __enter__(self) -> None: ...
            def __exit__(self, *a: object) -> None: ...

        def handler(t: Task, c: Any, db: Any) -> None:
            raise error

        monkeypatch.setitem(daemon_module.HANDLERS, "transcript", handler)
        monkeypatch.setattr(daemon_module, "mark_transcript_failed", lambda *a, **k: None)
        monkeypatch.setattr(daemon_module, "requeue_after_download_failure", lambda *a: False)
        monkeypatch.setattr(daemon_module, "Heartbeat", HB)
        d = object.__new__(daemon_module.Daemon)
        d.queue = Q()
        d.config = SimpleNamespace(heartbeat_seconds=1)
        with caplog.at_level(logging.DEBUG):
            d.run_task(task())
        return [r for r in caplog.records if "failed" in r.getMessage()]

    def test_a_typed_transcript_failure_is_one_warning_with_no_traceback(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        [record] = self.run(
            monkeypatch, caplog,
            TranscriptUnavailable("transcription_failed", "connect OpenRouter first"),
        )
        assert record.levelname == "WARNING" and record.exc_info is None
        assert "transcription_failed" in record.getMessage()
        assert "connect OpenRouter first" in record.getMessage()

    def test_anything_else_keeps_its_traceback(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        [record] = self.run(monkeypatch, caplog, RuntimeError("a bug"))
        assert record.levelname == "ERROR" and record.exc_info is not None
