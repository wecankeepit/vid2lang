"""Falling back to the direct Gemini path when bloomwinnow cannot pay Google (Phase 16).

The rule is narrow and has to stay narrow: a 400 whose ``error.code`` is ``failed-precondition``,
or a refused job whose ``reason`` is ``no_key`` or ``key_unusable``, is plumbing and falls back.
A ceiling, a content refusal, a 503 and a 400 about the video are none of those and must keep
behaving exactly as they did — so most of what follows is controls.

Why not match the message: §15.20 (bloomwinnow 0bc3304) says to key on the code, and gives one
code three wordings — no Google key at all ("add your Google AI key …"), a shared key that
cannot be opened (the live refusal of 2026-12-15, "no sealed copy of account google-0a1b2c3d
from onebrowser"), and the vid2lang entry not being offered. A rule written against any one of
them misses the other two, and the first classification of the live one — ``unsupported_media``,
from a substring list — is what a message-based rule looks like when it is wrong.
"""

from __future__ import annotations

from typing import Any

import pytest
from gateway_fixtures import SHOTS, FakeGateway

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import daemon as daemon_module
from vid2lang_worker import eyes as eyes_module
from vid2lang_worker import gemini_file
from vid2lang_worker.router import RouterError

#: The refusal bloomwinnow actually returned, kept verbatim as the fixture.
LIVE_400 = {
    "error": {
        "code": "failed-precondition",
        "message": "no sealed copy of account google-0a1b2c3d from onebrowser",
    }
}

#: The wording §15.20 documents for the same code — the reason a message is not the key.
CONTRACT_400 = {"error": {"code": "failed-precondition", "message": "add your Google AI key"}}



