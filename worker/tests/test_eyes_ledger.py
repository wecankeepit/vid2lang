"""The between-window ledger: a paid run is re-checked before every window and written down
as each one lands.

Fakes apply Firestore `Increment`s to an in-memory run document, so the ledger reads back
exactly what it wrote. The month is a real `spent_this_month_usd` over a fake collection, so
"this run is excluded once and added back once" is exercised and not assumed.
"""

from __future__ import annotations

from typing import Any

import pytest
from google.cloud import firestore

from vid2lang_worker import budget as budget_module
from vid2lang_worker import eyes as eyes_module
from vid2lang_worker.eyes import Usage, WindowResult
from vid2lang_worker.eyes_ledger import (
    REASON_CAP,
    REASON_UNREADABLE,
    EyesLedger,
    finish_fields,
    pause_fields,
)

CAP = 25.0
RUN_ID = "run-under-test"


def dollars(amount: float) -> Usage:
    """A usage that prices to `amount`, by the same $3/M input rate `Usage.cost_usd` uses."""
    tokens = round(amount / eyes_module.USD_PER_MILLION_INPUT * 1_000_000)
    return Usage(input_tokens=tokens, output_tokens=0, total_tokens=tokens)


class FakeRunRef:
    """One run document that applies `Increment`s the way Firestore does."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        self.updates: list[dict[str, Any]] = []

    def get(self) -> Any:
        return type("Snap", (), {"to_dict": lambda _self: self.doc})()

    def set(self, fields: dict[str, Any], merge: bool = False) -> None:
        """Plain keys only: the task's `set` calls never use a dotted path (that is what
        `update` is for, and why the old code had a bug about it)."""
        assert merge, "every set in this task merges"
        assert not [k for k in fields if "." in k], "a dotted key in a set is a literal field"
        self.doc.update(fields)

    def update(self, fields: dict[str, Any]) -> None:
        self.updates.append(fields)
        for key, value in fields.items():
            target = self.doc
            *parents, leaf = key.split(".")
            for part in parents:
                target = target.setdefault(part, {})
            if isinstance(value, firestore.Increment):
                target[leaf] = target.get(leaf, 0) + value.value
            else:
                target[leaf] = value


class FakeEyesSpend:
    """`db.collection("eyesSpend").where(filter=...).stream()` over a list of spend documents,
    filtered on `month` the way the real query is."""

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.month: str | None = None

    def where(self, **kw: Any) -> FakeEyesSpend:
        self.month = kw["filter"].value
        return self

    def stream(self) -> Any:
        return [
            type("Doc", (), {"id": d["id"], "to_dict": lambda _s, d=d: d})()
            for d in self.docs
            if self.month is None or d.get("month") == self.month
        ]


class FakeDb:
    """`collection_group("runs")` over a list of run dicts, the filters ignored."""

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self.runs = runs
        self.fail = False
        self.eyes_spend: list[dict[str, Any]] = []

    def collection_group(self, _name: str) -> FakeDb:
        return self

    def collection(self, _name: str) -> FakeEyesSpend:
        """`eyesSpend`: none by default, so these tests keep measuring the runs alone."""
        return FakeEyesSpend(self.eyes_spend)

    def where(self, **_kw: Any) -> FakeDb:
        return self

    def stream(self) -> Any:
        if self.fail:
            raise RuntimeError("firestore unavailable")
        return [type("Doc", (), {"to_dict": lambda _s, r=r: r})() for r in self.runs]


def month(others: float, this_run: float) -> tuple[FakeDb, FakeRunRef]:
    """A month holding `others` of other runs' spend and this run's own `this_run`.

    The run's document is *in* the month's runs, as it is in production, so the ledger has to
    exclude it once and add it back once -- the double count the manager asked to be tested.
    """
    mine = {
        "runId": RUN_ID,
        "stage": "analyzing",
        "engine": "agentic",
        "usage": {"estimatedCostUsd": this_run},
    }
    other = {
        "runId": "someone-else",
        "stage": "done",
        "engine": "gemini",
        "usage": {"estimatedCostUsd": others},
    }
    return FakeDb([mine, other]), FakeRunRef(mine)


@pytest.fixture(autouse=True)
def the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget_module, "cap_for", lambda _db, _engine: CAP)


def run_windows(
    monkeypatch: pytest.MonkeyPatch,
    ledger: EyesLedger | None,
    *,
    seconds: float,
    bills: Any,
    explode_at: int | None = None,
) -> tuple[list[dict[str, Any]], Usage]:
    """`eyes.run` with each window billing `bills(index)` dollars."""
    seen = {"n": 0}

    def fake_window(_key: str, _uri: Any, start: float, end: float, *_a: Any, **_kw: Any) -> Any:
        index = seen["n"]
        seen["n"] += 1
        if explode_at is not None and index == explode_at:
            raise eyes_module.EyesError("the window failed", "internal")
        return WindowResult(
            shots=[{"start": start, "end": end, "visible": "x"}],
            usage=dollars(bills(index)),
            started_at=start,
            ended_at=end,
        )

    monkeypatch.setattr(eyes_module, "analyze_window", fake_window)
    hooks: dict[str, Any] = {}
    if ledger is not None:
        hooks = {
            "before_window": ledger.before_window,
            "after_window": ledger.after_window,
            "on_partial": ledger.on_partial,
        }
    return eyes_module.run("key", "https://youtu.be/x", seconds, None, **hooks)


class TestARunAdmittedWithRoomStopsBeforePassingTheCap:
    """$11.5 of $25 at the start, 12 windows each billing 2.75x-ish over their estimate."""

    BILL = 2.61  # 2.75 x the $0.95 estimate of a 300 s window, as agentic-P2 billed
    SECONDS = 3600.0  # twelve 300 s windows

    def test_without_the_ledger_it_spends_through_the_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The control: this is the failure, and it must be reproducible, or the tests below
        would pass for any implementation."""
        db, ref = month(others=10.0, this_run=1.5)
        _, paid = run_windows(
            monkeypatch, None, seconds=self.SECONDS, bills=lambda _i: self.BILL
        )
        month_total = 10.0 + 1.5 + paid.cost_usd
        assert month_total > CAP + 5, f"the control should overshoot badly, got ${month_total:.2f}"

    def test_with_the_ledger_it_stops_and_never_passes_the_cap_by_more_than_one_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=10.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, paid = run_windows(
            monkeypatch, ledger, seconds=self.SECONDS, bills=lambda _i: self.BILL
        )
        final = budget_module.spent_this_month_usd(db, "gemini")
        assert final <= CAP, f"the month ended at ${final:.2f} against a ${CAP} cap"
        # Five windows fit: a window is admitted while spent + 2.85 <= 25, i.e. spent <= 22.15.
        # After 4 windows spent is 21.94, so the 5th goes; after it (24.55) the 6th does not.
        assert ledger.windows_done == 5
        assert len(shots) == 5
        assert paid.cost_usd == pytest.approx(5 * self.BILL, abs=1e-3)

    def test_it_says_so_in_a_typed_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db, ref = month(others=10.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        run_windows(monkeypatch, ledger, seconds=self.SECONDS, bills=lambda _i: self.BILL)
        record = ledger.partial_record()
        assert record is not None
        assert record["reason"] == REASON_CAP
        assert (record["windowsDone"], record["windowsPlanned"]) == (5, 12)
        assert record["capUsd"] == CAP
        assert record["spentUsd"] == pytest.approx(10.0 + 1.5 + 5 * self.BILL, abs=1e-2)

    def test_the_reservation_is_the_windows_cap_and_not_its_estimate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At $23.50 spent the estimate would fit ($24.45) and the cap would not ($26.35), and
        agentic is the case where the estimate has been shown to run over -- so the cap is what
        is reserved.
        """
        db, ref = month(others=23.5, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        assert eyes_module.estimate_cost_usd(300) == pytest.approx(0.95)
        assert eyes_module.window_cap_usd(0, 300) == pytest.approx(2.85)
        assert ledger.before_window(0, 0.0, 300.0) is not None, "refused: 23.50 + 2.85 > 25"

    def test_the_month_is_not_counted_twice(self) -> None:
        """The run is in the month's runs AND carries its own spend. Excluded once, added back
        once: $10 elsewhere plus $1.5 of its own is $11.5, never $13.0."""
        db, ref = month(others=10.0, this_run=1.5)
        verdict = budget_module.window_verdict(db, "gemini", ref, RUN_ID, 1.9)
        assert verdict.spent_usd == pytest.approx(11.5)
        assert verdict.allowed


class TestWindowsAreWrittenAsTheyLand:
    def test_the_increments_sum_to_the_old_end_of_run_figure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=1.0, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)

        def fake(_k: str, _u: Any, start: float, end: float, *_a: Any, **_kw: Any) -> Any:
            index = round(start / 300)
            return WindowResult(
                shots=[{"start": start, "end": end}],
                usage=dollars(0.4 + 0.07 * index),
                started_at=start,
                ended_at=end,
            )

        monkeypatch.setattr(eyes_module, "analyze_window", fake)
        _, total = eyes_module.run(
            "key",
            "u",
            1500.0,
            None,
            before_window=ledger.before_window,
            after_window=ledger.after_window,
            on_partial=ledger.on_partial,
        )
        usage = ref.doc["usage"]
        assert len(ref.updates) == 5, "one write per window"
        assert usage["inputTokens"] == total.input_tokens
        assert usage["outputTokens"] == total.output_tokens
        # What the old code wrote, once, at the end:
        assert usage["estimatedCostUsd"] == pytest.approx(round(total.cost_usd, 4), abs=1e-4)
        assert usage["paidEquivalentUsd"] == pytest.approx(round(total.cost_usd, 4), abs=1e-4)
        assert usage["eyesCostUsd"] == pytest.approx(round(total.cost_usd, 4), abs=1e-4)

    def test_the_end_of_the_run_adds_no_usage_on_top(self) -> None:
        """The double count: window writes plus an end-of-run write of the totals would count
        every paid window twice. The end write is a dict, so this asserts its keys."""
        for partial in (None, {"reason": REASON_CAP}):
            fields = finish_fields("analyses/x.eyes.json", partial)
            assert not [k for k in fields if k.startswith("usage")], fields
            assert fields["stage"] == "rendering"
            assert fields["eyesPath"] == "analyses/x.eyes.json"
        assert "eyesPartial" not in finish_fields("p", None)
        assert finish_fields("p", {"reason": REASON_CAP})["eyesPartial"] == {"reason": REASON_CAP}

    def test_a_run_that_fails_midway_keeps_the_windows_it_already_billed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other half of the old pattern: usage written only at the end meant a run that
        failed on window 3 had billed two windows that appeared on no document."""
        db, ref = month(others=1.0, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        with pytest.raises(eyes_module.EyesError):
            run_windows(monkeypatch, ledger, seconds=1500.0, bills=lambda _i: 0.5, explode_at=2)
        billed = ref.doc["usage"]["estimatedCostUsd"]
        assert billed == pytest.approx(1.0, abs=1e-4), "two windows of $0.50"


class TestWhatItDoesWhenItCannotLook:
    def test_an_unreadable_month_stops_the_run_and_says_why(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=1.0, this_run=0.0)
        db.fail = True
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, _ = run_windows(monkeypatch, ledger, seconds=900.0, bills=lambda _i: 0.5)
        assert shots == [], "a spend that cannot be read is not evidence of room"
        record = ledger.partial_record()
        assert record is not None and record["reason"] == REASON_UNREADABLE

    def test_a_stop_before_the_first_window_pauses_instead_of_rendering_nothing(self) -> None:
        db, ref = month(others=24.5, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        assert ledger.before_window(0, 0.0, 300.0) is not None
        ledger.on_partial(0, 4, "stopped")
        record = ledger.partial_record()
        assert record is not None and record["windowsDone"] == 0
        fields = pause_fields(record)
        assert fields["stage"] == "paused"
        assert fields["budget"]["unreadable"] is False
        assert fields["budget"]["capUsd"] == CAP


def test_run_with_no_hooks_behaves_as_it_did(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every existing caller passes none of the three."""
    shots, total = run_windows(monkeypatch, None, seconds=900.0, bills=lambda _i: 0.5)
    assert len(shots) == 3
    assert total.cost_usd == pytest.approx(1.5, abs=1e-3)


class TestTheTaskActuallyUsesIt:
    """`eyes.run` honouring three hooks proves nothing if the task never passes them: deleting
    `before_window=ledger.before_window` from `tasks.py` left every test above green. These
    drive the real `run_agentic_eyes_task`, with Firestore, storage and the gateway faked."""

    def _drive(
        self,
        monkeypatch: pytest.MonkeyPatch,
        others: float,
        bills: Any,
    ) -> tuple[FakeRunRef, list[dict[str, Any]]]:
        from vid2lang_worker import tasks
        from vid2lang_worker.queue import Task

        db, ref = month(others=others, this_run=1.5)
        written: list[dict[str, Any]] = []

        class Video:
            def get(self) -> Any:
                return type("S", (), {"to_dict": lambda _s: {"durationSeconds": 900}})()

            def collection(self, _n: str) -> Any:
                return type("Runs", (), {"document": lambda _s, _i: ref})()

        eyes_spend = db.collection

        def collection(name: str) -> Any:
            if name == "eyesSpend":
                return eyes_spend(name)
            return type("V", (), {"document": lambda _s, _i: Video()})()

        db.collection = collection  # type: ignore[method-assign]
        storage = type(
            "Storage",
            (),
            {
                "read_transcript": lambda _s, _v: None,
                "write_json": lambda _s, path, data: written.append(data) or path,
            },
        )()
        monkeypatch.setattr(tasks, "storage_for", lambda _c: storage)
        monkeypatch.setattr(tasks, "_user_settings", lambda _db: {"reportLanguage": None})
        # The check at the top is the OLD one and is not under test: let it through.
        monkeypatch.setattr(
            budget_module,
            "verdict",
            lambda *_a, **_k: budget_module.Verdict(True, 0.0, CAP, 0.0, None),
        )
        seen = {"n": 0}

        def fake_window(
            _k: str,
            _u: Any,
            start: float,
            end: float,
            *_a: Any,
            **_kw: Any,
        ) -> Any:
            index = seen["n"]
            seen["n"] += 1
            return WindowResult(
                shots=[{"start": start, "end": end, "visible": "x"}],
                usage=dollars(bills(index)),
                started_at=start,
                ended_at=end,
            )

        monkeypatch.setattr(eyes_module, "analyze_window", fake_window)
        config = type("C", (), {"gemini_api_key": "key"})()
        task = Task(
            task_id="t", type="agentic_eyes", video_id="vid", job_id=None, run_id=RUN_ID
        )
        tasks.run_agentic_eyes_task(task, config, db)  # type: ignore[arg-type]
        return ref, written

    def test_a_run_close_to_the_cap_stops_partway_and_says_so(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 900 s = three windows, each admitted at $2.85. $20.0 elsewhere + $1.5 own = $21.5.
        # Window 1: 21.5 + 2.85 = 24.35 <= 25, admitted, bills $1.0 (22.5).
        # Window 2: 22.5 + 2.85 = 25.35 > 25, refused.
        ref, written = self._drive(monkeypatch, others=20.0, bills=lambda _i: 1.0)
        assert ref.doc["stage"] == "rendering"
        assert ref.doc["eyesPartial"]["reason"] == REASON_CAP
        assert ref.doc["eyesPartial"]["windowsDone"] == 1
        assert len(written[0]["shots"]) == 1

    def test_a_run_stopped_before_its_first_window_is_paused_not_rendered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ref, written = self._drive(monkeypatch, others=24.0, bills=lambda _i: 1.0)
        assert ref.doc["stage"] == "paused"
        assert written == [], "no empty shot list was stored"

    def test_a_run_with_room_finishes_and_writes_each_window_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ref, written = self._drive(monkeypatch, others=1.0, bills=lambda _i: 0.5)
        assert ref.doc["stage"] == "rendering"
        assert "eyesPartial" not in ref.doc
        assert len(written[0]["shots"]) == 3
        # 1.5 of its own analysis + three windows of 0.5, each written once -- not twice.
        assert ref.doc["usage"]["estimatedCostUsd"] == pytest.approx(3.0, abs=1e-3)


class TestTheCapIsTheAgenticBudget:
    """A cap below 3x is refused `over_cap` at $0, so every paid window would be refused: safe, and
    no paid leg at all.
    """

    WINDOW = ("key", "https://youtu.be/x", 60.0, 360.0, "SYSTEM", "window {start} to {end}")

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [(300, 2.85), (60, 1.05), (31, 1.05), (150, 1.575)],
    )
    def test_the_cap_is_three_times_the_estimate(self, seconds: float, expected: float) -> None:
        assert eyes_module.AGENTIC_OVERRUN == 3.0
        assert eyes_module.window_cap_usd(0, seconds) == pytest.approx(expected)
        assert eyes_module.window_cap_usd(0, seconds) == pytest.approx(
            3 * eyes_module.estimate_cost_usd(seconds)
        )

    def test_it_is_still_held_under_the_per_ask_ceiling(self) -> None:
        assert eyes_module.window_cap_usd(0, 10_000) == eyes_module.MAX_CAP_USD

    def test_every_window_is_budgeted_at_least_its_own_estimate_times_three(self) -> None:
        """What the old rule broke: at 2x, 300 s sent $1.90 against a $2.85 budget."""
        for seconds in (2, 31, 60, 120, 299, 300):
            assert eyes_module.window_cap_usd(0, seconds) >= 3 * eyes_module.estimate_cost_usd(
                seconds
            ) - 1e-9

    def test_room_for_the_old_cap_but_not_the_new_is_now_refused(self) -> None:
        """$2.50 of room: the old $1.90 reserve admitted a window the new budget could not."""
        db, ref = month(others=22.5, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        assert ledger.before_window(0, 0.0, 300.0) is not None
        db, ref = month(others=22.1, this_run=0.0)  # $2.90 of room: fits 2.85
        assert EyesLedger(db, ref, RUN_ID).before_window(0, 0.0, 300.0) is None
