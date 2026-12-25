"""What `release_stale` promises, and the one thing it must never do.

A transcription of a two-hour video takes hours. `STALE_AFTER` is ten minutes. So the only
thing standing between a long task and being released mid-run, re-claimed, and started over
forever is that the sweeper keys on the **heartbeat** rather than on when the task was
claimed. This asserts that directly.

It is written as a test rather than observed by re-transcribing a 148-minute video, because
running one long task proves the answer once for one duration; this proves the mechanism for
every duration, and it costs milliseconds instead of an hour of CPU.

**The fake honours the filters**, which is the whole point of it. A fake whose `where()`
returned everything would pass this file identically whether the sweeper queried `heartbeatAt`
or `claimedAt` — and `claimedAt` is precisely the wrong answer that would release every long
task. The existing `test_queue_claim.py` makes the same argument about `order_by`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from vid2lang_worker.queue import STALE_AFTER, TaskQueue


@dataclass
class FakeSnapshot:
    id: str
    data: dict[str, Any]
    updates: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.data

    @property
    def reference(self) -> FakeSnapshot:
        return self

    def update(self, patch: dict) -> None:
        self.updates.append(patch)
        self.data.update(patch)


@dataclass
class FakeFilter:
    """Stands in for `firestore.FieldFilter`, which the real query is built from."""

    field_path: str
    op_string: str
    value: Any


@dataclass
class FakeQuery:
    rows: list[FakeSnapshot]
    applied: list[FakeFilter] = field(default_factory=list)

    def where(self, filter: Any = None) -> FakeQuery:  # noqa: A002 - matches the real name
        return FakeQuery(self.rows, [*self.applied, filter])

    def limit(self, count: int) -> FakeQuery:
        return self

    def stream(self):
        """Apply every filter, so a query against the wrong field returns the wrong rows."""
        out = []
        for row in self.rows:
            if all(_matches(row.data, f) for f in self.applied):
                out.append(row)
        return iter(out)


def _matches(data: dict, f: FakeFilter) -> bool:
    value = data.get(f.field_path)
    if f.op_string == "==":
        return value == f.value
    if f.op_string == "<":
        # A row with no value for the field cannot be less than anything. That is the real
        # Firestore behaviour — a document missing the field is not returned by an inequality
        # — and it matters here: a task claimed before heartbeats existed would otherwise be
        # swept on every pass.
        return value is not None and value < f.value
    raise AssertionError(f"the fake does not implement {f.op_string!r}")


def queue_with(*rows: FakeSnapshot) -> tuple[TaskQueue, list[FakeSnapshot]]:
    queue = TaskQueue.__new__(TaskQueue)
    queue.tasks = FakeQuery(list(rows))  # type: ignore[attr-defined]
    return queue, list(rows)


def task(
    task_id: str,
    status: str = "running",
    heartbeat_minutes_ago: float | None = 0.5,
    claimed_minutes_ago: float = 0.5,
) -> FakeSnapshot:
    now = datetime.now(UTC)
    return FakeSnapshot(
        task_id,
        {
            "status": status,
            "claimedAt": now - timedelta(minutes=claimed_minutes_ago),
            "heartbeatAt": (
                None
                if heartbeat_minutes_ago is None
                else now - timedelta(minutes=heartbeat_minutes_ago)
            ),
        },
    )


class TestALiveWorkerKeepsItsTask:
    def test_a_fresh_heartbeat_survives_however_long_the_task_has_run(self):
        """The property the whole daemon rests on.

        Claimed three hours ago, heartbeating thirty seconds ago: that is a two-hour Whisper
        run in progress, and releasing it would start it over — forever, since the next
        attempt takes just as long.
        """
        queue, rows = queue_with(
            task("long", claimed_minutes_ago=180, heartbeat_minutes_ago=0.5)
        )
        assert queue.release_stale() == 0
        assert rows[0].updates == []

    def test_a_heartbeat_just_inside_the_window_survives(self):
        minutes = STALE_AFTER.total_seconds() / 60
        queue, rows = queue_with(task("recent", heartbeat_minutes_ago=minutes - 1))
        assert queue.release_stale() == 0
        assert rows[0].updates == []


class TestADeadWorkerLosesIt:
    def test_a_stale_heartbeat_is_released(self):
        minutes = STALE_AFTER.total_seconds() / 60
        queue, rows = queue_with(task("dead", heartbeat_minutes_ago=minutes + 1))
        assert queue.release_stale() == 1
        assert rows[0].data["status"] == "pending"
        assert rows[0].data["claimedBy"] is None
        assert rows[0].data["claimedAt"] is None

    def test_both_claimed_and_running_are_swept(self):
        # A worker can die between claiming and starting; the task is `claimed` then, and
        # sweeping only `running` would strand it.
        minutes = STALE_AFTER.total_seconds() / 60 + 1
        queue, _ = queue_with(
            task("a", status="claimed", heartbeat_minutes_ago=minutes),
            task("b", status="running", heartbeat_minutes_ago=minutes),
        )
        assert queue.release_stale() == 2

    def test_a_pending_task_is_never_released(self):
        # It is not held by anybody; "releasing" it would only churn the document.
        queue, rows = queue_with(
            task("waiting", status="pending", heartbeat_minutes_ago=999)
        )
        assert queue.release_stale() == 0
        assert rows[0].updates == []


class TestItKeysOnTheHeartbeatAndNotTheClaim:
    def test_an_old_claim_with_a_live_heartbeat_is_not_released(self):
        """The regression that would return a long transcription to the queue mid-run.

        If the sweeper ever compared `claimedAt` instead, this row — claimed three hours ago,
        heartbeating now — would be released, and so would every video longer than ten
        minutes of Whisper. The distinction is invisible in production until somebody submits
        a long video, which is exactly when it is most expensive to discover.
        """
        queue, rows = queue_with(
            task("live", claimed_minutes_ago=180, heartbeat_minutes_ago=0.1)
        )
        assert queue.release_stale() == 0
        assert rows[0].updates == []

    def test_a_recent_claim_with_a_dead_heartbeat_is_released(self):
        # The mirror image: claimed a moment ago by a worker that died immediately. Keying on
        # the claim would leave it held for ten minutes after nobody was working on it.
        queue, rows = queue_with(
            task("crashed", claimed_minutes_ago=0.1, heartbeat_minutes_ago=999)
        )
        assert queue.release_stale() == 1
        assert rows[0].data["status"] == "pending"

    def test_a_task_with_no_heartbeat_at_all_is_left_alone(self):
        # Firestore's inequality does not return documents missing the field, so a task
        # written before heartbeats existed is not swept on every pass forever.
        queue, rows = queue_with(task("ancient", heartbeat_minutes_ago=None))
        assert queue.release_stale() == 0
        assert rows[0].updates == []
