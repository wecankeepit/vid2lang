"""What `claim` looks at before deciding the queue is empty.

The bug this file exists for: the age cutoff that keeps the worker from taking forgotten work
is applied after the query, and the query used to stop at five candidates. Five stale tasks
at the head of the queue therefore hid everything behind them — the worker logged "queue is
empty" every five seconds while a task queued a minute ago sat ninth in line. Found in
production, with eight stale tasks from earlier in the week doing exactly that to a freshly
queued `render_pdf`.

The cutoff cannot simply move into the query: `createdAt` is a Timestamp from the Cloud
Functions and an ISO string from the emulator's REST helper, and an inequality against a
datetime would silently drop every one of the latter. So the claim pages instead, and these
tests are about the paging.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from vid2lang_worker.queue import CLAIM_PAGE, MAX_CLAIM_SCAN, Task, TaskQueue


@dataclass
class FakeSnapshot:
    id: str
    data: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.data

    @property
    def reference(self) -> FakeSnapshot:
        return self


@dataclass
class FakeQuery:
    """Enough of the Firestore query surface for `claim`, and no more.

    Ordering is by `createdAt` because that is the only ordering `claim` asks for; a fake
    that accepted any `order_by` and ignored it would make the paging test pass by accident.
    """

    rows: list[FakeSnapshot]
    _after: FakeSnapshot | None = None
    _limit: int | None = None

    def where(self, filter: Any = None) -> FakeQuery:  # noqa: A002 - matches the real name
        return self

    def order_by(self, field_path: str) -> FakeQuery:
        assert field_path == "createdAt"
        return self

    def start_after(self, cursor: FakeSnapshot) -> FakeQuery:
        return FakeQuery(self.rows, _after=cursor, _limit=self._limit)

    def limit(self, count: int) -> FakeQuery:
        return FakeQuery(self.rows, _after=self._after, _limit=count)

    def stream(self) -> list[FakeSnapshot]:
        rows = self.rows
        if self._after is not None:
            index = next(i for i, r in enumerate(rows) if r.id == self._after.id)
            rows = rows[index + 1 :]
        return rows[: self._limit] if self._limit else rows


@dataclass
class FakeQueue(TaskQueue):
    """A `TaskQueue` with the query replaced and claiming reduced to "did it try?"."""

    rows: list[FakeSnapshot] = field(default_factory=list)
    attempted: list[str] = field(default_factory=list)
    claimable: set[str] = field(default_factory=set)

    def __init__(
        self, rows: list[FakeSnapshot], claimable: set[str], runner: str | None = None
    ) -> None:
        self.config = SimpleNamespace(runner=runner)  # type: ignore[assignment]
        self.rows = rows
        self.attempted = []
        self.claimable = claimable

    @property
    def tasks(self) -> FakeQuery:  # type: ignore[override]
        return FakeQuery(self.rows)

    def _try_claim(self, ref: FakeSnapshot) -> Any:  # type: ignore[override]
        self.attempted.append(ref.id)
        if ref.id not in self.claimable:
            return None
        # A real Task, not a sentinel: `claim` logs `task.type` on the way out, and a stub
        # that only carried an id would make this fake disagree with the code it is testing.
        return Task(task_id=ref.id, type="render_pdf", video_id="vid", job_id=None, run_id=None)


def rows(*specs: tuple[str, float]) -> list[FakeSnapshot]:
    """Snapshots in `createdAt` order, oldest first, from (id, age in hours) pairs."""
    now = datetime.now(UTC)
    return [
        FakeSnapshot(
            id=task_id,
            data={"type": "render_pdf", "createdAt": now - timedelta(hours=age)},
        )
        for task_id, age in sorted(specs, key=lambda s: -s[1])
    ]


SIX_HOURS = 6 * 3600


def test_a_fresh_task_behind_a_page_of_stale_ones_is_still_claimed():
    """The regression. Every stale task fits in the first page; the fresh one does not."""
    stale = [(f"old{i}", 48.0) for i in range(CLAIM_PAGE + 3)]
    queue = FakeQueue(rows(*stale, ("fresh", 0.1)), claimable={"fresh"})

    assert queue.claim(types=("render_pdf",), max_age_seconds=SIX_HOURS).task_id == "fresh"
    # The stale ones are skipped rather than attempted: claiming them is the thing the cutoff
    # exists to prevent, and an attempt would be a claim under a racing worker.
    assert queue.attempted == ["fresh"]


def test_a_stale_task_is_taken_when_nothing_holds_it_back():
    queue = FakeQueue(rows(("old1", 48.0)), claimable={"old1"})
    assert queue.claim(types=("render_pdf",), max_age_seconds=None).task_id == "old1"


def test_a_queue_of_only_stale_tasks_reports_nothing():
    queue = FakeQueue(rows(("old1", 48.0), ("old2", 40.0)), claimable={"old1", "old2"})
    assert queue.claim(types=("render_pdf",), max_age_seconds=SIX_HOURS) is None
    assert queue.attempted == []


def test_a_task_whose_age_cannot_be_read_stays_claimable():
    """Unknown is not old.

    The emulator writes `createdAt` as an ISO string and a hand-written task may have no
    usable value at all. Treating that as old would make the worker skip it forever, and the
    string case is what the whole post-filter exists for.
    """
    now = datetime.now(UTC)
    snapshots = [
        FakeSnapshot("iso", {"type": "render_pdf", "createdAt": now.isoformat()}),
        FakeSnapshot("none", {"type": "render_pdf", "createdAt": None}),
    ]
    for snapshot in snapshots:
        queue = FakeQueue([snapshot], claimable={snapshot.id})
        claimed = queue.claim(types=("render_pdf",), max_age_seconds=SIX_HOURS)
        assert claimed is not None and claimed.task_id == snapshot.id


def test_the_scan_is_bounded():
    """A queue larger than the cap costs a bounded number of reads, not a growing one."""
    stale = [(f"old{i}", 48.0) for i in range(MAX_CLAIM_SCAN + CLAIM_PAGE * 2)]
    queue = FakeQueue(rows(*stale), claimable=set())
    assert queue.claim(types=("render_pdf",), max_age_seconds=SIX_HOURS) is None


def test_naming_no_types_claims_nothing():
    queue = FakeQueue(rows(("fresh", 0.1)), claimable={"fresh"})
    assert queue.claim(types=(), max_age_seconds=SIX_HOURS) is None
    assert queue.attempted == []


# === the `runner` field (multi-user stage 1) =============================================


def aimed(*specs: tuple[str, str | None]) -> list[FakeSnapshot]:
    """Snapshots from (id, runner) pairs; `None` leaves the field off, as every task is today."""
    now = datetime.now(UTC)
    out = []
    for i, (task_id, runner) in enumerate(specs):
        data: dict[str, Any] = {"type": "render_pdf", "createdAt": now - timedelta(minutes=10 - i)}
        if runner is not None:
            data["runner"] = runner
        out.append(FakeSnapshot(id=task_id, data=data))
    return out


class TestRunner:
    def test_a_task_that_names_no_runner_is_taken_by_the_mini(self) -> None:
        """Every task there is today. This is the line that keeps the owner's behaviour."""
        queue = FakeQueue(aimed(("t1", None)), claimable={"t1"}, runner=None)
        assert queue.claim(types=("render_pdf",)).task_id == "t1"

    def test_the_mini_leaves_a_task_aimed_at_another_machine_pending(self) -> None:
        queue = FakeQueue(aimed(("t1", "local:laptop")), claimable={"t1"}, runner=None)
        assert queue.claim(types=("render_pdf",)) is None
        assert queue.attempted == [], "not even a claim attempt: the task stays pending"

    def test_a_machine_takes_a_task_aimed_at_it(self) -> None:
        queue = FakeQueue(aimed(("t1", "local:laptop")), claimable={"t1"}, runner="local:laptop")
        assert queue.claim(types=("render_pdf",)).task_id == "t1"

    def test_a_machine_takes_a_task_that_names_nobody(self) -> None:
        queue = FakeQueue(aimed(("t1", None)), claimable={"t1"}, runner="local:laptop")
        assert queue.claim(types=("render_pdf",)).task_id == "t1"

    def test_a_machine_leaves_a_task_aimed_at_a_different_one(self) -> None:
        queue = FakeQueue(aimed(("t1", "local:other")), claimable={"t1"}, runner="local:laptop")
        assert queue.claim(types=("render_pdf",)) is None

    def test_a_task_aimed_elsewhere_does_not_hide_the_one_behind_it(self) -> None:
        queue = FakeQueue(
            aimed(("theirs", "local:laptop"), ("anyones", None)),
            claimable={"theirs", "anyones"},
            runner=None,
        )
        assert queue.claim(types=("render_pdf",)).task_id == "anyones"
        assert queue.attempted == ["anyones"]

    def test_an_empty_or_cloud_runner_is_not_the_minis_either(self) -> None:
        """A cloud worker (stage 4) will have its own value; the mini never takes it."""
        for named in ("cloud:run-1", "local:"):
            queue = FakeQueue(aimed(("t1", named)), claimable={"t1"}, runner=None)
            assert queue.claim(types=("render_pdf",)) is None, named

    def test_the_rule_is_applied_without_a_new_query(self) -> None:
        """No composite index: the filter is in Python after the existing query."""
        import inspect

        from vid2lang_worker import queue as queue_module

        source = inspect.getsource(queue_module.TaskQueue.claim)
        assert '"runner"' not in source, "a runner filter in the query needs a new index"
