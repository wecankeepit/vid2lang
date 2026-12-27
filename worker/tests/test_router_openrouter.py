"""The OpenRouter backend, against a recorded fake. No test here makes a live call.

What is pinned: the request each shape produces, the status mapping (402/429 failed, a content
block refused), that cost is complete only when `/generation` answered, that money is checked
before anything is sent and written once afterwards, and that the user's key reaches nothing but
the `Authorization` header.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import pytest
from openrouter_fakes import FakeDb, Net

from vid2lang_worker import router as r
from vid2lang_worker import router_openrouter as ro
from vid2lang_worker.connection_keys import ConnectionKeyError, Secret
from vid2lang_worker.spend_ledger import SpendLedger

KEY = "sk-or-v1-feedfacefeedface-TOPSECRET"
BASE = "https://openrouter.ai/api/v1"
CHAT = f"{BASE}/chat/completions"
GEN = f"{BASE}/generation"
STT = f"{BASE}/audio/transcriptions"
FILES = "https://storage.googleapis.com/"
UID = "u1"
YOUTUBE = "https://www.youtube.com/watch?v=abc123"
SIGNED = "https://storage.googleapis.com/vid2lang-handoff/x.mp4?X-Goog-Signature=zz"
NOW = datetime(2026, 12, 19, tzinfo=UTC)

TEXT_MODEL = ro.Model("acme/text-1", prompt_usd_per_token=1e-6, completion_usd_per_token=2e-6)
VIDEO_MODEL = ro.Model(
    "google/gemini-x",
    prompt_usd_per_token=1e-6,
    completion_usd_per_token=4e-6,
    youtube=True,
    max_inline_bytes=1024,
)
PLAIN_VIDEO_MODEL = ro.Model("acme/video-1", 1e-6, 4e-6, youtube=False, max_inline_bytes=1024)
STT_MODEL = ro.Model("acme/whisper-x", usd_per_audio_second=0.0001)
AUDIO_CHAT_MODEL = ro.Model("acme/audio-1", 1e-6, 1e-6)

TABLE = {
    ("standard", "text"): TEXT_MODEL,
    ("best", "video"): VIDEO_MODEL,
    ("standard", "video"): PLAIN_VIDEO_MODEL,
    ("standard", "transcript"): STT_MODEL,
    ("standard", "audio"): AUDIO_CHAT_MODEL,
}


def completion(
    text: str = '{"a": 1}', *, cost: float | None = 0.012, finish: str = "stop", **extra: Any
) -> dict[str, Any]:
    usage: dict[str, Any] = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    if cost is not None:
        usage["cost"] = cost
    message = {"role": "assistant", "content": text, **extra}
    return {
        "id": "gen-abc123",
        "choices": [{"finish_reason": finish, "message": message}],
        "usage": usage,
    }


def generation(total: float = 0.0125, provider: str = "Google AI Studio") -> tuple[int, Any]:
    return 200, {"data": {"total_cost": total, "provider_name": provider}}


def err(status: int, message: str = "x", **metadata: Any) -> tuple[int, Any]:
    error: dict[str, Any] = {"code": status, "message": message}
    if metadata:
        error["metadata"] = metadata
    return status, {"error": error}


class Setup:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, key: str | None = KEY, cap: float = 10):
        self.net = Net()
        self.db = FakeDb()
        self.slept: list[float] = []
        self.key_calls = 0
        self.key = Secret(key) if key is not None else None
        monkeypatch.setattr(ro.urllib.request, "urlopen", self.net)
        self.ledger = SpendLedger(self.db, UID, now=lambda: NOW)
        self.backend = ro.OpenRouterBackend(
            key=self._key,
            ledger=self.ledger,
            cap_usd=cap,
            models=TABLE,
            task_id="task9",
            run_id="run1",
            sleep=self.slept.append,
        )
        self.router = r.Router({"openrouter": self.backend}, route="openrouter")

    def _key(self) -> Secret | None:
        self.key_calls += 1
        return self.key

    def chat(self, *replies: tuple[int, Any]) -> Setup:
        self.net.on("POST", CHAT, *replies)
        return self

    def gen(self, *replies: tuple[int, Any]) -> Setup:
        self.net.on("GET", GEN, *replies)
        return self

    def files(self, blob: bytes) -> Setup:
        self.net.on("GET", FILES, (200, blob))
        return self

    def ok(self, text: str = '{"a": 1}', total: float = 0.0125) -> Setup:
        return self.chat((200, completion(text))).gen(generation(total))

    def ledger_docs(self) -> dict[str, dict[str, Any]]:
        return self.db.store(f"users/{UID}/spend")


@pytest.fixture
def s(monkeypatch: pytest.MonkeyPatch) -> Setup:
    return Setup(monkeypatch)


def text_ask(**kw: Any) -> r.Ask:
    defaults: dict[str, Any] = {
        "prompt": "say hi",
        "need": r.Need(modality_out=r.OUT_JSON),
        "spend": r.Spend(allow_paid=True, ceiling_usd=1.0),
        "request_id": "rid-1",
        "output_schema": {"type": "object"},
    }
    defaults.update(kw)
    return r.Ask(**defaults)


def vmedia(url: str = YOUTUBE, end: float | None = 60.0, **kw: Any) -> r.Media:
    start = 0.0 if end is not None else None
    if url == YOUTUBE:
        # A link is billed whole: the ask says how long the whole video is (60 s here).
        kw.setdefault("duration_s", end if end is not None else 60.0)
    return r.Media(kind=r.MODALITY_VIDEO, url=url, start_s=start, end_s=end, **kw)


def video_ask(url: str = YOUTUBE, level: str = "best", **kw: Any) -> r.Ask:
    need = r.Need(
        level=level,
        modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO),
        modality_out=r.OUT_JSON,
    )
    defaults: dict[str, Any] = {
        "prompt": "describe",
        "need": need,
        "spend": r.Spend(allow_paid=True, ceiling_usd=5.0),
        "request_id": "rid-v",
        "media": vmedia(url),
    }
    defaults.update(kw)
    return r.Ask(**defaults)


def audio_ask(out: str = r.OUT_TRANSCRIPT, **kw: Any) -> r.Ask:
    media = r.Media(
        kind=r.MODALITY_AUDIO, url=SIGNED, start_s=830.0, end_s=900.0, mime="audio/mpeg"
    )
    defaults: dict[str, Any] = {
        "prompt": "",
        "need": r.Need(modalities_in=(r.MODALITY_AUDIO,), modality_out=out),
        "spend": r.Spend(allow_paid=True, ceiling_usd=1.0),
        "request_id": "rid-a",
        "media": media,
    }
    defaults.update(kw)
    return r.Ask(**defaults)


# ----------------------------------------------------------------------------- no table row


class TestAnAskWithNoRowInTheTable:
    def test_an_ask_with_no_model_fails_in_words_and_sends_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        net = Net()
        monkeypatch.setattr(ro.urllib.request, "urlopen", net)
        opened: list[int] = []

        def key() -> Secret:
            opened.append(1)
            return Secret(KEY)

        backend = ro.OpenRouterBackend(
            key=key, ledger=SpendLedger(FakeDb(), UID), cap_usd=10, models={}
        )
        answer = r.Router({"openrouter": backend}, route="openrouter").ask(text_ask())
        assert (answer.status, answer.reason) == (r.STATUS_FAILED, "no_model")
        assert answer.declined and "no OpenRouter model is set" in (answer.error or "")
        assert net.sent == [] and opened == [], "no request, and the key was not even opened"

    def test_a_missing_level_falls_to_standard(self, s: Setup) -> None:
        s.ok()
        assert s.router.ask(text_ask()).status == r.STATUS_DONE
        assert s.net.to(CHAT)[0].json()["model"] == "acme/text-1"


# --------------------------------------------------------------------------------- the text


class TestATextAsk:
    def ask(self, s: Setup, **kw: Any) -> r.Answer:
        s.ok()
        return s.router.ask(text_ask(**kw))

    def test_the_request(self, s: Setup) -> None:
        self.ask(s)
        sent = s.net.to(CHAT)[0]
        body = sent.json()
        assert sent.method == "POST"
        assert body["model"] == "acme/text-1"
        content = [{"type": "text", "text": "say hi"}]
        assert body["messages"] == [{"role": "user", "content": content}]
        assert body["max_tokens"] == ro.DEFAULT_OUTPUT_TOKENS
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["schema"] == {"type": "object"}
        assert "provider" not in body
        assert sent.headers["authorization"] == f"Bearer {KEY}"

    def test_a_max_output_is_the_callers_not_the_default(self, s: Setup) -> None:
        self.ask(s, max_output_tokens=500)
        assert s.net.to(CHAT)[0].json()["max_tokens"] == 500

    def test_no_schema_means_no_response_format(self, s: Setup) -> None:
        self.ask(s, output_schema=None)
        assert "response_format" not in s.net.to(CHAT)[0].json()

    def test_the_answer(self, s: Setup) -> None:
        answer = self.ask(s)
        assert answer.status == r.STATUS_DONE and answer.finished
        assert answer.answer == '{"a": 1}' and answer.schema_ok is True
        assert answer.backend == "openrouter" and answer.model == "acme/text-1"
        assert answer.usage == {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}
        by = answer.answered_by
        assert (by.tier, by.channel, by.model) == (r.TIER_PAID, "api", "acme/text-1")
        assert answer.free is False and answer.handle is None

    def test_text_that_is_not_json_is_schema_not_ok(self, s: Setup) -> None:
        s.ok("not json")
        assert s.router.ask(text_ask()).schema_ok is False

    def test_a_read_returns_the_answer_it_is_given(self, s: Setup) -> None:
        answer = self.ask(s)
        assert s.router.read(answer, 5) is answer


# ------------------------------------------------------------------------------------ cost


class TestCostIsCompleteOnlyWhenGenerationAnswered:
    def test_generation_answered(self, s: Setup) -> None:
        s.chat((200, completion(cost=0.012))).gen(generation(0.0125))
        answer = s.router.ask(text_ask())
        assert (answer.cost_usd, answer.cost_complete) == (0.0125, True)
        assert answer.answered_by.cost_usd == 0.0125
        assert answer.answered_by.surface == "Google AI Studio"
        assert s.net.to(GEN)[0].url.endswith("?id=gen-abc123")

    def test_generation_never_answers_so_usage_cost_stands_and_is_not_complete(
        self, s: Setup
    ) -> None:
        s.chat((200, completion(cost=0.012))).gen(err(404))
        answer = s.router.ask(text_ask())
        assert (answer.cost_usd, answer.cost_complete) == (0.012, False)
        assert len(s.net.to(GEN)) == ro.GENERATION_TRIES
        assert len(s.slept) == ro.GENERATION_TRIES - 1, "it waited between tries, not after"

    def test_a_lagging_generation_is_waited_for(self, s: Setup) -> None:
        s.chat((200, completion())).gen(err(404), err(404), generation(0.02))
        answer = s.router.ask(text_ask())
        assert (answer.cost_usd, answer.cost_complete) == (0.02, True)

    def test_no_cost_anywhere_falls_to_the_estimate_and_says_so(self, s: Setup) -> None:
        s.chat((200, completion(cost=None))).gen(err(404))
        answer = s.router.ask(text_ask())
        estimate = (len("say hi") / 4) * 1e-6 + ro.DEFAULT_OUTPUT_TOKENS * 2e-6
        assert answer.cost_usd == pytest.approx(estimate) and answer.cost_complete is False

    def test_what_it_cost_is_written_once_to_the_users_own_ledger(self, s: Setup) -> None:
        s.ok(total=0.0125)
        answer = s.router.ask(text_ask())
        assert answer.ledgered is True
        assert list(s.ledger_docs()) == ["rid-1"]
        doc = s.ledger_docs()["rid-1"]
        assert doc["backend"] == "openrouter" and doc["model"] == "acme/text-1"
        assert doc["costUsd"] == 0.0125 and doc["costComplete"] is True
        assert doc["generationId"] == "gen-abc123" and doc["kind"] == "text"
        assert doc["taskId"] == "task9" and doc["runId"] == "run1"
        assert doc["month"] == "2026-12" and doc["via"] == "worker"
        assert doc["requestId"] == "rid-1" and doc["estimateUsd"] > 0 and doc["at"]

    def test_over_its_ceiling_afterwards_says_over_cap(self, s: Setup) -> None:
        s.ok(total=3.0)
        answer = s.router.ask(text_ask(spend=r.Spend(allow_paid=True, ceiling_usd=1.0)))
        assert answer.over_cap is True and answer.status == r.STATUS_DONE


class TestMoneyIsCheckedBeforeAnythingIsSent:
    def test_an_estimate_over_the_asks_ceiling(self, s: Setup) -> None:
        answer = s.router.ask(text_ask(spend=r.Spend(allow_paid=True, ceiling_usd=0.0001)))
        assert (answer.status, answer.reason) == (r.STATUS_FAILED, "over_cap")
        assert answer.declined
        assert answer.held and s.net.sent == [] and s.key_calls == 0

    def test_the_monthly_cap_counts_what_the_user_already_spent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s = Setup(monkeypatch, cap=1.0)
        s.ledger_docs()["earlier"] = {"month": "2026-12", "costUsd": 0.99}
        answer = s.router.ask(text_ask(max_output_tokens=10_000))
        assert answer.reason == "month_cap" and answer.held and s.net.sent == []

    def test_another_months_spend_does_not_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = Setup(monkeypatch, cap=1.0)
        s.ledger_docs()["old"] = {"month": "2026-11", "costUsd": 50.0}
        s.ok()
        assert s.router.ask(text_ask()).status == r.STATUS_DONE

    def test_only_this_users_ledger_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = Setup(monkeypatch, cap=1.0)
        s.db.store("users/someone-else/spend")["x"] = {"month": "2026-12", "costUsd": 99.0}
        s.ok()
        assert s.router.ask(text_ask()).status == r.STATUS_DONE

    def test_the_same_id_is_never_paid_for_twice(self, s: Setup) -> None:
        s.ok()
        s.router.ask(text_ask())
        before = len(s.net.sent)
        again = s.router.ask(text_ask())
        assert again.status == r.STATUS_FAILED and "already" in (again.error or "")
        assert len(s.net.sent) == before, "no second request, so no second bill"

    def test_an_ask_that_does_not_allow_paid_is_not_made(self, s: Setup) -> None:
        answer = s.router.ask(text_ask(spend=r.Spend(allow_paid=False)))
        assert answer.reason == "unavailable" and s.net.sent == []

    def test_a_failed_call_that_cost_nothing_writes_nothing(self, s: Setup) -> None:
        s.chat(err(402, "no credits"))
        s.router.ask(text_ask())
        assert s.ledger_docs() == {}


# ----------------------------------------------------------------------------- the statuses


class TestStatuses:
    def reply(self, s: Setup, status: int, body: Any) -> r.Answer:
        # A generation that was made is looked up even when it ended without an answer: a
        # provider can bill for a refusal.
        s.chat((status, body)).gen(generation(0.0))
        return s.router.ask(text_ask())

    def test_402_is_failed_with_a_reason_not_refused(self, s: Setup) -> None:
        answer = self.reply(s, *err(402, "Insufficient credits"))
        assert (answer.status, answer.reason) == (r.STATUS_FAILED, "over_cap")
        assert not answer.refused and "credits" in (answer.error or "")
        assert (answer.cost_usd, answer.cost_complete) == (0.0, True)
        assert len(s.net.sent) == 1, "a 402 is not retried"

    def test_429_is_failed_and_retryable_and_is_not_retried_here(self, s: Setup) -> None:
        answer = self.reply(s, *err(429, "Rate limit exceeded"))
        assert (answer.status, answer.reason) == (r.STATUS_FAILED, "unavailable")
        assert answer.retryable is True and len(s.net.sent) == 1

    def test_a_provider_content_policy_block_is_refused_and_final(self, s: Setup) -> None:
        answer = self.reply(s, *err(403, "blocked", error_type="content_policy_violation"))
        assert answer.status == r.STATUS_REFUSED and answer.refused
        assert answer.refusal_kind in r.CONTENT_REFUSALS and answer.reason == "content"

    def test_a_moderation_flag_is_refused(self, s: Setup) -> None:
        answer = self.reply(s, *err(403, "flagged", reasons=["violence"], flagged_input="..."))
        assert answer.status == r.STATUS_REFUSED

    def test_a_403_that_is_not_about_content_is_a_failure(self, s: Setup) -> None:
        assert self.reply(s, *err(403, "guardrail")).status == r.STATUS_FAILED

    def test_finish_reason_content_filter_is_refused(self, s: Setup) -> None:
        answer = self.reply(s, 200, completion("", finish="content_filter"))
        assert answer.status == r.STATUS_REFUSED

    def test_a_message_refusal_is_refused(self, s: Setup) -> None:
        answer = self.reply(s, 200, completion("", refusal="I can't help with that"))
        assert answer.status == r.STATUS_REFUSED

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            (401, "no_key"),
            (400, "bad_input"),
            (413, "bad_input"),
            (504, "timeout"),
            (524, "timeout"),
            (500, "unavailable"),
            (503, "unavailable"),
        ],
    )
    def test_the_other_statuses(self, s: Setup, status: int, reason: str) -> None:
        answer = self.reply(s, *err(status))
        assert (answer.status, answer.reason) == (r.STATUS_FAILED, reason)

    def test_an_error_inside_a_200_is_a_failure(self, s: Setup) -> None:
        body = completion("")
        body["error"] = {"message": "provider dropped"}
        assert self.reply(s, 200, body).status == r.STATUS_FAILED

    def test_an_empty_reply_is_a_failure_not_a_done_answer(self, s: Setup) -> None:
        answer = self.reply(s, 200, completion(""))
        assert answer.status == r.STATUS_FAILED and answer.reason == "other"

    def test_a_connection_failure_names_only_its_type(
        self, s: Setup, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_a: Any, **_k: Any) -> None:
            raise ro.urllib.error.URLError(f"cannot reach with Authorization: Bearer {KEY}")

        monkeypatch.setattr(ro.urllib.request, "urlopen", boom)
        answer = s.router.ask(text_ask())
        assert answer.reason == "unavailable" and "URLError" in (answer.error or "")
        assert KEY not in (answer.error or "")

    def test_a_timeout_is_a_timeout(self, s: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
        def slow(*_a: Any, **_k: Any) -> None:
            raise TimeoutError

        monkeypatch.setattr(ro.urllib.request, "urlopen", slow)
        assert s.router.ask(text_ask()).reason == "timeout"


# ------------------------------------------------------------------------------------ video


class TestVideo:
    def test_a_youtube_link_goes_straight_to_the_model_that_takes_one(self, s: Setup) -> None:
        s.ok()
        s.router.ask(video_ask(YOUTUBE, "best"))
        body = s.net.to(CHAT)[0].json()
        parts = body["messages"][0]["content"]
        assert parts[1] == {"type": "video_url", "video_url": {"url": YOUTUBE}}
        assert body["provider"] == {"order": ["google-ai-studio"], "allow_fallbacks": False}
        assert [x for x in s.net.sent if "youtube" in x.url and x.method == "GET"] == []

    def test_a_youtube_link_the_model_cannot_take_says_to_upload_the_file(self, s: Setup) -> None:
        answer = s.router.ask(video_ask(YOUTUBE, "standard"))
        assert (answer.reason, answer.declined) == ("bad_input", True)
        assert "upload the video instead" in (answer.error or "")
        assert s.net.sent == []

    def test_a_signed_file_goes_as_a_base64_data_url(self, s: Setup) -> None:
        s.ok().files(b"\x00\x01video-bytes")
        media = vmedia(SIGNED, 30.0, mime="video/webm")
        s.router.ask(video_ask(SIGNED, "standard", media=media))
        body = s.net.to(CHAT)[0].json()
        url = body["messages"][0]["content"][1]["video_url"]["url"]
        assert url == "data:video/webm;base64," + base64.b64encode(b"\x00\x01video-bytes").decode()
        assert "provider" not in body

    def test_a_file_over_the_models_limit_is_not_sent(self, s: Setup) -> None:
        s.files(b"x" * 2048)
        answer = s.router.ask(video_ask(SIGNED, "standard"))
        assert answer.reason == "bad_input" and "too big" in (answer.error or "")
        assert s.net.to(BASE) == []

    def test_the_transcript_lines_ride_in_the_prompt(self, s: Setup) -> None:
        s.ok()
        lines = [{"start": 1.0, "end": 2.0, "text": "hello there"}]
        s.router.ask(video_ask(media=vmedia(transcript=lines)))
        text = s.net.to(CHAT)[0].json()["messages"][0]["content"][0]["text"]
        assert "hello there" in text and text.startswith("describe")

    def test_an_unknown_length_cannot_be_priced_so_it_is_not_asked(self, s: Setup) -> None:
        answer = s.router.ask(video_ask(media=vmedia(end=None, duration_s=None)))
        assert answer.reason == "bad_input" and "length" in (answer.error or "")
        assert s.net.sent == []

    def test_a_link_is_priced_for_the_whole_video_not_the_window_asked_about(
        self, s: Setup
    ) -> None:
        window = r.Media(kind=r.MODALITY_VIDEO, url=YOUTUBE, start_s=70.0, end_s=100.0,
                         duration_s=3600.0)
        whole = s.router.measure(video_ask(media=window))
        assert whole.duration_s == 3600.0
        short = r.Media(kind=r.MODALITY_VIDEO, url=YOUTUBE, start_s=70.0, end_s=100.0,
                        duration_s=60.0)
        cheap = s.router.measure(video_ask(media=short))
        assert whole.estimated_cost_usd > cheap.estimated_cost_usd

    def test_a_link_with_no_length_for_the_whole_video_is_not_asked(self, s: Setup) -> None:
        window = r.Media(kind=r.MODALITY_VIDEO, url=YOUTUBE, start_s=70.0, end_s=100.0)
        answer = s.router.ask(video_ask(media=window))
        assert answer.reason == "bad_input" and s.net.sent == []

    def test_a_file_is_still_priced_for_the_part_sent(self, s: Setup) -> None:
        part = r.Media(kind=r.MODALITY_VIDEO, url=SIGNED, start_s=0.0, end_s=30.0,
                       duration_s=3600.0)
        assert s.router.measure(video_ask(media=part)).duration_s == 30.0

    def test_the_estimate_counts_the_seconds(self, s: Setup) -> None:
        short = s.router.measure(video_ask(media=vmedia(end=10.0)))
        long = s.router.measure(video_ask(media=vmedia(end=100.0)))
        assert long.estimated_cost_usd > short.estimated_cost_usd
        assert long.model == "google/gemini-x"


# ------------------------------------------------------------------------------------ audio


SEGMENT = {"id": 0, "start": 0.0, "end": 1.0, "text": "hi"}


class TestAudio:
    def stt(self, s: Setup, body: dict[str, Any]) -> r.Answer:
        s.files(b"mp3-bytes")
        s.net.on("POST", STT, (200, body))
        return s.router.ask(audio_ask())

    def test_a_transcription_asks_for_segment_timestamps(self, s: Setup) -> None:
        self.stt(s, {"text": "hi", "segments": [SEGMENT]})
        body = s.net.to(STT)[0].json()
        assert body["model"] == "acme/whisper-x"
        assert body["response_format"] == "verbose_json"
        assert body["timestamp_granularities"] == ["segment"]
        data = base64.b64encode(b"mp3-bytes").decode()
        assert body["input_audio"] == {"data": data, "format": "mp3"}

    def test_a_model_with_finer_times_carries_no_coarse_note(self, s: Setup) -> None:
        answer = self.stt(s, {"text": "hi", "segments": [SEGMENT]})
        assert answer.notes == []

    def test_segment_times_are_absolute_seconds_of_the_whole(self, s: Setup) -> None:
        """The part starts at 830 s; a segment at 2.5 s into it is at 832.5 s of the video."""
        segments = [
            {"id": 0, "start": 2.5, "end": 4.0, "text": " hello "},
            {"id": 1, "start": 4.0, "end": 6.0, "text": "world"},
        ]
        usage = {"seconds": 70, "cost": 0.007}
        answer = self.stt(s, {"text": "hello world", "segments": segments, "usage": usage})
        assert answer.segments == [
            {"start": 832.5, "end": 834.0, "text": "hello"},
            {"start": 834.0, "end": 836.0, "text": "world"},
        ]
        assert answer.timed is True and answer.kind == r.KIND_AUDIO

    def test_a_transcription_has_no_generation_id_so_its_cost_is_not_complete(
        self, s: Setup
    ) -> None:
        """The transcription reply names no generation, so `/generation` cannot confirm the bill;
        `usage.cost` is the best reading and the answer says it is not the confirmed one."""
        answer = self.stt(s, {"text": "x", "usage": {"seconds": 70, "cost": 0.0069}})
        assert (answer.cost_usd, answer.cost_complete) == (0.0069, False)
        assert s.net.to(GEN) == []

    def test_text_without_segments_is_not_a_timed_transcript(self, s: Setup) -> None:
        answer = self.stt(s, {"text": "plain words only"})
        assert answer.status == r.STATUS_DONE and answer.timed is False
        assert answer.segments == []

    def test_the_audio_format_follows_the_mime(self, s: Setup) -> None:
        s.files(b"wav")
        s.net.on("POST", STT, (200, {"text": "x"}))
        media = r.Media(
            kind=r.MODALITY_AUDIO, url=SIGNED, start_s=0.0, end_s=10.0, mime="audio/wav"
        )
        s.router.ask(audio_ask(media=media))
        assert s.net.to(STT)[0].json()["input_audio"]["format"] == "wav"

    def test_the_estimate_is_by_the_second_for_a_transcription_model(self, s: Setup) -> None:
        assert s.router.measure(audio_ask()).estimated_cost_usd == pytest.approx(70 * 0.0001)

    def test_audio_to_be_read_goes_as_an_input_audio_part_of_a_chat(self, s: Setup) -> None:
        s.files(b"mp3").ok("heard it")
        answer = s.router.ask(audio_ask(out=r.OUT_TEXT, prompt="what is said?"))
        part = s.net.to(CHAT)[0].json()["messages"][0]["content"][1]
        data = base64.b64encode(b"mp3").decode()
        assert part == {"type": "input_audio", "input_audio": {"data": data, "format": "mp3"}}
        assert answer.answer == "heard it"


# ------------------------------------------------------------------------------------ keys


class TestTheKey:
    def test_no_stored_key_is_no_key_and_nothing_is_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s = Setup(monkeypatch, key=None)
        answer = s.router.ask(text_ask())
        assert (answer.reason, answer.declined) == ("no_key", True) and s.net.sent == []

    def test_a_key_that_cannot_be_opened_is_failed_in_words(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s = Setup(monkeypatch)

        def broken() -> Secret:
            raise ConnectionKeyError("Cloud KMS would not unwrap the key (HTTP 403)")

        s.backend._key = broken
        answer = s.router.ask(text_ask())
        assert answer.reason == "unavailable" and s.net.sent == []
        assert "could not be opened" in (answer.error or "")

    def test_the_key_is_opened_only_once_money_has_been_checked(self, s: Setup) -> None:
        s.router.ask(text_ask(spend=r.Spend(allow_paid=True, ceiling_usd=0.0)))
        assert s.key_calls == 0


def echoing_cases() -> list[tuple[int, Any]]:
    """Replies in which a provider repeats the key it was sent, in every field it could."""
    blocked = err(403, f"blocked {KEY}", error_type="content_policy_violation")
    return [
        (200, completion()),
        err(402, f"credits gone for {KEY}"),
        err(429, f"slow down {KEY}"),
        blocked,
        (200, completion(f"you sent {KEY}")),
        (500, b"<html>" + KEY.encode() + b"</html>"),
    ]


class TestTheKeyReachesOnlyTheAuthorizationHeader:
    """A plain key never appears in logs, exceptions, Firestore or task documents."""

    def run_everything(self, s: Setup) -> list[r.Answer]:
        out = []
        s.gen(generation())
        for index, reply in enumerate(echoing_cases()):
            s.chat(reply)
            out.append(s.router.ask(text_ask(request_id=f"rid-{index}")))
        return out

    def test_not_in_a_log_line_at_any_level(
        self, s: Setup, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG):
            self.run_everything(s)
        assert KEY not in caplog.text and "TOPSECRET" not in caplog.text

    def test_not_in_any_answer_even_when_a_provider_echoes_it_back(self, s: Setup) -> None:
        for answer in self.run_everything(s):
            dumped = json.dumps(asdict(answer), default=str)
            assert KEY not in dumped and KEY not in repr(answer)

    def test_not_in_the_ledger(self, s: Setup) -> None:
        self.run_everything(s)
        assert KEY not in json.dumps(s.ledger_docs(), default=str)

    def test_the_header_is_the_only_place_the_wire_carries_it(self, s: Setup) -> None:
        self.run_everything(s)
        for sent in s.net.sent:
            assert KEY not in (sent.body or b"").decode(), "never in a body"
            assert KEY not in sent.url, "never in a url"
            assert sent.headers["authorization"] == f"Bearer {KEY}"

    def test_not_in_an_answer_from_a_transport_failure(
        self, s: Setup, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_a: Any, **_k: Any) -> None:
            raise OSError(f"proxy said Bearer {KEY}")

        monkeypatch.setattr(ro.urllib.request, "urlopen", boom)
        assert KEY not in repr(s.router.ask(text_ask()))


class TestMeasure:
    def test_it_prices_without_sending_or_opening_the_key(self, s: Setup) -> None:
        estimate = s.router.measure(text_ask(max_output_tokens=1000))
        expected = (len("say hi") / 4) * 1e-6 + 1000 * 2e-6
        assert estimate.estimated_cost_usd == pytest.approx(expected)
        assert s.net.sent == [] and s.key_calls == 0

    def test_no_model_is_an_error_in_words(self) -> None:
        backend = ro.OpenRouterBackend(
            key=lambda: None, ledger=SpendLedger(FakeDb(), UID), cap_usd=1, models={}
        )
        with pytest.raises(r.RouterError, match="no OpenRouter model"):
            r.Router({"openrouter": backend}, route="openrouter").measure(text_ask())
