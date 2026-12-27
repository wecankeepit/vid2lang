"""The between-window ledger: a paid run is re-checked before every window and written down
as each one lands.

What these exist to catch is the thing that actually happened on 2026-12-17: bloomwinnow
checks `capUsd` once, against its estimate, and stops nothing partway, so two agentic asks
billed 1.12x and 2.75x the flat $0.35. A check made once before the first window cannot see
that, and a run admitted with room spends straight through the cap.

Fakes apply Firestore `Increment`s to an in-memory run document, so the ledger reads back
exactly what it wrote. The month is a real `spent_this_month_usd` over a fake collection, so
"this run is excluded once and added back once" is exercised and not assumed.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_fixtures import SHOTS, FakeGateway
from google.cloud import firestore

from vid2lang_worker import bloomwinnow_video as bv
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
    exclude it once and add it back once -- the double count to test for.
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
    free: bool = False,
    explode_at: int | None = None,
    stop_at: int | None = None,
) -> tuple[list[dict[str, Any]], Usage, Usage]:
    """`eyes.run` with each window billing `bills(index)` dollars, answered free or not."""
    seen = {"n": 0}

    def fake_window(_key: str, _uri: Any, start: float, end: float, *_a: Any, **_kw: Any) -> Any:
        index = seen["n"]
        seen["n"] += 1
        if explode_at is not None and index == explode_at:
            raise eyes_module.EyesError("the window failed", "internal")
        if stop_at is not None and index == stop_at:
            raise eyes_module.EyesOverCapStopped(
                "stopped past its budget", dollars(bills(index)), bills(index)
            )
        return WindowResult(
            shots=[{"start": start, "end": end, "visible": "x"}],
            usage=dollars(bills(index)),
            started_at=start,
            ended_at=end,
            answered_free=free,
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
        _, _, paid = run_windows(
            monkeypatch, None, seconds=self.SECONDS, bills=lambda _i: self.BILL
        )
        month_total = 10.0 + 1.5 + paid.cost_usd
        assert month_total > CAP + 5, f"the control should overshoot badly, got ${month_total:.2f}"

    def test_with_the_ledger_it_stops_and_never_passes_the_cap_by_more_than_one_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=10.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, _, paid = run_windows(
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
        """A 300 s window estimates $0.95 and is admitted at $2.85 (3x, bloomwinnow's agentic
        budget). At $23.50 spent the estimate would fit ($24.45) and the cap would not
        ($26.35), and agentic is the case where the estimate has been shown to run over -- so
        the cap is what is reserved."""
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


class TestASeatOnlyRunIsUnaffected:
    def test_free_windows_run_to_the_end_and_charge_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=10.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, total, paid = run_windows(
            monkeypatch, ledger, seconds=3600.0, bills=lambda _i: 2.61, free=True
        )
        assert len(shots) == 12, "every window was made"
        assert ledger.partial_record() is None
        assert paid.cost_usd == 0
        assert ref.doc["usage"]["estimatedCostUsd"] == pytest.approx(1.5, abs=1e-4), (
            "the cap was not charged"
        )
        assert ref.doc["usage"]["eyesCostUsd"] == pytest.approx(0.0)
        assert ref.doc["usage"]["paidEquivalentUsd"] == pytest.approx(total.cost_usd, abs=1e-3), (
            "what it would have cost paid is still recorded"
        )


class TestWindowsAreWrittenAsTheyLand:
    def test_the_increments_sum_to_the_old_end_of_run_figure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=1.0, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        # Mixed: seat, paid, seat, paid, paid -- a half-free run is a real shape.
        free_at = {0, 2}

        def fake(_k: str, _u: Any, start: float, end: float, *_a: Any, **_kw: Any) -> Any:
            index = round(start / 300)
            return WindowResult(
                shots=[{"start": start, "end": end}],
                usage=dollars(0.4 + 0.07 * index),
                started_at=start,
                ended_at=end,
                answered_free=index in free_at,
            )

        monkeypatch.setattr(eyes_module, "analyze_window", fake)
        _, total, paid = eyes_module.run(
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
        assert usage["estimatedCostUsd"] == pytest.approx(round(paid.cost_usd, 4), abs=1e-4)
        assert usage["paidEquivalentUsd"] == pytest.approx(round(total.cost_usd, 4), abs=1e-4)
        assert usage["eyesCostUsd"] == pytest.approx(round(paid.cost_usd, 4), abs=1e-4)

    def test_the_cap_is_charged_the_paid_half_and_the_equivalent_keeps_the_whole(
        self,
    ) -> None:
        """Replaces a test that asserted this on the SOURCE TEXT of the old end-of-run write.
        The two fields must come from different numbers: asserting a count of one expression
        would pass again if both reverted to the same one."""
        _, ref = month(others=0.0, this_run=0.0)
        ledger = EyesLedger(None, ref, RUN_ID)
        ledger.after_window(total=dollars(1.0), paid=dollars(0.25))
        usage = ref.doc["usage"]
        assert usage["estimatedCostUsd"] == pytest.approx(0.25, abs=1e-4)
        assert usage["eyesCostUsd"] == pytest.approx(0.25, abs=1e-4)
        assert usage["paidEquivalentUsd"] == pytest.approx(1.0, abs=1e-4)
        assert usage["estimatedCostUsd"] != usage["paidEquivalentUsd"]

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
        shots, _, _ = run_windows(monkeypatch, ledger, seconds=900.0, bills=lambda _i: 0.5)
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
    shots, total, paid = run_windows(monkeypatch, None, seconds=900.0, bills=lambda _i: 0.5)
    assert len(shots) == 3
    assert total.cost_usd == pytest.approx(1.5, abs=1e-3)
    assert paid.cost_usd == pytest.approx(1.5, abs=1e-3)


class TestTheTaskActuallyUsesIt:
    """`eyes.run` honouring three hooks proves nothing if the task never passes them: deleting
    `before_window=ledger.before_window` from `tasks.py` left every test above green. These
    drive the real `run_agentic_eyes_task`, with Firestore, storage and the gateway faked."""

    def _drive(
        self,
        monkeypatch: pytest.MonkeyPatch,
        others: float,
        bills: Any,
        seat: bool = False,
        stop_at: int | None = None,
    ) -> tuple[FakeRunRef, list[dict[str, Any]]]:
        from vid2lang_worker import bloomwinnow_video, tasks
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
        #: `seat=True` offers `["web","api"]` and a gateway object, so a closed paid leg has a seat
        #: to fall to. The fake window below ignores the gateway; `run` only needs one to exist.
        monkeypatch.setattr(
            bloomwinnow_video, "client_for", lambda _c, _d: object() if seat else None
        )
        monkeypatch.setattr(bloomwinnow_video, "video_sub_enabled", lambda _db: False)
        if seat:
            monkeypatch.setattr(tasks, "eyes_channel_for_window", lambda *_a, **_k: ["web", "api"])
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
            seats_only: bool = False,
            **_kw: Any,
        ) -> Any:
            index = seen["n"]
            seen["n"] += 1
            if stop_at is not None and index == stop_at:
                raise eyes_module.EyesOverCapStopped(
                    "stopped past its budget", dollars(bills(index)), bills(index)
                )
            return WindowResult(
                shots=[{"start": start, "end": end, "visible": "x"}],
                usage=dollars(bills(index)),
                started_at=start,
                ended_at=end,
                answered_free=seats_only,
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


# === Near the cap, a seat still answers =====================================================


class RecordingGateway(FakeGateway):
    """Remembers what each ask was sent, which the shared fake throws away."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.calls: list[dict[str, Any]] = []

    def ask(self, **kw: Any) -> Any:
        self.calls.append(kw)
        return super().ask(**kw)


