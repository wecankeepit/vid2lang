"""The shipped OpenRouter model table: stage 0's measured rows, and the rules they carry.

`docs/MULTI-USER.md` §3.3a. Nothing here calls OpenRouter; the backend runs against the same
recorded fakes as `test_router_openrouter`, with the table the worker really ships.
"""

from __future__ import annotations

from typing import Any

import pytest
from openrouter_fakes import FakeDb, Net
from test_router_openrouter import (
    CHAT,
    KEY,
    STT,
    UID,
    audio_ask,
    completion,
    text_ask,
    video_ask,
)

from vid2lang_worker import router as r
from vid2lang_worker import router_openrouter as ro
from vid2lang_worker.connection_keys import Secret
from vid2lang_worker.spend_ledger import SpendLedger

T = ro.MODEL_TABLE
TIGHT = r.Time(precision_s=1.0, frame_exact=r.FRAME_EXACT_PREFERRED)


def backend(monkeypatch: pytest.MonkeyPatch) -> tuple[r.Router, Net]:
    net = Net()
    monkeypatch.setattr(ro.urllib.request, "urlopen", net)
    one = ro.OpenRouterBackend(
        key=lambda: Secret(KEY), ledger=SpendLedger(FakeDb(), UID), cap_usd=50
    )
    net.on("GET", ro.BASE_URL + "/generation", (200, {"data": {"total_cost": 0.01}}))
    return r.Router({"openrouter": one}, route="openrouter"), net


def video(level: str, time: r.Time | None = None, **kw: Any) -> r.Ask:
    ask = video_ask(level=level, **kw)
    need = r.Need(
        level=level, modalities_in=ask.need.modalities_in, modality_out=r.OUT_JSON, time=time
    )
    return r.Ask(**{**ask.__dict__, "need": need})


class TestTheRows:
    def test_the_measured_rows_and_nothing_more(self) -> None:
        assert set(T) == {
            ("fast", "video"),
            ("standard", "video"),
            ("standard", "transcript"),
            ("fast", "text"),
            ("standard", "text"),
            ("best", "text"),
        }

    def test_video_standard_is_35_flash_and_takes_a_youtube_link(self) -> None:
        model = T[("standard", "video")]
        assert (model.slug, model.youtube) == ("google/gemini-3.5-flash", True)
        assert model.serves_tight_time

    def test_video_fast_is_lite_and_will_not_serve_a_tight_time(self) -> None:
        model = T[("fast", "video")]
        assert model.slug == "google/gemini-3.1-flash-lite" and not model.serves_tight_time

    def test_video_is_estimated_at_the_measured_91_tokens_a_second(self) -> None:
        assert T[("standard", "video")].video_tokens_per_s == 91.0
        assert T[("fast", "video")].video_tokens_per_s == 91.0

    def test_the_transcript_row_is_whisper_1_priced_by_the_second_and_coarse(self) -> None:
        model = T[("standard", "transcript")]
        assert model.slug == "openai/whisper-1" and model.time_coarse
        assert model.usd_per_audio_second == pytest.approx(0.006 / 60)

    def test_text_rows_are_by_price(self) -> None:
        assert [T[(lv, "text")].slug for lv in ("fast", "standard", "best")] == [
            "google/gemini-3.1-flash-lite",
            "google/gemini-3.5-flash",
            "google/gemini-4-neon",
        ]

    def test_no_gemini_model_is_ever_a_transcript_and_nothing_audio_is_read_by_chat(self) -> None:
        """Gemini audio's times drifted up to 30 s early: never where times matter."""
        for (level, shape), model in T.items():
            if shape == ro.SHAPE_TRANSCRIPT:
                assert not model.slug.startswith("google/"), (level, model.slug)
                assert model.usd_per_audio_second is not None
        assert not any(shape == ro.SHAPE_AUDIO for _level, shape in T)

    def test_a_non_transcript_audio_ask_has_no_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, net = backend(monkeypatch)
        answer = router.ask(audio_ask(out=r.OUT_TEXT))
        assert answer.reason == "no_model" and net.sent == []


