"""A dollar an OpenRouter ask paid is counted once, in that user's ledger, never also in the pot.

`usage.ledgeredUsd` on a run and `ledgeredUsd` on an `eyesSpend` attempt record the part of a
cost the user's own ledger already holds; the owner's month sums subtract it, to the letter of
`potShareUsd` in packages/shared/src/router.ts (whose own tests pin the same table below).
A document with no such field is summed exactly as before.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from vid2lang_worker import budget, daemon, eyes_range
from vid2lang_worker import router as r

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class TestPotShare:
    @pytest.mark.parametrize("none", [None, 0, -1, float("nan"), float("inf"), "x", {}, True])
    def test_nothing_ledgered_means_the_whole_figure(self, none: Any) -> None:
        assert budget.pot_share_usd(3.5, none) == 3.5

    @pytest.mark.parametrize(("total", "ledgered", "share"),
                             [(4, 4, 0), (3, 1, 2), (1, 0.25, 0.75), (5, 99, 0), (0, 3, 0)])
    def test_the_ledgered_part_comes_off_never_below_zero(
        self, total: float, ledgered: float, share: float
    ) -> None:
        assert budget.pot_share_usd(total, ledgered) == pytest.approx(share)

    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), "x"])
    def test_a_broken_total_is_nothing_with_or_without_a_ledgered_figure(self, bad: Any) -> None:
        assert budget.pot_share_usd(bad, 1) == 0.0
        assert budget.pot_share_usd(bad, None) == 0.0


class Snap:
    def __init__(self, id: str, data: dict[str, Any]) -> None:  # noqa: A002
        self.id, self._data = id, data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class Query:
    def __init__(self, rows: list[Snap]) -> None:
        self.rows = rows

    def where(self, filter: Any = None, **_: Any) -> Query:  # noqa: A002
        return self

    def stream(self) -> list[Snap]:
        return self.rows


class Db:
    """Runs and eyes attempts; the filters are not under test, the sums are."""

    def __init__(self, runs: list[dict[str, Any]], eyes: list[dict[str, Any]]) -> None:
        self.runs, self.eyes = runs, eyes

    def collection_group(self, _name: str) -> Query:
        return Query([Snap(f"r{i}", d) for i, d in enumerate(self.runs)])

    def collection(self, name: str) -> Query:
        assert name == "eyesSpend"
        return Query([Snap(f"e{i}__1", d) for i, d in enumerate(self.eyes)])


def run(cost: float, **extra: Any) -> dict[str, Any]:
    return {"stage": "done", "usage": {"estimatedCostUsd": cost, **extra}}


class TestTheMonthSums:
    def test_a_fully_ledgered_run_adds_nothing_and_a_part_ledgered_one_the_rest(self) -> None:
        db = Db([run(1.0), run(4, ledgeredUsd=4), run(3, ledgeredUsd=1)], [])
        assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(1 + 0 + 2)

    def test_a_run_with_no_such_field_is_summed_as_it_always_was(self) -> None:
        db = Db([run(1.25), run(0.5)], [])
        assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(1.75)

    def test_a_larger_or_broken_ledgered_figure_is_not_credit(self) -> None:
        db = Db([run(5, ledgeredUsd=99), run(1.5, ledgeredUsd=-3), run(0.5, ledgeredUsd="x")], [])
        assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(2.0)

    def test_the_same_holds_for_eyes_attempts(self) -> None:
        db = Db([], [{"paidUsd": 2, "ledgeredUsd": 2}, {"paidUsd": 1, "ledgeredUsd": 0.25},
                     {"paidUsd": 0.354}])
        assert budget.eyes_spent_this_month_usd(db, NOW) == pytest.approx(0.75 + 0.354)

    def test_a_run_reads_itself_back_the_same_way_at_the_next_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(budget, "cap_for", lambda _db, _engine: 25.0)
        mine = SimpleNamespace(
            get=lambda: Snap("run", {"usage": {"estimatedCostUsd": 4.0, "ledgeredUsd": 4.0}})
        )
        verdict = budget.window_verdict(Db([], []), "gemini", mine, "run", 1.0, NOW)
        assert verdict.spent_usd == pytest.approx(0.0), "ledgered dollars are not the pot's"
        plain = SimpleNamespace(get=lambda: Snap("run", {"usage": {"estimatedCostUsd": 4.0}}))
        assert budget.window_verdict(
            Db([], []), "gemini", plain, "run", 1.0, NOW
        ).spent_usd == pytest.approx(4.0)


class TestEyesWritesWhatItLedgered:
    class Store:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, ...]] = []

        def record_spend(self, owner: str, paid: float, uncertain: bool,
                         ledgered: float = 0.0) -> None:
            self.calls.append((paid, uncertain, ledgered))

    def answer(self, usd: float, ledgered: bool) -> eyes_range.Asked:
        job = r.Answer(status=r.STATUS_DONE, finished=True, ledgered=ledgered)
        return eyes_range.Asked(job=job, usage_usd=usd)

    def test_only_a_ledgered_answer_reports_a_ledgered_figure(self) -> None:
        assert self.answer(0.4, True).ledgered_usd == 0.4
        assert self.answer(0.4, False).ledgered_usd == 0.0

    def test_the_attempts_ledgered_part_accumulates_beside_its_paid_total(self) -> None:
        store, progress = self.Store(), eyes_range.Progress()
        for asked in (self.answer(0.4, True), self.answer(0.3, False)):
            eyes_range._account(store, "owner", progress, asked.usage_usd,  # type: ignore[arg-type]
                                ledgered=asked.ledgered_usd)
        assert store.calls == [(0.4, False, 0.4), (pytest.approx(0.7), False, 0.4)]
        assert eyes_range.pot_usd(progress) == pytest.approx(0.3)

    def test_an_owners_attempt_writes_no_ledgered_field_at_all(self) -> None:
        written: list[dict[str, Any]] = []
        db = SimpleNamespace(collection=lambda _n: SimpleNamespace(
            document=lambda _i: SimpleNamespace(set=written.append)))
        store = eyes_range.Store(db, "e", 1)
        store.record_spend("owner", 0.4, False)
        store.record_spend("owner", 0.4, False, 0.25)
        assert "ledgeredUsd" not in written[0]
        assert written[1]["ledgeredUsd"] == 0.25 and written[1]["paidUsd"] == 0.4


class TestTheHeartbeatNamesItsMachine:
    def beat(self, machine_id: str | None) -> dict[str, Any]:
        written: dict[str, Any] = {}
        doc = SimpleNamespace(set=lambda data, merge=False: written.update(data))
        db = SimpleNamespace(collection=lambda _n: SimpleNamespace(document=lambda _h: doc))
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.config = SimpleNamespace(worker_id="w", machine_id=machine_id)  # type: ignore[assignment]
        d.queue = SimpleNamespace(db=db)  # type: ignore[assignment]
        d._cycles = 1
        d._started_at = NOW
        d._maybe_beat()
        return written

    def test_the_mini_leaves_it_absent(self) -> None:
        assert "machineId" not in self.beat(None)

    def test_a_machine_with_an_id_writes_it(self) -> None:
        assert self.beat("laptop")["machineId"] == "laptop"


class TestTheAudioRunRecord:
    """`build_deps` writes the run the month sum reads; a ledgered cost says so on it."""

    def written(self, ledgered: bool, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        from vid2lang_worker import audio_transcript as at
        from vid2lang_worker import router_bloomwinnow

        docs: list[dict[str, Any]] = []

        class Node:
            def collection(self, _n: str) -> Node:
                return self

            def document(self, _i: str) -> Node:
                return self

            def set(self, data: dict[str, Any]) -> None:
                docs.append(data)

        monkeypatch.setattr(router_bloomwinnow, "audio_router", lambda *_a: None)
        deps = at.build_deps(
            SimpleNamespace(cloud=True), Node(), SimpleNamespace(), "v",
            route=lambda _g: r.Router({"openrouter": SimpleNamespace()}, route="openrouter"),  # type: ignore[dict-item]
        )
        if ledgered:
            deps.record_spend(0.5, "m", 0, ledgered=True)
        else:
            deps.record_spend(0.5, "m", 0)
        return docs[0]["usage"]

    def test_a_ledgered_cost_carries_ledgered_usd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.written(True, monkeypatch) == {"estimatedCostUsd": 0.5, "ledgeredUsd": 0.5}

    def test_an_owners_cost_is_exactly_what_it_was(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.written(False, monkeypatch) == {"estimatedCostUsd": 0.5}