def client(replies: list[tuple[int, dict[str, Any]]]) -> bv.BloomwinnowVideo:
    video = bv.BloomwinnowVideo("bw_test")
    index = {"i": 0}

    def fake_call(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        reply = replies[min(index["i"], len(replies) - 1)]
        index["i"] += 1
        return reply

    video._call = fake_call  # type: ignore[method-assign]
    return video


class TestWhatTheClientKeepsFromARefusal:
    def test_a_measure_keeps_the_code(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            client([(400, LIVE_400)]).measure("p", bv.video_object("https://youtu.be/x"), "r")
        assert caught.value.code == "failed-precondition"
        assert caught.value.status == 400
        assert "no sealed copy" in str(caught.value)

    def test_an_ask_keeps_the_code(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            client([(400, LIVE_400)]).ask(
                prompt="p",
                video=bv.video_object("https://youtu.be/x", start=0, end=10),
                request_id="r",
                cap_usd=1.0,
            )
        assert caught.value.code == "failed-precondition"

    def test_a_read_keeps_the_code_because_a_key_can_lapse_mid_job(self) -> None:
        # This used to raise a bare status without reading the body at all, so a key that
        # lapsed between the create and the read looked like the gateway being down. The
        # create is the expensive call; the read is where a long job is lost.
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            client([(400, LIVE_400)]).read("vid-1", 45)
        assert caught.value.code == "failed-precondition"
        assert caught.value.status == 400

    def test_a_body_with_no_code_still_gives_a_message(self) -> None:
        with pytest.raises(bv.BloomwinnowVideoError) as caught:
            client([(500, {})]).measure("p", bv.video_object("https://youtu.be/x"), "r")
        assert caught.value.code is None
        assert "500 measuring" in str(caught.value)


class TestWhatFallsBack:
    def test_the_live_refusal_falls_back(self) -> None:
        error = bv.BloomwinnowVideoError("x", status=400, code=bv.PLUMBING_CODE)
        assert bv.gateway_fallback_reason(error) == "failed-precondition"

    @pytest.mark.parametrize("reason", bv.PLUMBING_REASONS)
    def test_both_key_reasons_fall_back(self, reason: str) -> None:
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError("x", reason=reason)) == reason

    @pytest.mark.parametrize("reason", ["over_cap", "month_cap"])
    def test_a_ceiling_does_not_fall_back(self, reason: str) -> None:
        # The cap just declined this spend; paying Google directly spends what it refused.
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError("x", reason=reason)) is None

    # `unknown_length` is in §15.20's reason list and was missing from the condensed copy this
    # was first written against. Behaviour was already right — a plain failure, neither a ceiling
    # nor plumbing — but the control did not cover it until the verbatim text was read.
    @pytest.mark.parametrize("reason", ["unknown_price", "bad_file", "unknown_length"])
    def test_the_other_refusals_do_not_fall_back(self, reason: str) -> None:
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError("x", reason=reason)) is None

    @pytest.mark.parametrize("status", [401, 403, 500, 503, None])
    def test_the_code_alone_is_not_enough(self, status: int | None) -> None:
        error = bv.BloomwinnowVideoError("x", status=status, code=bv.PLUMBING_CODE)
        assert bv.gateway_fallback_reason(error) is None

    @pytest.mark.parametrize("code", ["invalid-argument", "not-found", "permission-denied"])
    def test_a_400_with_another_code_is_not_plumbing(self, code: str) -> None:
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError("x", 400, code)) is None

    @pytest.mark.parametrize(
        "message", [LIVE_400["error"]["message"], CONTRACT_400["error"]["message"]]
    )
    def test_the_message_is_never_the_key(self, message: str) -> None:
        # Both are the real thing with the code stripped. If either fell back the rule would
        # be reading prose, which is what got this classified as unsupported_media.
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError(message, 400)) is None
        assert bv.gateway_fallback_reason(RuntimeError(message)) is None

    def test_the_decision_does_not_depend_on_the_message_at_all(self) -> None:
        # §15.20 names three wordings and we have the text of two, so rather than inventing the
        # third, this asserts the property that makes the count irrelevant: two errors identical
        # but for their message classify the same. A wording nobody has written yet cannot
        # break it.
        messages = [
            LIVE_400["error"]["message"],
            CONTRACT_400["error"]["message"],
            "the vid2lang entry is not offered on this account",
            "",
            "something nobody has written yet",
        ]
        verdicts = {
            bv.gateway_fallback_reason(
                bv.BloomwinnowVideoError(m, status=400, code=bv.PLUMBING_CODE)
            )
            for m in messages
        }
        assert verdicts == {"failed-precondition"}

        ceilings = {
            bv.gateway_fallback_reason(bv.BloomwinnowVideoError(m, reason="over_cap"))
            for m in messages
        }
        assert ceilings == {None}, "and a ceiling stays a ceiling"

    def test_something_that_is_not_the_gateways_own_error(self) -> None:
        assert bv.gateway_fallback_reason(RuntimeError("no bloomwinnow key")) is None
        assert bv.gateway_fallback_reason(ValueError("x")) is None

    def test_plumbing_reason_asks_the_same_of_a_jobs_reason(self) -> None:
        assert bv.plumbing_reason("no_key") == "no_key"
        assert bv.plumbing_reason("key_unusable") == "key_unusable"
        assert bv.plumbing_reason("over_cap") is None
        assert bv.plumbing_reason(None) is None
        assert bv.plumbing_reason("") is None

    @pytest.mark.parametrize("kind", ["prohibited", "recitation"])
    def test_a_content_refusal_is_not_plumbing(self, kind: str) -> None:
        # A model that would not answer will not answer on the direct path either.
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError(kind, 400)) is None
        assert bv.gateway_fallback_reason(bv.BloomwinnowVideoError("x", reason=kind)) is None


