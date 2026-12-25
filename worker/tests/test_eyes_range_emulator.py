"""eyes_range against the real Firestore emulator: the transaction is the fence.

The unit tests drive a fake transaction, which can only prove the code asks the right question.
Whether a stale attempt really writes nothing is Firestore's to answer, so these run against its
emulator and are skipped without one:

    scripts/emulators.sh emulators:exec --only firestore \\
        "worker/.venv/bin/python -m pytest worker/tests/test_eyes_range_emulator.py"
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest
from google.cloud import firestore

pytestmark = pytest.mark.skipif(
    not os.environ.get("FIRESTORE_EMULATOR_HOST") or shutil.which("ffmpeg") is None,
    reason="needs the Firestore emulator (FIRESTORE_EMULATOR_HOST) and ffmpeg",
)

from test_eyes_range import (  # noqa: E402
    EYES_ID,
    SOUND_ANSWER,
    FakeGateway,
    Harness,
    job,
    range_answer,
    request,
    source,  # noqa: F401 - the module-scoped fixture
)

from vid2lang_worker import budget, eyes_range  # noqa: E402


@pytest.fixture
def db() -> Any:
    client = firestore.Client(project="demo-vid2lang")
    for name in ("eyesRequests", "eyesSpend"):
        for doc in client.collection(name).stream():
            doc.reference.delete()
    return client


@pytest.fixture(autouse=True)
def cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget, "cap_for", lambda _db, _engine: 25.0)


def seed(db: Any, attempt: int = 1, status: str = "queued") -> Any:
    ref = db.collection("eyesRequests").document(EYES_ID)
    ref.set(
        {
            "eyesId": EYES_ID, "ownerUid": "owner1", "attempt": attempt, "generation": 1,
            "status": status, "startedAt": None, "request": request(),
        }
    )
    return ref


class TestTheFenceOnRealFirestore:
    def test_claim_marks_running_once_and_bumps_generation(self, db: Any) -> None:
        ref = seed(db)
        doc = eyes_range.Store(db, EYES_ID, 1).claim()
        assert doc is not None
        after = ref.get().to_dict()
        assert after["status"] == "running" and after["generation"] == 2
        assert after["startedAt"] is not None and after["updatedAt"] is not None

    def test_a_stale_attempt_cannot_claim_or_write(self, db: Any) -> None:
        ref = seed(db, attempt=2)
        store = eyes_range.Store(db, EYES_ID, 1)
        assert store.claim() is None
        with pytest.raises(eyes_range.Superseded):
            store.write({"windows": [{"start": 0}]})
        after = ref.get().to_dict()
        assert after["status"] == "queued" and after["generation"] == 1 and "windows" not in after

    def test_a_terminal_request_refuses_further_writes(self, db: Any) -> None:
        seed(db)
        store = eyes_range.Store(db, EYES_ID, 1)
        store.claim()
        store.fail({"failure": {"reason": "invalid_output", "message": "x", "windows": []}})
        with pytest.raises(eyes_range.Superseded):
            store.write({"windows": []})
        with pytest.raises(eyes_range.Superseded):
            store.done({"result": {}})

    def test_the_attempt_moving_on_between_two_writes_stops_the_old_one(self, db: Any) -> None:
        ref = seed(db)
        store = eyes_range.Store(db, EYES_ID, 1)
        store.claim()
        store.write({"windows": [{"start": 0.0}]})
        ref.update({"attempt": 2})  # a newer attempt, status untouched: only the fence can tell
        with pytest.raises(eyes_range.Superseded):
            store.write({"windows": [{"start": 99.0}]})
        assert ref.get().to_dict()["windows"] == [{"start": 0.0}]

    def test_writes_racing_the_attempt_bump_stop_for_good_once_it_lands(self, db: Any) -> None:
        """A writer in a loop and Functions bumping the attempt from another thread. Firestore
        serialises them: writes before the bump land, and from the first refusal on every one
        is refused -- never an applied write after the document moved on."""
        ref = seed(db)
        store = eyes_range.Store(db, EYES_ID, 1)
        store.claim()
        outcomes: list[str] = []
        bump = threading.Thread(
            target=lambda: ref.update({"attempt": 2}), daemon=True
        )
        for i in range(40):
            if i == 5:
                bump.start()
            try:
                store.write({"windows": [{"start": float(i)}]})
                outcomes.append("applied")
            except eyes_range.Superseded:
                outcomes.append("refused")
        bump.join()
        first = outcomes.index("refused") if "refused" in outcomes else len(outcomes)
        assert "refused" in outcomes, "the bump must land inside 40 writes"
        assert all(o == "refused" for o in outcomes[first:]), outcomes
        final = ref.get().to_dict()
        assert final["attempt"] == 2
        assert final["windows"] == [{"start": float(first - 1)}], "the last applied write stands"

    def test_eyes_spend_is_rewritten_not_summed(self, db: Any) -> None:
        seed(db)
        store = eyes_range.Store(db, EYES_ID, 1)
        store.record_spend("owner1", 0.4, False)
        store.record_spend("owner1", 0.9, True)
        doc = db.collection("eyesSpend").document(f"{EYES_ID}__1").get().to_dict()
        assert doc["paidUsd"] == pytest.approx(0.9) and doc["billUncertain"] is True
        assert doc["month"] == budget.eyes_month()
        assert budget.eyes_spent_this_month_usd(db) == pytest.approx(0.9)
        assert budget.eyes_spent_this_month_usd(db, exclude_doc_id=f"{EYES_ID}__1") == 0.0


class _Proxy:
    """A document reference whose `get` is replaced; everything else is the real one."""

    def __init__(self, ref: Any, get: Any) -> None:
        self._ref, self.get = ref, get

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ref, name)


def test_a_whole_request_runs_to_done_on_the_emulator(db: Any, source: Path) -> None:  # noqa: F811
    ref = seed(db)
    harness = Harness(db, FakeGateway(job(range_answer(21.0)), job(SOUND_ANSWER)), source)
    harness.run()
    doc = ref.get().to_dict()
    assert doc["status"] == "done" and doc["finishedAt"] is not None
    assert doc["result"]["shots"][0]["start"] == 5.0
    assert doc["windows"][0]["madeFrom"]["clip"]["startSeconds"] == 4.0
    assert doc["generation"] >= 4, "claim, window, done: each bumped it"