def seat_run(
    monkeypatch: pytest.MonkeyPatch,
    ledger: EyesLedger,
    *,
    seconds: float,
    paid_bill: float = 2.61,
    seat_declines_at: int | None = None,
    channel: list[str] | None = None,
    gateway: Any = ...,
) -> tuple[list[dict[str, Any]], list[bool], list[dict[str, Any]]]:
    """`eyes.run` where a window asked with the paid leg closed is answered free by a seat,
    unless it is index `seat_declines_at`. Returns the shots, each window's `seats_only`, and
    the `made_from` record."""
    flags: list[bool] = []
    made: list[list[dict[str, Any]]] = []

    def fake(
        _k: str,
        _u: Any,
        start: float,
        end: float,
        *_a: Any,
        seats_only: bool = False,
        **_kw: Any,
    ) -> Any:
        index = len(flags)
        flags.append(seats_only)
        if seats_only and index == seat_declines_at:
            raise eyes_module.EyesSeatsDeclined("no seat would take it")
        return WindowResult(
            shots=[{"start": start, "end": end, "visible": "x"}],
            usage=dollars(0.5 if seats_only else paid_bill),
            started_at=start,
            ended_at=end,
            answered_free=seats_only,
        )

    monkeypatch.setattr(eyes_module, "analyze_window", fake)
    shots, _, _ = eyes_module.run(
        "key",
        "https://youtu.be/x",
        seconds,
        None,
        #: `...` means "a gateway exists"; `None` means there is none. The fake ignores it.
        gateway=object() if gateway is ... else gateway,
        channel=["web", "api"] if channel is None else channel,
        before_window=ledger.before_window,
        after_window=ledger.after_window,
        on_partial=ledger.on_partial,
        on_made_from=made.append,
    )
    return shots, flags, made[0] if made else []