class TestWhatTheAnswerActuallyCarries:
    def test_payment_is_parsed(self) -> None:
        job = client(
            [
                (
                    200,
                    {
                        "video_id": "v1",
                        "status": "done",
                        "finished": True,
                        "answer": "{}",
                        "payment": {"from": "sealed", "accountId": "google-0a1b2c3d"},
                    },
                )
            ]
        ).ask(
            prompt="p",
            video=bv.video_object("https://youtu.be/x", start=0, end=10),
            request_id="r",
            cap_usd=1.0,
        )
        assert job.payment == {"from": "sealed", "accountId": "google-0a1b2c3d"}

    def test_an_answer_without_ratio_gives_none_not_a_zero(self) -> None:
        # Contractual as of §15.20 at `5c8b4c8` but still optional here: a job answered before
        # their deploy of that change carries none. Missing must not read as "the ratio was 0",
        # which would look like a free call, nor as a fault — which is what the None on the
        # first real video job looked like.
        job = client(
            [(200, {"video_id": "v1", "status": "done", "finished": True, "answer": "{}"})]
        ).ask(
            prompt="p",
            video=bv.video_object("https://youtu.be/x", start=0, end=10),
            request_id="r",
            cap_usd=1.0,
        )
        assert job.ratio is None
        assert job.payment == {}


    def test_a_ratio_is_parsed_once_they_send_one(self) -> None:
        # bloomwinnow `5c8b4c8`: `costUsd` ÷ the measured estimate. 0.5888 is the first real
        # video job's figure, so this is that job's answer as it will arrive after their deploy.
        job = client(
            [
                (
                    200,
                    {
                        "video_id": "v1",
                        "status": "done",
                        "finished": True,
                        "answer": "{}",
                        "ratio": 0.5888,
                    },
                )
            ]
        ).ask(
            prompt="p",
            video=bv.video_object("https://youtu.be/x", start=0, end=10),
            request_id="r",
            cap_usd=1.0,
        )
        assert job.ratio == 0.5888


class TestTheAccountIdStaysOut:
    def test_the_live_message_loses_the_id_and_keeps_the_sentence(self) -> None:
        scrubbed = bv.scrub_gateway_ids(LIVE_400["error"]["message"])
        assert scrubbed == "no sealed copy of account google-[account] from onebrowser"
        assert "0a1b2c3d" not in scrubbed

    def test_every_id_goes_not_only_the_first(self) -> None:
        assert (
            bv.scrub_gateway_ids("google-0a1b2c3d fell back to google-deadbeef")
            == "google-[account] fell back to google-[account]"
        )

    @pytest.mark.parametrize("message", ["add your Google AI key", "kind video is not built yet"])
    def test_a_message_with_no_id_is_untouched(self, message: str) -> None:
        assert bv.scrub_gateway_ids(message) == message

    @pytest.mark.parametrize("text", ["google-ai-studio", "see google docs"])
    def test_a_word_that_merely_starts_with_google_is_left_alone(self, text: str) -> None:
        assert bv.scrub_gateway_ids(text) == text


class FakeInteractions:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def create(self, **kw: Any) -> Any:
        self.calls += 1
        return type("I", (), {"output_text": self.text, "usage": None})()


def direct_path(monkeypatch: pytest.MonkeyPatch, text: str = SHOTS) -> FakeInteractions:
    """Stub `genai.Client` so the direct path can be taken without touching Google."""
    from google import genai

    interactions = FakeInteractions(text)
    monkeypatch.setattr(
        genai, "Client", lambda **kw: type("C", (), {"interactions": interactions})()
    )
    return interactions


