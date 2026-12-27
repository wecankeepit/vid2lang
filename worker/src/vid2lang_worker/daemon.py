"""The run loop.

Long-lived and unattended: launchd on macOS, Task Scheduler on Windows. It claims one task
at a time, heartbeats while working, and shuts down on SIGINT/SIGTERM without abandoning a
claim. With no credentials it says exactly what is missing and exits 0 — a scaffold that
exits cleanly is easier to install than one that crashes on first run.
"""

from __future__ import annotations

import platform
import signal
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from types import FrameType

from . import owner as owner_module
from .config import Config
from .firestore import client
from .log import get
from .queue import Heartbeat, Task, TaskQueue
from .tasks import (
    HANDLERS,
    mark_run_failed,
    mark_transcript_failed,
    publish_interim,
    requeue_after_download_failure,
)
from .transcript import TranscriptUnavailable

log = get("daemon")

#: Task types this worker will claim — whatever it has a handler for. `filmot_corpus` is not
#: in there yet, and claiming a task with no handler would take it out of the queue only to
#: fail it.
SUPPORTED_TASK_TYPES = tuple(HANDLERS)

#: What the cloud worker may take: what is deterministic here and asks its model only through
#: the user's own OpenRouter connection. The transcript (whisper-1 for the words, the
#: translation after it); and the two eyes types, which cut the file here and ask for it as a
#: paid-only ask (no seats are built in cloud, so `seats_enabled` is False and the channel is
#: `["api"]`). The other types need the owner's Gemini key (`gemini_file_analyze`,
#: `gemini_web_reask`, `agentic_eyes`), a seat, or the owner's machine (`classify_motion`,
#: `render_pdf`, `align_captions`), so a task of those types aimed at `cloud` would be claimed
#: only to fail; leaving it pending is honest.
CLOUD_TASK_TYPES = ("transcript", "eyes_range", "eyes_overview")

#: Task types that move a run document's `stage`, and so must leave it `failed` rather than
#: mid-flight when the handler raises something it did not expect.
#:
#: `agentic_eyes` was missing, and the consequence was not a worse error message: the handler
#: sets `stage: "analyzing"` before it starts, nothing here wrote a failure, and nothing sweeps
#: `analyzing` — `retryDeferredRuns` takes `deferred` and `paused`, and `release_stale` only
#: returns *tasks* that stopped heartbeating. So the run sat in `analyzing` for good while the
#: task showed failed. Found when checking how the bloomwinnow video client classifies a
#: refusal: `BloomwinnowVideoError` is neither `EyesHeld` nor `EyesError`, so it re-raises
#: straight through `run_agentic_eyes_task`.
#:
#: `classify_motion` and `render_pdf` are absent deliberately. Neither owns a run stage, and
#: `render_pdf` documents why it must not touch the report when it fails.
RUN_OWNING_TASK_TYPES = ("gemini_file_analyze", "agentic_eyes")

#: How often to sweep for tasks a crashed worker left claimed, in poll cycles.
STALE_SWEEP_EVERY = 60

#: How many tasks to run at once when the owner's settings do not say.
#:
#: Mirrors DEFAULT_WHISPER_CONCURRENCY in packages/shared. Two, measured: a pair of
#: concurrent Whisper runs did 175 minutes of audio in 103 against 164 serial, and the
#: machine gave up another 330% of CPU when asked. Hardware-specific; three is untested.
DEFAULT_CONCURRENCY = 2

#: How often to bring the local mirror in step, in poll cycles.
#:
#: At the default five-second poll that is about every five minutes. The mirror is what makes
#: the corpus greppable offline, and a corpus that is only current when someone remembers to
#: run a command is not one.
MIRROR_SWEEP_EVERY = 60

#: How often to copy finished reports into Drive, in poll cycles.
#:
#: Ten times rarer than the mirror. A Drive round trip is a network call rather than a local
#: write, the copy is a convenience rather than the archive, and each pass reads the whole
#: `reports` collection to find what is behind — so it is worth doing tens of times a day and
#: not thousands. A report is in Drive within the hour; nobody is waiting at the folder.
DRIVE_SWEEP_EVERY = 600