class TestATightTimeOnVideo:
    def test_fast_with_no_time_asked_uses_lite(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        router.ask(video("fast"))
        assert net.to(CHAT)[0].json()["model"] == "google/gemini-3.1-flash-lite"

    @pytest.mark.parametrize(
        "time",
        [
            r.Time(precision_s=1.0),
            r.Time(precision_s=0.5),
            r.Time(frame_exact=r.FRAME_EXACT_PREFERRED),
            r.Time(frame_exact=r.FRAME_EXACT_REQUIRED),
            TIGHT,
        ],
    )
    def test_a_tight_ask_at_fast_goes_up_to_standard(
        self, monkeypatch: pytest.MonkeyPatch, time: r.Time
    ) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        router.ask(video("fast", time))
        assert net.to(CHAT)[0].json()["model"] == "google/gemini-3.5-flash"

    def test_a_loose_time_stays_on_lite(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        router.ask(video("fast", r.Time(precision_s=5.0)))
        assert net.to(CHAT)[0].json()["model"] == "google/gemini-3.1-flash-lite"

    def test_the_estimate_is_for_the_model_that_will_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        router, _net = backend(monkeypatch)
        loose = router.measure(video("fast"))
        tight = router.measure(video("fast", TIGHT))
        assert (loose.model, tight.model) == (
            "google/gemini-3.1-flash-lite",
            "google/gemini-3.5-flash",
        )
        assert tight.estimated_cost_usd > loose.estimated_cost_usd

    def test_the_youtube_link_is_pinned_to_ai_studio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        router.ask(video("standard", TIGHT))
        body = net.to(CHAT)[0].json()
        assert body["provider"] == {"order": ["google-ai-studio"], "allow_fallbacks": False}

    @pytest.mark.parametrize("time", [None, TIGHT])
    def test_best_video_is_served_by_the_best_row_there_is(
        self, monkeypatch: pytest.MonkeyPatch, time: r.Time | None
    ) -> None:
        """Eyes asks for `best`; no `best` row is measured, so `standard` answers."""
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        router.ask(video("best", time))
        assert net.to(CHAT)[0].json()["model"] == "google/gemini-3.5-flash"

    def test_best_transcript_falls_to_whisper(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, _net = backend(monkeypatch)
        base = audio_ask()
        need = r.Need(level="best", modalities_in=base.need.modalities_in,
                      modality_out=r.OUT_TRANSCRIPT)
        got = router.measure(r.Ask(**{**base.__dict__, "need": need}))
        assert got.model == "openai/whisper-1"

    def test_a_tight_best_ask_never_lands_on_lite(self) -> None:
        only_fast = {("fast", "video"): T[("fast", "video")]}
        one = ro.OpenRouterBackend(
            key=lambda: Secret(KEY), ledger=SpendLedger(FakeDb(), UID), cap_usd=5,
            models=only_fast,
        )
        assert one.ask(video("best", TIGHT)).reason == "no_model"
        assert one.measure(video("best")).model == "google/gemini-3.1-flash-lite"

    def test_a_tight_ask_with_nothing_above_a_loose_model_says_so(self) -> None:
        only_fast = {("fast", "video"): T[("fast", "video")]}
        one = ro.OpenRouterBackend(
            key=lambda: Secret(KEY), ledger=SpendLedger(FakeDb(), UID), cap_usd=5,
            models=only_fast,
        )
        answer = one.ask(video("fast", TIGHT))
        assert answer.reason == "no_model" and "tight time" in (answer.error or "")

    def test_the_video_estimate_uses_91_tokens_a_second(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        router, _net = backend(monkeypatch)
        ask = video("standard")  # 60 s, the default prompt, 8192 output tokens
        model = T[("standard", "video")]
        prompt_tokens = len(ask.prompt) / 4 + 60 * 91.0
        expected = (
            prompt_tokens * model.prompt_usd_per_token + 8192 * model.completion_usd_per_token
        )
        assert router.measure(ask).estimated_cost_usd == pytest.approx(expected)


class TestWhisperAnswers:
    def ask(self, monkeypatch: pytest.MonkeyPatch, time: r.Time | None) -> r.Answer:
        router, net = backend(monkeypatch)
        net.on("POST", STT, (200, {"text": "hi", "segments": [
            {"id": 0, "start": 2.0, "end": 3.0, "text": "hi"}]}))
        base = audio_ask()
        need = r.Need(modalities_in=base.need.modalities_in, modality_out=r.OUT_TRANSCRIPT,
                      time=time)
        net.on("GET", base.media.url, (200, b"mp3-bytes"))
        return router.ask(r.Ask(**{**base.__dict__, "need": need}))

    def test_a_tight_ask_is_answered_but_not_met(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer = self.ask(monkeypatch, TIGHT)
        assert answer.status == r.STATUS_DONE and answer.timed is True
        assert answer.meets_time is False

    def test_a_loose_ask_makes_no_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.ask(monkeypatch, r.Time(precision_s=5.0)).meets_time is None

    def test_no_time_asked_makes_no_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.ask(monkeypatch, None).meets_time is None

    def test_every_whisper_answer_says_its_times_are_whole_seconds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even when no time was asked: the caller records what the times are."""
        assert self.ask(monkeypatch, None).notes == [r.NOTE_TIMES_COARSE]


class TestText:
    @pytest.mark.parametrize(
        ("level", "slug"),
        [
            ("fast", "google/gemini-3.1-flash-lite"),
            ("standard", "google/gemini-3.5-flash"),
            ("best", "google/gemini-4-neon"),
        ],
    )
    def test_each_level_asks_its_own_model(
        self, monkeypatch: pytest.MonkeyPatch, level: str, slug: str
    ) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        ask = text_ask()
        router.ask(r.Ask(**{**ask.__dict__, "need": r.Need(level=level,
                                                             modality_out=r.OUT_JSON)}))
        assert net.to(CHAT)[0].json()["model"] == slug

    def test_a_text_ask_has_no_tight_time_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        router, net = backend(monkeypatch)
        net.on("POST", CHAT, (200, completion()))
        ask = text_ask()
        need = r.Need(level="fast", modality_out=r.OUT_JSON, time=TIGHT)
        router.ask(r.Ask(**{**ask.__dict__, "need": need}))
        assert net.to(CHAT)[0].json()["model"] == "google/gemini-3.1-flash-lite"


class TestALevelWithNoRow:
    def test_it_is_not_quietly_served_by_a_dearer_level(self) -> None:
        """Only a tight time moves an ask up; an unmeasured level is not a reason to."""
        only_standard = {("standard", "text"): T[("standard", "text")]}
        one = ro.OpenRouterBackend(
            key=lambda: Secret(KEY),
            ledger=SpendLedger(FakeDb(), UID),
            cap_usd=5,
            models=only_standard,
        )
        ask = text_ask()
        fast = r.Ask(**{**ask.__dict__, "need": r.Need(level="fast", modality_out=r.OUT_JSON)})
        assert one.ask(fast).reason == "no_model"
