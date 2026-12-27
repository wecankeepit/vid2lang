"""an API caller's eyes spend is part of the Gemini month: one pool, one cap .

The case: $20 of runs plus $4 of `eyesSpend` refuses a $2.85 window against $25,
while a seat still answers it. Either figure alone leaves room ($22.85 and $26.85 -> the sum
is what refuses), so the test fails if eyesSpend is left out of the month.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from test_eyes_ledger import FakeDb, FakeRunRef

from vid2lang_worker import budget

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
CAP = 25.0
WINDOW = 2.85  # three times the $0.95 estimate of a 300 s window


@pytest.fixture(autouse=True)
def the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget, "cap_for", lambda _db, _engine: CAP)


def month(runs: float, *spends: tuple[str, str, float]) -> FakeDb:
    db = FakeDb(
        [{"runId": "r", "stage": "done", "engine": "gemini", "usage": {"estimatedCostUsd": runs}}]
    )
    db.eyes_spend = [
        {"id": doc_id, "month": m, "paidUsd": paid} for doc_id, m, paid in spends
    ]
    return db


def test_the_month_adds_what_eyes_requests_billed() -> None:
    db = month(20.0, ("e1__1", "2026-12", 4.0))
    assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(24.0)


def test_runs_plus_eyes_spend_refuses_a_window_a_run_alone_would_admit() -> None:
    db = month(20.0, ("e1__1", "2026-12", 4.0))
    verdict = budget.eyes_window_verdict(db, "e2__1", 0.0, WINDOW, NOW)
    assert not verdict.allowed
    assert verdict.spent_usd == pytest.approx(24.0)
    # the control: $20 of runs alone leaves room for a 2.85 window
    assert budget.eyes_window_verdict(month(20.0), "e2__1", 0.0, WINDOW, NOW).allowed


def test_a_report_runs_window_check_sees_eyes_spend_too() -> None:
    db = month(20.0, ("e1__1", "2026-12", 4.0))
    mine = FakeRunRef({"usage": {"estimatedCostUsd": 0.0}})
    verdict = budget.window_verdict(db, "gemini", mine, "me", WINDOW, NOW)
    assert not verdict.allowed


def test_another_months_eyes_spend_is_not_this_months() -> None:
    db = month(20.0, ("e1__1", "2026-11", 4.0))
    assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(20.0)
    assert budget.eyes_window_verdict(db, "e2__1", 0.0, WINDOW, NOW).allowed


def test_the_attempts_own_document_is_excluded_and_its_paid_spend_added_back_once() -> None:
    db = month(0.0, ("e1__1", "2026-12", 4.0), ("e2__1", "2026-12", 1.0))
    verdict = budget.eyes_window_verdict(db, "e2__1", 1.0, WINDOW, NOW)
    assert verdict.spent_usd == pytest.approx(5.0), "4 elsewhere + 1 own, not 6"


def test_the_exact_boundary_is_allowed_and_a_cent_over_is_not() -> None:
    db = month(CAP - WINDOW)
    assert budget.eyes_window_verdict(db, "e__1", 0.0, WINDOW, NOW).allowed
    db = month(CAP - WINDOW + 0.01)
    assert not budget.eyes_window_verdict(db, "e__1", 0.0, WINDOW, NOW).allowed


def test_an_unreadable_month_is_closed_not_open() -> None:
    db = month(0.0)
    db.fail = True
    verdict = budget.eyes_window_verdict(db, "e__1", 0.0, WINDOW, NOW)
    assert not verdict.allowed and verdict.unknown


def test_a_missing_paid_usd_counts_as_zero() -> None:
    db = month(0.0)
    db.eyes_spend = [{"id": "e1__1", "month": "2026-12"}]
    assert budget.spent_this_month_usd(db, "gemini", NOW) == 0.0


def test_the_month_label_is_utc() -> None:
    # 23:30 on 31 Dec in UTC-5 is already January in UTC
    from datetime import timedelta, timezone

    late = datetime(2026, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-5)))
    assert budget.eyes_month(late) == "2027-01"
    assert budget.eyes_month(NOW) == "2026-12"


_ = Any
