"""What a user's own means pay never counts in the owner's pot (docs/USER-SPEND.md).

The Python twins of `functions/src/lib/budget.ts` as of 0f8ab07: a run carrying a truthy `ownerUid`
and an `eyesSpend` attempt carrying a non-empty-string `billedToUid` are skipped, and the worker
writes `billedToUid` on its own attempts for a task that names a user. Owner documents carry
neither field and are summed and written exactly as they were.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_pot_gate import Db, Snap, run

from vid2lang_worker import budget, eyes_range, routing
from vid2lang_worker import router as r

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class TestTheMonthSums:
    def test_a_run_for_a_user_with_own_means_is_not_the_pots(self) -> None:
        db = Db([run(1.0), {**run(9.0), "ownerUid": "u1"}, {**run(2.0), "ownerUid": ""}], [])
        assert budget.spent_this_month_usd(db, "gemini", NOW) == pytest.approx(3.0)

    def test_an_eyes_attempt_billed_to_a_user_is_not_the_pots(self) -> None:
        eyes = [{"paidUsd": 5.0, "billedToUid": "u1"}, {"paidUsd": 1.0},
                {"paidUsd": 2.0, "billedToUid": ""}, {"paidUsd": 4.0, "billedToUid": 7}]
        assert budget.eyes_spent_this_month_usd(Db([], eyes), NOW) == pytest.approx(7.0)

    def test_the_gemini_month_counts_neither(self) -> None:
        db = Db([{**run(9.0), "ownerUid": "u1"}], [{"paidUsd": 5.0, "billedToUid": "u1"}])
        assert budget.spent_this_month_usd(db, "gemini", NOW) == 0.0

    @pytest.mark.parametrize(("value", "billed"), [("u1", True), ("", False), (None, False),
                                                   (3, False), (True, False)])
    def test_only_a_non_empty_string_bills_a_user(self, value: Any, billed: bool) -> None:
        assert budget.billed_to_user({"billedToUid": value}) is billed
        assert budget.billed_to_user({}) is False


class Boom(Db):
    """A month that cannot be read: any query raises."""

    def collection_group(self, _name: str) -> Any:
        raise RuntimeError("month unreadable")

    def collection(self, _name: str) -> Any:
        raise RuntimeError("month unreadable")


class TestTheVerdicts:
    """A user's request skips the owner's Gemini-month gate; the owner's keeps today's exactly."""

    @pytest.fixture(autouse=True)
    def cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(budget, "cap_for", lambda _db, _engine: 25.0)

    def run_ref(self, **fields: Any) -> Any:
        return SimpleNamespace(get=lambda: Snap("run", {"usage": {"estimatedCostUsd": 4.0},
                                                        **fields}))

    # --- the user's side ---------------------------------------------------------------
    def test_a_users_run_window_is_allowed_though_the_owners_month_is_full(self) -> None:
        full = Db([run(24.9)], [])
        got = budget.window_verdict(full, "gemini", self.run_ref(ownerUid="u1"), "run", 5.0, NOW)
        assert got.allowed is True and got.unknown is False and got.reason is None

    def test_a_users_eyes_window_is_allowed_though_the_owners_month_is_full(self) -> None:
        full = Db([run(24.9)], [{"paidUsd": 0.5}])
        got = budget.eyes_window_verdict(full, "e__1", 3.0, 5.0, NOW, billed_to_uid="u1")
        assert got.allowed is True and got.unknown is False and got.reason is None

    def test_a_users_window_reads_nothing_so_an_unreadable_month_cannot_hold_it(self) -> None:
        assert budget.eyes_window_verdict(
            Boom([], []), "e__1", 3.0, 5.0, NOW, billed_to_uid="u1").allowed is True

    # --- the owner's side: byte-for-byte what it was ---------------------------------------
    def test_an_owners_run_window_is_held_when_the_month_is_full(self) -> None:
        full = Db([run(24.9)], [])
        got = budget.window_verdict(full, "gemini", self.run_ref(), "run", 5.0, NOW)
        assert got.allowed is False and got.spent_usd == pytest.approx(24.9 + 4.0)

    def test_an_owners_eyes_window_is_held_when_the_month_is_full(self) -> None:
        full = Db([run(22.0)], [{"paidUsd": 0.5}])
        got = budget.eyes_window_verdict(full, "e__1", 3.0, 5.0, NOW)
        assert got.allowed is False and got.spent_usd == pytest.approx(22.0 + 0.5 + 3.0)

    def test_an_owner_whose_month_cannot_be_read_is_still_held(self) -> None:
        got = budget.eyes_window_verdict(Boom([], []), "e__1", 3.0, 5.0, NOW)
        assert got.allowed is False and got.unknown is True

    def test_an_owners_run_whose_month_cannot_be_read_is_still_held(self) -> None:
        got = budget.window_verdict(Boom([], []), "gemini", self.run_ref(), "run", 5.0, NOW)
        assert got.allowed is False and got.unknown is True

    def test_an_owners_run_with_room_is_allowed_and_adds_itself_back(self) -> None:
        got = budget.window_verdict(Db([], []), "gemini", self.run_ref(), "run", 1.0, NOW)
        assert got.allowed is True and got.spent_usd == pytest.approx(4.0)

    def test_an_owners_attempt_adds_its_own_paid_spend(self) -> None:
        assert budget.eyes_window_verdict(Db([], []), "e__1", 3.0, 1.0, NOW).spent_usd == 3.0


class TestEyesWritesWhoPays:
    def written(self, uid: str | None) -> dict[str, Any]:
        docs: list[dict[str, Any]] = []
        db = SimpleNamespace(collection=lambda _n: SimpleNamespace(
            document=lambda _i: SimpleNamespace(set=docs.append)))
        eyes_range.Store(db, "e", 1, billed_to_uid=uid).record_spend("owner", 0.4, False)
        return docs[0]

    def test_a_task_that_names_a_user_writes_billed_to_uid(self) -> None:
        assert self.written("u1")["billedToUid"] == "u1"

    def test_an_owners_attempt_has_no_such_field(self) -> None:
        assert "billedToUid" not in self.written(None)
        assert "billedToUid" not in self.written("")


class Ledger:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict[str, Any]]] = []

    def record(self, request_id: str, **kw: Any) -> bool:
        if any(rid == request_id for rid, _ in self.rows):
            return False
        self.rows.append((request_id, kw))
        return True


class Inner:
    name = "bloomwinnow"
    extra = "the client's own attribute"

    def __init__(self, answer: r.Answer) -> None:
        self.answer = answer

    def ask(self, ask: r.Ask) -> r.Answer:
        return self.answer

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return self.answer

    def measure(self, ask: r.Ask) -> r.Estimate:
        return r.Estimate(budget_usd=1.0, estimated_cost_usd=1.0, model="m")


def paid(cost: float | None = 0.3, **kw: Any) -> r.Answer:
    fields: dict[str, Any] = {
        "kind": "video", "status": r.STATUS_DONE, "finished": True, "free": False,
        "cost_usd": cost, "cost_complete": True, "model": "gemini-4-neon",
        "answered_by": r.AnsweredBy(tier=r.TIER_PAID, channel="api"),
        "request_id": "rid-1",
    }
    fields.update(kw)
    return r.Answer(**fields)


def ask(rid: str = "rid-1") -> r.Ask:
    return r.Ask(prompt="x", need=r.Need(), spend=r.Spend(), request_id=rid)


class TestABloomwinnowPaidAnswerIsTheUsersSpend:
    def wrap(self, answer: r.Answer) -> tuple[routing.BilledToUser, Ledger]:
        ledger = Ledger()
        return routing.BilledToUser(Inner(answer), ledger, task_id="t1", run_id="run1"), ledger

    def test_it_writes_the_entry_the_way_the_functions_side_sums_it(self) -> None:
        wrapped, ledger = self.wrap(paid())
        got = wrapped.ask(ask())
        assert got.ledgered is True
        [(rid, row)] = ledger.rows
        assert rid == "rid-1"
        assert row == {
            "model": "gemini-4-neon", "cost_usd": 0.3, "cost_complete": True,
            "estimate_usd": 0.3, "kind": "video", "generation_id": None, "task_id": "t1",
            "run_id": "run1", "backend": "bloomwinnow",
        }

    def test_a_second_read_of_the_same_answer_is_not_a_second_entry(self) -> None:
        wrapped, ledger = self.wrap(paid())
        first = wrapped.ask(ask())
        again = wrapped.read(first, 5)
        assert len(ledger.rows) == 1 and again.ledgered is True

    @pytest.mark.parametrize(
        "answer",
        [
            paid(free=True),
            paid(cost=0.0),
            paid(cost=None),
            paid(finished=False),
            paid(answered_by=r.AnsweredBy(tier=r.TIER_SUB, channel="cli")),
            paid(request_id=None),
            paid(ledgered=True),
        ],
    )
    def test_a_free_or_unfinished_or_unpriced_answer_writes_nothing(
        self, answer: r.Answer
    ) -> None:
        wrapped, ledger = self.wrap(answer)
        wrapped.ask(ask() if answer.request_id else r.Ask(
            prompt="x", need=r.Need(), spend=r.Spend(), request_id=""))
        assert ledger.rows == []

    def test_a_ledger_that_fails_does_not_lose_the_answer_or_claim_it_ledgered(self) -> None:
        class Broken(Ledger):
            def record(self, *a: Any, **k: Any) -> bool:
                raise RuntimeError("down")

        wrapped = routing.BilledToUser(Inner(paid()), Broken())
        got = wrapped.ask(ask())
        assert got.answer is None and got.ledgered is False and got.cost_usd == 0.3

    def test_the_rest_of_the_backend_is_the_inner_ones(self) -> None:
        wrapped, _ = self.wrap(paid())
        assert wrapped.name == "bloomwinnow" and wrapped.extra == "the client's own attribute"
        assert wrapped.measure(ask()).budget_usd == 1.0


def test_the_ledger_writes_the_backend_it_is_told() -> None:
    from vid2lang_worker.spend_ledger import SpendLedger

    created: list[dict[str, Any]] = []

    class Doc:
        def create(self, data: dict[str, Any]) -> None:
            created.append(data)

    db = SimpleNamespace(collection=lambda _n: SimpleNamespace(document=lambda _i: Doc()))
    kw: dict[str, Any] = {"model": "m", "cost_usd": 1, "cost_complete": True, "estimate_usd": 1,
                          "kind": "text", "generation_id": None, "task_id": None, "run_id": None}
    SpendLedger(db, "u1").record("a", **kw)
    SpendLedger(db, "u1").record("b", backend="bloomwinnow", **kw)
    assert [c["backend"] for c in created] == ["openrouter", "bloomwinnow"]
    assert all(c["via"] == "worker" for c in created)


class TestTheAudioPreRunVerdict:
    """`audio_transcript.build_deps.month_allows`: the owner's pre-run Gemini verdict."""

    def deps(self, monkeypatch: pytest.MonkeyPatch, billed_to_uid: str | None) -> Any:
        from vid2lang_worker import audio_transcript as at
        from vid2lang_worker import router_bloomwinnow

        calls: list[str] = []
        closed = SimpleNamespace(allowed=False, reason="month full")
        monkeypatch.setattr(budget, "verdict", lambda *_a, **_k: calls.append("v") or closed)
        monkeypatch.setattr(router_bloomwinnow, "audio_router", lambda *_a: None)
        deps = at.build_deps(
            SimpleNamespace(cloud=False), SimpleNamespace(), SimpleNamespace(), "v",
            route=lambda _g: r.Router({"bloomwinnow": SimpleNamespace(name="bloomwinnow")},  # type: ignore[dict-item]
                                      route="bloomwinnow"),
            billed_to_uid=billed_to_uid,
        )
        deps.calls = calls  # type: ignore[attr-defined]
        return deps

    def test_the_owners_task_on_seats_is_still_held_by_a_full_month(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deps = self.deps(monkeypatch, None)
        assert deps.month_allows(1.0) == (False, "month full") and deps.calls == ["v"]

    def test_a_task_billed_to_a_user_never_asks_the_owners_month(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deps = self.deps(monkeypatch, "u1")
        allowed, _why = deps.month_allows(1.0)
        assert allowed is True and deps.calls == []

    def test_the_transcriber_is_told_who_it_is_billed_to(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from vid2lang_worker import audio_transcript as at
        from vid2lang_worker import media

        seen: list[tuple[Any, ...]] = []
        monkeypatch.setattr(at, "build_deps", lambda *a, **k: seen.append(a) or object())
        monkeypatch.setattr(media, "probe", lambda _p: {"durationSeconds": 5.0})
        monkeypatch.setattr(at, "transcribe", lambda *_a, **_k: "T")
        at.transcriber_for(None, None, None, "v", 1, billed_to_uid="u1")(
            tmp_path / "a.mp3", None, None)
        assert seen[0][-1] == "u1"


class TestTheTranscriptTaskNamesWhoPays:
    def billed(self, monkeypatch: pytest.MonkeyPatch, owner: bool) -> Any:
        from test_cloud_worker import bare_task

        from vid2lang_worker import audio_transcript as at
        from vid2lang_worker import tasks

        seen: dict[str, Any] = {}

        class Stop(Exception):
            pass

        def transcriber_for(*_a: Any, **k: Any) -> Any:
            seen.update(k)
            raise Stop

        monkeypatch.setattr(at, "transcriber_for", transcriber_for)
        monkeypatch.setattr(tasks.routing, "is_owners_task", lambda *_a: owner)
        monkeypatch.setattr(tasks, "_user_settings", lambda _db: {})
        monkeypatch.setattr(tasks, "storage_for", lambda _c: None)
        db = SimpleNamespace(collection=lambda _n: SimpleNamespace(
            document=lambda _i: SimpleNamespace(set=lambda *_a, **_k: None)))
        with pytest.raises(Stop):
            tasks.run_transcript_task(bare_task(runner="cloud"), SimpleNamespace(), db)  # type: ignore[arg-type]
        return seen["billed_to_uid"]

    def test_a_users_task_names_the_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.billed(monkeypatch, owner=False) == "u1"

    def test_the_owners_task_names_no_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.billed(monkeypatch, owner=True) is None