class TestTheEyesWindowFallsBack:
    def _window(self, gateway: Any) -> Any:
        return eyes_module.analyze_window(
            "key",
            "https://youtu.be/x",
            60.0,
            360.0,
            "SYSTEM",
            "window {start} to {end}",
            {"type": "object"},
            gateway=gateway,
        )

    def test_a_plumbing_refusal_takes_the_direct_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        direct = direct_path(monkeypatch)
        gateway = FakeGateway(
            raises=bv.BloomwinnowVideoError("x", status=400, code=bv.PLUMBING_CODE)
        )
        result = self._window(gateway)
        assert gateway.asks == 1, "the gateway was tried first"
        assert direct.calls == 1, "and Google was asked directly after it refused"
        assert result.shots, "the window still produced its shots"
        assert result.gateway_fallback == "failed-precondition"

    def test_a_no_key_job_takes_the_direct_path_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        direct = direct_path(monkeypatch)
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=True, reason="no_key"))
        result = self._window(gateway)
        assert direct.calls == 1
        assert result.gateway_fallback == "no_key"

    def test_a_ceiling_is_still_held_and_not_fallen_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        direct = direct_path(monkeypatch)
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=True, reason="over_cap"))
        with pytest.raises(eyes_module.EyesHeld):
            self._window(gateway)
        assert direct.calls == 0, "paying Google directly spends what the cap refused"

    @pytest.mark.parametrize("kind", ["prohibited", "recitation"])
    def test_a_content_refusal_is_still_a_refusal(
        self, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        direct = direct_path(monkeypatch)
        gateway = FakeGateway(
            job=bv.VideoJob(status="done", finished=True, refusal_kind=kind)
        )
        with pytest.raises(eyes_module.EyesError) as caught:
            self._window(gateway)
        assert caught.value.kind == "content_blocked"
        assert direct.calls == 0, "the model would refuse the same video on the direct path"

    def test_an_unrelated_failure_is_not_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        direct = direct_path(monkeypatch)
        gateway = FakeGateway(raises=bv.BloomwinnowVideoError("gateway down", status=503))
        with pytest.raises(bv.BloomwinnowVideoError):
            self._window(gateway)
        assert direct.calls == 0

    def test_a_plumbing_refusal_is_read_before_the_unfinished_case(self) -> None:
        # §15.20 (0bc3304) now says `finished` is true for every end state, so this fixture's
        # `finished=False` is no longer a shape the gateway produces. Kept deliberately: it is
        # the control that the outcome is read from `status`, not from `finished`, so a client
        # cannot drift back to reporting a refusal as "returned no output".
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=False, reason="no_key"))
        with pytest.raises(RouterError) as caught:
            eyes_module._analyze_window_via_gateway(
                gateway, "https://youtu.be/x", 60.0, 360.0, "S", "w {start} {end}", {}
            )
        assert caught.value.reason == "no_key"
        assert "no output" not in str(caught.value)


