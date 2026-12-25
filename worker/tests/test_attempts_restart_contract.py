"""`attempts` rises once per claim, and a stale release leaves it alone.

Functions starts one cloud execution per `attempts` value (`startCloudJob`: it records
`cloudExecution.attempt` and starts another when the task is pending with a different `attempts`).
The record is made while the task is pending, so it lags the claim's increment by one: a task the
stale release returns to pending always has `attempts` ahead of the record, and that starts
another execution. The release must NOT bump it as well: `attempts` is also a budget
(`align_captions` gives up after a few), and a second increment per lost worker would spend it
twice.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from google.cloud import firestore
from test_release_stale import STALE_AFTER, queue_with, task

from vid2lang_worker.queue import TaskQueue


class Tx:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def update(self, _ref: Any, fields: dict[str, Any]) -> None:
        self.updates.append(fields)


def claim(data: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setattr(firestore, "transactional", lambda fn: fn)
    tx = Tx()
    queue = TaskQueue.__new__(TaskQueue)
    queue.db = SimpleNamespace(transaction=lambda: tx)  # type: ignore[attr-defined]
    queue.config = SimpleNamespace(runner="cloud", worker_id="w")  # type: ignore[attr-defined]
    ref = SimpleNamespace(get=lambda transaction=None: SimpleNamespace(
        id="t1", to_dict=lambda: dict(data)))
    assert queue._try_claim(ref) is not None  # type: ignore[arg-type]
    return tx.updates


def test_a_claim_adds_one_to_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    [fields] = claim({"status": "pending", "runner": "cloud", "attempts": 2}, monkeypatch)
    assert isinstance(fields["attempts"], firestore.Increment) and fields["attempts"].value == 1


def test_a_stale_release_does_not_touch_attempts() -> None:
    minutes = STALE_AFTER.total_seconds() / 60 + 1
    queue, rows = queue_with(task("dead", status="claimed", heartbeat_minutes_ago=minutes))
    assert queue.release_stale() == 1
    assert all("attempts" not in patch for patch in rows[0].updates)
