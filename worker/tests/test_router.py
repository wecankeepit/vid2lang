"""The inference router (stage 1): the generic ask, the generic answer, and the mapping between
those and bloomwinnow's request fields.

`test_router_golden.py` holds the bytes; `test_router_is_the_only_door.py` holds that nothing
goes around. This holds what is left: that the mapping is right in every combination callers use,
and that the answer means what the general-ask draft says it means.
"""

from __future__ import annotations

from typing import Any

import pytest

from vid2lang_worker import bloomwinnow as bw
from vid2lang_worker import bloomwinnow_audio as ba
from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import eyes as eyes_module
from vid2lang_worker import router as r
from vid2lang_worker import router_bloomwinnow as rb

VIDEO_NEED = r.Need(modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO), modality_out=r.OUT_JSON)
AUDIO_NEED = r.Need(modalities_in=(r.MODALITY_AUDIO,), modality_out=r.OUT_TRANSCRIPT)


def video_ask(**kw: Any) -> r.Ask:
    media = kw.pop("media", None) or r.Media(kind=r.MODALITY_VIDEO, url="https://u/v.mp4")
    defaults: dict[str, Any] = {
        "prompt": "p",
        "need": VIDEO_NEED,
        "spend": r.Spend(allow_paid=False, ceiling_usd=1.0),
        "request_id": "rid",
        "media": media,
    }
    defaults.update(kw)
    return r.Ask(**defaults)


class RecordingVideo:
    """A stand-in for the video client that records exactly how it was called."""

    def __init__(self, job: Any = None) -> None:
        self.job = job if job is not None else bv.VideoJob(status="done", finished=True)
        self.asks: list[dict[str, Any]] = []
        self.reads: list[tuple[Any, ...]] = []

    def ask(self, **kw: Any) -> Any:
        self.asks.append(kw)
        return self.job

    def read(self, *args: Any, **kw: Any) -> Any:
        assert not kw, "a read is positional, so a stand-in's parameter names cannot hide a bug"
        self.reads.append(args)
        return self.job


def router_for(video: Any = None, **clients: Any) -> r.Router:
    return r.Router({"bloomwinnow": rb.BloomwinnowBackend(video=video, **clients)})


# ------------------------------------------------------------------------------ the router


class TestTheRoute:
    def test_a_fallback_route_needs_every_backend_it_names(self) -> None:
        """A fallback that silently does not fall back is the worst of both."""
        backend = rb.BloomwinnowBackend()
        with pytest.raises(r.RouterError, match="no backend named 'openrouter'"):
            r.Router({"bloomwinnow": backend}, route="bloomwinnow->openrouter")

    def test_a_backend_named_twice_is_refused(self) -> None:
        backend = rb.BloomwinnowBackend()
        with pytest.raises(r.RouterError, match="twice"):
            r.Router({"bloomwinnow": backend}, route="bloomwinnow->bloomwinnow")

    def test_a_route_naming_a_backend_that_is_not_here_is_refused(self) -> None:
        with pytest.raises(r.RouterError, match="no backend named 'openrouter'"):
            r.Router({"bloomwinnow": rb.BloomwinnowBackend()}, route="openrouter")

    def test_an_empty_route_is_refused(self) -> None:
        with pytest.raises(r.RouterError):
            r.Router({"bloomwinnow": rb.BloomwinnowBackend()}, route=" ")


class TestWhatTheRouterRefusesBeforeAnyBackendSeesIt:
    def ask(self, router: r.Router, **need: Any) -> Any:
        return router.ask(video_ask(need=r.Need(modalities_in=(r.MODALITY_VIDEO,), **need)))

    def test_crowd_synthesize_is_not_mapped_yet(self) -> None:
        video = RecordingVideo()
        with pytest.raises(r.RouterError, match="crowd 'synthesize'"):
            self.ask(router_for(video), crowd=r.CROWD_SYNTHESIZE)
        assert video.asks == [], "nothing was sent"

    def test_there_is_no_judge(self) -> None:
        with pytest.raises(r.RouterError, match="crowd 'judge'"):
            self.ask(router_for(RecordingVideo()), crowd="judge")

    def test_an_unknown_level_is_refused(self) -> None:
        with pytest.raises(r.RouterError, match="level takes"):
            self.ask(router_for(RecordingVideo()), level="ultra")

    def test_an_unknown_output_is_refused(self) -> None:
        with pytest.raises(r.RouterError, match="out takes"):
            self.ask(router_for(RecordingVideo()), modality_out="image")

    def test_an_unknown_modality_is_refused(self) -> None:
        router = router_for(RecordingVideo())
        with pytest.raises(r.RouterError, match="in takes"):
            router.ask(video_ask(need=r.Need(modalities_in=("smell",))))

    def test_a_kind_this_worker_has_no_client_for_is_refused_in_words(self) -> None:
        with pytest.raises(r.RouterError, match="no bloomwinnow client for audio"):
            router_for(RecordingVideo()).ask(
                r.Ask(
                    prompt="",
                    need=AUDIO_NEED,
                    spend=r.Spend(),
                    request_id="x",
                    media=r.Media(kind=r.MODALITY_AUDIO, url="u"),
                    placement=r.Placement((r.SURFACE_PROGRAM,)),
                )
            )