class TestTheRunRecordsIt:
    def test_run_reports_the_fallback_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        direct_path(monkeypatch)
        seen: list[str] = []
        gateway = FakeGateway(job=bv.VideoJob(status="refused", finished=True, reason="no_key"))
        eyes_module.run(
            "key",
            "https://youtu.be/x",
            700.0,  # long enough for more than one window
            None,
            gateway=gateway,
            on_gateway_fallback=seen.append,
        )
        assert len(eyes_module.windows(700.0)) > 1, "the control: this video has many windows"
        assert seen == ["no_key"], "once per run, not once per window"

    def test_nothing_is_reported_when_the_gateway_works(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        gateway = FakeGateway(job=bv.VideoJob(status="done", finished=True, answer=SHOTS))
        eyes_module.run(
            "key",
            "https://youtu.be/x",
            310.0,
            None,
            gateway=gateway,
            on_gateway_fallback=seen.append,
        )
        assert seen == []


class TestArmAPrimeReportsTheReason:
    def test_a_refusal_says_why_rather_than_saying_nothing(self) -> None:
        # It used to fall through to "the gateway returned no output": a job refused for
        # `no_key` was recorded as having said nothing, when it had said exactly why.
        job = bv.VideoJob(status="refused", finished=True, reason="no_key")
        with pytest.raises(RouterError) as caught:
            gemini_file.finish_gateway_job(FakeGateway(job=job), job, 1.0)
        assert caught.value.reason == "no_key"
        assert "no output" not in str(caught.value)
        assert bv.gateway_fallback_reason(caught.value) == "no_key"

    def test_a_ceiling_is_still_held(self) -> None:
        job = bv.VideoJob(status="refused", finished=True, reason="over_cap")
        with pytest.raises(gemini_file.GeminiFileHeld):
            gemini_file.finish_gateway_job(FakeGateway(job=job), job, 1.0)

    @pytest.mark.parametrize("kind", ["prohibited", "recitation"])
    def test_a_content_refusal_is_still_a_content_block(self, kind: str) -> None:
        job = bv.VideoJob(status="done", finished=True, refusal_kind=kind)
        with pytest.raises(gemini_file.GeminiFileError) as caught:
            gemini_file.finish_gateway_job(FakeGateway(job=job), job, 1.0)
        assert caught.value.kind == "content_blocked"

    def test_a_finished_job_with_no_answer_still_says_so(self) -> None:
        job = bv.VideoJob(status="done", finished=True, answer=None)
        with pytest.raises(gemini_file.GeminiFileError) as caught:
            gemini_file.finish_gateway_job(FakeGateway(job=job), job, 1.0)
        assert caught.value.kind == "invalid_output"


class TestTheStrandedRunIsClosed:
    def test_agentic_eyes_owns_a_run_and_must_mark_it_failed(self) -> None:
        assert "agentic_eyes" in daemon_module.RUN_OWNING_TASK_TYPES

    def test_the_other_run_owning_types_are_still_there(self) -> None:
        #: `twelvelabs_analyze` stood here until its worker code went on 2026-12-17. It is
        #: not simply absent from this list: it is absent from `HANDLERS` too, so there is
        #: no longer a task of that type that could strand a run.
        assert "gemini_file_analyze" in daemon_module.RUN_OWNING_TASK_TYPES
        assert "twelvelabs_analyze" not in daemon_module.SUPPORTED_TASK_TYPES

    def test_the_types_that_own_no_run_stay_out(self) -> None:
        # `render_pdf` documents why it must not touch the report when it fails, and
        # `classify_motion` moves no stage at all.
        for task_type in ("classify_motion", "render_pdf", "transcript"):
            assert task_type not in daemon_module.RUN_OWNING_TASK_TYPES

    def test_every_named_type_is_a_real_handler(self) -> None:
        from vid2lang_worker.tasks import HANDLERS

        for task_type in daemon_module.RUN_OWNING_TASK_TYPES:
            assert task_type in HANDLERS, "a tuple naming a type nothing dispatches is dead"

    def test_the_daemon_reads_the_tuple_rather_than_a_literal(self) -> None:
        from pathlib import Path

        source = Path(daemon_module.__file__).read_text()
        branch = source[source.index("elif task.type in") :]
        assert "RUN_OWNING_TASK_TYPES" in branch[:80], (
            "an inline tuple here is how agentic_eyes was missed in the first place"
        )


class TestTheRecordNamesBothRoutes:
    """Step C puts onebrowser's seats in front of the paid route, so `reason` alone stops being
    readable at three routes: it says why a run left one and not what fell back to what. Added
    before any run carried the field, which is the only cheap time to add it."""

    def test_the_route_names_are_one_list(self) -> None:
        routes = (
            bv.ROUTE_SUBSCRIPTION,
            bv.ROUTE_API,
            bv.ROUTE_DIRECT,
        )
        assert len(set(routes)) == 3
        assert bv.ROUTE_API == "bloomwinnow-api"
        assert bv.ROUTE_DIRECT == "gemini-direct"

    def test_the_names_match_the_shared_type(self) -> None:
        # The worker duplicates the vocabulary because it is Python; the comment is the link,
        # so this is the check that the link is still true.
        from pathlib import Path as _Path

        shared = _Path(__file__).resolve().parents[2] / "packages/shared/src/types/firestore.ts"
        text = shared.read_text()
        line = next(
            row for row in text.splitlines() if row.startswith("export type GatewayRoute")
        )
        for route in (
            bv.ROUTE_SUBSCRIPTION,
            bv.ROUTE_API,
            bv.ROUTE_DIRECT,
        ):
            assert f"'{route}'" in line, f"{route} is not in the shared GatewayRoute union"

    @pytest.mark.parametrize("marker", ["run_gemini_file_task", "run_agentic_eyes_task"])
    def test_both_writers_name_the_routes(self, marker: str) -> None:
        from pathlib import Path as _Path

        from vid2lang_worker import tasks

        source = _Path(tasks.__file__).read_text()
        body = source[source.index(f"def {marker}") :]
        body = body[: body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
        write = body[body.index("gatewayFallback") :][:400]
        assert "ROUTE_API" in write, f"{marker} does not record which route was left"
        assert "ROUTE_DIRECT" in write, f"{marker} does not record which route answered"


class TestThePollingLoopsStop:
    def test_the_deadline_leaves_room_past_the_45_minute_job_limit(self) -> None:
        assert bv.POLL_DEADLINE_SECONDS > 45 * 60
        assert bv.POLL_DEADLINE_SECONDS < 90 * 60

    def test_the_eyes_loop_has_a_deadline(self) -> None:
        from pathlib import Path

        source = Path(eyes_module.__file__).read_text()
        loop = source[source.index("while not job.finished") :]
        assert "time.monotonic() < deadline" in loop[:120], (
            "the worker has no platform timeout to end a loop that never stops"
        )

    def test_a_job_that_never_finishes_is_not_polled_for_good(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The deadline is the thing under test, so the clock moves rather than the test
        # waiting fifty minutes: each read advances it by a quarter of an hour.
        clock = {"t": 0.0}
        monkeypatch.setattr(eyes_module.time, "monotonic", lambda: clock["t"])

        class NeverFinishes:
            def __init__(self) -> None:
                self.reads = 0

            def ask(self, **kw: Any) -> Any:
                return bv.VideoJob(status="running", finished=False, video_id="v1")

            def read(self, video_id: str, wait: int = 0) -> Any:
                self.reads += 1
                clock["t"] += 900
                # Without this the test would *hang* rather than fail if the deadline were
                # removed, and a hanging test says nothing to whoever removed it. Checked:
                # taking the deadline out makes this raise, not spin.
                if self.reads > 20:
                    raise AssertionError("this loop has no deadline")
                return bv.VideoJob(status="running", finished=False, video_id="v1")

        gateway = NeverFinishes()
        with pytest.raises(eyes_module.EyesError) as caught:
            eyes_module._analyze_window_via_gateway(
                gateway, "https://youtu.be/x", 60.0, 360.0, "S", "w {start} {end}", {}
            )
        assert gateway.reads < 10, "it stopped"
        assert caught.value.kind in ("invalid_output", "timeout")


class TestTheseChecksCanFail:
    def test_a_widened_rule_would_be_caught(self) -> None:
        def wide(error: BaseException) -> str | None:
            return "failed-precondition" if isinstance(error, bv.BloomwinnowVideoError) else None

        ceiling = bv.BloomwinnowVideoError("x", reason="over_cap")
        assert wide(ceiling) == "failed-precondition"
        assert bv.gateway_fallback_reason(ceiling) is None

    def test_a_message_based_rule_would_be_caught(self) -> None:
        def by_message(error: BaseException) -> str | None:
            text = str(error)
            return "failed-precondition" if "sealed copy" in text else None

        plain = RuntimeError(LIVE_400["error"]["message"])
        assert by_message(plain) == "failed-precondition"
        assert bv.gateway_fallback_reason(plain) is None

    def test_a_scrubber_that_did_nothing_would_be_caught(self) -> None:
        assert bv.scrub_gateway_ids(LIVE_400["error"]["message"]) != LIVE_400["error"]["message"]
