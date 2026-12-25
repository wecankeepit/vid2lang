"""Deferred work: how a re-alignment waits without spinning.

The aligner being down is a reason to try later, not a reason to fail a run. `notBefore` is how
"later" is expressed, and these tests are about the two ways that goes wrong: work claimed too
early (it fails the same way and spins) and work claimed never (invisible, and nothing reports
it as stuck).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from vid2lang_worker.queue import TASK_TYPES, Task, TaskQueue, _is_due

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def test_a_task_with_no_notbefore_is_due() -> None:
    """Every task queued before deferral existed, which is all of them."""
    assert _is_due({}, NOW) is True
    assert _is_due({"notBefore": None}, NOW) is True


def test_a_task_due_in_the_future_is_not_claimable() -> None:
    assert _is_due({"notBefore": NOW + timedelta(minutes=5)}, NOW) is False


def test_a_task_whose_time_has_come_is_claimable() -> None:
    assert _is_due({"notBefore": NOW - timedelta(seconds=1)}, NOW) is True
    assert _is_due({"notBefore": NOW}, NOW) is True, "due exactly now is due"


def test_an_iso_string_notbefore_is_understood() -> None:
    """The emulator's REST helper writes ISO strings where Firestore writes Timestamps. A

    `notBefore` it could not parse would be ignored -- and the same mismatch already broke the
    age cutoff once, which is why that one is post-filtered in Python too.
    """
    assert _is_due({"notBefore": (NOW + timedelta(minutes=5)).isoformat()}, NOW) is False
    assert _is_due({"notBefore": (NOW - timedelta(minutes=5)).isoformat()}, NOW) is True


def test_an_unreadable_notbefore_means_due_not_never() -> None:
    """The direction of this is the whole decision.

    Treating an unreadable `notBefore` as "never due" strands the task where nothing claims it
    and nothing reports it as stuck -- invisible work, the failure the age cutoff was written to
    avoid. Running early is recoverable: the attempt fails, defers again, and `attempts` makes
    the spinning visible.
    """
    for unreadable in ("soon", "", 0, [], {"seconds": 1}):
        assert _is_due({"notBefore": unreadable}, NOW) is True, unreadable


def test_the_aligner_task_type_is_claimable_at_all() -> None:
    """A task type missing from TASK_TYPES is queued, visible in Firestore, and never claimed by

    anything -- the queue's `type in [...]` filter simply passes it over.
    """
    assert "align_captions" in TASK_TYPES


# === that `claim` actually consults any of this =============================================
#
# `_is_due` can be perfect and never called. A mutation removing its call from `claim` survived
# every test above, because they all call the predicate directly -- the same reachability gap
# that let an unreachable `delete(eyes_object)` pass a string-matching test. So this drives
# `claim` itself against a fake collection.


class _Snapshot:
    def __init__(self, doc_id: str, data: dict[str, Any]) -> None:
        self.id = doc_id
        self._data = data
        self.reference = self

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class _Query:
    """Records the filters and replays a fixed candidate list, as Firestore's chain would."""

    def __init__(self, docs: list[_Snapshot]) -> None:
        self.docs = docs
        self._after: Any = None
        self._limit: int | None = None

    def where(self, filter: Any = None) -> _Query:  # noqa: A002 - Firestore's own keyword
        return self

    def order_by(self, _field: str) -> _Query:
        return self

    def start_after(self, cursor: Any) -> _Query:
        clone = _Query(self.docs)
        clone._after = cursor
        return clone

    def limit(self, count: int) -> _Query:
        self._limit = count
        return self

    def stream(self) -> list[_Snapshot]:
        start = 0
        if self._after is not None:
            start = self.docs.index(self._after) + 1
        return self.docs[start : start + (self._limit or len(self.docs))]


def _queue_over(docs: list[_Snapshot], claimed: list[str]) -> Any:
    queue = object.__new__(TaskQueue)
    queue.tasks = _Query(docs)
    queue.db = None
    queue.config = SimpleNamespace(worker_id="w1", runner=None)

    def try_claim(ref: Any) -> Any:
        claimed.append(ref.id)
        return Task(
            task_id=ref.id,
            type=ref.to_dict().get("type", ""),
            video_id=None,
            job_id=None,
            run_id=None,
        )

    queue._try_claim = try_claim  # type: ignore[method-assign]
    return queue


def test_claim_passes_over_a_task_that_is_not_due_yet() -> None:
    """The mutation this exists for: deleting the `_is_due` call from `claim` leaves a deferred

    re-alignment claimable the instant it is queued, where it fails the same way and spins.
    """
    future = datetime.now(UTC) + timedelta(minutes=30)
    docs = [
        _Snapshot("deferred", {"type": "align_captions", "notBefore": future}),
        _Snapshot("ready", {"type": "align_captions"}),
    ]
    claimed: list[str] = []
    task = _queue_over(docs, claimed).claim(types=("align_captions",))

    assert claimed == ["ready"], "the deferred task must not even be attempted"
    assert task is not None and task.task_id == "ready"


def test_claim_takes_a_deferred_task_once_its_time_has_come() -> None:
    past = datetime.now(UTC) - timedelta(minutes=1)
    docs = [_Snapshot("was_deferred", {"type": "align_captions", "notBefore": past})]
    claimed: list[str] = []
    task = _queue_over(docs, claimed).claim(types=("align_captions",))

    assert claimed == ["was_deferred"]
    assert task is not None


def test_a_queue_of_only_deferred_work_claims_nothing_rather_than_the_first_one() -> None:
    future = datetime.now(UTC) + timedelta(minutes=30)
    docs = [_Snapshot(f"d{i}", {"type": "align_captions", "notBefore": future}) for i in range(3)]
    claimed: list[str] = []
    assert _queue_over(docs, claimed).claim(types=("align_captions",)) is None
    assert claimed == []