class TestHandingTheRouterWhatACallerHolds:
    def test_a_router_is_returned_as_it_is(self) -> None:
        router = router_for(RecordingVideo())
        assert r.as_router(router, "video") is router

    def test_a_standin_is_wrapped_and_still_sees_its_own_calls(self) -> None:
        video = RecordingVideo()
        r.as_router(video, "video").ask(video_ask())
        assert len(video.asks) == 1

    def test_a_backend_job_is_mapped_and_an_answer_is_returned_as_it_is(self) -> None:
        answer = r.as_answer(bv.VideoJob(status="done", finished=True, answer="a"))
        assert isinstance(answer, r.Answer) and answer.answer == "a"
        assert r.as_answer(answer) is answer

    def test_something_that_is_not_a_job_is_refused(self) -> None:
        with pytest.raises(r.RouterError, match="not a job"):
            r.as_answer(object())

    def test_a_read_is_positional_and_goes_by_the_handle(self) -> None:
        video = RecordingVideo(bv.VideoJob(status="done", finished=True, video_id="v9"))
        router = router_for(video)
        running = r.Answer(kind=r.KIND_VIDEO, handle="v9")
        assert router.read(running, 45).finished
        assert video.reads == [("v9", 45)]

    def test_an_answer_with_no_handle_cannot_be_read(self) -> None:
        with pytest.raises(r.RouterError, match="no handle"):
            router_for(RecordingVideo()).read(r.Answer(kind=r.KIND_VIDEO), 45)


# ------------------------------------------------------------------- the mapping to channels


CHANNEL_LISTS = [
    None,
    ["api"],
    ["web"],
    ["web", "api"],
    ["web", "cli"],
    ["web", "cli", "api"],
    ["cli", "web"],
    ["cli", "web", "api"],
]


class TestEveryChannelListInUseSurvivesTheRoundTrip:
    @pytest.mark.parametrize("channel", CHANNEL_LISTS, ids=repr)
    def test_it_comes_back_as_it_went(self, channel: list[str] | None) -> None:
        placement, spend = r.from_channels(channel, 1.0)
        assert rb.channels_of(video_ask(placement=placement, spend=spend)) == channel

    def test_none_and_paid_only_are_different_requests(self) -> None:
        none_placement, none_spend = r.from_channels(None, 1.0)
        api_placement, api_spend = r.from_channels(["api"], 1.0)
        assert none_placement is None and api_placement == r.Placement(())
        assert not none_spend.allow_paid and api_spend.allow_paid

    def test_the_paid_call_may_only_be_last(self) -> None:
        with pytest.raises(r.RouterError, match="only last"):
            r.from_channels(["api", "web"])

    def test_an_unknown_channel_is_refused_not_dropped(self) -> None:
        with pytest.raises(r.RouterError, match="web, cli and api"):
            r.from_channels(["web", "fax"])

    def test_nothing_that_may_answer_is_refused(self) -> None:
        with pytest.raises(r.RouterError, match="nothing may answer"):
            rb.channels_of(video_ask(placement=r.Placement(()), spend=r.Spend(allow_paid=False)))