class TestNearTheCapASeatStillAnswers:
    """The check reserves a window's $2.85 cap whatever answers it, so with less than $2.85 of
    room it used to stop a run even when a seat would answer the window for nothing."""

    def test_a_seat_answerable_window_completes_at_zero_when_the_paid_leg_is_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=23.5, this_run=0.0)  # $1.50 of room: under one window's $2.85
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, flags, made = seat_run(monkeypatch, ledger, seconds=900.0)
        assert len(shots) == 3, "every window was made"
        assert flags == [True, True, True], "each was asked of a seat alone"
        assert ledger.partial_record() is None, "a refusal of the paid leg is not a stop"
        assert [m["seatsOnly"] for m in made] == [True, True, True]
        assert "usage" not in ref.doc or ref.doc["usage"].get("estimatedCostUsd", 0) == 0, (
            "the cap was charged nothing"
        )
        assert budget_module.spent_this_month_usd(db, "gemini") == pytest.approx(23.5)

    def test_a_seat_that_declines_stops_the_run_with_budget_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=23.5, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, flags, _ = seat_run(monkeypatch, ledger, seconds=900.0, seat_declines_at=1)
        assert len(shots) == 1, "window 1 was answered, window 2 was not"
        record = ledger.partial_record()
        assert record is not None and record["reason"] == REASON_CAP
        assert (record["windowsDone"], record["windowsPlanned"]) == (1, 3)
        assert flags == [True, True], "the third window was never asked"

    def test_the_paid_leg_is_used_while_there_is_room_and_closed_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # $18.0 + 0 own. Window 1: 18 + 2.85 ok, bills 2.61 (20.61). Window 2: 20.61 + 2.85 =
        # 23.46 ok, bills 2.61 (23.22). Window 3: 23.22 + 2.85 > 25 -> closed, a seat answers.
        db, ref = month(others=18.0, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, flags, _ = seat_run(monkeypatch, ledger, seconds=1200.0)
        assert len(shots) == 4
        assert flags == [False, False, True, True]
        assert ledger.partial_record() is None

    def test_with_no_seat_on_offer_it_still_stops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The paid leg is all that was on offer, so there is nothing to fall to."""
        for channel, gateway in ((["api"], object()), (None, object()), (["web", "api"], None)):
            db, ref = month(others=23.5, this_run=0.0)
            ledger = EyesLedger(db, ref, RUN_ID)
            shots, flags, _ = seat_run(
                monkeypatch, ledger, seconds=900.0, channel=channel or [], gateway=gateway
            )
            assert shots == [] and flags == [], (channel, gateway)
            record = ledger.partial_record()
            assert record is not None and record["windowsDone"] == 0

    def test_an_unreadable_month_still_lets_a_seat_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not being able to read the spend is a reason not to pay. It is no reason to refuse a
        window that costs nothing."""
        db, ref = month(others=1.0, this_run=0.0)
        db.fail = True
        ledger = EyesLedger(db, ref, RUN_ID)
        shots, flags, _ = seat_run(monkeypatch, ledger, seconds=600.0)
        assert len(shots) == 2 and flags == [True, True]
        assert ledger.partial_record() is None


class TestASeatsOnlyWindowCannotPay:
    WINDOW = ("key", "https://youtu.be/x", 60.0, 360.0, "SYSTEM", "window {start} to {end}")

    def _direct(self, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        from google import genai

        built: list[int] = []

        def client(**_kw: Any) -> Any:
            built.append(1)
            raise AssertionError("the direct path is the paid call")

        monkeypatch.setattr(genai, "Client", client)
        return built

    def test_a_plumbing_refusal_never_falls_to_the_direct_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = self._direct(monkeypatch)
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=True, reason="no_key"))
        with pytest.raises(eyes_module.EyesSeatsDeclined):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"],
                seats_only=True,
            )
        assert built == [], "the direct Gemini call is paid and must not be reached"

    def test_the_control_without_seats_only_does_fall_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without this the test above would pass for a gateway that never fell back at all."""
        built = self._direct(monkeypatch)
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=True, reason="no_key"))
        with pytest.raises(AssertionError):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"]
            )
        assert built == [1]

    @pytest.mark.parametrize(
        "job",
        [
            bv.VideoJob(status="refused", finished=True, reason="no_seat"),
            bv.VideoJob(status="refused", finished=True, reason="over_cap"),
            bv.VideoJob(status="done", finished=True, answer=None),
        ],
    )
    def test_any_failure_to_get_a_seat_answer_is_declined_not_failed(
        self, monkeypatch: pytest.MonkeyPatch, job: Any
    ) -> None:
        self._direct(monkeypatch)
        with pytest.raises(eyes_module.EyesSeatsDeclined):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=FakeGateway(job=job),
                channel=["web", "api"], seats_only=True,
            )

    def test_a_bug_is_not_dressed_up_as_a_budget_stop(self) -> None:
        gateway = FakeGateway(raises=TypeError("a bug in this module"))
        with pytest.raises(TypeError):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"],
                seats_only=True,
            )

    def test_the_ask_is_web_alone_with_no_paid_leg_fields(self) -> None:
        paid = RecordingGateway(job=bv.VideoJob(status="done", finished=True, answer=SHOTS))
        seat = RecordingGateway(job=bv.VideoJob(status="done", finished=True, answer=SHOTS))
        for gateway, only in ((paid, False), (seat, True)):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"],
                seats_only=only,
            )
        sent, was = seat.calls[0], paid.calls[0]
        assert sent["channel"] == ["web"], "no api leg, so nothing here can bill"
        for field in ("processing", "resolution"):
            assert field not in sent["video"], f"a web-only ask refuses `{field}`"
            assert field in was["video"], "and the paid ask still sends it"
        assert sent["request_id"] != was["request_id"], (
            "a seats-only ask must not rejoin a paid job for the same window"
        )

    def test_the_task_records_which_windows_were_seats_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ref, _ = TestTheTaskActuallyUsesIt()._drive(
            monkeypatch, others=23.5, bills=lambda _i: 2.61, seat=True
        )
        assert ref.doc["stage"] == "rendering"
        assert "eyesPartial" not in ref.doc
        assert [w["seatsOnly"] for w in ref.doc["eyesMadeFrom"]] == [True, True, True]
        # The run's own $1.50 analysis half, untouched: three seat windows added nothing.
        assert ref.doc["usage"]["estimatedCostUsd"] == pytest.approx(1.5, abs=1e-4)


class TestTheCapIsTheAgenticBudget:
    """bloomwinnow budgets a paid agentic ask at 3x its estimate and checks THAT against
    `capUsd`, the month and the key's day. A cap below 3x is refused `over_cap` at $0, so
    every paid window would be refused: safe, and no paid leg at all."""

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
        assert eyes_module.window_cap_usd(0, 10_000) == bv.MAX_CAP_USD

    def test_every_window_is_budgeted_at_least_its_own_estimate_times_three(self) -> None:
        """What the old rule broke: at 2x, 300 s sent $1.90 against a $2.85 budget."""
        for seconds in (2, 31, 60, 120, 299, 300):
            assert eyes_module.window_cap_usd(0, seconds) >= 3 * eyes_module.estimate_cost_usd(
                seconds
            ) - 1e-9

    def test_the_ask_sends_that_cap(self) -> None:
        gateway = RecordingGateway(job=bv.VideoJob(status="done", finished=True, answer=SHOTS))
        eyes_module.analyze_window(
            *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"]
        )
        assert gateway.calls[0]["cap_usd"] == pytest.approx(2.85)
        assert gateway.calls[0]["video"]["processing"] == "agentic"

    def test_the_ledger_reserves_exactly_what_the_ask_sends(self) -> None:
        """One definition: the figure the ledger refuses on is the figure on the wire."""
        gateway = RecordingGateway(job=bv.VideoJob(status="done", finished=True, answer=SHOTS))
        eyes_module.analyze_window(
            *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"]
        )
        db, ref = month(others=24.0, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        assert ledger.before_window(0, 60.0, 360.0) is not None
        assert ledger.refused is not None
        assert ledger.refused.would_add_usd == pytest.approx(gateway.calls[0]["cap_usd"])

    def test_room_for_the_old_cap_but_not_the_new_is_now_refused(self) -> None:
        """$2.50 of room: the old $1.90 reserve admitted a window the new budget could not."""
        db, ref = month(others=22.5, this_run=0.0)
        ledger = EyesLedger(db, ref, RUN_ID)
        assert ledger.before_window(0, 0.0, 300.0) is not None
        db, ref = month(others=22.1, this_run=0.0)  # $2.90 of room: fits 2.85
        assert EyesLedger(db, ref, RUN_ID).before_window(0, 0.0, 300.0) is None


def _cancelled(cost: float = 1.95, **kw: Any) -> Any:
    """A job bloomwinnow cancelled past its budget: billed, partial, and carrying an answer."""
    return bv.VideoJob(
        status=kw.pop("status", "refused"),
        finished=True,
        reason="over_cap_stopped",
        cost_usd=cost,
        answer=SHOTS,  # partial: must never be used
        usage={
            "inputTokens": 400_000,
            "toolUseTokens": 100_000,
            "outputTokens": 10_000,
            "thoughtTokens": 20_000,
        },
        **kw,
    )


class TestAWindowStoppedPastItsBudgetIsBilledAndFailed:
    WINDOW = TestTheCapIsTheAgenticBudget.WINDOW

    def _direct(self, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        from google import genai

        built: list[int] = []

        def client(**_kw: Any) -> Any:
            built.append(1)
            raise AssertionError("the direct path is a second payment for the same window")

        monkeypatch.setattr(genai, "Client", client)
        return built

    @pytest.mark.parametrize("status", ["refused", "failed", "cancelled", "done"])
    def test_it_is_recognised_by_its_reason_and_carries_the_billed_usage(
        self, monkeypatch: pytest.MonkeyPatch, status: str
    ) -> None:
        built = self._direct(monkeypatch)
        gateway = FakeGateway(job=_cancelled(status=status))
        with pytest.raises(eyes_module.EyesOverCapStopped) as raised:
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=gateway, channel=["web", "api"]
            )
        usage = raised.value.usage
        # tool-use tokens bill as input and thinking as output, as for a finished window
        assert (usage.input_tokens, usage.output_tokens) == (500_000, 30_000)
        assert usage.cost_usd == pytest.approx(1.95)
        assert raised.value.billed_usd == pytest.approx(1.95)
        assert built == [], "it must not fall through to the direct Gemini path"

    def test_it_is_not_held_and_not_plumbing(self) -> None:
        """`over_cap` is refused unspent and retried later; this was spent."""
        assert not bv.is_held_reason(bv.OVER_CAP_STOPPED)
        assert bv.plumbing_reason(bv.OVER_CAP_STOPPED) is None
        assert not issubclass(eyes_module.EyesOverCapStopped, eyes_module.EyesHeld)

    def test_the_partial_answer_is_not_used(self) -> None:
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=FakeGateway(job=_cancelled()),
                channel=["web", "api"],
            )

    def test_the_control_a_plain_over_cap_refusal_is_held_and_bills_nothing(self) -> None:
        """Without this, the tests above would pass for any refusal at all."""
        job = bv.VideoJob(status="refused", finished=True, reason="over_cap")
        with pytest.raises(eyes_module.EyesHeld):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=FakeGateway(job=job),
                channel=["web", "api"],
            )

    def test_a_seats_only_window_surfaces_it_instead_of_calling_it_declined(self) -> None:
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=FakeGateway(job=_cancelled()),
                channel=["web", "api"], seats_only=True,
            )

    def test_the_ledger_records_what_it_billed_then_the_run_fails(self) -> None:
        db, ref = month(others=5.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.run(
                "key", "https://youtu.be/x", 300.0, None,
                gateway=FakeGateway(job=_cancelled()), channel=["web", "api"],
                before_window=ledger.before_window,
                after_window=ledger.after_window,
                on_partial=ledger.on_partial,
            )
        usage = ref.doc["usage"]
        assert usage["inputTokens"] == 500_000
        assert usage["outputTokens"] == 30_000
        # the run's own $1.50 analysis half plus the cancelled window's $1.95
        assert usage["estimatedCostUsd"] == pytest.approx(1.5 + 1.95, abs=1e-4)
        assert usage["eyesCostUsd"] == pytest.approx(1.95, abs=1e-4)
        assert budget_module.spent_this_month_usd(db, "gemini") == pytest.approx(
            5.0 + 1.5 + 1.95, abs=1e-3
        ), "the month's cap can see money that bought nothing"
        assert ledger.partial_record() is None, "a failed window is not a quiet partial report"

    def test_no_later_window_is_asked_and_nothing_is_merged(self) -> None:
        gateway = FakeGateway(job=_cancelled())
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.run(
                "key", "https://youtu.be/x", 900.0, None, gateway=gateway, channel=["api"]
            )
        assert gateway.asks == 1

    def test_earlier_windows_stay_counted_beside_the_cancelled_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db, ref = month(others=5.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        with pytest.raises(eyes_module.EyesOverCapStopped):
            run_windows(monkeypatch, ledger, seconds=900.0, bills=lambda _i: 1.0, stop_at=1)
        assert ref.doc["usage"]["eyesCostUsd"] == pytest.approx(2.0, abs=1e-4)

    def test_the_task_fails_loudly_and_has_already_written_the_spend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not swallowed by the held or content-blocked handlers, and not paused: a paused run
        is retried, and a retry rejoins the same cancelled job by its request id."""
        with pytest.raises(eyes_module.EyesOverCapStopped):
            TestTheTaskActuallyUsesIt()._drive(
                monkeypatch, others=1.0, bills=lambda _i: 1.95, stop_at=1
            )


