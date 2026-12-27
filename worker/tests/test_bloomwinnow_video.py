"""The worker's video client, and the eyes window that takes it.

The invariant worth pinning hardest is the declared window. An agentic ask with no window is
*not* refused by the gateway: the minutes come from the counted tokens, err long, and a long
video is then refused by the $15 cap — a missing field that presents as a spend problem. So
this client refuses it first, where the error says what is actually wrong.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import eyes as eyes_module


def client(replies: list[tuple[int, dict[str, Any]]]) -> tuple[bv.BloomwinnowVideo, list[dict]]:
    sent: list[dict[str, Any]] = []
    video = bv.BloomwinnowVideo("bw_test")
    index = {"i": 0}

    def fake_call(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        sent.append({"method": method, "path": path, "body": body})
        reply = replies[min(index["i"], len(replies) - 1)]
        index["i"] += 1
        return reply

    video._call = fake_call  # type: ignore[method-assign]
    return video, sent


class TestTheDeclaredWindow:
    def test_an_agentic_ask_without_a_window_is_refused_here(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError, match="must declare its window"):
            bv.video_object("u", processing="agentic")

    def test_the_error_says_why_rather_than_just_that(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError, match="errs long"):
            bv.video_object("u", processing="agentic")

    def test_fps_with_agentic_is_refused(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError, match="fps is refused"):
            bv.video_object("u", start=0, end=300, fps=0.2, processing="agentic")

    def test_an_agentic_window_sends_start_end_and_no_fps(self) -> None:
        assert bv.video_object("u", start=0, end=300, processing="agentic") == {
            "url": "u",
            "start": 0,
            "end": 300,
            "processing": "agentic",
        }

    def test_a_static_ask_carries_its_fps(self) -> None:
        assert bv.video_object("u", fps=0.2, processing="static")["fps"] == 0.2

    def test_a_static_ask_with_no_fps_sends_none_rather_than_null(self) -> None:
        assert "fps" not in bv.video_object("u", processing="static")


class TestSpend:
    def test_an_ask_without_a_cap_is_refused(self) -> None:
        video, _ = client([(200, {"finished": True})])
        with pytest.raises(bv.BloomwinnowVideoError, match="needs a spend cap"):
            video.ask("p", bv.video_object("u"), "rid", cap_usd=0)

    def test_a_cap_over_fifteen_is_refused_here_not_expensively(self) -> None:
        video, _ = client([(200, {"finished": True})])
        with pytest.raises(bv.BloomwinnowVideoError, match="per-ask ceiling"):
            video.ask("p", bv.video_object("u"), "rid", cap_usd=20)

    def test_measuring_needs_no_cap_and_says_measure(self) -> None:
        video, sent = client([(200, {"tokens": 10, "estimatedCostUsd": 0.1, "basis": "static"})])
        video.measure("p", bv.video_object("u"), "rid")
        assert sent[0]["body"]["measure"] is True
        assert "spend" not in sent[0]["body"]

    def test_a_real_ask_carries_the_cap_and_no_measure_flag(self) -> None:
        video, sent = client([(200, {"finished": True, "answer": "{}"})])
        video.ask("p", bv.video_object("u"), "rid", cap_usd=1.5)
        assert sent[0]["body"]["spend"] == {"capUsd": 1.5}
        assert "measure" not in sent[0]["body"]


class TestTheBasis:
    def test_every_basis_the_contract_names_is_accepted(self) -> None:
        for basis in bv.BASES:
            video, _ = client([(200, {"tokens": 10, "estimatedCostUsd": 0.1, "basis": basis})])
            assert video.measure("p", bv.video_object("u"), "r").basis == basis

    def test_the_name_from_before_a3bb538_is_not_quietly_accepted(self) -> None:
        video, _ = client(
            [(200, {"tokens": 10, "estimatedCostUsd": 0.1, "basis": "static-upper-bound"})]
        )
        with pytest.raises(bv.BloomwinnowVideoError, match="unknown measurement basis"):
            video.measure("p", bv.video_object("u"), "r")

    def test_a_measurement_without_tokens_is_not_one(self) -> None:
        video, _ = client([(200, {"basis": "static"})])
        with pytest.raises(bv.BloomwinnowVideoError, match="not a measurement"):
            video.measure("p", bv.video_object("u"), "r")


class TestTheCreateIsNeverRepeated:
    def test_a_failed_create_is_sent_once(self) -> None:
        video, sent = client([(500, {"error": {"message": "boom"}})])
        with pytest.raises(bv.BloomwinnowVideoError):
            video.ask("p", bv.video_object("u"), "rid", cap_usd=1.0)
        assert len(sent) == 1

    def test_a_429_is_a_ceiling_rather_than_a_throw(self) -> None:
        video, _ = client([(429, {"error": {"message": "today's 40 free runs"}})])
        job = video.ask("p", bv.video_object("u"), "rid", cap_usd=1.0)
        assert job.status == "refused"
        assert job.reason == "ceiling:account"


class TestOurRatio:
    def test_billed_over_measured_not_billed_over_estimate(self) -> None:
        job = bv.VideoJob(
            usage={"inputTokens": 88_400},
            measured=bv.Measurement(tokens=100_000, estimated_cost_usd=0.1, basis="static"),
        )
        assert bv.input_token_ratio(job) == pytest.approx(0.884)

    def test_the_broken_case_reads_about_one_point_nine_seven(self) -> None:
        job = bv.VideoJob(
            usage={"inputTokens": 197_000},
            measured=bv.Measurement(tokens=100_000, estimated_cost_usd=0.1, basis="static"),
        )
        assert bv.input_token_ratio(job) == pytest.approx(1.97)

    def test_a_missing_side_is_none_never_a_flattering_zero(self) -> None:
        assert bv.input_token_ratio(bv.VideoJob(usage={})) is None
        assert (
            bv.input_token_ratio(
                bv.VideoJob(
                    usage={"inputTokens": 10},
                    measured=bv.Measurement(tokens=0, estimated_cost_usd=0, basis="count"),
                )
            )
            is None
        )


SHOTS = json.dumps(
    {"shots": [{"start": 1.0, "end": 4.0, "visible": "a desk", "on_screen_text": []}]}
)


class FakeGateway:
    def __init__(self, job: bv.VideoJob) -> None:
        self.job = job
        self.asks: list[dict[str, Any]] = []

    def ask(self, **kw: Any) -> bv.VideoJob:
        self.asks.append(kw)
        return self.job

    def read(self, video_id: str, wait: int = 0) -> bv.VideoJob:
        raise AssertionError("this job was already finished")


class TestEyesThroughTheGateway:
    def _run(self, job: bv.VideoJob) -> tuple[Any, FakeGateway]:
        gateway = FakeGateway(job)
        result = eyes_module.analyze_window(
            "",
            "https://youtu.be/x",
            60.0,
            360.0,
            "SYSTEM WORDS",
            "window {start} to {end}",
            {"type": "object"},
            gateway=gateway,
        )
        return result, gateway

    def test_the_window_is_declared_and_also_named_in_the_prompt(self) -> None:
        _, gateway = self._run(bv.VideoJob(status="done", finished=True, answer=SHOTS))
        ask = gateway.asks[0]
        assert ask["video"]["start"] == 60.0 and ask["video"]["end"] == 360.0
        assert "60" in ask["prompt"] and "360" in ask["prompt"]

    def test_the_system_instruction_is_folded_into_the_prompt(self) -> None:
        _, gateway = self._run(bv.VideoJob(status="done", finished=True, answer=SHOTS))
        assert "SYSTEM WORDS" in gateway.asks[0]["prompt"]

    def test_the_ask_is_agentic_and_capped_under_the_ceiling(self) -> None:
        _, gateway = self._run(bv.VideoJob(status="done", finished=True, answer=SHOTS))
        assert gateway.asks[0]["video"]["processing"] == "agentic"
        assert 0 < gateway.asks[0]["cap_usd"] <= bv.MAX_CAP_USD

    def test_shot_times_come_back_absolute(self) -> None:
        result, _ = self._run(bv.VideoJob(status="done", finished=True, answer=SHOTS))
        assert result.shots[0]["start"] == 61.0, "a window's shots are offset to the video"

    def test_tool_use_bills_as_input_and_thinking_as_output(self) -> None:
        result, _ = self._run(
            bv.VideoJob(
                status="done",
                finished=True,
                answer=SHOTS,
                usage={
                    "inputTokens": 100,
                    "toolUseTokens": 900,
                    "outputTokens": 10,
                    "thoughtTokens": 40,
                    "totalTokens": 1050,
                },
            )
        )
        assert result.usage.input_tokens == 1000, "an agentic run's cost lands in tool-use"
        assert result.usage.output_tokens == 50

    def test_a_spend_refusal_is_held_not_failed(self) -> None:
        for reason in ("over_cap", "month_cap"):
            with pytest.raises(eyes_module.EyesHeld) as caught:
                self._run(bv.VideoJob(status="refused", finished=True, reason=reason))
            assert caught.value.reason == reason

    def test_a_block_is_a_content_block_so_phase_13_can_see_it(self) -> None:
        for kind in ("prohibited", "recitation"):
            with pytest.raises(eyes_module.EyesError) as caught:
                self._run(bv.VideoJob(status="failed", finished=True, refusal_kind=kind))
            assert caught.value.kind == "content_blocked"

    def test_another_refusal_kind_is_not_a_content_block(self) -> None:
        with pytest.raises(eyes_module.EyesError) as caught:
            self._run(bv.VideoJob(status="failed", finished=True, refusal_kind="safety"))
        assert caught.value.kind == "internal"

    def test_no_answer_is_an_invalid_output_rather_than_a_silent_empty(self) -> None:
        with pytest.raises(eyes_module.EyesError) as caught:
            self._run(bv.VideoJob(status="done", finished=True, answer=None))
        assert caught.value.kind == "invalid_output"