class TestTheVideoObject:
    def test_its_keys_come_in_the_order_the_callers_always_wrote_them(self) -> None:
        ask = video_ask(
            need=r.Need(level=r.LEVEL_BEST, modalities_in=(r.MODALITY_VIDEO,)),
            media=r.Media(
                kind=r.MODALITY_VIDEO,
                url="u",
                start_s=1.0,
                end_s=31.0,
                mime="video/mp4",
                resolution="low",
                fps=10.0,
            ),
        )
        assert list(rb.video_of(ask)) == [
            "url", "start", "end", "fps", "resolution", "model", "mime"
        ]

    def test_the_best_level_is_the_model_eyes_has_always_named(self) -> None:
        assert rb.PAID_MODELS[r.LEVEL_BEST] == eyes_module.MODEL

    def test_no_level_names_no_model(self) -> None:
        assert "model" not in rb.video_of(video_ask())

    def test_a_level_without_a_model_names_none(self) -> None:
        ask = video_ask(need=r.Need(level=r.LEVEL_FAST, modalities_in=(r.MODALITY_VIDEO,)))
        assert "model" not in rb.video_of(ask)

    def test_an_agentic_ask_still_has_to_declare_its_window(self) -> None:
        ask = video_ask(media=r.Media(kind=r.MODALITY_VIDEO, url="u", processing="agentic"))
        with pytest.raises(bv.BloomwinnowVideoError, match="declare its window"):
            rb.video_of(ask)


class TestWhatStageOneDoesNotYetRead:
    def test_the_time_a_caller_needs_changes_nothing_sent(self) -> None:
        """Carried so a caller can say it; stage 2 starts reading it deliberately."""
        plain, exact = RecordingVideo(), RecordingVideo()
        router_for(plain).ask(video_ask())
        router_for(exact).ask(
            video_ask(
                need=r.Need(
                    modalities_in=(r.MODALITY_VIDEO,),
                    modality_out=r.OUT_JSON,
                    time=r.Time(precision_s=0.5, frame_exact=r.FRAME_EXACT_REQUIRED),
                )
            )
        )
        assert plain.asks == exact.asks


class TestTheKeywordsAStandinWasWrittenAgainst:
    """The fake-gateway tests across this suite pin these names; the backend must keep them."""

    def test_the_names_and_nothing_else(self) -> None:
        video = RecordingVideo()
        router_for(video).ask(video_ask(output_schema={"type": "object"}))
        assert set(video.asks[0]) == {
            "prompt", "video", "request_id", "cap_usd", "output_schema", "channel"
        }

    def test_a_transcript_is_sent_only_when_one_was_given(self) -> None:
        for given, expected in ((r.UNSET, False), (None, True), ([], True), ([{"t": 1}], True)):
            video = RecordingVideo()
            media = r.Media(kind=r.MODALITY_VIDEO, url="u", transcript=given)
            router_for(video).ask(video_ask(media=media))
            assert ("transcript" in video.asks[0]) is expected, given

    def test_max_output_tokens_only_when_given(self) -> None:
        video = RecordingVideo()
        router_for(video).ask(video_ask())
        router_for(video).ask(video_ask(max_output_tokens=32768))
        assert "max_output_tokens" not in video.asks[0]
        assert video.asks[1]["max_output_tokens"] == 32768


class RecordingAudio:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def ask_audio(self, *args: Any, **kw: Any) -> Any:
        self.calls.append((args, kw))
        return ba.AudioJob(status="done", finished=True)


class TestTheAudioCapIsPaidOnly:
    """A seat costs nothing, so a ceiling rides on an audio ask only when `api` may answer."""

    def ask(self, *, allow_paid: bool) -> dict[str, Any]:
        audio = RecordingAudio()
        r.Router({"bloomwinnow": rb.BloomwinnowBackend(audio=audio)}).ask(
            r.Ask(
                prompt="",
                need=AUDIO_NEED,
                spend=r.Spend(allow_paid=allow_paid, ceiling_usd=0.05),
                request_id="rid",
                media=r.Media(kind=r.MODALITY_AUDIO, url="u"),
                placement=r.Placement((r.SURFACE_PROGRAM, r.SURFACE_SITE)),
            )
        )
        return audio.calls[0][1]

    def test_no_cap_on_seats_only(self) -> None:
        assert self.ask(allow_paid=False)["cap_usd"] is None

    def test_the_cap_when_paid_may_answer(self) -> None:
        assert self.ask(allow_paid=True)["cap_usd"] == 0.05


# ----------------------------------------------------------------------- the answer


def answer_of(**kw: Any) -> r.Answer:
    return rb.answer_from(bv.VideoJob(**kw))


