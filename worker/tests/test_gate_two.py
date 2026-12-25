"""Gate 2: the translate, range and overview builders ask through the task's own routing."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from test_cloud_worker import bare_task
from test_routing import OWNER, world

from vid2lang_worker import router as r
from vid2lang_worker import routing, tasks
from vid2lang_worker.translate import Translator

LINES = [SimpleNamespace(text="hola"), SimpleNamespace(text="adiós")]


class Backend:
    """A backend stand-in that answers every chunk with the same translation."""

    def __init__(self, name: str, cost: float = 0.0, ledgered: bool = False,
                 reply: str | None = None, declined: str | None = None) -> None:
        self.name = name
        self.cost, self.ledgered, self.declined = cost, ledgered, declined
        self.reply = reply or json.dumps({"lines": [{"i": 0, "text": "hello"},
                                                    {"i": 1, "text": "bye"}]})
        self.asks: list[r.Ask] = []

    def ask(self, ask: r.Ask) -> r.Answer:
        self.asks.append(ask)
        if self.declined:
            return r.Answer(status=r.STATUS_FAILED, finished=True, reason=self.declined,
                            declined=True)
        return r.Answer(status=r.STATUS_DONE, finished=True, answer=self.reply,
                        cost_usd=self.cost, ledgered=self.ledgered, model="acme/text")

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return answer

    def measure(self, ask: r.Ask) -> r.Estimate:
        raise AssertionError


def routed(backend: Backend) -> r.Router:
    return r.Router(backend)  # type: ignore[arg-type]


class TestTranslateThroughTheRouter:
    def test_the_one_ask_is_the_paid_one(self) -> None:
        backend = Backend("openrouter", cost=0.01, ledgered=True)
        done = Translator("", gateway=routed(backend)).translate(LINES, "es")
        assert done is not None and len(done.segments) == 2
        assert [a.spend.allow_paid for a in backend.asks] == [True]

    def test_what_it_billed_is_on_the_translation_and_so_is_what_the_ledger_holds(self) -> None:
        done = Translator("", gateway=routed(Backend("openrouter", 0.012, True))).translate(
            LINES, "es")
        assert done is not None
        assert done.cost_usd == pytest.approx(0.012) and done.ledgered_usd == pytest.approx(0.012)

    def test_an_unledgered_bill_is_cost_without_a_ledgered_part(self) -> None:
        done = Translator("", gateway=routed(Backend("openrouter", 0.02, False))).translate(
            LINES, "es")
        assert done is not None and done.cost_usd == pytest.approx(0.02)
        assert done.ledgered_usd == 0.0

    def test_a_bad_answer_that_was_billed_is_still_counted(self) -> None:
        backend = Backend("openrouter", 0.01, True, reply="not json")
        done = Translator("", gateway=routed(backend)).translate(LINES, "es")
        assert done is not None and len(backend.asks) == 2, "one re-ask, then a gap"
        assert done.cost_usd == pytest.approx(0.02) and done.ledgered_usd == pytest.approx(0.02)

    def test_a_declined_ask_says_it_was_their_connection_not_the_owners_capacity(self) -> None:
        done = Translator("", gateway=routed(Backend("openrouter", declined="month_cap"))
                          ).translate(LINES, "es")
        assert done is not None and done.deferred
        assert "OpenRouter connection" in (done.note or "") and "owner" not in done.note
        assert done.cost_usd == 0.0

    def test_a_second_translation_does_not_inherit_the_first_ones_bill(self) -> None:
        translator = Translator("", gateway=routed(Backend("openrouter", 0.01, True)))
        translator.translate(LINES, "es")
        again = translator.translate(LINES, "es")
        assert again is not None and again.cost_usd == pytest.approx(0.01)


class TestTheTranslationRecord:
    def written(self, **billing: float) -> dict[str, Any]:
        docs: list[dict[str, Any]] = []

        class Node:
            def collection(self, _n: str) -> Node:
                return self

            def document(self, _i: str) -> Node:
                return self

            def set(self, data: dict[str, Any]) -> None:
                docs.append(data)

        translation = Translator("", gateway=routed(Backend("openrouter", **billing))
                                 ).translate(LINES, "es")
        tasks._record_translation_spend("v", Node(), translation)
        return docs[0]["usage"]

    def test_a_ledgered_translation_says_so_on_the_run_the_pot_sums(self) -> None:
        assert self.written(cost=0.03, ledgered=True) == {
            "estimatedCostUsd": pytest.approx(0.03), "ledgeredUsd": pytest.approx(0.03)}

    def test_the_owners_translation_record_has_no_ledgered_field(self) -> None:
        assert list(self.written(cost=0.03, ledgered=False)) == ["estimatedCostUsd"]


class TestWhoseGeminiKeyIsThis:
    def test_a_task_that_names_no_one_or_the_owner_is_the_owners(self) -> None:
        db = world(OWNER, "owner-uid")
        assert routing.is_owners_task(db, None)
        assert routing.is_owners_task(db, "owner-uid")

    def test_someone_else_is_not_and_not_knowing_is_not(self) -> None:
        db = world(OWNER, "owner-uid")
        assert not routing.is_owners_task(db, "u1")

        class Broken:
            def collection(self, *_a: Any) -> Any:
                raise RuntimeError("down")

            document = collection

        assert not routing.is_owners_task(Broken(), "owner-uid")

    def attach(self, monkeypatch: pytest.MonkeyPatch, gateway: Any, owner: bool) -> list[Any]:
        built: list[Any] = []
        monkeypatch.setattr(tasks, "_routed", lambda *_a: gateway)
        monkeypatch.setattr(tasks.routing, "is_owners_task", lambda *_a: owner)
        monkeypatch.setattr(
            tasks, "Translator",
            lambda *a, **k: built.append((a, k)) or SimpleNamespace(
                translate=lambda *_a: None),
        )
        result = SimpleNamespace(segments=[], language="es", translation=None)
        tasks._attach_translation(result, SimpleNamespace(gemini_api_key="owner-key"), "en",
                                  "v", None, bare_task(runner="cloud"))
        return built

    def test_someone_elses_task_with_no_router_never_reaches_the_owners_gemini(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self.attach(monkeypatch, None, owner=False) == []

    def test_the_owners_task_with_no_router_still_falls_to_its_own_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = self.attach(monkeypatch, None, owner=True)
        assert built and built[0][0][0] == "owner-key"

    def test_a_routed_task_is_translated_through_its_router(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mine = routed(Backend("openrouter"))
        built = self.attach(monkeypatch, mine, owner=False)
        assert built[0][1]["gateway"] is mine


class TestTheRangeBuildersAreRouted:
    @pytest.mark.parametrize(("handler", "overview"),
                             [("run_eyes_range_task", False), ("run_eyes_overview_task", True)])
    def test_the_handler_hands_the_builder_this_tasks_routing(
        self, monkeypatch: pytest.MonkeyPatch, handler: str, overview: bool
    ) -> None:
        from vid2lang_worker import eyes_range

        seen: dict[str, Any] = {}

        def build_deps(config: Any, db: Any, route: Any = None) -> str:
            seen["route"] = route
            return "deps"

        monkeypatch.setattr(eyes_range, "build_deps", build_deps)
        monkeypatch.setattr(eyes_range, "run", lambda *a, **k: seen.update(
            overview=k.get("overview", False), uid=k.get("uid")))
        asked: list[Any] = []

        def router_for(config: Any, db: Any, **kw: Any) -> str:
            asked.append(kw)
            return "routed"

        monkeypatch.setattr(tasks.routing, "router_for", router_for)
        getattr(tasks, handler)(bare_task(runner="cloud"), SimpleNamespace(), None)
        assert seen["overview"] is overview
        assert seen["uid"] == "u1", "the task's user is who the attempt is billed to"
        assert seen["route"]() == "routed"
        assert asked[0]["uid"] == "u1"

    def test_the_builder_uses_what_the_route_returns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vid2lang_worker import eyes_range

        monkeypatch.setattr("vid2lang_worker.render.load_prompts", lambda: {})
        monkeypatch.setattr("vid2lang_worker.render.load_schema", lambda _n: {})
        monkeypatch.setattr("vid2lang_worker.storage.storage_for", lambda _c: object())
        mine = routed(Backend("openrouter"))
        deps = eyes_range.build_deps(SimpleNamespace(), None, route=lambda: mine)
        assert deps.gateway is mine


class TestCoarseTimesAreRecorded:
    """Whole-second words from OpenRouter's whisper-1 are accepted, and the transcript says so."""

    def made(self, tmp_path: Any, notes: list[str]) -> Any:
        from test_cloud_worker import OpenRouterStandIn, audio_rig

        from vid2lang_worker import audio_transcript as at

        class Backend(OpenRouterStandIn):
            def ask(self, ask: r.Ask) -> r.Answer:
                answer = super().ask(ask)
                answer.notes = list(notes)
                return answer

        deps, _piece, _spend, _deleted = audio_rig(tmp_path, Backend())
        deps.cut = lambda audio, start, end, dest: dest.write_bytes(b"x")
        return at.transcribe(
            tmp_path / "a.mp3", deps, video_id="v", duration=30.0, workdir=tmp_path
        )

    def test_a_coarse_transcript_is_accepted_and_says_so_on_the_transcript(
        self, tmp_path: Any
    ) -> None:
        got = self.made(tmp_path, [r.NOTE_TIMES_COARSE])
        assert got.segments, "the words are kept, not failed or re-asked"
        made = got.transcription
        assert made["timing"] == "coarse" and "whole seconds" in made["timingNote"]
        assert [p["timing"] for p in made["parts"]] == ["coarse"]
        from vid2lang_worker import audio_transcript as at

        assert got.validation.note == at.COARSE_TIMING_NOTE
        assert "whole seconds" in got.validation.note
        assert not [c for c in got.validation.checks if c.name == "timing"], (
            "a note, not a new check name the shared schema would have to learn"
        )

    def test_an_ordinary_transcript_carries_none_of_it(self, tmp_path: Any) -> None:
        got = self.made(tmp_path, [])
        assert "timing" not in got.transcription and "timingNote" not in got.transcription
        assert all("timing" not in p for p in got.transcription["parts"])
        assert got.validation.note is None
        assert not [c for c in got.validation.checks if c.name == "timing"]