#: How many reports one automatic Drive pass will copy.
#:
#: Bounded so the sweep cannot turn into three hundred uploads while a transcript waits for
#: one of the two worker threads. The first pass over an existing archive is `vid2lang-worker
#: drive sync`, run deliberately, where there is no queue to starve.
DRIVE_SWEEP_LIMIT = 10

#: How often to publish interim transcripts for pending work, in poll cycles.
#:
#: At the default five-second poll that is about every minute. Fetching captions takes
#: seconds, so a video queued behind hours of Whisper still gets a readable transcript almost
#: immediately, which is the whole point of the interim.
INTERIM_SWEEP_EVERY = 12

#: How often to refresh this worker's liveness document, in poll cycles.
#:
#: At the default five-second poll that is every minute, matching WORKER_HEARTBEAT_SECONDS
#: in packages/shared. It is a separate thing from a task heartbeat and the difference is the
#: whole reason it exists: a task heartbeat is only kept fresh while a task is claimed, so it
#: says "this work is still moving" and can never say "the worker is there". An idle healthy
#: mini and a mini that is switched off both have no task heartbeat at all.
WORKER_HEARTBEAT_EVERY = 12

#: Mirrors WORKER_HEARTBEAT_SECONDS in packages/shared/src/types/firestore.ts.
WORKER_HEARTBEAT_SECONDS = 60

#: Anything queued longer ago than this is treated as forgotten rather than pending.
#:
#: A Firestore queue holds work across a restart by design. That is the behaviour we want,
#: and it is also how restarting the worker "so it is ready" quietly became "drain whatever
#: accumulated overnight": a stale Twelve Labs retry from the calibration batch was claimed
#: within five seconds of startup on 2026-09-04 and had begun a 264 MB download before
#: anyone could look. Nothing was billed, but only because someone was watching.
STALE_TASK_SECONDS = 6 * 60 * 60


