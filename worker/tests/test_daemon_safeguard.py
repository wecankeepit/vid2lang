"""What the worker refuses to claim on its own, and why.

A Firestore queue holds work across a restart by design — that is the behaviour we want, and
it is also how "restart the worker so it is ready" quietly became "drain whatever accumulated
overnight". On 2026-09-04 a stale Twelve Labs retry left over from the calibration batch was
claimed within five seconds of startup and had begun a 264 MB download before anyone could
look. Nothing was billed, but only because someone happened to be watching the log.

So the worker now says what is waiting before it takes any of it, and holds back the two
kinds of task that are more often forgotten than wanted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vid2lang_worker.config import Config
from vid2lang_worker.daemon import (
    DEFAULT_CONCURRENCY,
    STALE_TASK_SECONDS,
    Daemon,
)


def daemon(drain: bool = False) -> Daemon:
    config = Config(
        project_id="test",
        config_dir=__import__("pathlib").Path("/tmp"),
        secrets_file=__import__("pathlib").Path("/tmp/secrets.env"),
        service_account=None,
        report_mirror=__import__("pathlib").Path("/tmp/reports"),
        worker_id="test-worker",
        poll_interval_seconds=1.0,
        heartbeat_seconds=5.0,
    )
    return Daemon(config, drain=drain)


def task(kind: str, age_hours: float) -> dict:
    return {
        "taskId": "t1",
        "type": kind,
        "videoId": "vid",
        "createdAt": datetime.now(UTC) - timedelta(hours=age_hours),
        "ageSeconds": age_hours * 3600,
    }


class TestHoldBack:
    def test_a_fresh_transcript_task_is_claimed(self) -> None:
        assert daemon().skip_reason(task("transcript", 0.1)) is None

    def test_a_task_older_than_the_cutoff_is_left_alone(self) -> None:
        reason = daemon().skip_reason(task("transcript", 7))
        assert reason is not None
        assert "older than" in reason

    def test_the_cutoff_is_six_hours(self) -> None:
        assert daemon().skip_reason(task("transcript", 5.9)) is None
        assert daemon().skip_reason(task("transcript", 6.1)) is not None
        assert STALE_TASK_SECONDS == 6 * 60 * 60

    def test_an_unknown_age_is_not_treated_as_stale(self) -> None:
        # A task with no createdAt is malformed, not old. Refusing it would hide it.
        stale = {**task("transcript", 0.1), "ageSeconds": None}
        assert daemon().skip_reason(stale) is None


class TestDrain:
    def test_drain_takes_everything(self) -> None:
        # The escape hatch has to be complete, or it is not an escape hatch: someone who
        # types --drain has decided, and the worker should not second-guess which half.
        d = daemon(drain=True)
        assert d.skip_reason(task("transcript", 48)) is None
        assert d.skip_reason(task("gemini_file_analyze", 48)) is None

    def test_no_type_is_held_back_any_more(self) -> None:
        """`--drain` changes what is claimed by age, not by type.

        Twelve Labs was the only held-back type and its worker code went on 2026-12-17. A
        flag that still claimed to unlock a type would be a promise about nothing, so the
        set went with it — and every supported type is claimable either way.
        """
        from vid2lang_worker.daemon import SUPPORTED_TASK_TYPES

        assert set(daemon().claimable_types()) == set(SUPPORTED_TASK_TYPES)
        assert set(daemon(drain=True).claimable_types()) == set(SUPPORTED_TASK_TYPES)
        assert "twelvelabs_analyze" not in SUPPORTED_TASK_TYPES

    def test_the_age_filter_is_off_under_drain(self) -> None:
        assert daemon().max_age == STALE_TASK_SECONDS
        assert daemon(drain=True).max_age is None


class TestCreatedAtShapes:
    """`createdAt` is not always a Firestore Timestamp.

    The emulator's REST helper writes an ISO string, and a hand-written task may have
    nothing at all. Comparing a string to a datetime raises, and because that comparison
    lives in `claim`, the exception stopped the worker taking *any* task — a safeguard meant
    to prevent unwanted work stopped all of it. Caught by the existing end-to-end test.
    """

    def test_a_timestamp_is_used_as_is(self) -> None:
        from vid2lang_worker.queue import _as_datetime

        now = datetime.now(UTC)
        assert _as_datetime(now) == now

    def test_a_naive_datetime_is_assumed_utc(self) -> None:
        from vid2lang_worker.queue import _as_datetime

        naive = datetime(2026, 9, 4, 12, 0, 0)  # noqa: DTZ001 - the point of the test
        assert _as_datetime(naive).tzinfo is UTC

    def test_an_iso_string_is_parsed(self) -> None:
        from vid2lang_worker.queue import _as_datetime

        parsed = _as_datetime("2026-09-04T12:00:00Z")
        assert parsed is not None
        assert parsed.year == 2026

    def test_anything_else_is_an_unknown_age_rather_than_an_error(self) -> None:
        from vid2lang_worker.queue import _as_datetime

        assert _as_datetime(None) is None
        assert _as_datetime("not a date") is None
        assert _as_datetime(12345) is None


class TestInterimSweep:
    """Interim transcripts must not queue behind Whisper.

    The worker runs one task at a time and each includes its Whisper pass, so on a batch of
    long talks the fifteenth video's *interim* sat behind fourteen Whisper runs — hours.
    the owner had four reports with no usable transcript at all, three of them with an empty
    Gemini transcript underneath. Fetching captions takes about four seconds; there is no
    reason for it to wait behind anything.
    """

    def test_the_sweep_covers_every_pending_transcript_task(self, monkeypatch) -> None:
        from vid2lang_worker import daemon as daemon_module

        d = daemon()
        seen: list[str] = []

        class FakeQueue:
            db = object()

            def pending(self) -> list[dict]:
                return [
                    {"taskId": "a", "type": "transcript", "videoId": "v1", "ageSeconds": 1},
                    {"taskId": "b", "type": "transcript", "videoId": "v2", "ageSeconds": 2},
                    {
                        "taskId": "c",
                        "type": "gemini_file_analyze",
                        "videoId": "v3",
                        "ageSeconds": 3,
                    },
                    {"taskId": "d", "type": "transcript", "videoId": None, "ageSeconds": 4},
                ]

        d.queue = FakeQueue()
        monkeypatch.setattr(
            daemon_module, "publish_interim", lambda v, c, db: seen.append(v) or "youtube_auto"
        )

        assert d.sweep_interims() == 2
        # Only transcript tasks, and only those naming a video.
        assert seen == ["v1", "v2"]

    def test_one_bad_video_does_not_stop_the_sweep(self, monkeypatch) -> None:
        from vid2lang_worker import daemon as daemon_module

        d = daemon()
        done: list[str] = []

        class FakeQueue:
            db = object()

            def pending(self) -> list[dict]:
                return [
                    {"taskId": "a", "type": "transcript", "videoId": "bad", "ageSeconds": 1},
                    {"taskId": "b", "type": "transcript", "videoId": "good", "ageSeconds": 2},
                ]

        def flaky(video_id: str, _c: object, _db: object) -> str:
            if video_id == "bad":
                raise RuntimeError("captions unavailable")
            done.append(video_id)
            return "youtube_auto"

        d.queue = FakeQueue()
        monkeypatch.setattr(daemon_module, "publish_interim", flaky)

        assert d.sweep_interims() == 1
        assert done == ["good"]

    def test_a_queue_that_cannot_be_listed_is_not_fatal(self, monkeypatch) -> None:
        d = daemon()

        class BrokenQueue:
            db = object()

            def pending(self) -> list[dict]:
                raise RuntimeError("firestore is unhappy")

        d.queue = BrokenQueue()
        assert d.sweep_interims() == 0


def daemon_reading(settings: object) -> Daemon:
    """A daemon whose one user document carries `settings` as its `whisperConcurrency`.

    The lookup is three chained calls deep on the Firestore client, so the fake mirrors that
    shape rather than the daemon reaching for anything simpler than it really does.
    """
    d = daemon()

    class Doc:
        id = "owner-uid"

        @staticmethod
        def to_dict() -> dict:
            # `owner: True` because the lookup no longer takes the first user document. With
            # four accounts it has to name one, and this fake has to be that one or the
            # daemon correctly declines to read anybody's setting.
            return {"owner": True, "settings": {"whisperConcurrency": settings}}

    class Stream:
        @staticmethod
        def stream() -> list[Doc]:
            return [Doc()]

    class Collection:
        @staticmethod
        def where(filter: object = None) -> Stream:  # noqa: A002 - matches the real name
            return Stream()

        @staticmethod
        def limit(_n: int) -> Stream:
            return Stream()

    class Db:
        @staticmethod
        def collection(_name: str) -> Collection:
            return Collection()

    class Queue:
        db = Db()

    d.queue = Queue()  # type: ignore[assignment]
    return d


class TestConcurrency:
    """How many tasks run at once, and why the number is what it is."""

    def test_the_default_is_the_measured_two(self) -> None:
        # Two concurrent Whisper runs did 175 minutes of audio in 103 against 164 serial.
        # Not a guess and not a core count: reasoning from core counts had said one.
        assert DEFAULT_CONCURRENCY == 2

    def test_the_setting_overrides_the_default(self) -> None:
        assert daemon_reading(4).concurrency() == 4

    def test_a_nonsense_setting_falls_back_rather_than_crashing(self) -> None:
        # `True` is in the list because `bool` is an `int` in Python: without a guard it
        # would read as 1 and a mistyped setting would silently become serial.
        for value in (0, -3, "two", None, True):
            assert daemon_reading(value).concurrency() == DEFAULT_CONCURRENCY, value

    def test_a_fractional_setting_is_truncated(self) -> None:
        # No sane reading of 2.5 workers; taking the floor is at least predictable.
        assert daemon_reading(2.5).concurrency() == 2

    def test_one_is_honoured_because_serial_is_a_real_choice(self) -> None:
        # The boundary matters: 1 is not nonsense, it is the old behaviour, and someone on
        # slower hardware asking for it must not be silently given two.
        assert daemon_reading(1).concurrency() == 1

    def test_it_is_read_once_and_then_fixed(self) -> None:
        # Changing it mid-run would leave tasks in flight under the old value. A worker whose
        # parallelism drifts while it works is harder to reason about than one that needs a
        # restart to change.
        d = daemon_reading(3)
        assert d.concurrency() == 3
        d.queue.db = None  # type: ignore[attr-defined]
        assert d.concurrency() == 3

    def test_a_settings_lookup_that_fails_does_not_stop_the_worker(self) -> None:
        d = daemon()

        class Broken:
            class db:
                @staticmethod
                def collection(_name: str) -> object:
                    raise RuntimeError("firestore is unhappy")

        d.queue = Broken()  # type: ignore[assignment]
        assert d.concurrency() == DEFAULT_CONCURRENCY