class TestStatusMeansWhatTheDraftSays:
    def test_done(self) -> None:
        answer = answer_of(status="done", finished=True, answer="a")
        assert (answer.status, answer.declined) == (r.STATUS_DONE, False)

    def test_not_finished_is_running(self) -> None:
        assert answer_of(status="running", finished=False).status == r.STATUS_RUNNING

    @pytest.mark.parametrize("kind", ["prohibited", "recitation"])
    def test_a_content_refusal_is_refused_and_only_that(self, kind: str) -> None:
        answer = answer_of(status="refused", finished=True, refusal_kind=kind)
        assert answer.status == r.STATUS_REFUSED and answer.refused

    @pytest.mark.parametrize("reason", ["over_cap", "month_cap"])
    def test_a_spend_ceiling_is_failed_declined_and_held_never_refused(self, reason: str) -> None:
        answer = answer_of(status="refused", finished=True, reason=reason)
        assert answer.status == r.STATUS_FAILED
        assert answer.declined and answer.held and not answer.refused

    def test_a_missing_key_is_failed_not_refused(self) -> None:
        answer = answer_of(status="refused", finished=True, reason="no_key")
        assert (answer.status, answer.declined, answer.held) == (r.STATUS_FAILED, True, False)

    def test_a_run_ceiling_is_held(self) -> None:
        assert answer_of(status="refused", finished=True, reason="ceiling:key").held

    def test_a_job_that_ran_and_failed_is_failed_and_not_declined(self) -> None:
        answer = answer_of(status="failed", finished=True, reason="link_unreadable")
        assert (answer.status, answer.declined) == (r.STATUS_FAILED, False)

    def test_a_failed_job_naming_a_non_content_refusal_is_not_refused(self) -> None:
        answer = answer_of(status="failed", finished=True, refusal_kind="safety")
        assert answer.status == r.STATUS_FAILED and answer.refusal_kind == "safety"

    def test_an_outcome_is_read_from_the_status_not_from_finished(self) -> None:
        """The control `test_gateway_fallback` keeps: a refusal is never 'returned no output'."""
        answer = answer_of(status="refused", finished=False, reason="no_key")
        assert answer.declined and answer.status == r.STATUS_FAILED


class TestCostOnEveryOutcome:
    def test_a_subscription_answer_is_free_and_complete(self) -> None:
        answer = answer_of(
            status="done", finished=True, answered_by="cli", cost_usd=0.0, answer="a"
        )
        assert answer.free and answer.cost_usd == 0.0 and answer.cost_complete
        assert answer.answered_by.tier == r.TIER_SUB

    def test_a_paid_answer_that_names_its_cost_is_complete(self) -> None:
        answer = answer_of(
            status="done", finished=True, answered_by="api", cost_usd=0.41, answer="a"
        )
        assert (answer.free, answer.cost_complete) == (False, True)
        assert answer.answered_by.tier == r.TIER_PAID and answer.answered_by.cost_usd == 0.41

    def test_a_paid_answer_that_names_no_cost_is_not_complete(self) -> None:
        answer = answer_of(status="done", finished=True, answered_by="api", answer="a")
        assert answer.cost_complete is False

    def test_a_cancelled_agentic_job_billed_what_ran_and_says_the_figure_is_a_floor(self) -> None:
        answer = answer_of(
            status="failed", finished=True, reason=r.OVER_CAP_STOPPED, cost_usd=1.2, over_cap=True
        )
        assert answer.cost_usd == 1.2 and answer.over_cap is True
        assert answer.cost_complete is False and not answer.held

    def test_a_subscription_answer_with_a_payment_row_is_not_free(self) -> None:
        answer = answer_of(
            status="done", finished=True, answered_by="web", cost_usd=0.0, payment={"from": "x"}
        )
        assert answer.free is False


