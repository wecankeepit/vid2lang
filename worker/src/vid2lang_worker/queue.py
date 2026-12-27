"""The Firestore task queue.

Claiming is a transaction: read a ``pending`` task, write ``claimed`` with this worker's id,
commit. Two workers racing for the same document means one transaction fails and retries,
which is the point. A claimed task carries a heartbeat; a task whose heartbeat has gone
stale is released back to ``pending``, which is how a crashed worker's work gets picked up.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from google.api_core import exceptions as gcloud_exceptions
from google.cloud import firestore

from .config import RUNNER_CLOUD, Config
from .firestore import client
from .log import get

log = get("queue")

#: The default set `claim()` will take when a caller does not name one — iterating a queue,
#: mostly, which is what the tests do.
#:
#: Not the authority on what this worker can run: the daemon derives that from `HANDLERS` in
#: `tasks`, so a new task type with a handler is claimable the moment it exists. This list
#: cannot be derived the same way, because `tasks` imports `Task` from here. It is kept in
#: step by hand, and the cost of forgetting is that `for task in queue` silently skips a
#: type — which is how `classify_motion` and `render_pdf` came to be missing from it.
TASK_TYPES = (
    "transcript",
    "align_captions",
    "filmot_corpus",
    "gemini_file_analyze",
    "gemini_web_reask",
    "agentic_eyes",
    "eyes_range",
    "eyes_overview",
    "classify_motion",
    "render_pdf",
)

#: How many pending tasks `claim` reads per round trip, and how many it will look at in total
#: before giving up on a poll. The cap is there so a queue full of stale work costs a bounded
#: number of reads every five seconds rather than a growing one; 200 is far more than this
#: project will ever have pending, and a queue past it is a thing to be told about.
CLAIM_PAGE = 20
MAX_CLAIM_SCAN = 200

#: Flipped to True when the methods below stop raising. The daemon reads it so a fresh
#: install runs to a clean exit rather than crashing on its first poll.
IMPLEMENTED = True

#: A claim older than this with no heartbeat is treated as abandoned. Generous, because the
#: cost of releasing a task a slow worker still holds is doing the work twice.
STALE_AFTER = timedelta(minutes=10)


@dataclass
class Task:
    task_id: str
    type: str
    video_id: str | None
    job_id: str | None
    run_id: str | None
    payload: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    #: Whose task this is, when Functions says (`uid`). None is the deployment's owner, which is
    #: every task written before multi-user. It picks whose OpenRouter connection may answer.
    uid: str | None = None
    #: Where this task was aimed (`cloud`, `local:<id>`), or None for "anyone's". Kept so that
    #: follow-up work the worker queues goes to the same place and for the same user.
    runner: str | None = None

    @classmethod
    def from_doc(cls, doc: firestore.DocumentSnapshot) -> Task:
        data = doc.to_dict() or {}
        return cls(
            task_id=doc.id,
            type=data.get("type", ""),
            video_id=data.get("videoId"),
            job_id=data.get("jobId"),
            run_id=data.get("runId"),
            payload=data.get("payload") or {},
            attempts=int(data.get("attempts") or 0),
            uid=data.get("uid") if isinstance(data.get("uid"), str) and data["uid"] else None,
            runner=data.get("runner")
            if isinstance(data.get("runner"), str) and data["runner"]
            else None,
        )


def runner_may_claim(data: dict[str, Any], runner: str | None) -> bool:
    """Whether a daemon whose own `runner` value is `runner` may take this task.

    A task with no `runner` is anyone's, which is every task written before multi-user and
    every task now. One that names a runner is for that runner alone: a task aimed at
    `local:laptop` is left pending for the laptop's daemon rather than taken by the mini, and
    a daemon with no machine id (the mini) takes nothing that is aimed at someone.

    Applied after the query, in Python, on purpose: a `runner` filter in the query would need
    a composite index that does not exist, and an inequality or `in` on a field most documents
    lack would hide the very tasks it has to keep.
    """
    named = data.get("runner")
    if runner == RUNNER_CLOUD:
        return named == RUNNER_CLOUD
    return not named or named == runner


def _as_datetime(value: Any) -> datetime | None:
    """A task's `createdAt` as a datetime, or None when it is not one.

    Not every writer stores a Firestore Timestamp here: the emulator's REST helper writes an
    ISO string, and a hand-written task may have neither. An age we cannot compute is
    unknown, not old — and getting that wrong is worse than it sounds, because comparing a
    string to a datetime raises and the exception came out of `claim`, which stopped the
    worker taking any task at all.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _is_due(data: dict[str, Any], now: datetime | None = None) -> bool:
    """Whether a pending task may be claimed yet.

    `notBefore` is how deferred work waits. A re-alignment queued because the aligner was down
    must not be claimed again immediately: it would fail the same way, re-queue, and spin.

    **A `notBefore` we cannot read means due, not never.** The opposite reading strands the task
    where nothing will ever claim it and nothing reports it as stuck -- invisible work, which is
    exactly the failure the age cutoff above was written to avoid. Running early is recoverable:
    the attempt fails and defers again, and `attempts` makes the spinning visible.
    """
    raw = data.get("notBefore")
    if raw is None:
        return True
    due = _as_datetime(raw)
    if due is None:
        return True
    return due <= (now or datetime.now(UTC))