class TestTheBillOfAStoppedWindowIsAFloor:
    """bloomwinnow takes a cancelled window's `costUsd` from the last usage it saw and says the
    real bill may be higher. So the ledger records the larger of that and what the reported
    tokens price to, and the window is marked as uncertain."""

    WINDOW = TestTheCapIsTheAgenticBudget.WINDOW

    def _stopped(self, job: Any) -> eyes_module.EyesOverCapStopped:
        with pytest.raises(eyes_module.EyesOverCapStopped) as raised:
            eyes_module.analyze_window(
                *self.WINDOW, {"type": "object"}, gateway=FakeGateway(job=job),
                channel=["web", "api"],
            )
        return raised.value

    def test_a_cost_with_no_tokens_is_still_recorded(self) -> None:
        job = bv.VideoJob(
            status="failed", finished=True, reason="over_cap_stopped", cost_usd=1.2, over_cap=True
        )
        stopped = self._stopped(job)
        assert (stopped.usage.input_tokens, stopped.usage.output_tokens) == (0, 0)
        assert stopped.usage.cost_usd == pytest.approx(1.2)

    def test_the_ledger_charges_it_and_the_month_sees_it(self) -> None:
        db, ref = month(others=5.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        job = bv.VideoJob(
            status="failed", finished=True, reason="over_cap_stopped", cost_usd=1.2, over_cap=True
        )
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.run(
                "key", "https://youtu.be/x", 300.0, None, gateway=FakeGateway(job=job),
                channel=["api"], before_window=ledger.before_window,
                after_window=ledger.after_window, on_partial=ledger.on_partial,
            )
        assert ref.doc["usage"]["estimatedCostUsd"] == pytest.approx(1.5 + 1.2, abs=1e-4)
        assert ref.doc["usage"]["eyesCostUsd"] == pytest.approx(1.2, abs=1e-4)
        assert ref.doc["usage"]["inputTokens"] == 0, "the tokens are not invented"

    def test_the_larger_of_the_two_wins_in_both_directions(self) -> None:
        tokens_only = _cancelled(cost=0.5)  # tokens price to $1.95
        assert self._stopped(tokens_only).usage.cost_usd == pytest.approx(1.95)
        reported_more = _cancelled(cost=3.1)
        assert self._stopped(reported_more).usage.cost_usd == pytest.approx(3.1)
        # and it is never counted twice: tokens plus the whole reported figure would be 5.05
        assert self._stopped(reported_more).usage.cost_usd < 4.0

    def test_a_difference_is_warned_about_and_agreement_is_not(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            self._stopped(_cancelled(cost=3.1))
        assert any("recording the larger" in r.getMessage() for r in caplog.records)
        caplog.clear()
        with caplog.at_level("WARNING"):
            self._stopped(_cancelled(cost=1.95))
        assert not any("recording the larger" in r.getMessage() for r in caplog.records)

    def test_the_exception_says_the_bill_is_uncertain(self) -> None:
        assert self._stopped(_cancelled()).bill_uncertain is True

    def test_the_window_is_marked_in_the_provenance_and_the_others_are_not(self) -> None:
        recorded: list[list[dict[str, Any]]] = []
        db, ref = month(others=5.0, this_run=1.5)
        ledger = EyesLedger(db, ref, RUN_ID)
        done = bv.VideoJob(status="done", finished=True, answer=SHOTS)
        seq = SequenceGateway([done, _cancelled(cost=1.95)])
        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.run(
                "key", "https://youtu.be/x", 600.0, None, gateway=seq, channel=["api"],
                before_window=ledger.before_window, after_window=ledger.after_window,
                on_partial=ledger.on_partial, on_made_from=recorded.append,
            )
        assert len(recorded) == 1
        first, second = recorded[0]
        assert first["billUncertain"] is False
        assert second["billUncertain"] is True
        assert second["stopped"] == "over_cap_stopped"
        assert second["billedUsd"] == pytest.approx(1.95)
        assert (second["start"], second["end"]) == (300.0, 600.0)

    def test_a_failing_provenance_write_does_not_hide_the_failure(self) -> None:
        def boom(_windows: Any) -> None:
            raise RuntimeError("firestore down")

        with pytest.raises(eyes_module.EyesOverCapStopped):
            eyes_module.run(
                "key", "https://youtu.be/x", 300.0, None,
                gateway=FakeGateway(job=_cancelled()), channel=["api"], on_made_from=boom,
            )


class SequenceGateway(FakeGateway):
    """Answers each ask with the next job, so a run can finish one window and lose the next."""

    def __init__(self, jobs: list[Any]) -> None:
        super().__init__(job=None)
        self.jobs = jobs

    def ask(self, **kw: Any) -> Any:
        self.asks += 1
        return self.jobs[self.asks - 1]


def test_usage_add_carries_dollars_the_tokens_do_not_explain() -> None:
    """Without this, a surplus could be recorded on one window and lost in any sum of windows."""
    total = Usage()
    total.add(Usage(input_tokens=1_000_000, extra_cost_usd=0.4))
    total.add(Usage(extra_cost_usd=0.6))
    assert total.cost_usd == pytest.approx(3.0 + 1.0)
    assert total.token_cost_usd == pytest.approx(3.0)