class TestEveryFieldIsCarriedUnderTheRightName:
    """A mapping typo is silent where a field is optional, so every field gets a distinct value."""

    def test_a_video_job(self) -> None:
        job = bv.VideoJob(
            status="done", finished=True, video_id="v1", answer="A", schema_ok=True,
            usage={"inputTokens": 7}, cost_usd=0.5, over_cap=False,
            measured=bv.Measurement(tokens=100, estimated_cost_usd=0.2, basis="static"),
            ratio=0.9, payment={"from": "sealed"}, refusal_kind="safety", refusal_detail="d",
            reason="why", retryable=True, error="e", channel="api", answered_by="api",
            fell_over=True, passed_over=[{"channel": "web"}], seat={"surface": "S", "model": "M"},
            saw="video", ignored=["fps"], offset_seconds=1.5, offset_exact=True,
            cut=[{"n": 1}], reply_shape="prose", raw_reply="raw", repaired=True, way="file",
            fps=1.0, frames=10, sheets=2, heard=True, searched=False, tools=["x"],
            placed_passed_over=[{"seat": "z"}],
        )
        a = rb.answer_from(job)
        assert (a.kind, a.handle, a.answer, a.schema_ok) == (r.KIND_VIDEO, "v1", "A", True)
        assert (a.usage, a.cost_usd, a.over_cap) == ({"inputTokens": 7}, 0.5, False)
        assert (a.ratio, a.payment) == (0.9, {"from": "sealed"})
        assert (a.refusal_kind, a.refusal_detail) == ("safety", "d")
        assert (a.reason, a.retryable, a.error) == ("why", True, "e")
        assert (a.fell_over, a.passed_over) == (True, [{"channel": "web"}])
        assert (a.seat, a.saw, a.ignored) == ({"surface": "S", "model": "M"}, "video", ["fps"])
        assert (a.offset_seconds, a.offset_exact, a.cut) == (1.5, True, [{"n": 1}])
        assert (a.reply_shape, a.raw_reply, a.repaired) == ("prose", "raw", True)
        assert (a.way, a.fps, a.frames, a.sheets) == ("file", 1.0, 10, 2)
        assert (a.heard, a.searched, a.tools) == (True, False, ["x"])
        assert a.placed_passed_over == [{"seat": "z"}]
        assert a.measured["tokens"] == 100 and a.measured["basis"] == "static"
        assert a.answered_by.surface == "S" and a.answered_by.model == "M"
        assert a.answered_by.channel == "api" and a.answered_by.way == "file"
        assert a.backend_status == "done" and a.route == bv.ROUTE_API
        assert a.input_token_ratio == pytest.approx(7 / 100)
        assert a.schema_failure_final is False

    def test_an_audio_job(self) -> None:
        job = ba.AudioJob(
            status="done", finished=True, audio_id="a1", timed=True, answered_by="cli",
            segments=[{"start": 1.0, "end": 2.0, "text": "t"}], seat={"site": "antigravity"},
            model="m", cost_usd=0.0, usage={"u": 1}, measured={"incomplete": False},
            passed_over=[{"site": "x"}], paid_option={"estimatedCostUsd": 0.04}, repaired=True,
            request_id="rq", reason="r", error="e", refusal_kind=None,
        )
        a = rb.answer_from(job)
        assert (a.kind, a.handle, a.timed, a.model) == (r.KIND_AUDIO, "a1", True, "m")
        assert a.segments == [{"start": 1.0, "end": 2.0, "text": "t"}]
        assert (a.paid_option, a.passed_over) == ({"estimatedCostUsd": 0.04}, [{"site": "x"}])
        assert (a.measured, a.usage, a.repaired, a.request_id) == (
            {"incomplete": False}, {"u": 1}, True, "rq"
        )
        assert a.answered_by.channel == "cli" and a.answered_by.surface == "antigravity"
        assert a.answered_by.tier == r.TIER_SUB and a.route == bv.ROUTE_SUBSCRIPTION

    def test_an_audio_content_refusal_is_refused(self) -> None:
        job = ba.AudioJob(status="failed", finished=True, refusal_kind="content")
        assert rb.answer_from(job).status == r.STATUS_REFUSED
        assert rb.answer_from(ba.AudioJob(status="failed", finished=True, reason="refused")).refused

    def test_a_paid_audio_answer(self) -> None:
        job = ba.AudioJob(status="done", finished=True, answered_by="api", cost_usd=0.04)
        a = rb.answer_from(job)
        assert (a.answered_by.tier, a.route, a.cost_complete) == (r.TIER_PAID, bv.ROUTE_API, True)


