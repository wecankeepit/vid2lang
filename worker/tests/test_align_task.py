"""The alignment task: what it records, and how it waits.

The property under test throughout is that **a video is never left with no alignment record**.
A consumer reading "no entry" has to guess, and both guesses are wrong: absent-as-timed ships
untrustworthy captions, absent-as-untimed hides that nothing ever looked.
"""

from __future__ import annotations

from typing import Any

from vid2lang_worker import aligner_client as ac
from vid2lang_worker import tasks
from vid2lang_worker.queue import Task

PARTS = [
    {"id": "p0", "audioUri": "gs://b/a0.wav", "text": "hello", "language": "en"},
    {"id": "p1", "audioUri": "gs://b/a1.wav", "text": "world", "language": "en"},
]


class _RunRef:
    def __init__(self) -> None:
        self.written: dict[str, Any] = {}

    def set(self, payload: dict[str, Any], merge: bool = False) -> None:
        self.written.update(payload)


class _Db:
    def __init__(self, run_ref: _RunRef) -> None:
        self.run_ref = run_ref

    def collection(self, _name: str) -> Any:
        return self

    def document(self, _name: str) -> Any:
        return self.run_ref


class _Queue:
    def __init__(self) -> None:
        self.queued: list[dict[str, Any]] = []

    def enqueue(self, task_type: str, **kwargs: Any) -> str:
        self.queued.append({"type": task_type, **kwargs})
        return "queued-1"


def _task(attempts: int = 1, parts: list[dict[str, Any]] | None = None) -> Task:
    return Task(
        task_id="t1",
        type="align_captions",
        video_id="vid",
        job_id=None,
        run_id="run-1",
        payload={"parts": PARTS if parts is None else parts},
        attempts=attempts,
    )


def _run(monkeypatch: Any, task: Task, outcome: Any) -> tuple[_RunRef, _Queue]:
    """`outcome` is an Alignment to return or an AlignerUnavailable to raise."""
    run_ref = _RunRef()
    bus = _Queue()

    class _Client:
        def align(self, *_args: Any, **_kwargs: Any) -> Any:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(tasks.aligner_client, "client_for", lambda *_a, **_k: _Client())
    monkeypatch.setattr(tasks.queue, "TaskQueue", lambda _config: bus)
    monkeypatch.setattr(tasks, "storage_for", lambda _config: object())
    tasks.run_align_captions_task(task, object(), _Db(run_ref))
    return run_ref, bus


def _alignment(timed: list[bool]) -> ac.Alignment:
    return ac.Alignment(
        video_id="vid",
        parts=[
            ac.PartOutcome(
                part_id=f"p{i}",
                timed=value,
                accepted=value,
                offset_seconds=float(i * 30),
                why=None if value else "15% of units below the floor",
            )
            for i, value in enumerate(timed)
        ],
    )


# === a real alignment =======================================================================


def test_a_successful_alignment_records_every_part_and_the_count(monkeypatch: Any) -> None:
    run_ref, bus = _run(monkeypatch, _task(), _alignment([True, False]))

    recorded = run_ref.written["alignment"]
    assert [p["partId"] for p in recorded["parts"]] == ["p0", "p1"]
    assert [p["timed"] for p in recorded["parts"]] == [True, False]
    assert recorded["timedParts"] == 1
    assert recorded["totalParts"] == 2
    assert recorded["deferred"] is False
    assert bus.queued == [], "nothing to retry"


def test_a_paraphrase_is_recorded_and_never_retried(monkeypatch: Any) -> None:
    """The job looked and the times are not trustworthy. Re-running gives the same answer, so a

    retry would spend an execution to learn nothing.
    """
    run_ref, bus = _run(monkeypatch, _task(), _alignment([False, False]))
    assert run_ref.written["alignment"]["timedParts"] == 0
    assert run_ref.written["alignment"]["deferred"] is False
    assert bus.queued == []


# === the aligner being down =================================================================


def test_an_unavailable_aligner_defers_and_says_so(monkeypatch: Any) -> None:
    run_ref, bus = _run(monkeypatch, _task(attempts=1), ac.AlignerUnavailable("the job failed"))

    assert len(bus.queued) == 1
    assert bus.queued[0]["type"] == "align_captions"
    assert bus.queued[0]["payload"]["parts"] == PARTS, "the retry must carry the same parts"
    assert bus.queued[0]["not_before"] is not None

    recorded = run_ref.written["alignment"]
    assert recorded["deferred"] is True
    assert [p["timed"] for p in recorded["parts"]] == [False, False]
    assert "the job failed" in recorded["why"]


def test_the_wait_grows_with_each_attempt(monkeypatch: Any) -> None:
    waits = []
    for attempt in (1, 2, 3):
        _run_ref, bus = _run(
            monkeypatch, _task(attempts=attempt), ac.AlignerUnavailable("down")
        )
        waits.append(bus.queued[0]["not_before"])
    gaps = [(w - waits[0]).total_seconds() for w in waits]
    assert gaps[1] > gaps[0] and gaps[2] > gaps[1], f"backoff must grow, got {gaps}"


def test_it_gives_up_and_records_untimed_rather_than_deferring_forever(monkeypatch: Any) -> None:
    """The failure this prevents is the quiet one: a task that re-queues for ever leaves the

    video permanently "deferred", which no consumer can act on and no report explains.
    """
    run_ref, bus = _run(
        monkeypatch,
        _task(attempts=len(tasks.ALIGN_RETRY_SECONDS) + 1),
        ac.AlignerUnavailable("still down"),
    )
    assert bus.queued == [], "no further attempt"
    recorded = run_ref.written["alignment"]
    assert recorded["deferred"] is False, "nothing is coming, so it is not deferred"
    assert [p["timed"] for p in recorded["parts"]] == [False, False]
    assert "after 4 attempts" in recorded["why"]


def test_no_credentials_is_a_deferral_not_a_crash(monkeypatch: Any) -> None:
    run_ref = _RunRef()
    bus = _Queue()
    monkeypatch.setattr(tasks.aligner_client, "client_for", lambda *_a, **_k: None)
    monkeypatch.setattr(tasks.queue, "TaskQueue", lambda _config: bus)
    monkeypatch.setattr(tasks, "storage_for", lambda _config: object())
    tasks.run_align_captions_task(_task(), object(), _Db(run_ref))

    assert len(bus.queued) == 1
    assert "credentials" in run_ref.written["alignment"]["why"]


# === the degenerate case ====================================================================


def test_a_task_with_no_parts_is_not_deferred(monkeypatch: Any) -> None:
    """A manifest with no parts will have no parts next time either. Deferring would retry four

    times to reach the same place.
    """
    run_ref, bus = _run(monkeypatch, _task(parts=[]), _alignment([]))
    assert bus.queued == []
    assert run_ref.written["alignment"]["deferred"] is False
    assert run_ref.written["alignment"]["totalParts"] == 0


def test_the_handler_is_reachable_from_the_dispatch() -> None:
    """A handler missing from HANDLERS is claimed and then silently does nothing."""
    assert tasks.HANDLERS["align_captions"] is tasks.run_align_captions_task