class Daemon:
    def __init__(self, config: Config, drain: bool = False) -> None:
        self.config = config
        self.drain = drain
        self._concurrency: int | None = None
        self.max_age = None if drain else STALE_TASK_SECONDS
        self.queue: TaskQueue | None = None
        self._stop = threading.Event()
        self._cycles = 0
        self._started_at = datetime.now(UTC)

    def request_stop(self, signum: int, _frame: FrameType | None = None) -> None:
        log.info("received %s, finishing current task then stopping", signal.Signals(signum).name)
        self._stop.set()

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self.request_stop)

    def report_queue(self) -> list[dict]:
        """Say what is waiting before claiming any of it, and say what will be skipped.

        Printed at startup, unconditionally. The point is that a person restarting the worker
        finds out what it is about to do *before* it does it, rather than from a log line
        after the download has started.
        """
        assert self.queue is not None
        try:
            pending = self.queue.pending()
        except Exception:  # noqa: BLE001 - a summary must never be why the worker will not start
            log.warning("could not list the pending queue; starting anyway", exc_info=True)
            return []
        self._log_content_blocks()

        if not pending:
            log.info("queue is empty")
            return pending

        log.info("%d task(s) waiting:", len(pending))
        for task in pending:
            age = task["ageSeconds"]
            age_text = f"{age / 3600:.1f}h" if age is not None else "unknown age"
            skipped = self.skip_reason(task)
            suffix = f"  SKIPPED: {skipped}" if skipped else ""
            log.info(
                "   %s  %s  video=%s  queued %s ago%s",
                task["taskId"],
                task["type"],
                task["videoId"],
                age_text,
                suffix,
            )
        return pending

    def _log_content_blocks(self) -> None:
        """Say how many videos Gemini has refused outright, if any.

        Printed at startup beside the queue because it is the number that decides whether a
        second vendor is ever worth building, and it is otherwise invisible without a
        hand-written Firestore query. Silent when there are none: a line saying "none" on
        every start is noise that trains people to skip the summary.

        Never fatal. `census` returns an empty count on any failure, for the same reason
        `summary` catches its own — a status read must not be why the worker will not start.
        """
        from .content_blocks import census

        assert self.queue is not None
        counted = census(self.queue.db)
        if not counted.total:
            return
        log.info("content blocks: %s", counted.summary())
        for video_id in counted.video_ids:
            log.info("   %s", video_id)

    def skip_reason(self, task: dict) -> str | None:
        """Why this task will not be claimed, or None if it will be."""
        if self.drain:
            return None
        age = task["ageSeconds"]
        if age is not None and age > STALE_TASK_SECONDS:
            return f"queued {age / 3600:.1f}h ago, older than {STALE_TASK_SECONDS / 3600:.0f}h"
        return None

    def claimable_types(self) -> tuple[str, ...]:
        """Every supported type.

        No type is held back any more. `--drain` still changes what is claimed, but by age
        rather than by type: see `skip_reason`.
        """
        return CLOUD_TASK_TYPES if self.config.cloud else SUPPORTED_TASK_TYPES

    def concurrency(self) -> int:
        """How many tasks to run at once, from the owner's settings.

        Read once at startup rather than per cycle: changing it mid-run would leave tasks
        in flight under the old value, and a worker whose parallelism drifts while it is
        working is harder to reason about than one that needs restarting to change.
        """
        if self._concurrency is not None:
            return self._concurrency
        if self.config.cloud:
            # A deployment fact (the instance's memory), not the owner's Mac setting.
            self._concurrency = self.config.cloud_concurrency
            return self._concurrency

        value = DEFAULT_CONCURRENCY
        try:
            assert self.queue is not None
            # The owner's, not any account's: how many tasks *this Mac* runs at once is a
            # property of the machine rather than a preference. (The key keeps its name from
            # when Whisper ran here.)
            setting = owner_module.settings(self.queue.db).get("whisperConcurrency")
            # `bool` is an `int` in Python, and `whisperConcurrency: true` would otherwise
            # read as 1 — a wrong-typed value quietly becoming a real choice.
            if isinstance(setting, int | float) and not isinstance(setting, bool) and setting >= 1:
                value = int(setting)
        except Exception:  # noqa: BLE001 - a settings lookup must not stop the worker
            log.debug("could not read whisperConcurrency; using %d", value, exc_info=True)

        self._concurrency = max(1, value)
        return self._concurrency

    def run_task(self, task: Task) -> None:
        """Run one claimed task to completion. Safe to call from a worker thread.

        Tasks share no model (none runs here), so two threads are as independent as the two
        separate processes the concurrency was first measured with.
        """
        assert self.queue is not None
        handler = HANDLERS.get(task.type)
        if handler is None:
            self.queue.fail(task, f"no handler for task type {task.type}")
            return

        self.queue.start(task)
        try:
            with Heartbeat(self.queue, task, self.config.heartbeat_seconds):
                handler(task, self.config, self.queue.db)
        except Exception as exc:  # noqa: BLE001 - one bad task must not stop the daemon
            if isinstance(exc, TranscriptUnavailable):
                #: A typed, expected outcome (no connection, a private video, too long): one
                #: line, not an ERROR with a traceback that reads as a bug.
                log.warning("task %s failed: %s: %s", task.task_id, exc.reason, str(exc)[:300])
            else:
                log.exception("task %s failed", task.task_id)
            self.queue.fail(task, str(exc))
            if task.type == "transcript":
                # `reason` the same way runs carry `kind`: typed by whatever raised, and
                # absent on anything that did not know — which `mark_transcript_failed`
                # turns into the retryable reason rather than guessing.
                mark_transcript_failed(
                    task, self.queue.db, str(exc), getattr(exc, "reason", None)
                )
                try:
                    requeue_after_download_failure(task, self.config, exc)
                except Exception:  # noqa: BLE001 - a re-queue must not hide the failure above
                    log.exception("could not re-queue %s", task.task_id)
            elif task.type in RUN_OWNING_TASK_TYPES:
                mark_run_failed(
                    task,
                    self.queue.db,
                    str(exc),
                    getattr(exc, "kind", "internal"),
                    #: The gateway's own reason, as the transcript branch above already does.
                    #: Carried as a field so the report route can name `link_unreadable`
                    #: rather than search the message for it.
                    reason=getattr(exc, "reason", None),
                )
            return

        self.queue.complete(task)

    def run(self, once: bool = False) -> int:
        """Poll until stopped, or — with ``once`` — drain whatever is queued and exit.

        The one-shot mode is what the end-to-end tests drive, and it is also how someone
        would run this from cron instead of as a daemon.
        """
        log.info("vid2lang worker %s starting", self.config.worker_id)
        log.info("project=%s config=%s", self.config.project_id, self.config.config_dir)

        for problem in self.config.problems:
            log.warning("%s", problem)

        if not self.config.can_claim_tasks:
            log.info(
                "no Firestore credentials, so there is no queue to poll. "
                "See worker/README.md for setup; exiting cleanly."
            )
            return 0

        try:
            self.queue = TaskQueue(self.config)
            client(self.config)
        except Exception as exc:  # noqa: BLE001
            log.error("cannot reach Firestore: %s", exc)
            return 1

        self.install_signal_handlers()

        # Before claiming anything, say what is there. A queue that survived a restart may
        # hold work nobody remembers queueing, and the first anyone knew about it last time
        # was a download already in progress.
        # The cloud worker does none of the machine's housekeeping: no mirror of the report
        # corpus, no Drive, no interim captions (a datacenter cannot fetch them), no
        # liveness document (it would make the machine look online to the planner), and it
        # does not release other workers' stale tasks.
        if self.config.cloud:
            try:
                self.queue.release_stale()
            except Exception:  # noqa: BLE001 - a housekeeping failure must not stop the work
                log.warning("could not release stale tasks", exc_info=True)
        else:
            self.report_queue()

            # And before starting on the first video, give every pending one a readable
            # transcript. Seconds each, and it means a batch's last video is not sitting with
            # no transcript at all while the queue works through the ones in front of it.
            self.sweep_interims()
            self.sweep_mirror()

        claimable = self.claimable_types()
        log.info(
            "polling every %.1fs for %s%s",
            self.config.poll_interval_seconds,
            ", ".join(claimable),
            ""
            if self.drain
            else f" (--drain to include tasks over {STALE_TASK_SECONDS / 3600:.0f}h old)",
        )

        workers = self.concurrency()
        if workers > 1:
            log.info("running up to %d tasks at once", workers)

        in_flight: set[Future[None]] = set()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vid2lang") as pool:
            while not self._stop.is_set():
                try:
                    if not self.config.cloud:
                        self._maybe_sweep_stale()
                        self._maybe_sweep_interims()
                        self._maybe_sweep_mirror()
                        self._maybe_sweep_drive()

                    in_flight = {f for f in in_flight if not f.done()}

                    claimed = 0
                    while len(in_flight) < workers:
                        task = self.queue.claim(
                            self.claimable_types(), max_age_seconds=self.max_age
                        )
                        if task is None:
                            break
                        in_flight.add(pool.submit(self.run_task, task))
                        claimed += 1

                    if not claimed and not in_flight:
                        if once:
                            # Sweep once more before leaving, and this is not belt and
                            # braces — without it a one-shot pass never syncs what it made.
                            #
                            # The sweeps run at the top of the loop, so on cycle 0 they see
                            # the queue as it was *before* anything ran. A pass that renders
                            # two PDFs therefore exits having swept Drive while those reports
                            # still had no current PDF, and `sync` skipped them for exactly
                            # the right reason. The next sweep is six hundred cycles away and
                            # `--once` never gets there.
                            #
                            # Left alone, anyone using `run --once` as a cron-style pass gets
                            # a Drive folder permanently one pass behind — always showing the
                            # previous run's work, always looking like it is working. Found
                            # by draining two render tasks and watching three Drive refreshes
                            # stay due afterwards.
                            if not self.config.cloud:
                                self.sweep_mirror()
                                self.sweep_drive()
                            log.info("queue is empty; --once, so stopping")
                            break
                        self._stop.wait(self.config.poll_interval_seconds)
                    elif not claimed:
                        # Work in flight but nothing new to take: wait briefly rather than
                        # spinning on an empty queue while two transcriptions run.
                        self._stop.wait(min(self.config.poll_interval_seconds, 2.0))
                except Exception:  # noqa: BLE001
                    log.exception("task loop failed; backing off")
                    if once:
                        return 1
                    self._stop.wait(self.config.poll_interval_seconds)

            # Let anything still running finish rather than abandoning a claimed task
            # mid-transcription, which would leave it for the stale sweeper to release.
            if in_flight:
                log.info("waiting for %d task(s) in flight", len(in_flight))
                wait(in_flight)

        log.info("stopped")
        return 0

    def sweep_interims(self) -> int:
        """Publish the automatic-caption transcript for every pending transcript task.

        Runs ahead of the Whisper queue rather than inside it. `publish_interim` refuses to
        touch a video that already has a transcript, so this never overwrites Whisper's work
        and never repeats itself.
        """
        assert self.queue is not None
        published = 0
        try:
            pending = self.queue.pending()
        except Exception:  # noqa: BLE001 - an interim sweep must not stop the worker
            log.debug("could not list pending tasks for the interim sweep", exc_info=True)
            return 0

        for task in pending:
            if task["type"] != "transcript" or not task["videoId"]:
                continue
            try:
                if publish_interim(task["videoId"], self.config, self.queue.db):
                    published += 1
            except Exception:  # noqa: BLE001 - one bad video must not stop the sweep
                log.warning("interim transcript failed for %s", task["videoId"], exc_info=True)

        if published:
            log.info("published %d interim transcript(s) ahead of the queue", published)
        return published

    def sweep_mirror(self) -> int:
        """Copy any report that has changed since last time. Quiet when nothing has."""
        assert self.queue is not None
        try:
            from .mirror import sync
            from .storage import storage_for

            result = sync(self.queue.db, storage_for(self.config), self.config.report_mirror)
        except Exception:  # noqa: BLE001 - a mirror sweep must never stop the worker
            log.warning("mirror sync failed; continuing", exc_info=True)
            return 0
        if result.written or result.failed:
            log.info("mirror at %s: %s", self.config.report_mirror, result)
        return result.written

    def _maybe_sweep_mirror(self) -> None:
        if self._cycles % MIRROR_SWEEP_EVERY == 0:
            self.sweep_mirror()

    def sweep_drive(self) -> int:
        """Copy finished reports into the chosen Drive folder, if one has been chosen.

        Silent and free when the feature is off, which is the default: `drive_sync.sync`
        returns before reading anything when no folder is set. Every failure inside it is
        already caught and parked with a reason on the report; the guard here is for the
        ones that are not — an unreachable network, a keyring that will not open — because a
        copy of a copy must never stop the worker.
        """
        assert self.queue is not None
        try:
            from .drive_sync import sync
            from .storage import storage_for

            result = sync(self.queue.db, storage_for(self.config), limit=DRIVE_SWEEP_LIMIT)
        except Exception:  # noqa: BLE001 - Drive must never stop the worker
            log.warning("drive sync failed; continuing", exc_info=True)
            return 0
        if result.uploaded or result.updated or result.failed:
            log.info("drive: %s", result)
        return result.uploaded + result.updated

    def _maybe_sweep_drive(self) -> None:
        if self._cycles % DRIVE_SWEEP_EVERY == 0:
            self.sweep_drive()

    def _maybe_sweep_interims(self) -> None:
        if self._cycles % INTERIM_SWEEP_EVERY == 0:
            self.sweep_interims()
        # There was an unconditional `self.sweep_mirror()` here, which made
        # MIRROR_SWEEP_EVERY decorative: the mirror ran on every poll instead of every
        # sixtieth. It streamed all 48 report documents every five seconds — around 830,000
        # Firestore reads a day from a worker sitting idle, for a directory that changes
        # when a report is written. `_maybe_sweep_mirror` below is the one that should run
        # it, and does.

    def _maybe_beat(self) -> None:
        """Refresh this worker's liveness document.

        **Never fatal, and never retried.** This exists so a reader can tell an idle worker
        from an absent one; a worker that stops working because it could not write a status
        document has made the thing it was reporting on worse. A missed beat is covered by
        the staleness threshold being three intervals wide.
        """
        if self._cycles % WORKER_HEARTBEAT_EVERY != 1:
            return
        if self.queue is None:
            return
        try:
            self.queue.db.collection("workers").document(platform.node()).set(
                {
                    "workerId": self.config.worker_id,
                    "lastSeenAt": datetime.now(UTC),
                    "startedAt": self._started_at,
                    **({"machineId": self.config.machine_id} if self.config.machine_id else {}),
                },
                merge=True,
            )
        except Exception:  # noqa: BLE001 - see above
            log.warning("could not refresh the worker heartbeat", exc_info=True)

    def _maybe_sweep_stale(self) -> None:
        assert self.queue is not None
        self._cycles += 1
        self._maybe_beat()
        if self._cycles % STALE_SWEEP_EVERY != 1:
            return
        released = self.queue.release_stale()
        if released:
            log.info("released %d stale task(s)", released)