class TestATextAnswer:
    def test_done(self) -> None:
        a = rb.answer_from(bw.TextAnswer(answer="hi", model="m", schema_ok=True, usage={"a": 1}))
        assert (a.status, a.answer, a.model, a.schema_ok) == (r.STATUS_DONE, "hi", "m", True)
        assert (a.cost_usd, a.free, a.answered_by.tier) == (0.0, True, r.TIER_SUB)

    @pytest.mark.parametrize("kind", ["key", "account"])
    def test_a_run_ceiling_is_failed_and_held_with_its_reset(self, kind: str) -> None:
        a = rb.answer_from(
            bw.TextAnswer(ceiling_kind=kind, ceiling_message="m", until="2026-12-20T00:00:00Z")
        )
        assert (a.status, a.declined, a.held) == (r.STATUS_FAILED, True, True)
        assert (a.reason, a.ceiling_kind, a.until) == (
            f"ceiling:{kind}", kind, "2026-12-20T00:00:00Z"
        )

    def test_unavailable_and_held_ids_are_failed_and_declined(self) -> None:
        for answer in (
            bw.TextAnswer(unavailable_reason="plans_out", until="u"),
            bw.TextAnswer(held_id="h1"),
        ):
            a = rb.answer_from(answer)
            assert (a.status, a.declined) == (r.STATUS_FAILED, True)
        assert rb.answer_from(bw.TextAnswer(held_id="h1")).reason == "held"

    def test_still_running_is_running_with_its_handle(self) -> None:
        a = rb.answer_from(bw.TextAnswer(pending_run_id="run1"))
        assert (a.status, a.finished, a.handle) == (r.STATUS_RUNNING, False, "run1")

    def test_a_text_ask_names_how_long_to_wait(self) -> None:
        router = r.Router({"bloomwinnow": rb.BloomwinnowBackend(text=object())})
        with pytest.raises(r.RouterError, match="how long to wait"):
            router.ask(
                r.Ask(prompt="p", need=r.Need(), spend=r.Spend(), request_id="x")
            )


class TestEveryBackendFailureIsARouterError:
    @pytest.mark.parametrize(
        "error",
        [
            bv.BloomwinnowVideoError("x", status=400, code="c", reason="r"),
            ba.BloomwinnowAudioError("x"),
            bw.BloomwinnowError("x", code="c", status=429),
        ],
    )
    def test_a_caller_written_against_the_router_catches_it(self, error: Exception) -> None:
        assert isinstance(error, r.RouterError)

    def test_the_text_clients_argument_order_is_kept(self) -> None:
        error = bw.BloomwinnowError("m", "the-code", 503)
        assert (error.code, error.status) == ("the-code", 503)

    def test_the_fallback_rule_reads_any_router_error(self) -> None:
        plumbing = r.RouterError("x", status=400, code=r.PLUMBING_CODE)
        assert r.gateway_fallback_reason(plumbing) == r.PLUMBING_CODE
        assert r.gateway_fallback_reason(r.RouterError("x", reason="no_key")) == "no_key"
        assert r.gateway_fallback_reason(r.RouterError("x", reason="over_cap")) is None
        assert r.gateway_fallback_reason(RuntimeError("x")) is None

    def test_the_moved_names_are_still_where_everything_looks_for_them(self) -> None:
        for name in (
            "HELD_REASONS", "OVER_CAP_STOPPED", "PLUMBING_REASONS", "POLL_DEADLINE_SECONDS",
            "is_held_reason", "plumbing_reason", "gateway_fallback_reason", "scrub_gateway_ids",
            "transcript_lines", "TRANSCRIPT_MAX_BYTES",
        ):
            assert getattr(bv, name) is getattr(r, name), name


class TestTheEstimate:
    def test_an_audio_measure_comes_back_as_an_estimate(self) -> None:
        class Audio:
            def measure_audio(self, url: str, start: float = 0.0, mime: str | None = None) -> Any:
                assert (url, start, mime) == ("u", 12.0, "audio/mpeg")
                return ba.AudioMeasure(
                    model="m", duration_sec=100.0, tokens=3200, estimated_cost_usd=0.04,
                    budget_usd=0.05, max_output_tokens=8192, price={"in": 1},
                )

        estimate = r.as_router(Audio(), "audio").measure(
            r.Ask(
                prompt="", need=AUDIO_NEED, spend=r.Spend(allow_paid=True), request_id="",
                media=r.Media(kind=r.MODALITY_AUDIO, url="u", start_s=12.0, mime="audio/mpeg"),
            )
        )
        assert (estimate.budget_usd, estimate.estimated_cost_usd) == (0.05, 0.04)
        assert (estimate.model, estimate.tokens, estimate.duration_s) == ("m", 3200, 100.0)

    def test_a_video_measure_is_not_mapped_and_says_so(self) -> None:
        with pytest.raises(r.RouterError, match="only an audio ask"):
            router_for(RecordingVideo()).measure(video_ask())