class TaskQueue:
    """A handle on ``tasks/`` in Firestore."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.db = client(config)
        self.tasks = self.db.collection("tasks")

    def pending(self, limit: int = 50) -> list[dict[str, Any]]:
        """Every task waiting to be claimed, oldest first, with its age.

        Read for the startup summary rather than for claiming. A Firestore queue holds work
        across a restart by design, which is what we want — but it means starting the worker
        can silently mean draining whatever accumulated while it was down, within seconds and
        before anyone has looked.
        """
        now = datetime.now(UTC)
        out: list[dict[str, Any]] = []
        # Ordered in Python rather than by Firestore. `status == ... order_by createdAt`
        # needs its own composite index, and a summary whose whole job is to make startup
        # safer must not be the thing that requires a deploy before the worker can start.
        for doc in (
            self.tasks.where(filter=firestore.FieldFilter("status", "==", "pending"))
            .limit(limit)
            .stream()
        ):
            data = doc.to_dict() or {}
            created = _as_datetime(data.get("createdAt"))
            age = (now - created).total_seconds() if created else None
            out.append(
                {
                    "taskId": doc.id,
                    "type": data.get("type", ""),
                    "videoId": data.get("videoId"),
                    "createdAt": created,
                    "ageSeconds": age,
                    #: Deferred work is pending but not claimable. Counting it as waiting would
                    #: make the startup summary report work the worker is deliberately not
                    #: going to take yet, which is the opposite of what that summary is for.
                    "deferred": not _is_due(data, now),
                }
            )
        out.sort(key=lambda t: t["ageSeconds"] if t["ageSeconds"] is not None else -1, reverse=True)
        return out

    def claim(
        self,
        types: tuple[str, ...] = TASK_TYPES,
        max_age_seconds: float | None = None,
    ) -> Task | None:
        """Claim the oldest pending task of an accepted type, or return None.

        Candidates are read outside the transaction and then confirmed inside it. Firestore
        transactions cannot run a query, so the read-then-confirm is the shape available;
        the confirmation is what makes the race safe, not the query.

        `max_age_seconds` skips work that has been waiting long enough to have been
        forgotten. It filters rather than failing: an old task stays pending and visible, so
        `--drain` can still take it deliberately.
        """
        if not types:
            return None

        cutoff = (
            datetime.now(UTC) - timedelta(seconds=max_age_seconds)
            if max_age_seconds is not None
            else None
        )

        base = (
            self.tasks.where(filter=firestore.FieldFilter("status", "==", "pending"))
            .where(filter=firestore.FieldFilter("type", "in", list(types)))
            .order_by("createdAt")
        )

        # Paged rather than a single `limit`, and this is the whole point of the loop.
        #
        # The age cutoff is applied here rather than in the query, because `createdAt` is not
        # always a Timestamp — the emulator's REST helper writes an ISO string — and an
        # inequality against a datetime would silently exclude every one of those. But a
        # post-filter under a fixed limit starves: with five stale tasks at the head of the
        # queue, a fresh task behind them is never even looked at, and the daemon reports an
        # empty queue while work sits in it. That is not hypothetical — eight stale tasks
        # from earlier in the week were doing exactly that, and a newly queued `render_pdf`
        # was ninth in line and invisible.
        scanned = 0
        cursor: firestore.DocumentSnapshot | None = None
        while scanned < MAX_CLAIM_SCAN:
            page = base.start_after(cursor).limit(CLAIM_PAGE) if cursor else base.limit(CLAIM_PAGE)
            batch = list(page.stream())
            if not batch:
                return None

            for candidate in batch:
                scanned += 1
                data = candidate.to_dict() or {}
                if cutoff is not None:
                    created = _as_datetime(data.get("createdAt"))
                    # An age we cannot compute is unknown, not old: a task with no usable
                    # `createdAt` stays claimable rather than being quietly skipped forever.
                    if created is not None and created < cutoff:
                        continue
                if not _is_due(data):
                    continue
                if not runner_may_claim(data, self.config.runner):
                    continue
                task = self._try_claim(candidate.reference)
                if task is not None:
                    log.info("claimed %s (%s)", task.task_id, task.type)
                    return task

            cursor = batch[-1]
            if len(batch) < CLAIM_PAGE:
                return None

        log.warning(
            "scanned %d pending task(s) without finding one to claim; "
            "run with --drain to take the older ones",
            scanned,
        )
        return None

    def _try_claim(self, ref: firestore.DocumentReference) -> Task | None:
        transaction = self.db.transaction()

        @firestore.transactional
        def attempt(tx: firestore.Transaction) -> Task | None:
            snapshot = ref.get(transaction=tx)
            data = snapshot.to_dict() or {}
            if data.get("status") != "pending":
                return None
            if not runner_may_claim(data, self.config.runner):
                return None
            now = datetime.now(UTC)
            tx.update(
                ref,
                {
                    "status": "claimed",
                    "claimedBy": self.config.worker_id,
                    "claimedAt": now,
                    "heartbeatAt": now,
                    "attempts": firestore.Increment(1),
                    "error": None,
                },
            )
            return Task.from_doc(snapshot)

        try:
            return attempt(transaction)
        except gcloud_exceptions.Aborted:
            # Another worker won the race. Nothing went wrong; try the next candidate.
            return None

    def enqueue(
        self,
        task_type: str,
        *,
        video_id: str | None = None,
        run_id: str | None = None,
        job_id: str | None = None,
        payload: dict[str, Any] | None = None,
        not_before: datetime | None = None,
        runner: str | None = None,
        uid: str | None = None,
    ) -> str:
        """Queue work, optionally not claimable until `not_before`.

        `runner` and `uid` are the claiming task's own, passed on by anything queueing a
        follow-up of it: a follow-up with neither would be claimed by the mini and run on the
        owner's seats, for a cloud task that belongs to someone else.

        The worker queues its own follow-up work here -- a re-alignment after the aligner was
        unavailable. Functions queue the rest.
        """
        doc = self.tasks.document()
        body: dict[str, Any] = {
            "type": task_type,
            "status": "pending",
            "createdAt": datetime.now(UTC),
            "videoId": video_id,
            "runId": run_id,
            "jobId": job_id,
            "payload": payload or {},
            "attempts": 0,
        }
        if not_before is not None:
            body["notBefore"] = not_before
        if runner:
            body["runner"] = runner
        if uid:
            body["uid"] = uid
        doc.set(body)
        log.info(
            "queued %s (%s)%s",
            doc.id,
            task_type,
            f" not before {not_before.isoformat()}" if not_before else "",
        )
        return doc.id

    def start(self, task: Task) -> None:
        self.tasks.document(task.task_id).update(
            {"status": "running", "heartbeatAt": datetime.now(UTC)}
        )

    def heartbeat(self, task: Task) -> None:
        self.tasks.document(task.task_id).update({"heartbeatAt": datetime.now(UTC)})

    def complete(self, task: Task) -> None:
        self.tasks.document(task.task_id).update(
            {"status": "done", "heartbeatAt": datetime.now(UTC), "error": None}
        )
        log.info("completed %s", task.task_id)

    def fail(self, task: Task, error: str) -> None:
        self.tasks.document(task.task_id).update(
            {"status": "failed", "heartbeatAt": datetime.now(UTC), "error": error[:2000]}
        )
        log.error("failed %s: %s", task.task_id, error[:500])

    def release_stale(self) -> int:
        """Return tasks whose worker stopped heartbeating to ``pending``."""
        cutoff = datetime.now(UTC) - STALE_AFTER
        released = 0
        for status in ("claimed", "running"):
            stale = (
                self.tasks.where(filter=firestore.FieldFilter("status", "==", status))
                .where(filter=firestore.FieldFilter("heartbeatAt", "<", cutoff))
                .limit(20)
                .stream()
            )
            for doc in stale:
                doc.reference.update({"status": "pending", "claimedBy": None, "claimedAt": None})
                released += 1
                log.warning("released stale task %s", doc.id)
        return released

    def __iter__(self) -> Iterator[Task]:
        while (task := self.claim()) is not None:
            yield task


class Heartbeat:
    """Keep a claimed task's heartbeat fresh while long work runs.

    Downloading and transcribing an hour of video takes minutes, and without this the task
    would look abandoned to `release_stale` and be picked up a second time.
    """

    def __init__(self, queue: TaskQueue, task: Task, interval_seconds: float) -> None:
        self.queue = queue
        self.task = task
        self.interval = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Heartbeat:
        self._thread = threading.Thread(target=self._beat, daemon=True, name="heartbeat")
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _beat(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.queue.heartbeat(self.task)
            except Exception:  # noqa: BLE001 - a lost heartbeat must not kill the work
                log.warning("heartbeat failed for %s", self.task.task_id, exc_info=True)
                time.sleep(1)
